from __future__ import annotations

import http.server
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import zipfile

from repo_tool.external import (
    ExternalPublisher,
    fetch_github_run_packages,
    load_external_publishers,
    validate_external_pkg,
)
from repo_tool.pkginfo import PkgInfo
from tests.helpers import make_fake_pkg


class _MockGitHubServer:
    """模拟 GitHub Actions run/artifacts API 以及跨主机 302 重定向下载。"""

    def __init__(self, run_payload: dict, artifacts: list[dict], blobs: dict[str, bytes]) -> None:
        self.run_payload = run_payload
        self.artifacts = artifacts
        self.blobs = blobs
        self.redirect_auth_headers: list[str | None] = []
        self._api_server: http.server.ThreadingHTTPServer | None = None
        self._blob_server: http.server.ThreadingHTTPServer | None = None
        self.api_base = ""
        self.blob_base = ""

    def __enter__(self) -> _MockGitHubServer:
        outer = self

        class BlobHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                # 使用 localhost 而非 127.0.0.1 构造跨主机重定向
                outer.redirect_auth_headers.append(self.headers.get("Authorization"))
                key = self.path.lstrip("/")
                if key not in outer.blobs:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = outer.blobs[key]
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        class ApiHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send_json(self, code: int, obj: dict) -> None:
                body = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path.endswith("/actions/runs/12345"):
                    self._send_json(200, outer.run_payload)
                elif path.endswith("/actions/runs/12345/artifacts"):
                    self._send_json(200, {"artifacts": outer.artifacts})
                elif path.startswith("/dl/"):
                    key = path[len("/dl/") :]
                    self.send_response(302)
                    self.send_header("Location", f"{outer.blob_base}/{key}")
                    self.end_headers()
                else:
                    self._send_json(404, {"message": "not found"})

        self._blob_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BlobHandler)
        self._api_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ApiHandler)
        self.blob_base = f"http://localhost:{self._blob_server.server_port}"
        self.api_base = f"http://127.0.0.1:{self._api_server.server_port}"

        for art in self.artifacts:
            art["archive_download_url"] = f"{self.api_base}/dl/{art['id']}"

        self._threads = [
            threading.Thread(target=self._blob_server.serve_forever, daemon=True),
            threading.Thread(target=self._api_server.serve_forever, daemon=True),
        ]
        for t in self._threads:
            t.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._api_server is not None:
            self._api_server.shutdown()
            self._api_server.server_close()
        if self._blob_server is not None:
            self._blob_server.shutdown()
            self._blob_server.server_close()


