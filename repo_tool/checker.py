from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from .config import RepoConfig
from .pkginfo import DbPackage, parse_db_tar, vercmp

AUR_RPC_INFO_URL = "https://aur.archlinux.org/rpc/v5/info"

RUNNER_BY_ARCH = {
    "x86_64": "ubuntu-latest",
    "aarch64": "ubuntu-24.04-arm",
}


@dataclass(frozen=True)
class BuildTarget:
    """单个需要纳入构建矩阵的任务目标。"""

    pkgbase: str
    arch: str
    source: str  # "aur" | "local"


def parse_pkg_list_file(path: Path) -> list[str]:
    """解析单列包列表文本，去重并保留声明顺序。"""
    if not path.exists():
        return []
    seen: set[str] = set()
    items: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line in seen:
            continue
        seen.add(line)
        items.append(line)
    return items


def load_pkg_targets(cfg: RepoConfig) -> tuple[dict[str, set[str]], set[str], set[str]]:
    """加载所有配置的包与目标架构映射，返回 ({pkgbase: {arch...}}, aur_set, local_set)。"""
    pkgs_dir = cfg.base_dir / "pkgs"
    targets: dict[str, set[str]] = {}
    aur_set: set[str] = set()
    local_set: set[str] = set()

    def add_target(pkgbase: str, arch: str, is_local: bool) -> None:
        if arch not in cfg.arches:
            return
        targets.setdefault(pkgbase, set()).add(arch)
        if is_local:
            local_set.add(pkgbase)
        else:
            aur_set.add(pkgbase)

    for pkg in parse_pkg_list_file(pkgs_dir / "aur.txt"):
        for arch in cfg.arches:
            add_target(pkg, arch, is_local=False)

    for arch in cfg.arches:
        for pkg in parse_pkg_list_file(pkgs_dir / f"{arch}.txt"):
            add_target(pkg, arch, is_local=False)

    local_dir = pkgs_dir / "local"
    if local_dir.is_dir():
        for entry in sorted(local_dir.iterdir()):
            if not entry.is_dir():
                continue
            pkgbuild = entry / "PKGBUILD"
            if not pkgbuild.is_file():
                continue
            arches = _read_local_pkgbuild_arches(pkgbuild, cfg.arches)
            for arch in arches:
                add_target(entry.name, arch, is_local=True)

    return targets, aur_set, local_set


def _read_local_pkgbuild_arches(pkgbuild_path: Path, configured_arches: tuple[str, ...]) -> list[str]:
    """解析本地 PKGBUILD 的 arch=()，决定要在哪些目标架构上构建。"""
    text = pkgbuild_path.read_text(encoding="utf-8")
    m = re.search(r"^\s*arch=\(([^)]*)\)", text, flags=re.MULTILINE)
    if not m:
        return list(configured_arches)
    raw_items = [item.strip(" '\"") for item in m.group(1).split() if item.strip(" '\"")]
    if "any" in raw_items:
        # any 包仅需在 x86_64 构建一次，由 publish 阶段自动投递到全部启用架构
        return [configured_arches[0]]
    matched = [a for a in configured_arches if a in raw_items]
    return matched or list(configured_arches)


def read_local_pkgbuild_version(pkg_dir: Path) -> str:
    """从本地 PKGBUILD（或同级 .SRCINFO）读取 pkgver-pkgrel。"""
    srcinfo = pkg_dir / ".SRCINFO"
    if srcinfo.is_file():
        kv = {}
        for line in srcinfo.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if " = " in stripped:
                k, v = stripped.split(" = ", 1)
                kv.setdefault(k, v)
        if "pkgver" in kv:
            epoch = f"{kv['epoch']}:" if kv.get("epoch") else ""
            pkgrel = kv.get("pkgrel", "1")
            return f"{epoch}{kv['pkgver']}-{pkgrel}"

    # 无 .SRCINFO 时用 bash -c 安全解析纯变量赋值
    pkgbuild = pkg_dir / "PKGBUILD"
    out = subprocess.check_output(
        [
            "bash",
            "-c",
            'source "$1" >/dev/null 2>&1; '
            'ep="${epoch:+${epoch}:}"; '
            'printf "%s%s-%s" "$ep" "$pkgver" "${pkgrel:-1}"',
            "_",
            str(pkgbuild),
        ],
        text=True,
    )
    return out.strip()


