from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from typing import Any


class RcloneError(RuntimeError):
    """rclone 命令执行异常。"""


class RcloneClient:
    """封装 rclone 远程对象操作，区分只读拉取与写入变更以安全支持 dry-run。"""

    def __init__(
        self,
        config_path: Path | None = None,
        extra_env: dict[str, str] | None = None,
        dry_run: bool = False,
    ) -> None:
        self.config_path = config_path
        self.extra_env = extra_env or {}
        self.dry_run = dry_run

    def _base_cmd(self) -> list[str]:
        cmd = ["rclone"]
        if self.config_path is not None:
            cmd.extend(["--config", str(self.config_path)])
        return cmd

    def _run(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(self.extra_env)
        proc = subprocess.run(
            [*self._base_cmd(), *args],
            capture_output=True,
            text=True,
            env=env,
        )
        if check and proc.returncode != 0:
            raise RcloneError(
                f"rclone {' '.join(args)} 失败 (exit={proc.returncode}): {proc.stderr.strip()}"
            )
        return proc

    def lsjson(self, remote_dir: str) -> list[dict[str, Any]]:
        """列出目录元数据；目录尚不存在（exit=3）时视为空目录。"""
        proc = self._run(["lsjson", remote_dir], check=False)
        if proc.returncode == 3:
            return []
        if proc.returncode != 0:
            raise RcloneError(
                f"rclone lsjson {remote_dir} 失败 (exit={proc.returncode}): {proc.stderr.strip()}"
            )
        if not proc.stdout.strip():
            return []
        return json.loads(proc.stdout)

    def exists(self, remote_path: str) -> bool:
        """检查远端单对象是否存在。"""
        parent, _, name = remote_path.rpartition("/")
        for entry in self.lsjson(parent):
            if entry.get("Name") == name and not entry.get("IsDir", False):
                return True
        return False

    def download_file(self, remote_path: str, local_path: Path) -> bool:
        """下载远端对象到本地；不存在返回 False。"""
        local_path.parent.mkdir(parents=True, exist_ok=True)
        proc = self._run(["copyto", remote_path, str(local_path)], check=False)
        # rclone 在远端路径不存在时返回 3 或 4
        if proc.returncode in (3, 4):
            return False
        if proc.returncode != 0:
            raise RcloneError(
                f"rclone copyto {remote_path} -> {local_path} 失败: {proc.stderr.strip()}"
            )
        return local_path.exists()

    def upload_file(
        self,
        local_path: Path,
        remote_path: str,
        cache_control: str | None = None,
    ) -> None:
        """上传本地文件到远端，并按需附带 Cache-Control 元数据。"""
        if self.dry_run:
            print(f"[dry-run] upload {local_path} -> {remote_path} (Cache-Control={cache_control})")
            return

        args = ["copyto", str(local_path), remote_path]
        if cache_control:
            # 必须同时开启 --metadata，否则 rclone 会忽略 --metadata-set
            args.extend(["--metadata", "--metadata-set", f"cache-control={cache_control}"])
        self._run(args)

    def server_copy(
        self,
        src_remote: str,
        dst_remote: str,
        cache_control: str | None = None,
    ) -> None:
        """在远端对象存储内部复制对象（如 any 包复制到多架构前缀）。"""
        if self.dry_run:
            print(f"[dry-run] copy {src_remote} -> {dst_remote} (Cache-Control={cache_control})")
            return

        args = ["copyto", src_remote, dst_remote]
        if cache_control:
            args.extend(["--metadata", "--metadata-set", f"cache-control={cache_control}"])
        self._run(args)

    def moveto(self, src_remote: str, dst_remote: str) -> None:
        """移动远端对象（主要用于 GC 移入 _trash/）。"""
        if self.dry_run:
            print(f"[dry-run] moveto {src_remote} -> {dst_remote}")
            return
        self._run(["moveto", src_remote, dst_remote])

    def deletefile(self, remote_path: str) -> None:
        """删除单个远端对象（如清理已入库的 _incoming/ 对象）。"""
        if self.dry_run:
            print(f"[dry-run] deletefile {remote_path}")
            return
        self._run(["deletefile", remote_path])
