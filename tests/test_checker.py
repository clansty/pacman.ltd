from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from repo_tool.checker import (
    check_aur_dependencies,
    compute_build_matrix,
    parse_pkg_list_entries,
    parse_pkg_list_file,
)
from repo_tool.config import RepoConfig
from repo_tool.pkginfo import DbPackage


class CheckerTests(unittest.TestCase):
    def _make_workspace(self, base: Path) -> RepoConfig:
        (base / "pkgs" / "local" / "my-tool").mkdir(parents=True)
        (base / "pkgs" / "aur.txt").write_text(
            "# 注释\nfoo\nfoo\nsplit-base\nmy-git-pkg\nood-pkg\n",
            encoding="utf-8",
        )
        (base / "pkgs" / "x86_64.txt").write_text("x86-only\n", encoding="utf-8")
        (base / "pkgs" / "aarch64.txt").write_text("", encoding="utf-8")
        (base / "pkgs" / "local" / "my-tool" / "PKGBUILD").write_text(
            "pkgname=my-tool\npkgver=1.0.0\npkgrel=1\narch=('any')\n",
            encoding="utf-8",
        )
        return RepoConfig(
            name="clansty",
            root="archlinux",
            bucket="r2:clansty-repo",
            arches=("x86_64", "aarch64"),
            any_mode="copy",
            trash_grace_days=7,
            public_url="https://pacman.ltd/archlinux",
            github_repo="clansty/pacman.ltd",
            key_id="",
            sign_packages=True,
            sign_database=True,
            aur_git_mirror="https://github.com/archlinux/aur.git",
            arm_image="ghcr.io/clansty/archlinuxarm-base-devel:latest",
            base_dir=base,
        )

    def test_parse_pkg_list_dedup_and_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "aur.txt"
            p.write_text("# comment\nalpha\n\nbeta fix-arch # inline\nalpha\n", encoding="utf-8")
            self.assertEqual(parse_pkg_list_file(p), ["alpha", "beta"])
            self.assertEqual(
                parse_pkg_list_entries(p),
                [("alpha", set()), ("beta", {"fix-arch"})],
            )

    def test_fix_arch_and_check_aur_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_workspace(Path(tmp))
            (cfg.base_dir / "pkgs" / "aur.txt").write_text("pacseek fix-arch\ndiscord-electron-openasar\n", encoding="utf-8")
            (cfg.base_dir / "pkgs" / "x86_64.txt").write_text("", encoding="utf-8")

            aur_mock = {
                "pacseek": {
                    "Name": "pacseek",
                    "PackageBase": "pacseek",
                    "Version": "1.8.7-1",
                    "OutOfDate": None,
                    "Depends": ["glibc", "split-sub"],
                    "MakeDepends": ["go"],
                },
                "discord-electron-openasar": {
                    "Name": "discord-electron-openasar",
                    "PackageBase": "discord-electron-openasar",
                    "Version": "0.0.124-1",
                    "OutOfDate": None,
                    "Depends": ["electron37", "libxss"],
                },
                "electron37": {
                    "Name": "electron37",
                    "PackageBase": "electron37",
                    "Version": "37.10.3-1",
                },
                "electron37-bin": {
                    "Name": "electron37-bin",
                    "PackageBase": "electron37-bin",
                    "Version": "37.10.3-1",
                    "Provides": ["electron37=37.10.3"],
                },
                "split-sub": {
                    "Name": "split-sub",
                    "PackageBase": "pacseek",
                    "Version": "1.8.7-1",
                },
            }
            matrix, _ = compute_build_matrix(
                cfg,
                aur_fetcher=lambda names: {k: aur_mock[k] for k in names if k in aur_mock},
                db_fetcher=lambda _cfg, _arch: [],
            )
            pacseek_rows = [r for r in matrix if r["pkgbase"] == "pacseek"]
            self.assertEqual(len(pacseek_rows), 2)
            self.assertTrue(all(r["fix_arch"] == "true" for r in pacseek_rows))

            report = check_aur_dependencies(
                cfg,
                official_pkgs={"glibc", "go", "libxss"},
                aur_fetcher=lambda names: {k: aur_mock[k] for k in names if k in aur_mock},
            )
            self.assertEqual(report["not_found"], [])
            self.assertEqual(len(report["missing"]), 1)
            self.assertEqual(report["missing"][0]["dep"], "electron37")
            self.assertEqual(report["missing"][0]["recommended"], "electron37-bin")

    def test_compute_matrix_split_git_and_out_of_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_workspace(Path(tmp))

            aur_mock = {
                "foo": {"Name": "foo", "PackageBase": "foo", "Version": "2.0-1", "OutOfDate": None},
                "split-base": {
                    "Name": "split-sub1",
                    "PackageBase": "split-base",
                    "Version": "1.0-1",
                    "OutOfDate": None,
                },
                "my-git-pkg": {
                    "Name": "my-git-pkg",
                    "PackageBase": "my-git-pkg",
                    "Version": "0.1.r5-1",
                    "OutOfDate": None,
                },
                "ood-pkg": {
                    "Name": "ood-pkg",
                    "PackageBase": "ood-pkg",
                    "Version": "3.0-1",
                    "OutOfDate": 1700000000,
                },
                "x86-only": {
                    "Name": "x86-only",
                    "PackageBase": "x86-only",
                    "Version": "1.1-1",
                    "OutOfDate": None,
                },
            }

            db_mock = {
                "x86_64": [
                    DbPackage(name="foo", base="foo", version="1.0-1", filename="foo-1.0-1-x86_64.pkg.tar.zst"),
                    # split package 子包名与 pkgbase 不同，靠 %BASE% 匹配并跳过
                    DbPackage(
                        name="split-sub1",
                        base="split-base",
                        version="1.0-1",
                        filename="split-sub1-1.0-1-x86_64.pkg.tar.zst",
                    ),
                    # -git 包线上已高于 AUR 静态版本，不应重复构建
                    DbPackage(
                        name="my-git-pkg",
                        base="my-git-pkg",
                        version="0.1.r99-1",
                        filename="my-git-pkg-0.1.r99-1-x86_64.pkg.tar.zst",
                    ),
                    DbPackage(
                        name="my-tool",
                        base="my-tool",
                        version="1.0.0-1",
                        filename="my-tool-1.0.0-1-any.pkg.tar.zst",
                    ),
                ],
                "aarch64": [
                    DbPackage(name="foo", base="foo", version="2.0-1", filename="foo-2.0-1-aarch64.pkg.tar.zst"),
                    DbPackage(
                        name="split-sub1",
                        base="split-base",
                        version="1.0-1",
                        filename="split-sub1-1.0-1-aarch64.pkg.tar.zst",
                    ),
                    DbPackage(
                        name="my-git-pkg",
                        base="my-git-pkg",
                        version="0.1.r99-1",
                        filename="my-git-pkg-0.1.r99-1-aarch64.pkg.tar.zst",
                    ),
                ],
            }

            matrix, warnings = compute_build_matrix(
                cfg,
                aur_fetcher=lambda names: {k: aur_mock[k] for k in names if k in aur_mock},
                db_fetcher=lambda _cfg, arch: db_mock.get(arch, []),
            )

            pairs = {(item["pkgbase"], item["arch"], item["source"]) for item in matrix}
            self.assertEqual(
                pairs,
                {
                    ("foo", "x86_64", "aur"),
                    ("ood-pkg", "x86_64", "aur"),
                    ("ood-pkg", "aarch64", "aur"),
                    ("x86-only", "x86_64", "aur"),
                },
            )
            self.assertTrue(any("ood-pkg" in w for w in warnings))

            # force + packages 应能强制重编 -git 包
            forced, _ = compute_build_matrix(
                cfg,
                only_packages={"my-git-pkg"},
                force=True,
                aur_fetcher=lambda names: {k: aur_mock[k] for k in names if k in aur_mock},
                db_fetcher=lambda _cfg, arch: db_mock.get(arch, []),
            )
            self.assertEqual(
                {(i["pkgbase"], i["arch"]) for i in forced},
                {("my-git-pkg", "x86_64"), ("my-git-pkg", "aarch64")},
            )

    def test_missing_aur_raises_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_workspace(Path(tmp))
            with self.assertRaises(RuntimeError):
                compute_build_matrix(
                    cfg,
                    aur_fetcher=lambda _names: {},
                    db_fetcher=lambda _cfg, _arch: [],
                )


if __name__ == "__main__":
    unittest.main()
