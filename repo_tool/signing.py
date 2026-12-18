from __future__ import annotations

import base64
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def _find_gpg_preset_passphrase() -> Path:
    """定位 gpg-preset-passphrase 辅助程序（兼容 Arch 与 Debian/Ubuntu 路径）。"""
    candidates = [
        Path("/usr/lib/gnupg/gpg-preset-passphrase"),
        Path("/usr/libexec/gpg-preset-passphrase"),
        Path("/usr/lib/gnupg2/gpg-preset-passphrase"),
    ]
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path
    which = shutil.which("gpg-preset-passphrase")
    if which:
        return Path(which)
    raise FileNotFoundError("未找到 gpg-preset-passphrase，无法在无交互环境下预热子密钥口令")


class GpgSigner:
    """隔离 GNUPGHOME 的 GPG 签名上下文，支持无交互运行 repo-add -s 与 gpg --detach-sign。"""

    def __init__(
        self,
        key_id: str = "",
        signing_key_b64: str | None = None,
        passphrase: str | None = None,
        gnupg_home: Path | None = None,
    ) -> None:
        self.key_id = key_id
        self.signing_key_b64 = signing_key_b64
        self.passphrase = passphrase
        self._provided_home = gnupg_home
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        self.gnupg_home: Path | None = None

    def _gpg_env(self) -> dict[str, str]:
        assert self.gnupg_home is not None
        env = os.environ.copy()
        env["GNUPGHOME"] = str(self.gnupg_home)
        env["LC_ALL"] = "C"
        return env

    def _run_gpg(self, args: list[str], input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        proc = subprocess.run(
            ["gpg", *args],
            input=input_bytes,
            capture_output=True,
            env=self._gpg_env(),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"gpg {' '.join(args)} 失败 (exit={proc.returncode}): "
                f"{proc.stderr.decode('utf-8', errors='replace').strip()}"
            )
        return proc

    def _configure_and_preset(self) -> None:
        assert self.gnupg_home is not None
        self.gnupg_home.mkdir(parents=True, exist_ok=True)
        os.chmod(self.gnupg_home, 0o700)

        (self.gnupg_home / "gpg.conf").write_text(
            "batch\nyes\npinentry-mode loopback\n",
            encoding="utf-8",
        )
        (self.gnupg_home / "gpg-agent.conf").write_text(
            "allow-loopback-pinentry\nallow-preset-passphrase\n"
            "default-cache-ttl 3600\nmax-cache-ttl 3600\n",
            encoding="utf-8",
        )

        if self.signing_key_b64:
            key_bytes = base64.b64decode(self.signing_key_b64.strip())
            import_args = ["--batch"]
            if self.passphrase:
                import_args.extend(["--pinentry-mode", "loopback", "--passphrase", self.passphrase])
            import_args.append("--import")
            self._run_gpg(import_args, input_bytes=key_bytes)

        # 未显式指定 key_id 时，优先挑选具备签名能力 (S) 的子密钥指纹
        if not self.key_id:
            self.key_id = self._detect_signing_key_id()

        if self.passphrase:
            subprocess.run(
                ["gpgconf", "--launch", "gpg-agent"],
                check=True,
                env=self._gpg_env(),
            )
            preset_bin = _find_gpg_preset_passphrase()
            keygrips = self._list_keygrips(self.key_id)
            if not keygrips:
                raise RuntimeError(f"未能获取密钥 {self.key_id} 的 keygrip")
            # gpg-preset-passphrase 从 stdin 读取末尾带换行的口令
            pw_bytes = (self.passphrase + "\n").encode("utf-8")
            for grip in keygrips:
                subprocess.run(
                    [str(preset_bin), "--preset", grip],
                    input=pw_bytes,
                    check=True,
                    capture_output=True,
                    env=self._gpg_env(),
                )

    def _detect_signing_key_id(self) -> str:
        proc = self._run_gpg(["--with-colons", "--list-secret-keys"])
        lines = proc.stdout.decode("utf-8", errors="replace").splitlines()
        sub_fprs: list[str] = []
        primary_fprs: list[str] = []
        current_kind: str | None = None
        current_caps = ""

        for line in lines:
            parts = line.split(":")
            rec_type = parts[0]
            if rec_type in ("sec", "ssb"):
                current_kind = rec_type
                current_caps = parts[11] if len(parts) > 11 else ""
            elif rec_type == "fpr" and len(parts) > 9:
                fpr = parts[9]
                if current_kind == "ssb" and "s" in current_caps.lower():
                    sub_fprs.append(fpr)
                elif current_kind == "sec" and "s" in current_caps.lower():
                    primary_fprs.append(fpr)
                current_kind = None

        if sub_fprs:
            return sub_fprs[0]
        if primary_fprs:
            return primary_fprs[0]
        raise RuntimeError("GNUPGHOME 中未找到可用签名密钥")

    def _list_keygrips(self, key_id: str) -> list[str]:
        proc = self._run_gpg(["--with-colons", "--with-keygrip", "--list-secret-keys", key_id])
        grips: list[str] = []
        for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
            parts = line.split(":")
            if parts[0] == "grp" and len(parts) > 9 and parts[9]:
                grips.append(parts[9])
        return grips

    def __enter__(self) -> GpgSigner:
        if self._provided_home is not None:
            self.gnupg_home = self._provided_home
        else:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="pacman-gpg-")
            self.gnupg_home = Path(self._temp_dir.name)
        self._configure_and_preset()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.gnupg_home is not None:
            subprocess.run(
                ["gpgconf", "--kill", "gpg-agent"],
                capture_output=True,
                env=self._gpg_env(),
            )
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    def sign_file(self, file_path: Path) -> Path:
        """为目标文件生成 detached binary .sig 签名文件。"""
        sig_path = file_path.with_name(file_path.name + ".sig")
        if sig_path.exists():
            sig_path.unlink()

        args = [
            "--batch",
            "--yes",
            "--pinentry-mode",
            "loopback",
            "--detach-sign",
            "--no-armor",
        ]
        if self.key_id:
            args.extend(["--local-user", self.key_id])
        if self.passphrase:
            args.extend(["--passphrase", self.passphrase])
        args.extend(["--output", str(sig_path), str(file_path)])
        self._run_gpg(args)
        return sig_path

    def repo_add(
        self,
        db_tar_path: Path,
        pkg_paths: list[Path],
        sign: bool = True,
    ) -> None:
        """调用 repo-add --prevent-downgrade 更新本地 .db.tar.gz 与 .files.tar.gz。"""
        if not pkg_paths:
            return
        cmd = ["repo-add", "--prevent-downgrade"]
        if sign:
            if not self.key_id:
                raise RuntimeError("启用了 DB 签名但未确定 GPG key_id")
            cmd.extend(["-s", "-k", self.key_id])
        cmd.append(str(db_tar_path))
        cmd.extend(str(p) for p in pkg_paths)

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=self._gpg_env(),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"repo-add 失败 (exit={proc.returncode}):\n"
                f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
            )
