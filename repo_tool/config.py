from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import tomllib


@dataclass(frozen=True)
class RepoConfig:
    """仓库全局配置。"""

    name: str
    root: str
    bucket: str
    arches: tuple[str, ...]
    any_mode: str
    trash_grace_days: int
    public_url: str
    github_repo: str
    key_id: str
    sign_packages: bool
    sign_database: bool
    aur_git_mirror: str
    arm_image: str
    base_dir: Path

    def remote_arch_dir(self, arch: str) -> str:
        return f"{self.bucket}/{self.root}/{arch}"

    def remote_incoming_dir(self) -> str:
        return f"{self.bucket}/_incoming"

    def remote_trash_dir(self, date_str: str, sub: str) -> str:
        return f"{self.bucket}/_trash/{date_str}/{sub}"

    def remote_build_info(self) -> str:
        return f"{self.bucket}/build-info.json.gz"

    def public_db_url(self, arch: str) -> str:
        base = self.public_url.rstrip("/")
        return f"{base}/{arch}/{self.name}.db"


def load_config(config_path: Path | None = None) -> RepoConfig:
    """读取 repo.toml 并允许通过环境变量覆盖关键部署参数（便于 CI 与测试隔离）。"""
    if config_path is None:
        env_path = os.environ.get("REPO_CONFIG")
        if env_path:
            config_path = Path(env_path).resolve()
        else:
            config_path = Path(__file__).resolve().parent.parent / "repo.toml"

    with config_path.open("rb") as fp:
        raw = tomllib.load(fp)

    repo = raw["repo"]
    sign = raw.get("sign", {})
    build = raw.get("build", {})

    bucket = os.environ.get("REPO_BUCKET", repo["bucket"]).rstrip("/")
    root = os.environ.get("REPO_ROOT", repo["root"]).strip("/")
    name = os.environ.get("REPO_NAME", repo["name"])
    public_url = os.environ.get("REPO_PUBLIC_URL", repo["public_url"]).rstrip("/")
    github_repo = os.environ.get("REPO_GITHUB_REPO", repo.get("github_repo", "clansty/pacman.ltd"))
    key_id = os.environ.get("GPG_KEY_ID", sign.get("key_id", ""))
    grace_days_env = os.environ.get("REPO_TRASH_GRACE_DAYS")
    trash_grace_days = int(grace_days_env) if grace_days_env is not None else int(repo["trash_grace_days"])

    return RepoConfig(
        name=name,
        root=root,
        bucket=bucket,
        arches=tuple(repo["arches"]),
        any_mode=repo.get("any_mode", "copy"),
        trash_grace_days=trash_grace_days,
        public_url=public_url,
        github_repo=github_repo,
        key_id=key_id,
        sign_packages=bool(sign.get("sign_packages", True)),
        sign_database=bool(sign.get("sign_database", True)),
        aur_git_mirror=build.get("aur_git_mirror", "https://github.com/archlinux/aur.git"),
        arm_image=build.get("arm_image", "ghcr.io/clansty/archlinuxarm-base-devel:latest"),
        base_dir=config_path.parent,
    )
