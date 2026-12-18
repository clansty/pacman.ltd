from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from .build_info import generate_build_info, write_build_info_gz
from .checker import load_pkg_targets
from .config import RepoConfig
from .pkginfo import DbPackage, PkgInfo, is_pkg_filename, parse_db_tar, read_pkginfo, vercmp
from .rclone import RcloneClient
from .signing import GpgSigner

CACHE_CONTROL_PKG = "public, max-age=31536000, immutable"
CACHE_CONTROL_DB = "no-cache, no-store, must-revalidate"
CACHE_CONTROL_BUILD_INFO = "public, max-age=300"


@dataclass
class PendingPackage:
    """待入库包及其来源描述。"""

    local_path: Path
    info: PkgInfo
    incoming_remote: str | None = None


def _collect_local_packages(input_dir: Path | None) -> list[Path]:
    if input_dir is None or not input_dir.exists():
        return []
    found: list[Path] = []
    for path in sorted(input_dir.rglob("*")):
        if path.is_file() and is_pkg_filename(path.name):
            found.append(path)
    return found


def _parse_rclone_modtime(raw: str) -> datetime | None:
    if not raw:
        return None
    # rclone lsjson 时间戳带 Z 或偏移量，部分版本精度到纳秒，fromisoformat 在 3.11+ 支持但需截断超过6位的小数
    normalized = raw.replace("Z", "+00:00")
    if "." in normalized:
        head, tail = normalized.split(".", 1)
        tz_idx = max(tail.find("+"), tail.find("-"))
        if tz_idx != -1:
            frac = tail[:tz_idx][:6]
            tz = tail[tz_idx:]
            normalized = f"{head}.{frac}{tz}"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _download_arch_dbs(
    cfg: RepoConfig,
    rclone: RcloneClient,
    arch: str,
    arch_work: Path,
) -> tuple[Path, Path, bool]:
    """下载指定架构的 .db 与 .files；必须同时拉取两者以防 repo-add 丢失旧包 files 记录。"""
    arch_work.mkdir(parents=True, exist_ok=True)
    db_local = arch_work / f"{cfg.name}.db.tar.gz"
    files_local = arch_work / f"{cfg.name}.files.tar.gz"
    remote_dir = cfg.remote_arch_dir(arch)

    db_existed = rclone.download_file(f"{remote_dir}/{cfg.name}.db", db_local)
    files_existed = rclone.download_file(f"{remote_dir}/{cfg.name}.files", files_local)
    if db_existed and not files_existed:
        print(f"[warn] {arch} 缺少远端 {cfg.name}.files，将在此次发布重新生成")
    return db_local, files_local, db_existed


def _upload_db_bundle(
    cfg: RepoConfig,
    rclone: RcloneClient,
    arch: str,
    db_local: Path,
    files_local: Path,
    sign_db: bool,
) -> None:
    """按顺序上传 db / db.sig / files / files.sig，确保客户端不会读到未签名的半成品。"""
    remote_dir = cfg.remote_arch_dir(arch)

    uploads: list[tuple[Path, str]] = [
        (db_local, f"{remote_dir}/{cfg.name}.db"),
    ]
    db_sig = db_local.with_name(db_local.name + ".sig")
    if sign_db and db_sig.exists():
        uploads.append((db_sig, f"{remote_dir}/{cfg.name}.db.sig"))

    if files_local.exists():
        uploads.append((files_local, f"{remote_dir}/{cfg.name}.files"))
        files_sig = files_local.with_name(files_local.name + ".sig")
        if sign_db and files_sig.exists():
            uploads.append((files_sig, f"{remote_dir}/{cfg.name}.files.sig"))

    for src, dst in uploads:
        rclone.upload_file(src, dst, cache_control=CACHE_CONTROL_DB)


def _gc_arch(
    cfg: RepoConfig,
    rclone: RcloneClient,
    arch: str,
    referenced_filenames: set[str],
    today_str: str,
    now: datetime,
) -> int:
    """将不在 DB 引用集且超过宽限期的旧包及 .sig 移至 _trash/<date>/<arch>/。"""
    remote_dir = cfg.remote_arch_dir(arch)
    entries = rclone.lsjson(remote_dir)
    entry_names = {e["Name"] for e in entries if not e.get("IsDir", False)}
    cutoff = now - timedelta(days=cfg.trash_grace_days)
    moved = 0

    for entry in entries:
        if entry.get("IsDir", False):
            continue
        name = entry["Name"]
        if not is_pkg_filename(name) or name in referenced_filenames:
            continue
        mod_time = _parse_rclone_modtime(entry.get("ModTime", ""))
        if mod_time is None or mod_time >= cutoff:
            continue

        trash_dir = cfg.remote_trash_dir(today_str, arch)
        rclone.moveto(f"{remote_dir}/{name}", f"{trash_dir}/{name}")
        sig_name = f"{name}.sig"
        if sig_name in entry_names:
            rclone.moveto(f"{remote_dir}/{sig_name}", f"{trash_dir}/{sig_name}")
        moved += 1
    return moved


