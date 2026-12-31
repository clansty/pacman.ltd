from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
import shutil
import subprocess
import tarfile


@dataclass(frozen=True)
class PkgInfo:
    """从包内 .PKGINFO 解析的核心元数据。"""

    pkgname: str
    pkgbase: str
    pkgver: str
    arch: str
    filename: str = ""
    provides: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    replaces: tuple[str, ...] = ()


@dataclass(frozen=True)
class DbPackage:
    """从 pacman DB desc 文件解析出的条目。"""

    name: str
    base: str
    version: str
    filename: str
    csize: str = ""
    isize: str = ""
    desc: str = ""
    url: str = ""
    builddate: str = ""
    provides: tuple[str, ...] = field(default_factory=tuple)
    depends: tuple[str, ...] = field(default_factory=tuple)
    conflicts: tuple[str, ...] = field(default_factory=tuple)


def is_pkg_filename(name: str) -> bool:
    """判断文件名是否为合法的 Arch 软件包文件（排除 .sig）。"""
    if name.endswith(".sig"):
        return False
    return ".pkg.tar" in name


def strip_dep_version(entry: str) -> str:
    """剥离依赖/provides/replaces 条目中的版本约束，只保留包名。"""
    for sep in (">=", "<=", "=", ">", "<"):
        if sep in entry:
            entry = entry.split(sep, 1)[0]
    return entry.strip()


