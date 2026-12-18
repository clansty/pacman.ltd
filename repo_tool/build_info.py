from __future__ import annotations

from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
from typing import Any

from .pkginfo import DbPackage


def _format_build_time(builddate: str) -> str:
    if not builddate:
        return ""
    try:
        ts = int(builddate)
    except ValueError:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def generate_build_info(
    db_by_arch: dict[str, list[DbPackage]],
    aur_pkgbases: set[str],
) -> dict[str, Any]:
    """从各架构 DB 元数据生成兼容前端格式的 build-info 数据结构。"""
    packages: dict[str, list[dict[str, Any]]] = {}
    for arch, entries in db_by_arch.items():
        arch_list: list[dict[str, Any]] = []
        for pkg in sorted(entries, key=lambda item: item.name):
            arch_list.append(
                {
                    "name": pkg.name,
                    "base": pkg.base,
                    "desc": pkg.desc,
                    "version": pkg.version,
                    "csize": pkg.csize,
                    "isize": pkg.isize,
                    "url": pkg.url,
                    "provides": list(pkg.provides),
                    "depends": list(pkg.depends),
                    "conflicts": list(pkg.conflicts),
                    "buildTime": _format_build_time(pkg.builddate),
                    "isAur": pkg.base in aur_pkgbases,
                    "filename": pkg.filename,
                }
            )
        packages[arch] = arch_list

    return {
        "buildTime": datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z"),
        "packages": packages,
    }


def write_build_info_gz(data: dict[str, Any], out_path: Path) -> Path:
    """将 build-info.json 压缩为 build-info.json.gz。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with out_path.open("wb") as raw_fp:
        with gzip.GzipFile(fileobj=raw_fp, mode="wb", mtime=0, compresslevel=9) as gz:
            gz.write(raw)
    return out_path