def fetch_aur_info_batch(pkgbases: list[str]) -> dict[str, dict[str, Any]]:
    """批量调用 AUR RPC v5 info 接口，返回 {pkgbase_or_name: record}。"""
    if not pkgbases:
        return {}

    result: dict[str, dict[str, Any]] = {}
    batch_size = 150
    for i in range(0, len(pkgbases), batch_size):
        chunk = pkgbases[i : i + batch_size]
        query = "&".join(f"arg[]={urllib.parse.quote(name)}" for name in chunk)
        url = f"{AUR_RPC_INFO_URL}?{query}"
        req = urllib.request.Request(url, headers={"User-Agent": "pacman.ltd-checker/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        for item in payload.get("results", []):
            base = item.get("PackageBase") or item.get("Name")
            if base:
                result[base] = item
            name = item.get("Name")
            if name and name not in result:
                result[name] = item
    return result


def fetch_public_db_packages(cfg: RepoConfig, arch: str) -> list[DbPackage]:
    """从公开 URL 拉取现有 DB；404 视为空仓库。"""
    url = cfg.public_db_url(arch)
    req = urllib.request.Request(url, headers={"User-Agent": "pacman.ltd-checker/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return []
        raise
    except urllib.error.URLError:
        return []

    with tempfile.TemporaryDirectory(prefix="pacman-db-") as tmp:
        db_file = Path(tmp) / f"{cfg.name}.db"
        db_file.write_bytes(data)
        return parse_db_tar(db_file)


def _index_db_by_base(packages: list[DbPackage]) -> dict[str, str]:
    """将 DB 包列表按 %BASE% 归组，用于 split package 匹配。"""
    by_base: dict[str, str] = {}
    for pkg in packages:
        existing = by_base.get(pkg.base)
        if existing is None or vercmp(pkg.version, existing) > 0:
            by_base[pkg.base] = pkg.version
    return by_base


def compute_build_matrix(
    cfg: RepoConfig,
    only_packages: set[str] | None = None,
    force: bool = False,
    allow_missing: bool = False,
    aur_fetcher: Callable[[list[str]], dict[str, dict[str, Any]]] = fetch_aur_info_batch,
    db_fetcher: Callable[[RepoConfig, str], list[DbPackage]] = fetch_public_db_packages,
    local_version_reader: Callable[[Path], str] = read_local_pkgbuild_version,
) -> tuple[list[dict[str, str]], list[str]]:
    """计算需要构建的矩阵条目，同时返回告警列表。"""
    targets, aur_set, local_set = load_pkg_targets(cfg)
    if only_packages:
        targets = {k: v for k, v in targets.items() if k in only_packages}

    aur_query_names = sorted(pkg for pkg in targets if pkg in aur_set)
    aur_info = aur_fetcher(aur_query_names) if aur_query_names else {}

    missing_aur = [pkg for pkg in aur_query_names if pkg not in aur_info]
    if missing_aur and not allow_missing:
        raise RuntimeError(f"以下 AUR 包已不存在或查询失败: {', '.join(missing_aur)}")

    db_versions_by_arch: dict[str, dict[str, str]] = {}
    for arch in cfg.arches:
        db_versions_by_arch[arch] = _index_db_by_base(db_fetcher(cfg, arch))

    warnings: list[str] = []
    if missing_aur:
        warnings.append(f"忽略未在 AUR 查到的包: {', '.join(missing_aur)}")

    matrix: list[dict[str, str]] = []
    for pkgbase in sorted(targets):
        is_local = pkgbase in local_set
        source = "local" if is_local else "aur"

        if is_local:
            upstream_ver = local_version_reader(cfg.base_dir / "pkgs" / "local" / pkgbase)
        else:
            info = aur_info.get(pkgbase)
            if info is None:
                continue
            if info.get("OutOfDate") is not None and not force:
                warnings.append(f"跳过 OutOfDate AUR 包: {pkgbase}")
                continue
            upstream_ver = str(info["Version"])

        for arch in sorted(targets[pkgbase]):
            current_ver = db_versions_by_arch.get(arch, {}).get(pkgbase)
            should_build = force or current_ver is None or vercmp(upstream_ver, current_ver) > 0
            if not should_build:
                continue
            container = (
                cfg.arm_image if arch == "aarch64" else "archlinux:base-devel"
            )
            matrix.append(
                {
                    "pkgbase": pkgbase,
                    "arch": arch,
                    "source": source,
                    "runner": RUNNER_BY_ARCH.get(arch, "ubuntu-latest"),
                    "container": container,
                }
            )

    return matrix, warnings
