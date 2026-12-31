from __future__ import annotations

import base64
from dataclasses import dataclass
import io
import os
from pathlib import Path
import socket
import subprocess
import tarfile
import tempfile
import time
import urllib.request


def make_fake_pkg(
    out_dir: Path,
    pkgname: str,
    pkgver: str,
    arch: str,
    pkgbase: str | None = None,
    files: dict[str, bytes] | None = None,
    pkgdesc: str = "Test package",
    provides: tuple[str, ...] = (),
    conflicts: tuple[str, ...] = (),
    replaces: tuple[str, ...] = (),
) -> Path:
    """生成可被真实 repo-add 解析的 .pkg.tar.zst 假包。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    pkgbase = pkgbase or pkgname
    filename = f"{pkgname}-{pkgver}-{arch}.pkg.tar.zst"
    pkg_path = out_dir / filename

    payload_files = files or {f"usr/bin/{pkgname}": f"#!/bin/sh\necho {pkgname} {pkgver}\n".encode()}
    total_size = sum(len(v) for v in payload_files.values())

    extra_lines = []
    for item in provides:
        extra_lines.append(f"provides = {item}\n")
    for item in conflicts:
        extra_lines.append(f"conflict = {item}\n")
    for item in replaces:
        extra_lines.append(f"replaces = {item}\n")

    pkginfo = (
        f"pkgname = {pkgname}\n"
        f"pkgbase = {pkgbase}\n"
        f"pkgver = {pkgver}\n"
        f"pkgdesc = {pkgdesc}\n"
        f"url = https://example.com/{pkgbase}\n"
        f"builddate = 1700000000\n"
        f"packager = Test <test@example.com>\n"
        f"size = {total_size}\n"
        f"arch = {arch}\n"
        + "".join(extra_lines)
    ).encode("utf-8")

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as tf:
        info = tarfile.TarInfo(".PKGINFO")
        info.size = len(pkginfo)
        info.mode = 0o644
        tf.addfile(info, io.BytesIO(pkginfo))

        for rel_path, content in payload_files.items():
            finfo = tarfile.TarInfo(rel_path.lstrip("/"))
            finfo.size = len(content)
            finfo.mode = 0o755
            tf.addfile(finfo, io.BytesIO(content))

    compressed = subprocess.check_output(
        ["zstd", "-q", "-c", "-"],
        input=tar_buf.getvalue(),
    )
    pkg_path.write_bytes(compressed)
    return pkg_path


@dataclass
class TestGpgBundle:
    """包含带口令的纯签名子密钥（base64）及用于验签的公钥文件。"""

    subkey_b64: str
    passphrase: str
    key_id: str
    pubkey_path: Path
    verify_gnupg_home: Path


def create_test_gpg_bundle(base_dir: Path, passphrase: str = "test-pass-123") -> TestGpgBundle:
    """创建离线主密钥 + 带口令签名子密钥，模拟真实 CI 仅持有子密钥的场景。"""
    master_home = base_dir / "gpg-master"
    verify_home = base_dir / "gpg-verify"
    master_home.mkdir(parents=True, exist_ok=True)
    verify_home.mkdir(parents=True, exist_ok=True)
    os.chmod(master_home, 0o700)
    os.chmod(verify_home, 0o700)

    env = os.environ.copy()
    env["GNUPGHOME"] = str(master_home)
    env["LC_ALL"] = "C"

    subprocess.run(
        [
            "gpg",
            "--batch",
            "--pinentry-mode",
            "loopback",
            "--passphrase",
            passphrase,
            "--quick-generate-key",
            "Clansty Test <test@pacman.ltd>",
            "ed25519",
            "cert",
            "never",
        ],
        check=True,
        capture_output=True,
        env=env,
    )

    colons = subprocess.check_output(
        ["gpg", "--with-colons", "--list-secret-keys"],
        text=True,
        env=env,
    )
    primary_fpr = next(
        line.split(":")[9] for line in colons.splitlines() if line.startswith("fpr:")
    )

    subprocess.run(
        [
            "gpg",
            "--batch",
            "--pinentry-mode",
            "loopback",
            "--passphrase",
            passphrase,
            "--quick-add-key",
            primary_fpr,
            "ed25519",
            "sign",
            "never",
        ],
        check=True,
        capture_output=True,
        env=env,
    )

    # 只导出子密钥（带末尾 !），主私钥留在 master_home
    sub_colons = subprocess.check_output(
        ["gpg", "--with-colons", "--list-secret-keys"],
        text=True,
        env=env,
    )
    sub_fpr = ""
    in_ssb = False
    for line in sub_colons.splitlines():
        parts = line.split(":")
        if parts[0] == "ssb":
            in_ssb = True
        elif parts[0] == "fpr" and in_ssb:
            sub_fpr = parts[9]
            break

    sub_secret = subprocess.check_output(
        [
            "gpg",
            "--batch",
            "--pinentry-mode",
            "loopback",
            "--passphrase",
            passphrase,
            "--export-secret-subkeys",
            f"{sub_fpr}!",
        ],
        env=env,
    )
    pubkey = subprocess.check_output(["gpg", "--export", primary_fpr], env=env)
    pubkey_path = base_dir / "pubkey.gpg"
    pubkey_path.write_bytes(pubkey)

    v_env = os.environ.copy()
    v_env["GNUPGHOME"] = str(verify_home)
    subprocess.run(["gpg", "--batch", "--import", str(pubkey_path)], check=True, capture_output=True, env=v_env)

    return TestGpgBundle(
        subkey_b64=base64.b64encode(sub_secret).decode("ascii"),
        passphrase=passphrase,
        key_id=sub_fpr,
        pubkey_path=pubkey_path,
        verify_gnupg_home=verify_home,
    )


def verify_gpg_sig(bundle: TestGpgBundle, file_path: Path, sig_path: Path) -> None:
    """使用独立公钥环验证签名文件。"""
    env = os.environ.copy()
    env["GNUPGHOME"] = str(bundle.verify_gnupg_home)
    subprocess.run(
        ["gpg", "--batch", "--verify", str(sig_path), str(file_path)],
        check=True,
        capture_output=True,
        env=env,
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class LocalS3Server:
    """通过 rclone serve s3 在本地暴露可控 S3 端点用于集成测试。"""

    def __init__(self, root_dir: Path, bucket_name: str = "clansty-repo") -> None:
        self.root_dir = root_dir
        self.bucket_dir = root_dir / bucket_name
        self.bucket_dir.mkdir(parents=True, exist_ok=True)
        self.bucket_name = bucket_name
        self.port = _free_port()
        self.access_key = "testaccess"
        self.secret_key = "testsecret"
        self.rclone_conf = root_dir / "rclone.conf"
        self.proc: subprocess.Popen[str] | None = None

    def __enter__(self) -> LocalS3Server:
        self.rclone_conf.write_text(
            f"[r2]\n"
            f"type = s3\n"
            f"provider = Other\n"
            f"env_auth = false\n"
            f"access_key_id = {self.access_key}\n"
            f"secret_access_key = {self.secret_key}\n"
            f"endpoint = http://127.0.0.1:{self.port}\n"
            f"force_path_style = true\n",
            encoding="utf-8",
        )
        self.proc = subprocess.Popen(
            [
                "rclone",
                "serve",
                "s3",
                str(self.root_dir),
                "--addr",
                f"127.0.0.1:{self.port}",
                "--auth-key",
                f"{self.access_key},{self.secret_key}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                stderr = self.proc.stderr.read() if self.proc.stderr else ""
                raise RuntimeError(f"rclone serve s3 提前退出: {stderr}")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.3):
                    return self
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("等待 rclone serve s3 启动超时")

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
            if self.proc.stdout is not None:
                self.proc.stdout.close()
            if self.proc.stderr is not None:
                self.proc.stderr.close()
