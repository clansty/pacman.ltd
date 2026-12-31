from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from repo_tool.pkginfo import _py_vercmp, parse_db_tar, parse_files_tar, read_pkginfo, strip_dep_version
from tests.helpers import make_fake_pkg


class PkgInfoTests(unittest.TestCase):
    def test_read_pkginfo_zst(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = make_fake_pkg(
                Path(tmp),
                pkgname="demo-cli",
                pkgbase="demo",
                pkgver="1.2.3-1",
                arch="x86_64",
                provides=("demo=1.2.3", "demo-bin"),
                conflicts=("demo-git",),
                replaces=("old-demo",),
            )
            info = read_pkginfo(pkg)
            self.assertEqual(info.pkgname, "demo-cli")
            self.assertEqual(info.pkgbase, "demo")
            self.assertEqual(info.pkgver, "1.2.3-1")
            self.assertEqual(info.arch, "x86_64")
            self.assertEqual(info.provides, ("demo=1.2.3", "demo-bin"))
            self.assertEqual(info.conflicts, ("demo-git",))
            self.assertEqual(info.replaces, ("old-demo",))
            self.assertEqual(strip_dep_version("demo>=1.2"), "demo")
            self.assertEqual(strip_dep_version("demo=1.2.3-1"), "demo")
            self.assertEqual(strip_dep_version(" demo-bin "), "demo-bin")

    def test_py_vercmp_matches_system_vercmp(self) -> None:
        sys_vercmp = shutil.which("vercmp")
        self.assertIsNotNone(sys_vercmp, "测试环境需要系统 vercmp")

        cases = [
            ("1.0-1", "1.0-2"),
            ("1.0-2", "1.0-1"),
            ("1.0-1", "1.0-1"),
            ("1:1.0-1", "2.0-1"),
            ("2.0-1", "1:1.0-1"),
            ("1.0rc1-1", "1.0-1"),
            ("1.0~rc1-1", "1.0-1"),
            ("1.0a-1", "1.0b-1"),
            ("1.0-1", "1.0"),
            ("1.0.1-1", "1.0-1"),
            ("1.0-1", "1.0.0-1"),
            ("r100.abc-1", "r99.xyz-1"),
            ("1.0-1", "1.00-1"),
            ("20260101-1", "20251231-1"),
            ("1.0.r10.gabcdef-1", "1.0.r2.g123456-1"),
            ("1.0-1.1", "1.0-1.2"),
            ("1.0-10", "1.0-2"),
            ("0.9.9-1", "0.10.0-1"),
            ("1.0_beta1-1", "1.0_beta2-1"),
            ("1.0-1", "1.0a-1"),
        ]
        for a, b in cases:
            expected = int(subprocess.check_output([sys_vercmp, a, b], text=True).strip())
            expected_norm = 1 if expected > 0 else (-1 if expected < 0 else 0)
            actual = _py_vercmp(a, b)
            self.assertEqual(actual, expected_norm, f"vercmp mismatch for {a} vs {b}")

    def test_parse_db_and_files_tar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = make_fake_pkg(
                root / "pkgs",
                pkgname="hello",
                pkgver="2.0-1",
                arch="x86_64",
                files={"usr/bin/hello": b"bin", "usr/share/doc/hello/README": b"doc"},
            )
            db_path = root / "clansty.db.tar.gz"
            files_path = root / "clansty.files.tar.gz"
            subprocess.run(["repo-add", str(db_path), str(pkg)], check=True, capture_output=True)

            entries = parse_db_tar(db_path)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].name, "hello")
            self.assertEqual(entries[0].version, "2.0-1")
            self.assertEqual(entries[0].filename, pkg.name)

            files_map = parse_files_tar(files_path)
            self.assertIn("hello-2.0-1", files_map)
            self.assertIn("usr/bin/hello", files_map["hello-2.0-1"])


if __name__ == "__main__":
    unittest.main()
