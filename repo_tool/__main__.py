from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from .build_info import generate_build_info, write_build_info_gz
from .checker import (
    check_aur_dependencies,
    compute_build_matrix,
    fetch_public_db_packages,
    load_pkg_targets,
)
from .config import load_config
from .external import fetch_github_run_packages, load_external_publishers
from .pkginfo import parse_db_tar
from .publisher import add_pkg, publish, reconcile
from .rclone import RcloneClient
from .signing import GpgSigner
import shutil
import tempfile


def _make_signer(cfg) -> GpgSigner | None:
    need_sign = cfg.sign_packages or cfg.sign_database
    if not need_sign:
        return None
    signing_key_b64 = os.environ.get("GPG_SIGNING_KEY")
    passphrase = os.environ.get("GPG_PASSPHRASE") or None
    gnupg_home_env = os.environ.get("GNUPGHOME")
    gnupg_home = Path(gnupg_home_env) if gnupg_home_env else None
    if not signing_key_b64 and not gnupg_home and not cfg.key_id:
        raise RuntimeError("启用了签名但未设置 GPG_SIGNING_KEY / GNUPGHOME / key_id")
    return GpgSigner(
        key_id=cfg.key_id,
        signing_key_b64=signing_key_b64,
        passphrase=passphrase,
        gnupg_home=gnupg_home,
    )


def _cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    only = {p.strip() for p in args.packages.split(",") if p.strip()} if args.packages else None
    matrix, warnings = compute_build_matrix(
        cfg,
        only_packages=only,
        force=args.force,
        allow_missing=args.allow_missing,
    )
    for w in warnings:
        print(f"::warning::{w}", file=sys.stderr)

    matrix_json = json.dumps({"include": matrix}, ensure_ascii=False)
    has_builds = "true" if matrix else "false"
    if args.github_output:
        with Path(args.github_output).open("a", encoding="utf-8") as fp:
            fp.write(f"matrix={matrix_json}\n")
            fp.write(f"has_builds={has_builds}\n")
    else:
        print(matrix_json)
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    rclone_cfg = Path(args.rclone_config) if args.rclone_config else None
    rclone = RcloneClient(config_path=rclone_cfg, dry_run=args.dry_run)
    input_dir = Path(args.input_dir) if args.input_dir else None

    ext_issuer = args.external_issuer.strip()
    ext_run_id = args.external_run_id.strip()
    if bool(ext_issuer) != bool(ext_run_id):
        raise SystemExit("--external-issuer 与 --external-run-id 必须同时指定")

    def _run_publish(effective_input_dir: Path | None) -> None:
        signer_ctx = _make_signer(cfg)
        if signer_ctx is not None:
            with signer_ctx as signer:
                publish(cfg, rclone, signer, input_dir=effective_input_dir)
        else:
            publish(cfg, rclone, None, input_dir=effective_input_dir)

    if ext_issuer:
        publishers_file = cfg.base_dir / "external-publishers.json"
        publishers = load_external_publishers(publishers_file)
        if ext_issuer not in publishers:
            raise ValueError(f"未知的外部发布者 issuer: {ext_issuer!r}")
        pub = publishers[ext_issuer]
        github_token = os.environ.get("GITHUB_TOKEN") or None

        with tempfile.TemporaryDirectory(prefix="pacman-ext-input-") as tmp_str:
            merged_dir = Path(tmp_str)
            # 先从外部 run 拉取并强校验，校验失败会在进入 publish/签名 前直接中止
            fetched = fetch_github_run_packages(
                pub=pub,
                run_id=ext_run_id,
                dest_dir=merged_dir,
                repo_arches=cfg.arches,
                github_token=github_token,
            )
            print(f"外部来源 {ext_issuer} run={ext_run_id} 校验通过，共 {len(fetched)} 个包")
            if input_dir is not None and input_dir.exists():
                for path in sorted(input_dir.rglob("*")):
                    if path.is_file():
                        shutil.copy2(path, merged_dir / path.name)
            _run_publish(merged_dir)
    else:
        _run_publish(input_dir)
    return 0