def _parse_pkginfo_text(text: str, filename: str = "") -> PkgInfo:
    single: dict[str, str] = {}
    multi: dict[str, list[str]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if " = " not in line:
            continue
        key, value = line.split(" = ", 1)
        cleaned = value.strip()
        if key not in single:
            single[key] = cleaned
        multi.setdefault(key, []).append(cleaned)

    pkgname = single.get("pkgname", "")
    pkgver = single.get("pkgver", "")
    arch = single.get("arch", "")
    if not pkgname or not pkgver or not arch:
        raise ValueError(f"包 {filename or '<unknown>'} 的 .PKGINFO 缺少必要字段")

    pkgbase = single.get("pkgbase") or pkgname
    # pacman .PKGINFO 中 conflict 为单数键，同时兼容 conflicts 以防手写或旧格式差异
    conflicts = tuple(multi.get("conflict", []) + multi.get("conflicts", []))
    return PkgInfo(
        pkgname=pkgname,
        pkgbase=pkgbase,
        pkgver=pkgver,
        arch=arch,
        filename=filename,
        provides=tuple(multi.get("provides", [])),
        conflicts=conflicts,
        replaces=tuple(multi.get("replaces", [])),
    )


def read_pkginfo(pkg_path: Path) -> PkgInfo:
    """读取软件包内的 .PKGINFO；对 .zst 使用 zstd 管道流式解包以兼容无原生 zstd 的 Python 环境。"""
    if pkg_path.name.endswith(".zst"):
        proc = subprocess.Popen(
            ["zstd", "-dc", str(pkg_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdout is not None
        pkginfo_bytes: bytes | None = None
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                for member in tf:
                    if member.name in (".PKGINFO", "./.PKGINFO"):
                        extracted = tf.extractfile(member)
                        if extracted is not None:
                            pkginfo_bytes = extracted.read()
                        break
        finally:
            # 读到 .PKGINFO 后即中止流式解压，避免大包浪费时间解完整体
            proc.stdout.close()
            if proc.poll() is None:
                proc.terminate()
            proc.wait()
            if proc.stderr is not None:
                proc.stderr.close()

        if pkginfo_bytes is None:
            raise ValueError(f"包 {pkg_path} 中未找到 .PKGINFO")
        return _parse_pkginfo_text(pkginfo_bytes.decode("utf-8"), filename=pkg_path.name)

    with tarfile.open(pkg_path, mode="r:*") as tf:
        for member in tf.getmembers():
            if member.name in (".PKGINFO", "./.PKGINFO"):
                extracted = tf.extractfile(member)
                if extracted is None:
                    break
                return _parse_pkginfo_text(
                    extracted.read().decode("utf-8"),
                    filename=pkg_path.name,
                )
    raise ValueError(f"包 {pkg_path} 中未找到 .PKGINFO")


def _parse_desc_sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current_key: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r")
        if line.startswith("%") and line.endswith("%") and len(line) > 2:
            current_key = line[1:-1]
            sections.setdefault(current_key, [])
        elif line == "":
            current_key = None
        elif current_key is not None:
            sections[current_key].append(line)
    return sections


def _open_db_tar(db_path: Path):
    """打开 pacman DB tar（支持 gzip/xz/bzip2，以及可能出现的 zstd 魔数）。"""
    with db_path.open("rb") as fp:
        magic = fp.read(4)
    if magic == b"\x28\xb5\x2f\xfd":
        data = subprocess.check_output(["zstd", "-dc", str(db_path)])
        import io

        return tarfile.open(fileobj=io.BytesIO(data), mode="r:")
    return tarfile.open(db_path, mode="r:*")


def parse_db_tar(db_path: Path) -> list[DbPackage]:
    """解析 pacman .db 文件，返回所有包的描述条目。"""
    if not db_path.exists() or db_path.stat().st_size == 0:
        return []

    packages: list[DbPackage] = []
    with _open_db_tar(db_path) as tf:
        for member in tf.getmembers():
            if not member.isfile() or not member.name.endswith("/desc"):
                continue
            extracted = tf.extractfile(member)
            if extracted is None:
                continue
            sections = _parse_desc_sections(extracted.read().decode("utf-8"))
            name = "\n".join(sections.get("NAME", []))
            version = "\n".join(sections.get("VERSION", []))
            filename = "\n".join(sections.get("FILENAME", []))
            if not name or not version:
                continue
            base = "\n".join(sections.get("BASE", [])) or name
            packages.append(
                DbPackage(
                    name=name,
                    base=base,
                    version=version,
                    filename=filename,
                    csize="\n".join(sections.get("CSIZE", [])),
                    isize="\n".join(sections.get("ISIZE", [])),
                    desc="\n".join(sections.get("DESC", [])),
                    url="\n".join(sections.get("URL", [])),
                    builddate="\n".join(sections.get("BUILDDATE", [])),
                    provides=tuple(sections.get("PROVIDES", [])),
                    depends=tuple(sections.get("DEPENDS", [])),
                    conflicts=tuple(sections.get("CONFLICTS", [])),
                )
            )
    return packages


def parse_files_tar(files_path: Path) -> dict[str, list[str]]:
    """解析 pacman .files 文件，返回 {pkgname-pkgver: [路径列表]}。"""
    if not files_path.exists() or files_path.stat().st_size == 0:
        return {}

    result: dict[str, list[str]] = {}
    with _open_db_tar(files_path) as tf:
        for member in tf.getmembers():
            if not member.isfile() or not member.name.endswith("/files"):
                continue
            extracted = tf.extractfile(member)
            if extracted is None:
                continue
            sections = _parse_desc_sections(extracted.read().decode("utf-8"))
            pkg_dir = member.name.rsplit("/", 1)[0]
            result[pkg_dir] = sections.get("FILES", [])
    return result


def _split_evr(ver: str) -> tuple[str, str, str | None]:
    """按 pacman 规则拆分 epoch:pkgver-pkgrel。"""
    if ":" in ver:
        epoch, rest = ver.split(":", 1)
    else:
        epoch, rest = "0", ver

    if "-" in rest:
        pkgver, pkgrel = rest.rsplit("-", 1)
    else:
        pkgver, pkgrel = rest, None
    return epoch, pkgver, pkgrel


def _rpmvercmp(a: str, b: str) -> int:
    """严格对齐 libalpm alpm_pkg_vercmp 的纯 Python 实现。"""
    if a == b:
        return 0

    la, lb = len(a), len(b)
    i = j = 0

    while i < la and j < lb:
        while i < la and not a[i].isalnum():
            i += 1
        while j < lb and not b[j].isalnum():
            j += 1

        if i == la or j == lb:
            break

        # libalpm 中非 ASCII 字符只按 ASCII isalnum 语义分段，这里用 isascii 保持一致
        is_num = a[i].isascii() and a[i].isdigit()
        b_is_num = b[j].isascii() and b[j].isdigit()

        start_i, start_j = i, j
        if is_num:
            while i < la and a[i].isascii() and a[i].isdigit():
                i += 1
            while j < lb and b[j].isascii() and b[j].isdigit():
                j += 1
            if j == start_j:
                # 数字段恒大于字母段
                return 1
            seg_a = a[start_i:i].lstrip("0")
            seg_b = b[start_j:j].lstrip("0")
            if len(seg_a) != len(seg_b):
                return 1 if len(seg_a) > len(seg_b) else -1
            if seg_a != seg_b:
                return 1 if seg_a > seg_b else -1
        else:
            if b_is_num:
                return -1
            while i < la and a[i].isascii() and a[i].isalpha():
                i += 1
            while j < lb and b[j].isascii() and b[j].isalpha():
                j += 1
            seg_a = a[start_i:i]
            seg_b = b[start_j:j]
            if seg_a != seg_b:
                return 1 if seg_a > seg_b else -1

    if i == la and j == lb:
        return 0
    # 其中一方到达末尾时的规则：若未耗尽的一方首字符不是字母，则未耗尽方更大（如 1.0.1 > 1.0）；
    # 若是字母（如 1.0a < 1.0），则耗尽方更大
    if i == la:
        return -1 if not (b[j].isascii() and b[j].isalpha()) else 1
    return 1 if not (a[i].isascii() and a[i].isalpha()) else -1


def _py_vercmp(a: str, b: str) -> int:
    """纯 Python 实现的 pacman vercmp（在无 pacman 的 Ubuntu runner 上使用）。"""
    if a == b:
        return 0

    ep_a, ver_a, rel_a = _split_evr(a)
    ep_b, ver_b, rel_b = _split_evr(b)

    ret = _rpmvercmp(ep_a, ep_b)
    if ret != 0:
        return ret

    ret = _rpmvercmp(ver_a, ver_b)
    if ret != 0:
        return ret

    # libalpm 规范：任意一方不带 pkgrel 时忽略 pkgrel 比较（例如 vercmp 1.0-1 1.0 == 0）
    if rel_a is not None and rel_b is not None:
        return _rpmvercmp(rel_a, rel_b)
    return 0


@lru_cache(maxsize=1)
def _system_vercmp_path() -> str | None:
    return shutil.which("vercmp")


def vercmp(a: str, b: str) -> int:
    """比较两个 pacman 版本号，返回 -1 / 0 / 1。"""
    if a == b:
        return 0
    bin_path = _system_vercmp_path()
    if bin_path:
        out = subprocess.check_output([bin_path, a, b], text=True).strip()
        val = int(out)
        return 1 if val > 0 else (-1 if val < 0 else 0)
    return _py_vercmp(a, b)
