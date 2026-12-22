import logging
import os
from mcp.server.fastmcp import FastMCP
import git_ops

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

mcp = FastMCP(
    "k8s-config-manager",
    host="0.0.0.0",
    port=int(os.environ.get("PORT", "8000")),
)


@mcp.tool()
def list_allowed_repos() -> list[str]:
    """Token'ın erişebildiği tüm aktif repoları (org/repo formatında) listeler."""
    return sorted(git_ops.ALLOWED_REPOS.keys())


@mcp.tool()
def refresh_repos() -> list[str]:
    """GitHub Enterprise'dan yetkili repo listesini yeniden çeker ve yeni repoları clone'lar."""
    return git_ops.discover_and_init_repos()


@mcp.tool()
def search_configs(query: str) -> str:
    """Yetkili tüm repolarda uygulama, ConfigMap, Secret veya key adına göre arama yapar."""
    return git_ops.search_in_repos(query)


@mcp.tool()
def get_file(repo: str, path: str) -> str:
    """Belirtilen repo (org/repo) içindeki dosyanın güncel içeriğini okur."""
    return git_ops.read_repo_file(repo, path)


@mcp.tool()
def validate_change(repo: str, path: str, updated_content: str, overlay_dir: str) -> str:
    """
    Değişikliği izole ortamda uygular, kustomize build ile doğrular ve git diff döner.
    Remote repoda hiçbir değişiklik yapmaz.
    """
    return git_ops.validate_kustomize_change(repo, path, updated_content, overlay_dir)


@mcp.tool()
def create_pull_request(
    repo: str,
    path: str,
    updated_content: str,
    branch_hint: str,
    pr_title: str,
    pr_description: str,
) -> str:
    """
    Yeni branch açar, değişikliği commit/push eder ve GitHub Enterprise'da Pull Request oluşturur.
    Sadece kullanıcıdan açık onay alındıktan sonra çağrılmalıdır.
    """
    return git_ops.create_ghe_pr(
        repo=repo,
        rel_path=path,
        updated_content=updated_content,
        branch_hint=branch_hint,
        pr_title=pr_title,
        pr_description=pr_description,
    )


if __name__ == "__main__":
    repos = git_ops.discover_and_init_repos()
    logging.info("Discovered %d repositories.", len(repos))
    transport = os.environ.get("MCP_TRANSPORT", "sse")
    mcp.run(transport=transport)