def _cmd_add_pkg(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    rclone_cfg = Path(args.rclone_config) if args.rclone_config else None
    rclone = RcloneClient(config_path=rclone_cfg, dry_run=args.dry_run)
    paths = [Path(p) for p in args.packages]
    uploaded = add_pkg(
        cfg,
        rclone,
        paths,
        trigger_workflow=not args.no_trigger,
        wait=args.wait,
    )
    for item in uploaded:
        print(f"已投递: {item}")
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    rclone_cfg = Path(args.rclone_config) if args.rclone_config else None
    rclone = RcloneClient(config_path=rclone_cfg, dry_run=args.dry_run)
    arches = tuple(args.arch) if args.arch else None

    signer_ctx = _make_signer(cfg)
    if signer_ctx is not None:
        with signer_ctx as signer:
            changed = reconcile(cfg, rclone, signer, arches=arches)
    else:
        changed = reconcile(cfg, rclone, None, arches=arches)
    print(json.dumps(changed, ensure_ascii=False))
    return 0


def _cmd_build_info(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    _, aur_set, _ = load_pkg_targets(cfg)
    db_by_arch = {}
    if args.db_dir:
        base = Path(args.db_dir)
        for arch in cfg.arches:
            db_file = base / arch / f"{cfg.name}.db"
            db_by_arch[arch] = parse_db_tar(db_file) if db_file.exists() else []
    else:
        for arch in cfg.arches:
            db_by_arch[arch] = fetch_public_db_packages(cfg, arch)

    data = generate_build_info(db_by_arch, aur_set)
    out = Path(args.output)
    write_build_info_gz(data, out)
    print(f"已写入 {out}")
    return 0


def _cmd_check_deps(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    report = check_aur_dependencies(cfg)
    missing = report["missing"]
    not_found = report["not_found"]

    if not missing and not not_found:
        print("AUR 依赖闭环检查通过：无缺失传递依赖。")
        return 0

    for item in missing:
        req_by = ", ".join(item["required_by"])
        print(f"缺失依赖 {item['dep']} (被 {req_by} 需要) -> 推荐添加: {item['recommended']}")
    for item in not_found:
        req_by = ", ".join(item["required_by"])
        print(f"未在官方源及 AUR 找到依赖 {item['dep']} (被 {req_by} 需要)")

    return 0 if args.no_fail else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="repo_tool", description="pacman.ltd 仓库管理工具")
    parser.add_argument("--config", type=Path, default=None, help="指定 repo.toml 路径")
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="检测需要构建的包并输出 GitHub Actions 矩阵")
    p_check.add_argument("--packages", default="", help="仅检查逗号分隔的 pkgbase 列表")
    p_check.add_argument("--force", action="store_true", help="忽略版本号强制加入构建矩阵")
    p_check.add_argument("--allow-missing", action="store_true", help="AUR 查无此包时仅告警不报错")
    p_check.add_argument("--github-output", default="", help="写入 GITHUB_OUTPUT 文件路径")
    p_check.set_defaults(func=_cmd_check)

    p_pub = sub.add_parser("publish", help="消费 artifact 与 _incoming/ 队列并发布仓库")
    p_pub.add_argument("--input-dir", default="", help="CI 构建产物所在目录")
    p_pub.add_argument("--external-issuer", default="", help="外部发布者 ID（对应 external-publishers.json）")
    p_pub.add_argument("--external-run-id", default="", help="外部 GitHub Actions run ID")
    p_pub.add_argument("--rclone-config", default="", help="指定 rclone.conf 路径")
    p_pub.add_argument("--dry-run", action="store_true", help="只读检测与打印操作，不写远端")
    p_pub.set_defaults(func=_cmd_publish)

    p_add = sub.add_parser("add-pkg", help="本地将构建好的包投递到 _incoming/ 队列")
    p_add.add_argument("packages", nargs="+", help="要投递的 .pkg.tar.* 文件路径")
    p_add.add_argument("-n", "--no-trigger", action="store_true", help="仅上传到 _incoming/，不触发 publish.yml")
    p_add.add_argument("-w", "--wait", action="store_true", help="触发 publish.yml 后等待其运行完成")
    p_add.add_argument("--rclone-config", default="", help="指定 rclone.conf 路径")
    p_add.add_argument("--dry-run", action="store_true", help="只校验并打印投递动作")
    p_add.set_defaults(func=_cmd_add_pkg)

    p_rec = sub.add_parser("reconcile", help="全量下载正式包，对账并按需重建 DB/files")
    p_rec.add_argument("--arch", action="append", default=[], help="仅对账指定架构（可多次传入）")
    p_rec.add_argument("--rclone-config", default="", help="指定 rclone.conf 路径")
    p_rec.add_argument("--dry-run", action="store_true", help="只检测差异，不写远端")
    p_rec.set_defaults(func=_cmd_reconcile)

    p_bi = sub.add_parser("build-info", help="根据线上或本地 DB 生成 build-info.json.gz")
    p_bi.add_argument("--db-dir", default="", help="本地按 <arch>/<name>.db 存放的目录（默认从线上拉取）")
    p_bi.add_argument("--output", default="build-info.json.gz", help="输出文件路径")
    p_bi.set_defaults(func=_cmd_build_info)

    p_deps = sub.add_parser("check-deps", help="检查包列表的 AUR 传递依赖闭环并推荐 -bin 包")
    p_deps.add_argument("--no-fail", action="store_true", help="发现缺失依赖时仍以 0 退出")
    p_deps.set_defaults(func=_cmd_check_deps)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
