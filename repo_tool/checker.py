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


def parse_pkg_list_entries(path: Path) -> list[tuple[str, set[str]]]:
    """解析包列表文本，支持 `<pkgbase> [flag...]` 与 `#` 注释，去重并保留声明顺序。"""
    if not path.exists():
        return []
    index_by_pkg: dict[str, int] = {}
    entries: list[tuple[str, set[str]]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        tokens = line.split()
        pkg = tokens[0]
        flags = set(tokens[1:])
        if pkg in index_by_pkg:
            entries[index_by_pkg[pkg]][1].update(flags)
            continue
        index_by_pkg[pkg] = len(entries)
        entries.append((pkg, flags))
    return entries


def parse_pkg_list_file(path: Path) -> list[str]:
    """解析单列包列表文本，去重并保留声明顺序。"""
    return [pkg for pkg, _ in parse_pkg_list_entries(path)]


def load_pkg_entries(
    cfg: RepoConfig,
) -> tuple[dict[str, set[str]], set[str], set[str], dict[str, set[str]]]:
    """加载所有包的目标架构与附加标记（如 fix-arch）。"""
    pkgs_dir = cfg.base_dir / "pkgs"
    targets: dict[str, set[str]] = {}
    aur_set: set[str] = set()
    local_set: set[str] = set()
    flags_by_pkg: dict[str, set[str]] = {}

    def add_target(pkgbase: str, arch: str, is_local: bool, flags: set[str]) -> None:
        if arch not in cfg.arches:
            return
        targets.setdefault(pkgbase, set()).add(arch)
        if flags:
            flags_by_pkg.setdefault(pkgbase, set()).update(flags)
        if is_local:
            local_set.add(pkgbase)
        else:
            aur_set.add(pkgbase)

    for pkg, flags in parse_pkg_list_entries(pkgs_dir / "aur.txt"):
        for arch in cfg.arches:
            add_target(pkg, arch, is_local=False, flags=flags)

    for arch in cfg.arches:
        for pkg, flags in parse_pkg_list_entries(pkgs_dir / f"{arch}.txt"):
            add_target(pkg, arch, is_local=False, flags=flags)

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
                add_target(entry.name, arch, is_local=True, flags=set())

    return targets, aur_set, local_set, flags_by_pkg


def load_pkg_targets(cfg: RepoConfig) -> tuple[dict[str, set[str]], set[str], set[str]]:
    """加载所有配置的包与目标架构映射，返回 ({pkgbase: {arch...}}, aur_set, local_set)。"""
    targets, aur_set, local_set, _ = load_pkg_entries(cfg)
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
    """批量调用 AUR RPC v5 info 接口，并对无同名子包的 split pkgbase 补充按 name 搜索回查。"""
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
            if base and base not in result:
                result[base] = item
            name = item.get("Name")
            if name and name not in result:
                result[name] = item

    # 对类似 maplemononl 这类没有同名 pkgname 的 split pkgbase，走 search?by=name 再回查 info
    unresolved = [name for name in pkgbases if name not in result]
    subnames_to_fetch: list[str] = []
    for base_name in unresolved:
        search_url = f"https://aur.archlinux.org/rpc/v5/search/{urllib.parse.quote(base_name)}?by=name"
        req = urllib.request.Request(search_url, headers={"User-Agent": "pacman.ltd-checker/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        for item in payload.get("results", []):
            if item.get("PackageBase") == base_name and item.get("Name"):
                subnames_to_fetch.append(str(item["Name"]))
                break

    if subnames_to_fetch:
        query = "&".join(f"arg[]={urllib.parse.quote(name)}" for name in subnames_to_fetch)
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
    targets, aur_set, local_set, flags_by_pkg = load_pkg_entries(cfg)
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
    for entry_name in sorted(targets):
        is_local = entry_name in local_set
        source = "local" if is_local else "aur"
        flags = flags_by_pkg.get(entry_name, set())

        if is_local:
            pkgbase = entry_name
            upstream_ver = local_version_reader(cfg.base_dir / "pkgs" / "local" / pkgbase)
        else:
            info = aur_info.get(entry_name)
            if info is None:
                continue
            pkgbase = str(info.get("PackageBase") or entry_name)
            if info.get("OutOfDate") is not None:
                warnings.append(f"AUR 包已标记 OutOfDate（仍按版本比较构建）: {pkgbase}")
            upstream_ver = str(info["Version"])

        for arch in sorted(targets[entry_name]):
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
                    "fix_arch": "true" if "fix-arch" in flags else "false",
                    "runner": RUNNER_BY_ARCH.get(arch, "ubuntu-latest"),
                    "container": container,
                }
            )

    return matrix, warnings


def _strip_dep_version(dep: str) -> str:
    return re.split(r"[=<>]", dep, maxsplit=1)[0].strip()


def _load_official_packages() -> set[str]:
    """从本机 pacman 数据库读取官方源（core/extra/multilib）所有包名与 Provides。"""
    official: set[str] = set()
    env = {"LC_ALL": "C", "PATH": "/usr/local/sbin:/usr/local/bin:/usr/bin:/bin"}
    for repo in ("core", "extra", "multilib"):
        proc = subprocess.run(["pacman", "-Slq", repo], capture_output=True, text=True, env=env)
        if proc.returncode == 0:
            official.update(line.strip() for line in proc.stdout.splitlines() if line.strip())

    proc = subprocess.run(["pacman", "-Si"], capture_output=True, text=True, env=env)
    in_official = False
    for line in proc.stdout.splitlines():
        if line.startswith("Repository"):
            repo_name = line.split(":", 1)[1].strip()
            in_official = repo_name in ("core", "extra", "multilib")
        elif in_official and line.startswith("Provides"):
            vals = line.split(":", 1)[1].strip()
            if vals != "None":
                for item in vals.split():
                    official.add(_strip_dep_version(item))
    return official


def check_aur_dependencies(
    cfg: RepoConfig,
    official_pkgs: set[str] | None = None,
    aur_fetcher: Callable[[list[str]], dict[str, dict[str, Any]]] = fetch_aur_info_batch,
) -> dict[str, Any]:
    """检查当前仓库 AUR 列表是否闭环，缺失依赖优先推荐 -bin 变体。"""
    if official_pkgs is None:
        official_pkgs = _load_official_packages()

    targets, aur_set, local_set, _ = load_pkg_entries(cfg)
    aur_names = sorted(aur_set)
    aur_info = aur_fetcher(aur_names) if aur_names else {}

    covered = set(official_pkgs) | set(targets.keys()) | local_set
    # 兼容 split package：将列表内 AUR 包自身的 Name / Provides 也纳入已覆盖集合
    for name in aur_names:
        rec = aur_info.get(name)
        if not rec:
            continue
        if rec.get("Name"):
            covered.add(str(rec["Name"]))
        if rec.get("PackageBase"):
            covered.add(str(rec["PackageBase"]))
        for prov in rec.get("Provides") or ():
            covered.add(_strip_dep_version(str(prov)))

    required_by: dict[str, set[str]] = {}
    for name in aur_names:
        rec = aur_info.get(name)
        if not rec:
            continue
        deps = list(rec.get("Depends") or ()) + list(rec.get("MakeDepends") or ())
        for raw_dep in deps:
            dep = _strip_dep_version(str(raw_dep))
            if not dep or dep in covered:
                continue
            required_by.setdefault(dep, set()).add(name)

    if not required_by:
        return {"missing": [], "not_found": []}

    probe_names: list[str] = []
    for dep in sorted(required_by):
        probe_names.append(dep)
        if not dep.endswith("-bin"):
            probe_names.append(f"{dep}-bin")

    probe_info = aur_fetcher(probe_names)
    missing: list[dict[str, Any]] = []
    not_found: list[dict[str, Any]] = []

    for dep in sorted(required_by):
        bin_name = f"{dep}-bin"
        bin_rec = probe_info.get(bin_name) if not dep.endswith("-bin") else None
        raw_rec = probe_info.get(dep)

        chosen = None
        if bin_rec is not None:
            bin_provides = {_strip_dep_version(str(p)) for p in (bin_rec.get("Provides") or ())}
            if dep in bin_provides or bin_rec.get("Name") == bin_name:
                chosen = bin_rec
        if chosen is None:
            chosen = raw_rec

        if chosen is None:
            not_found.append({"dep": dep, "required_by": sorted(required_by[dep])})
            continue

        chosen_base = str(chosen.get("PackageBase") or chosen["Name"])
        # split package 的子包依赖同一 pkgbase 产出的另一个子包时，列表本身已覆盖
        if chosen_base in covered:
            continue

        missing.append(
            {
                "dep": dep,
                "recommended": chosen_base,
                "pkg_name": str(chosen["Name"]),
                "required_by": sorted(required_by[dep]),
            }
        )

    return {"missing": missing, "not_found": not_found}
