import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
import httpx

logger = logging.getLogger("k8s-config-mcp")

GHE_HOST = os.environ["GHE_HOST"].rstrip("/")  # Örn: https://github.sirket.com
GHE_API_URL = f"{GHE_HOST}/api/v3"
GHE_TOKEN = os.environ["GHE_TOKEN"]
REPOS_BASE_DIR = Path(os.environ.get("REPOS_BASE_DIR", "/repos"))
BOT_NAME = os.environ.get("BOT_NAME", "k8s-config-bot")
BOT_EMAIL = os.environ.get("BOT_EMAIL", "k8s-config-bot@sirket.com")

# Opsiyonel: Sadece belirli bir organizasyondaki repoları almak istersen (boşsa hepsini alır)
GHE_ORG_FILTER = os.environ.get("GHE_ORG_FILTER", "").strip()
SYNC_TTL_SECONDS = int(os.environ.get("SYNC_TTL_SECONDS", "60"))

ALLOWED_REPOS: dict[str, dict] = {}
_repo_locks: dict[str, threading.Lock] = {}
_last_sync: dict[str, float] = {}
_discovery_lock = threading.Lock()


def _ghe_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {GHE_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(args: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    cred_helper = "!f() { echo username=x-access-token; echo password=$GHE_TOKEN; }; f"
    cmd = ["git", "-c", f"credential.helper={cred_helper}"] + args
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=_git_env(),
        capture_output=True,
        text=True,
        check=check,
    )


def discover_and_init_repos() -> list[str]:
    """Token'ın erişebildiği tüm aktif repoları GHE API'den çeker ve clone'lar."""
    REPOS_BASE_DIR.mkdir(parents=True, exist_ok=True)
    discovered: dict[str, dict] = {}

    with httpx.Client(timeout=20.0) as client:
        page = 1
        while True:
            resp = client.get(
                f"{GHE_API_URL}/user/repos",
                headers=_ghe_headers(),
                params={"per_page": 100, "page": page, "sort": "full_name"},
            )
            resp.raise_for_status()
            batch = resp.json()
            if not batch:
                break

            for r in batch:
                if r.get("archived") or r.get("disabled"):
                    continue
                if GHE_ORG_FILTER and r["owner"]["login"].lower() != GHE_ORG_FILTER.lower():
                    continue

                full_name = r["full_name"]  # org/repo-adi (çakışmayı önlemek için key olarak kullanılır)
                discovered[full_name] = {
                    "full_name": full_name,
                    "base_branch": r.get("default_branch") or "main",
                }

            if len(batch) < 100:
                break
            page += 1

    with _discovery_lock:
        ALLOWED_REPOS.clear()
        ALLOWED_REPOS.update(discovered)
        for full_name in ALLOWED_REPOS:
            _repo_locks.setdefault(full_name, threading.Lock())

    for full_name, cfg in list(ALLOWED_REPOS.items()):
        repo_dir = _repo_dir(full_name)
        clone_url = f"{GHE_HOST}/{full_name}.git"
        if not (repo_dir / ".git").exists():
            repo_dir.parent.mkdir(parents=True, exist_ok=True)
            logger.info("Cloning repo: %s", full_name)
            _run_git(["clone", "--branch", cfg["base_branch"], clone_url, str(repo_dir)])
            _last_sync[full_name] = time.time()
        else:
            sync_repo(full_name, force=True)

    return sorted(ALLOWED_REPOS.keys())


def _repo_dir(repo: str) -> Path:
    return REPOS_BASE_DIR / repo


def sync_repo(repo: str, force: bool = False) -> Path:
    if repo not in ALLOWED_REPOS:
        raise ValueError(f"Yetkisiz veya bulunamayan repo: {repo}. (Format: org/repo)")
    cfg = ALLOWED_REPOS[repo]
    repo_dir = _repo_dir(repo)
    base = cfg["base_branch"]

    now = time.time()
    if not force and (now - _last_sync.get(repo, 0)) < SYNC_TTL_SECONDS:
        return repo_dir

    with _repo_locks[repo]:
        _run_git(["fetch", "origin", base], cwd=repo_dir)
        _run_git(["reset", "--hard", f"origin/{base}"], cwd=repo_dir)
        _last_sync[repo] = time.time()
    return repo_dir


def _safe_rel_path(base_dir: Path, rel_path: str) -> Path:
    base = base_dir.resolve()
    target = (base / rel_path).resolve()
    if not str(target).startswith(str(base) + os.sep):
        raise ValueError(f"Geçersiz dosya yolu: {rel_path}")
    return target


def _sanitize_branch(hint: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9/_-]", "-", hint).strip("-/")
    if clean in {"main", "master", ""}:
        raise ValueError("Ana branch adı kullanılamaz.")
    suffix = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"config-update/{clean[:40]}-{suffix}"


def search_in_repos(query: str) -> str:
    results = []
    for full_name in list(ALLOWED_REPOS.keys()):
        repo_dir = sync_repo(full_name, force=False)
        proc = subprocess.run(
            ["rg", "-n", "--max-count", "10", "--glob", "!.git/*", query, str(repo_dir)],
            capture_output=True,
            text=True,
        )
        if proc.stdout:
            cleaned = proc.stdout.replace(str(repo_dir) + "/", "")
            results.append(f"=== {full_name} ===\n{cleaned.strip()}")
    return "\n\n".join(results) if results else "Eşleşme bulunamadı."


def read_repo_file(repo: str, rel_path: str) -> str:
    repo_dir = sync_repo(repo, force=True)
    target = _safe_rel_path(repo_dir, rel_path)
    if not target.is_file():
        raise FileNotFoundError(f"Dosya bulunamadı: {repo}/{rel_path}")
    return target.read_text(encoding="utf-8")


def validate_kustomize_change(repo: str, rel_path: str, updated_content: str, overlay_dir: str) -> str:
    repo_dir = sync_repo(repo, force=True)
    base = ALLOWED_REPOS[repo]["base_branch"]

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        _run_git(["worktree", "add", "--detach", str(tmp_path), f"origin/{base}"], cwd=repo_dir)
        try:
            target = _safe_rel_path(tmp_path, rel_path)
            target.write_text(updated_content, encoding="utf-8")

            overlay_path = _safe_rel_path(tmp_path, overlay_dir)
            kustomize = subprocess.run(
                ["kustomize", "build", str(overlay_path)],
                capture_output=True,
                text=True,
            )
            if kustomize.returncode != 0:
                return f"KUSTOMIZE HATASI:\n{kustomize.stderr}"

            diff = _run_git(["diff"], cwd=tmp_path)
            logger.info("Validation succeeded for %s/%s", repo, rel_path)
            return f"DOĞRULAMA BAŞARILI.\n\n--- GIT DIFF ---\n{diff.stdout}"
        finally:
            _run_git(["worktree", "remove", "--force", str(tmp_path)], cwd=repo_dir, check=False)


def create_ghe_pr(
    repo: str,
    rel_path: str,
    updated_content: str,
    branch_hint: str,
    pr_title: str,
    pr_description: str,
) -> str:
    repo_dir = sync_repo(repo, force=True)
    cfg = ALLOWED_REPOS[repo]
    base = cfg["base_branch"]
    branch_name = _sanitize_branch(branch_hint)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        _run_git(
            ["worktree", "add", "-b", branch_name, str(tmp_path), f"origin/{base}"],
            cwd=repo_dir,
        )
        try:
            target = _safe_rel_path(tmp_path, rel_path)
            target.write_text(updated_content, encoding="utf-8")

            _run_git(["add", rel_path], cwd=tmp_path)
            _run_git(
                [
                    "-c", f"user.name={BOT_NAME}",
                    "-c", f"user.email={BOT_EMAIL}",
                    "commit", "-m", pr_title,
                ],
                cwd=tmp_path,
            )
            _run_git(["push", "-u", "origin", branch_name], cwd=tmp_path)
        finally:
            _run_git(["worktree", "remove", "--force", str(tmp_path)], cwd=repo_dir, check=False)
            _run_git(["branch", "-D", branch_name], cwd=repo_dir, check=False)

    url = f"{GHE_API_URL}/repos/{cfg['full_name']}/pulls"
    payload = {
        "title": pr_title,
        "head": branch_name,
        "base": base,
        "body": pr_description,
    }

    with httpx.Client(timeout=20.0) as client:
        resp = client.post(url, headers=_ghe_headers(), json=payload)
        resp.raise_for_status()
        pr_url = resp.json()["html_url"]

    logger.info("PR created for %s/%s -> %s", repo, rel_path, pr_url)
    return f"Pull Request oluşturuldu: {pr_url}"