def publish(
    cfg: RepoConfig,
    rclone: RcloneClient,
    signer: GpgSigner | None,
    input_dir: Path | None = None,
) -> dict[str, list[DbPackage]]:
    """消费 CI 产物与 _incoming/ 队列，更新正式仓库、DB/files、GC 与 build-info.json.gz。"""
    now = datetime.now(tz=timezone.utc)
    today_str = now.strftime("%Y-%m-%d")

    with tempfile.TemporaryDirectory(prefix="pacman-publish-") as tmp_str:
        workdir = Path(tmp_str)
        incoming_local_dir = workdir / "incoming"
        incoming_local_dir.mkdir()

        # 1. 拉取 _incoming/ 队列并合并 CI input_dir 产物
        pending: list[PendingPackage] = []
        incoming_dir_remote = cfg.remote_incoming_dir()
        for entry in rclone.lsjson(incoming_dir_remote):
            if entry.get("IsDir", False):
                continue
            name = entry["Name"]
            if not is_pkg_filename(name):
                continue
            remote_path = f"{incoming_dir_remote}/{name}"
            local_path = incoming_local_dir / name
            if rclone.download_file(remote_path, local_path):
                info = read_pkginfo(local_path)
                pending.append(
                    PendingPackage(local_path=local_path, info=info, incoming_remote=remote_path)
                )

        for local_path in _collect_local_packages(input_dir):
            info = read_pkginfo(local_path)
            pending.append(PendingPackage(local_path=local_path, info=info, incoming_remote=None))

        # 2. 按目标架构路由包（any 进入所有启用架构）
        per_arch_candidates: dict[str, list[PendingPackage]] = {arch: [] for arch in cfg.arches}
        for item in pending:
            if item.info.arch == "any":
                for arch in cfg.arches:
                    per_arch_candidates[arch].append(item)
            elif item.info.arch in cfg.arches:
                per_arch_candidates[item.info.arch].append(item)
            else:
                raise ValueError(
                    f"包 {item.local_path.name} 的架构 {item.info.arch} 不在配置 {cfg.arches} 中"
                )

        # 跟踪每个 _incoming/ 包在各架构的最终处理结果，以便全流程成功后安全清理
        incoming_accepted: set[str] = set()
        incoming_seen: set[str] = set()
        for item in pending:
            if item.incoming_remote:
                incoming_seen.add(item.incoming_remote)

        # any 包在第一个架构上传后，后续架构通过服务端 copyto 复用，避免重复走带宽
        uploaded_remote_by_local: dict[Path, str] = {}
        db_by_arch: dict[str, list[DbPackage]] = {}

        # 3. 逐架构更新 DB、上传、GC
        for arch in cfg.arches:
            arch_work = workdir / f"arch-{arch}"
            db_local, files_local, _ = _download_arch_dbs(cfg, rclone, arch, arch_work)
            existing_pkgs = parse_db_tar(db_local)
            existing_by_name = {pkg.name: pkg for pkg in existing_pkgs}

            # 同轮同一 pkgname 若出现多个版本，先挑出最新版
            best_by_name: dict[str, PendingPackage] = {}
            for cand in per_arch_candidates[arch]:
                prev = best_by_name.get(cand.info.pkgname)
                if prev is None or vercmp(cand.info.pkgver, prev.info.pkgver) > 0:
                    best_by_name[cand.info.pkgname] = cand

            accepted: list[PendingPackage] = []
            for pkgname, cand in best_by_name.items():
                cur = existing_by_name.get(pkgname)
                if cur is not None and vercmp(cand.info.pkgver, cur.version) <= 0:
                    print(
                        f"[{arch}] 跳过包 {cand.local_path.name}: "
                        f"线上版本 {cur.version} >= 候选 {cand.info.pkgver}"
                    )
                    continue
                accepted.append(cand)

            if accepted:
                if (cfg.sign_packages or cfg.sign_database) and signer is None:
                    raise RuntimeError("配置要求签名但未提供 GpgSigner")

                remote_arch_dir = cfg.remote_arch_dir(arch)
                accepted_paths: list[Path] = []
                for cand in accepted:
                    pkg_path = cand.local_path
                    sig_path = pkg_path.with_name(pkg_path.name + ".sig")
                    if cfg.sign_packages and not sig_path.exists():
                        assert signer is not None
                        sig_path = signer.sign_file(pkg_path)

                    dst_pkg = f"{remote_arch_dir}/{pkg_path.name}"
                    dst_sig = f"{remote_arch_dir}/{pkg_path.name}.sig"
                    first_remote = uploaded_remote_by_local.get(pkg_path)
                    if first_remote is not None:
                        rclone.server_copy(first_remote, dst_pkg, cache_control=CACHE_CONTROL_PKG)
                        if cfg.sign_packages and sig_path.exists():
                            rclone.server_copy(
                                f"{first_remote}.sig", dst_sig, cache_control=CACHE_CONTROL_PKG
                            )
                    else:
                        rclone.upload_file(pkg_path, dst_pkg, cache_control=CACHE_CONTROL_PKG)
                        if cfg.sign_packages and sig_path.exists():
                            rclone.upload_file(sig_path, dst_sig, cache_control=CACHE_CONTROL_PKG)
                        uploaded_remote_by_local[pkg_path] = dst_pkg

                    accepted_paths.append(pkg_path)
                    if cand.incoming_remote:
                        incoming_accepted.add(cand.incoming_remote)

                assert signer is not None or not cfg.sign_database
                if signer is not None:
                    signer.repo_add(db_local, accepted_paths, sign=cfg.sign_database)
                else:
                    # 未开启数据库签名时的无签 repo-add
                    subprocess.run(
                        ["repo-add", "--prevent-downgrade", str(db_local), *(str(p) for p in accepted_paths)],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                _upload_db_bundle(cfg, rclone, arch, db_local, files_local, sign_db=cfg.sign_database)

            updated_pkgs = parse_db_tar(db_local)
            db_by_arch[arch] = updated_pkgs
            referenced = {p.filename for p in updated_pkgs if p.filename}
            _gc_arch(cfg, rclone, arch, referenced, today_str, now)

        # 4. 所有架构成功后清理 _incoming/：已入库删除，被跳过的移入 _trash/
        for incoming_remote in sorted(incoming_seen):
            if incoming_remote in incoming_accepted:
                rclone.deletefile(incoming_remote)
            else:
                name = incoming_remote.rsplit("/", 1)[-1]
                trash_dst = f"{cfg.remote_trash_dir(today_str, '_incoming_skipped')}/{name}"
                rclone.moveto(incoming_remote, trash_dst)

        # 5. 更新 build-info.json.gz
        _, aur_set, _ = load_pkg_targets(cfg)
        info_data = generate_build_info(db_by_arch, aur_set)
        info_gz = write_build_info_gz(info_data, workdir / "build-info.json.gz")
        rclone.upload_file(info_gz, cfg.remote_build_info(), cache_control=CACHE_CONTROL_BUILD_INFO)

        return db_by_arch


def add_pkg(
    cfg: RepoConfig,
    rclone: RcloneClient,
    pkg_paths: list[Path],
    trigger_workflow: bool = True,
    wait: bool = False,
) -> list[str]:
    """本地把 makepkg 产物投递到 _incoming/，不直接修改 DB。"""
    if not pkg_paths:
        raise ValueError("请至少提供一个软件包路径")

    uploaded: list[str] = []
    incoming_dir = cfg.remote_incoming_dir()
    for path in pkg_paths:
        if not path.is_file():
            raise FileNotFoundError(f"包文件不存在: {path}")
        if not is_pkg_filename(path.name):
            raise ValueError(f"非法的软件包文件名: {path.name}")
        info = read_pkginfo(path)
        if info.arch != "any" and info.arch not in cfg.arches:
            raise ValueError(f"包 {path.name} 的架构 {info.arch} 不受当前仓库支持")

        dst = f"{incoming_dir}/{path.name}"
        rclone.upload_file(path, dst)
        uploaded.append(dst)

    if trigger_workflow and not rclone.dry_run:
        subprocess.run(
            ["gh", "workflow", "run", "publish.yml", "--repo", cfg.github_repo],
            check=True,
        )
        if wait:
            time.sleep(3)
            out = subprocess.check_output(
                [
                    "gh", "run", "list",
                    "--repo", cfg.github_repo,
                    "--workflow", "publish.yml",
                    "--limit", "1",
                    "--json", "databaseId",
                ],
                text=True,
            )
            runs = json.loads(out)
            if runs:
                run_id = str(runs[0]["databaseId"])
                subprocess.run(
                    ["gh", "run", "watch", run_id, "--repo", cfg.github_repo, "--exit-status"],
                    check=True,
                )
    return uploaded


def reconcile(
    cfg: RepoConfig,
    rclone: RcloneClient,
    signer: GpgSigner | None,
    arches: tuple[str, ...] | None = None,
) -> dict[str, bool]:
    """全量下载正式目录所有包，从零重建 DB/files 并按差异替换线上状态。"""
    target_arches = arches or cfg.arches
    changed_by_arch: dict[str, bool] = {}

    with tempfile.TemporaryDirectory(prefix="pacman-reconcile-") as tmp_str:
        workdir = Path(tmp_str)
        db_by_arch: dict[str, list[DbPackage]] = {}

        for arch in cfg.arches:
            arch_work = workdir / f"arch-{arch}"
            remote_dir = cfg.remote_arch_dir(arch)
            old_db_local, _, _ = _download_arch_dbs(cfg, rclone, arch, arch_work)
            old_pkgs = parse_db_tar(old_db_local)

            if arch not in target_arches:
                db_by_arch[arch] = old_pkgs
                continue

            entries = rclone.lsjson(remote_dir)
            pkg_entries = [
                e["Name"] for e in entries if not e.get("IsDir", False) and is_pkg_filename(e["Name"])
            ]
            sig_names = {e["Name"] for e in entries if not e.get("IsDir", False) and e["Name"].endswith(".sig")}

            pkg_dir = arch_work / "pkgs"
            pkg_dir.mkdir(parents=True, exist_ok=True)
            downloaded_pkgs: list[Path] = []
            # 按版本从旧到新排序传给 repo-add，配合 --prevent-downgrade 确保同名包只保留最新版本
            parsed_with_path: list[tuple[PkgInfo, Path]] = []
            for name in sorted(pkg_entries):
                local_pkg = pkg_dir / name
                if rclone.download_file(f"{remote_dir}/{name}", local_pkg):
                    info = read_pkginfo(local_pkg)
                    parsed_with_path.append((info, local_pkg))
                    if cfg.sign_packages and f"{name}.sig" not in sig_names:
                        if signer is None:
                            raise RuntimeError("包缺少签名且未提供 GpgSigner")
                        sig_file = signer.sign_file(local_pkg)
                        rclone.upload_file(
                            sig_file, f"{remote_dir}/{sig_file.name}", cache_control=CACHE_CONTROL_PKG
                        )

            # 只保留每个 pkgname 的最新版本用于重建 DB
            latest_by_name: dict[str, tuple[PkgInfo, Path]] = {}
            for info, path in parsed_with_path:
                prev = latest_by_name.get(info.pkgname)
                if prev is None or vercmp(info.pkgver, prev[0].pkgver) > 0:
                    latest_by_name[info.pkgname] = (info, path)

            downloaded_pkgs = [pair[1] for _, pair in sorted(latest_by_name.items())]
            rebuilt_dir = arch_work / "rebuilt"
            rebuilt_dir.mkdir()
            new_db_local = rebuilt_dir / f"{cfg.name}.db.tar.gz"
            new_files_local = rebuilt_dir / f"{cfg.name}.files.tar.gz"

            if downloaded_pkgs:
                if cfg.sign_database:
                    if signer is None:
                        raise RuntimeError("启用了 DB 签名但未提供 GpgSigner")
                    signer.repo_add(new_db_local, downloaded_pkgs, sign=True)
                else:
                    subprocess.run(
                        ["repo-add", "--prevent-downgrade", str(new_db_local), *(str(p) for p in downloaded_pkgs)],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
            new_pkgs = parse_db_tar(new_db_local)

            old_sig = sorted((p.name, p.version, p.filename) for p in old_pkgs)
            new_sig = sorted((p.name, p.version, p.filename) for p in new_pkgs)
            has_diff = old_sig != new_sig
            changed_by_arch[arch] = has_diff

            if has_diff and downloaded_pkgs:
                _upload_db_bundle(
                    cfg, rclone, arch, new_db_local, new_files_local, sign_db=cfg.sign_database
                )
            db_by_arch[arch] = new_pkgs if has_diff else old_pkgs

        if any(changed_by_arch.values()):
            _, aur_set, _ = load_pkg_targets(cfg)
            info_data = generate_build_info(db_by_arch, aur_set)
            info_gz = write_build_info_gz(info_data, workdir / "build-info.json.gz")
            rclone.upload_file(info_gz, cfg.remote_build_info(), cache_control=CACHE_CONTROL_BUILD_INFO)

    return changed_by_arch