class ExternalPublisherTests(unittest.TestCase):
    def _sample_pub(self) -> ExternalPublisher:
        return ExternalPublisher(
            issuer="icalingua-plus-plus",
            github_repo="Icalingua-plus-plus/Icalingua-plus-plus",
            allowed_refs=("refs/tags/v*", "refs/heads/develop", "refs/heads/main"),
            allowed_workflows=(".github/workflows/main.yml",),
            allowed_pkgs=("icalingua++", "icalingua++-beta"),
            allowed_arches=("x86_64", "aarch64"),
            allowed_provides=("electron-qq", "icalingua", "icalingua++"),
            allowed_replaces=("electron-qq", "icalingua-plus-plus"),
            artifact_patterns=("*-x86_64.pkg.tar.zst", "*-aarch64.pkg.tar.zst"),
        )

    def test_load_real_external_publishers_json(self) -> None:
        cfg_path = Path(__file__).resolve().parent.parent / "external-publishers.json"
        pubs = load_external_publishers(cfg_path)
        self.assertIn("icalingua-plus-plus", pubs)
        ic = pubs["icalingua-plus-plus"]
        self.assertEqual(ic.github_repo, "Icalingua-plus-plus/Icalingua-plus-plus")
        self.assertIn("icalingua++-beta", ic.allowed_pkgs)
        self.assertNotIn("armv7l", ic.allowed_arches)

        self.assertIn("hikaria", pubs)
        hk = pubs["hikaria"]
        self.assertEqual(hk.github_repo, "7yunluo/Hikaria")
        self.assertEqual(hk.allowed_replaces, ())
        self.assertEqual(hk.allowed_pkgs, ("hikaria-desktop", "hikaria-desktop-nightly"))
        self.assertEqual(hk.artifact_patterns, ("Hikaria-ArchLinux-*",))

    def test_validate_external_pkg_rules(self) -> None:
        pub = self._sample_pub()
        repo_arches = ("x86_64", "aarch64")

        ok_pkg = PkgInfo(
            pkgname="icalingua++-beta",
            pkgbase="icalingua++-beta",
            pkgver="2.26.10-2",
            arch="x86_64",
            filename="icalingua++-beta-2.26.10-2-x86_64.pkg.tar.zst",
            provides=("electron-qq>=2.0", "icalingua"),
            replaces=("electron-qq", "icalingua-plus-plus"),
        )
        self.assertEqual(validate_external_pkg(ok_pkg, pub, repo_arches), [])

        bad_name = PkgInfo("linux", "linux", "999-1", "x86_64", "linux-999-1-x86_64.pkg.tar.zst")
        self.assertTrue(any("pkgname" in e for e in validate_external_pkg(bad_name, pub, repo_arches)))

        bad_arch = PkgInfo(
            "icalingua++", "icalingua++", "1.0-1", "armv7l", "icalingua++-1.0-1-armv7l.pkg.tar.zst"
        )
        self.assertTrue(any("arch" in e for e in validate_external_pkg(bad_arch, pub, repo_arches)))

        bad_replaces = PkgInfo(
            "icalingua++",
            "icalingua++",
            "1.0-1",
            "x86_64",
            "icalingua++-1.0-1-x86_64.pkg.tar.zst",
            replaces=("pacman",),
        )
        self.assertTrue(
            any("replaces" in e for e in validate_external_pkg(bad_replaces, pub, repo_arches))
        )

        bad_provides = PkgInfo(
            "icalingua++",
            "icalingua++",
            "1.0-1",
            "x86_64",
            "icalingua++-1.0-1-x86_64.pkg.tar.zst",
            provides=("glibc=999",),
        )
        self.assertTrue(
            any("provides" in e for e in validate_external_pkg(bad_provides, pub, repo_arches))
        )

    def test_fetch_supports_raw_zst_zip_slip_and_strips_redirect_auth(self) -> None:
        pub = self._sample_pub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg_x86 = make_fake_pkg(
                root / "src",
                "icalingua++-beta",
                "2.26.10-2",
                "x86_64",
                provides=("electron-qq", "icalingua"),
                replaces=("electron-qq",),
            )
            pkg_arm = make_fake_pkg(
                root / "src",
                "icalingua++-beta",
                "2.26.10-2",
                "aarch64",
                provides=("electron-qq", "icalingua"),
                replaces=("icalingua-plus-plus",),
            )

            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w") as zf:
                # 故意写入 ../ 路径验证 Zip Slip 保护
                zf.writestr(f"../../evil/{pkg_arm.name}", pkg_arm.read_bytes())

            run_payload = {
                "repository": {"full_name": "Icalingua-plus-plus/Icalingua-plus-plus"},
                "event": "push",
                "status": "in_progress",
                "path": ".github/workflows/main.yml",
                "head_branch": "develop",
            }
            artifacts = [
                {"id": 1, "name": pkg_x86.name, "size_in_bytes": pkg_x86.stat().st_size, "expired": False},
                {"id": 2, "name": pkg_arm.name, "size_in_bytes": len(zip_buf.getvalue()), "expired": False},
                {
                    "id": 3,
                    "name": "icalingua++-beta-2.26.10-2-armv7l.pkg.tar.zst",
                    "size_in_bytes": 100,
                    "expired": False,
                },
            ]
            blobs = {
                "1": pkg_x86.read_bytes(),
                "2": zip_buf.getvalue(),
                "3": b"should-not-download",
            }

            with _MockGitHubServer(run_payload, artifacts, blobs) as srv:
                dest = root / "dest"
                fetched = fetch_github_run_packages(
                    pub=pub,
                    run_id="12345",
                    dest_dir=dest,
                    repo_arches=("x86_64", "aarch64"),
                    github_token="ghs_secret_test",
                    api_base=srv.api_base,
                )
                self.assertEqual({p.name for p in fetched}, {pkg_x86.name, pkg_arm.name})
                self.assertTrue(all(p.parent == dest for p in fetched))
                # 验证重定向到不同主机时已剥离 Authorization header
                self.assertEqual(srv.redirect_auth_headers, [None, None])

    def test_fetch_rejects_pull_request_and_poisoned_pkginfo(self) -> None:
        pub = self._sample_pub()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pr_run = {
                "repository": {"full_name": "Icalingua-plus-plus/Icalingua-plus-plus"},
                "event": "pull_request",
                "status": "completed",
                "path": ".github/workflows/main.yml",
                "head_branch": "develop",
            }
            with _MockGitHubServer(pr_run, [], {}) as srv:
                with self.assertRaisesRegex(ValueError, "event"):
                    fetch_github_run_packages(pub, "12345", root / "d1", ("x86_64", "aarch64"), api_base=srv.api_base)

            # 文件名伪装成 icalingua++，但包内 .PKGINFO 却是 linux + 恶意 replaces
            evil_pkg = make_fake_pkg(
                root / "src",
                "linux",
                "999-1",
                "x86_64",
                replaces=("systemd",),
            )
            fake_name = "icalingua++-999-1-x86_64.pkg.tar.zst"
            push_run = {
                "repository": {"full_name": "Icalingua-plus-plus/Icalingua-plus-plus"},
                "event": "push",
                "status": "completed",
                "path": ".github/workflows/main.yml",
                "head_branch": "develop",
            }
            artifacts = [{"id": 9, "name": fake_name, "size_in_bytes": evil_pkg.stat().st_size, "expired": False}]
            with _MockGitHubServer(push_run, artifacts, {"9": evil_pkg.read_bytes()}) as srv:
                dest = root / "d2"
                with self.assertRaisesRegex(ValueError, "pkgname"):
                    fetch_github_run_packages(pub, "12345", dest, ("x86_64", "aarch64"), api_base=srv.api_base)
                self.assertEqual(list(dest.glob("*")), [])


if __name__ == "__main__":
    unittest.main()
