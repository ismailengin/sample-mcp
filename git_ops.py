import logging
import os
import re
import subprocess
import tempfile
import threading
from datetime import datetime
from pathlib import Path
import httpx
import yaml

logger = logging.getLogger("k8s-config-mcp")

GHE_HOST = os.environ["GHE_HOST"].rstrip("/")  # Örn: https://github.sirket.com
GHE_API_URL = f"{GHE_HOST}/api/v3"
GHE_TOKEN = os.environ["GHE_TOKEN"]
REPOS_BASE_DIR = Path(os.environ.get("REPOS_BASE_DIR", "/repos"))
REPOS_CONFIG_FILE = Path(os.environ.get("REPOS_CONFIG_FILE", "/app/repos.yaml"))
BOT_NAME = os.environ.get("BOT_NAME", "k8s-config-bot")
BOT_EMAIL = os.environ.get("BOT_EMAIL", "k8s-config-bot@sirket.com")

_repo_locks: dict[str, threading.Lock] = {}


def load_repos() -> dict[str, dict]:
    with open(REPOS_CONFIG_FILE, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    repos = data.get("repos", {})
    for name in repos:
        _repo_locks.setdefault(name, threading.Lock())
    return repos


ALLOWED_REPOS = load_repos()


def _git_env() -> dict[str, str]:
    """Token'ı .git/config'e yazmadan credential helper üzerinden verir."""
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


def init_repos() -> None:
    """Servis başlarken izinli repoları clone'lar veya günceller."""
    REPOS_BASE_DIR.mkdir(parents=True, exist_ok=True)
    for name, cfg in ALLOWED_REPOS.items():
        repo_dir = REPOS_BASE_DIR / name
        clone_url = f"{GHE_HOST}/{cfg['full_name']}.git"
        if not (repo_dir / ".git").exists():
            logger.info("Cloning repo: %s", name)
            _run_git(["clone", "--branch", cfg["base_branch"], clone_url, str(repo_dir)])
        else:
            sync_repo(name)


def sync_repo(repo: str) -> Path:
    if repo not in ALLOWED_REPOS:
        raise ValueError(f"Yetkisiz repo: {repo}")
    cfg = ALLOWED_REPOS[repo]
    repo_dir = REPOS_BASE_DIR / repo
    base = cfg["base_branch"]

    with _repo_locks[repo]:
        _run_git(["fetch", "origin", base], cwd=repo_dir)
        _run_git(["reset", "--hard", f"origin/{base}"], cwd=repo_dir)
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
    for name in ALLOWED_REPOS:
        repo_dir = sync_repo(name)
        proc = subprocess.run(
            ["rg", "-n", "--max-count", "10", "--glob", "!.git/*", query, str(repo_dir)],
            capture_output=True,
            text=True,
        )
        if proc.stdout:
            cleaned = proc.stdout.replace(str(repo_dir) + "/", "")
            results.append(f"=== {name} ===\n{cleaned.strip()}")
    return "\n\n".join(results) if results else "Eşleşme bulunamadı."


def read_repo_file(repo: str, rel_path: str) -> str:
    repo_dir = sync_repo(repo)
    target = _safe_rel_path(repo_dir, rel_path)
    if not target.is_file():
        raise FileNotFoundError(f"Dosya bulunamadı: {repo}/{rel_path}")
    return target.read_text(encoding="utf-8")


def validate_kustomize_change(repo: str, rel_path: str, updated_content: str, overlay_dir: str) -> str:
    repo_dir = sync_repo(repo)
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
    repo_dir = sync_repo(repo)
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
    headers = {
        "Authorization": f"Bearer {GHE_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    payload = {
        "title": pr_title,
        "head": branch_name,
        "base": base,
        "body": pr_description,
    }

    with httpx.Client(timeout=20.0) as client:
        resp = client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        pr_url = resp.json()["html_url"]

    logger.info("PR created for %s/%s -> %s", repo, rel_path, pr_url)
    return f"Pull Request oluşturuldu: {pr_url}"
