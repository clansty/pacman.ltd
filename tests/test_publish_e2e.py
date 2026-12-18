from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from repo_tool.config import RepoConfig
from repo_tool.pkginfo import parse_db_tar, parse_files_tar
from repo_tool.publisher import add_pkg, publish, reconcile
from repo_tool.rclone import RcloneClient
from repo_tool.signing import GpgSigner
from tests.helpers import LocalS3Server, create_test_gpg_bundle, make_fake_pkg, verify_gpg_sig


class PublishE2ETests(unittest.TestCase):
    def _make_cfg(self, work_root: Path, key_id: str, grace_days: int = 7) -> RepoConfig:
        (work_root / "pkgs").mkdir(parents=True, exist_ok=True)
        (work_root / "pkgs" / "aur.txt").write_text("app-x\n", encoding="utf-8")
        (work_root / "pkgs" / "x86_64.txt").write_text("", encoding="utf-8")
        (work_root / "pkgs" / "aarch64.txt").write_text("", encoding="utf-8")
        return RepoConfig(
            name="clansty",
            root="archlinux",
            bucket="r2:clansty-repo",
            arches=("x86_64", "aarch64"),
            any_mode="copy",
            trash_grace_days=grace_days,
            public_url="https://pacman.ltd/archlinux",
            github_repo="clansty/pacman.ltd",
            key_id=key_id,
            sign_packages=True,
            sign_database=True,
            aur_git_mirror="https://github.com/archlinux/aur.git",
            arm_image="ghcr.io/clansty/archlinuxarm-base-devel:latest",
            base_dir=work_root,
        )

    def test_full_publish_incoming_gc_and_reconcile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s3_root = root / "s3"
            gpg_bundle = create_test_gpg_bundle(root / "gpg")
            cfg = self._make_cfg(root / "repo", key_id=gpg_bundle.key_id, grace_days=7)

            with LocalS3Server(s3_root, bucket_name="clansty-repo") as s3:
                rclone = RcloneClient(config_path=s3.rclone_conf)
                bucket_dir = s3.bucket_dir

                # 1. 首次 CI 发布：x86_64 包 + aarch64 包 + any 包
                ci_dir = root / "ci-1"
                pkg_x86 = make_fake_pkg(
                    ci_dir, "app-x", "1.0-1", "x86_64", files={"usr/bin/app-x": b"v1"}
                )
                pkg_arm = make_fake_pkg(
                    ci_dir, "app-arm", "1.0-1", "aarch64", files={"usr/bin/app-arm": b"v1"}
                )
                pkg_any = make_fake_pkg(
                    ci_dir, "shared-data", "1.0-1", "any", files={"usr/share/shared/info": b"any"}
                )

                with GpgSigner(
                    key_id=gpg_bundle.key_id,
                    signing_key_b64=gpg_bundle.subkey_b64,
                    passphrase=gpg_bundle.passphrase,
                ) as signer:
                    publish(cfg, rclone, signer, input_dir=ci_dir)

                # 验证双架构 DB、files、包及全部签名均存在且验签通过
                for arch, expected_pkgs in (
                    ("x86_64", {"app-x", "shared-data"}),
                    ("aarch64", {"app-arm", "shared-data"}),
                ):
                    arch_dir = bucket_dir / "archlinux" / arch
                    db_file = arch_dir / "clansty.db"
                    files_file = arch_dir / "clansty.files"
                    self.assertTrue(db_file.exists())
                    self.assertTrue(files_file.exists())
                    verify_gpg_sig(gpg_bundle, db_file, arch_dir / "clansty.db.sig")
                    verify_gpg_sig(gpg_bundle, files_file, arch_dir / "clansty.files.sig")

                    db_entries = parse_db_tar(db_file)
                    self.assertEqual({e.name for e in db_entries}, expected_pkgs)
                    for e in db_entries:
                        pkg_f = arch_dir / e.filename
                        sig_f = arch_dir / f"{e.filename}.sig"
                        self.assertTrue(pkg_f.exists())
                        verify_gpg_sig(gpg_bundle, pkg_f, sig_f)

                # 验证 build-info.json.gz
                bi_gz = bucket_dir / "build-info.json.gz"
                self.assertTrue(bi_gz.exists())
                bi_data = json.loads(gzip.decompress(bi_gz.read_bytes()).decode("utf-8"))
                self.assertIn("x86_64", bi_data["packages"])
                self.assertTrue(
                    any(p["name"] == "app-x" and p["isAur"] is True for p in bi_data["packages"]["x86_64"])
                )

                # 2. 通过 _incoming/ 投递升级包 app-x 2.0-1，检查旧包 .files 仍完整保留
                local_dir = root / "local-drop"
                pkg_x86_v2 = make_fake_pkg(
                    local_dir, "app-x", "2.0-1", "x86_64", files={"usr/bin/app-x": b"v2"}
                )
                add_pkg(cfg, rclone, [pkg_x86_v2], trigger_workflow=False)
                self.assertTrue((bucket_dir / "_incoming" / pkg_x86_v2.name).exists())

                with GpgSigner(
                    key_id=gpg_bundle.key_id,
                    signing_key_b64=gpg_bundle.subkey_b64,
                    passphrase=gpg_bundle.passphrase,
                ) as signer:
                    publish(cfg, rclone, signer)

                self.assertEqual(list((bucket_dir / "_incoming").glob("*.pkg.*")), [])
                x86_dir = bucket_dir / "archlinux" / "x86_64"
                db_x86 = {p.name: p for p in parse_db_tar(x86_dir / "clansty.db")}
                self.assertEqual(db_x86["app-x"].version, "2.0-1")
                files_x86 = parse_files_tar(x86_dir / "clansty.files")
                self.assertIn("shared-data-1.0-1", files_x86)
                self.assertIn("usr/share/shared/info", files_x86["shared-data-1.0-1"])

                # 3. 通过 _incoming/ 投递旧版本（防降级测试），应跳过并移入 _trash/_incoming_skipped/
                pkg_x86_old = make_fake_pkg(local_dir, "app-x", "1.5-1", "x86_64")
                add_pkg(cfg, rclone, [pkg_x86_old], trigger_workflow=False)
                with GpgSigner(
                    key_id=gpg_bundle.key_id,
                    signing_key_b64=gpg_bundle.subkey_b64,
                    passphrase=gpg_bundle.passphrase,
                ) as signer:
                    publish(cfg, rclone, signer)

                db_x86_after = {p.name: p for p in parse_db_tar(x86_dir / "clansty.db")}
                self.assertEqual(db_x86_after["app-x"].version, "2.0-1")
                skipped = list((bucket_dir / "_trash").rglob(pkg_x86_old.name))
                self.assertEqual(len(skipped), 1)

                # 4. GC 测试：未超宽限期的旧包 app-x-1.0-1 保留；将 mtime 调回 10 天前后再 publish 应移入 _trash/
                old_pkg_path = x86_dir / pkg_x86.name
                old_sig_path = x86_dir / f"{pkg_x86.name}.sig"
                self.assertTrue(old_pkg_path.exists())
                ten_days_ago = time.time() - 10 * 86400
                os.utime(old_pkg_path, (ten_days_ago, ten_days_ago))
                os.utime(old_sig_path, (ten_days_ago, ten_days_ago))

                with GpgSigner(
                    key_id=gpg_bundle.key_id,
                    signing_key_b64=gpg_bundle.subkey_b64,
                    passphrase=gpg_bundle.passphrase,
                ) as signer:
                    publish(cfg, rclone, signer)

                self.assertFalse(old_pkg_path.exists())
                self.assertFalse(old_sig_path.exists())
                self.assertEqual(len(list((bucket_dir / "_trash").rglob(pkg_x86.name))), 1)
                self.assertEqual(len(list((bucket_dir / "_trash").rglob(f"{pkg_x86.name}.sig"))), 1)

                # 5. 中断幂等测试：模拟包已从 _incoming 上传正式目录但 DB 更新前中断（包仍留在 _incoming）
                pkg_interrupted = make_fake_pkg(local_dir, "mid-pkg", "1.0-1", "x86_64")
                add_pkg(cfg, rclone, [pkg_interrupted], trigger_workflow=False)
                with GpgSigner(
                    key_id=gpg_bundle.key_id,
                    signing_key_b64=gpg_bundle.subkey_b64,
                    passphrase=gpg_bundle.passphrase,
                ) as signer:
                    sig_mid = signer.sign_file(pkg_interrupted)
                    rclone.upload_file(pkg_interrupted, f"r2:clansty-repo/archlinux/x86_64/{pkg_interrupted.name}")
                    rclone.upload_file(sig_mid, f"r2:clansty-repo/archlinux/x86_64/{sig_mid.name}")

                    # 先测 dry-run：不应写入 DB，也不应清理 _incoming
                    dry_rclone = RcloneClient(config_path=s3.rclone_conf, dry_run=True)
                    publish(cfg, dry_rclone, signer)
                    self.assertTrue((bucket_dir / "_incoming" / pkg_interrupted.name).exists())
                    self.assertNotIn("mid-pkg", {p.name for p in parse_db_tar(x86_dir / "clansty.db")})

                    # 再真实重跑 publish：应幂等收敛入库并清空 _incoming
                    publish(cfg, rclone, signer)
                    self.assertFalse((bucket_dir / "_incoming" / pkg_interrupted.name).exists())
                    self.assertIn("mid-pkg", {p.name for p in parse_db_tar(x86_dir / "clansty.db")})

                # 6. reconcile 测试：正式目录多了一个未进 DB 的包（模拟脱离 _incoming 的半状态），reconcile 应修好 DB
                pkg_late = make_fake_pkg(ci_dir, "late-pkg", "1.0-1", "x86_64")
                with GpgSigner(
                    key_id=gpg_bundle.key_id,
                    signing_key_b64=gpg_bundle.subkey_b64,
                    passphrase=gpg_bundle.passphrase,
                ) as signer:
                    sig_late = signer.sign_file(pkg_late)
                    rclone.upload_file(pkg_late, f"r2:clansty-repo/archlinux/x86_64/{pkg_late.name}")
                    rclone.upload_file(sig_late, f"r2:clansty-repo/archlinux/x86_64/{sig_late.name}")
                    changed = reconcile(cfg, rclone, signer)

                self.assertTrue(changed["x86_64"])
                self.assertFalse(changed["aarch64"])
                reconciled_x86 = {p.name: p for p in parse_db_tar(x86_dir / "clansty.db")}
                self.assertIn("late-pkg", reconciled_x86)
                verify_gpg_sig(gpg_bundle, x86_dir / "clansty.db", x86_dir / "clansty.db.sig")
                verify_gpg_sig(gpg_bundle, x86_dir / "clansty.files", x86_dir / "clansty.files.sig")


if __name__ == "__main__":
    unittest.main()
