from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import json
from pathlib import Path
import shutil
import tempfile
import urllib.parse
import urllib.request
import zipfile

from .pkginfo import PkgInfo, is_pkg_filename, read_pkginfo, strip_dep_version

DEFAULT_MAX_ARTIFACT_BYTES = 1024 * 1024 * 1024  # 1 GiB
ALLOWED_GITHUB_EVENTS = frozenset({"push", "workflow_dispatch", "release"})
DOWNLOAD_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class ExternalPublisher:
    """外部仓库发布白名单策略（单一可信配置，与 ingest Worker 共用）。"""

    issuer: str
    github_repo: str
    allowed_refs: tuple[str, ...]
    allowed_workflows: tuple[str, ...]
    allowed_pkgs: tuple[str, ...]
    allowed_arches: tuple[str, ...]
    allowed_provides: tuple[str, ...]
    allowed_replaces: tuple[str, ...]
    artifact_patterns: tuple[str, ...]
    max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES


def load_external_publishers(path: Path) -> dict[str, ExternalPublisher]:
    """读取 external-publishers.json 并返回 issuer -> 策略映射。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    publishers_raw = raw.get("publishers", {})
    if not isinstance(publishers_raw, dict):
        raise ValueError(f"{path} 中的 publishers 必须是对象")

    result: dict[str, ExternalPublisher] = {}
    for issuer, cfg in publishers_raw.items():
        if not isinstance(cfg, dict):
            raise ValueError(f"publisher {issuer} 配置必须是对象")
        github_repo = str(cfg.get("github_repo", "")).strip()
        if not github_repo:
            raise ValueError(f"publisher {issuer} 缺少 github_repo")
        result[issuer] = ExternalPublisher(
            issuer=issuer,
            github_repo=github_repo,
            allowed_refs=tuple(cfg.get("allowed_refs", ())),
            allowed_workflows=tuple(cfg.get("allowed_workflows", ())),
            allowed_pkgs=tuple(cfg.get("allowed_pkgs", ())),
            allowed_arches=tuple(cfg.get("allowed_arches", ())),
            allowed_provides=tuple(cfg.get("allowed_provides", ())),
            allowed_replaces=tuple(cfg.get("allowed_replaces", ())),
            artifact_patterns=tuple(cfg.get("artifact_patterns", ())),
            max_artifact_bytes=int(cfg.get("max_artifact_bytes", DEFAULT_MAX_ARTIFACT_BYTES)),
        )
    return result


def match_glob(value: str, patterns: tuple[str, ...]) -> bool:
    """使用区分大小写的 glob 匹配。"""
    return any(fnmatch.fnmatchcase(value, pat) for pat in patterns)


def validate_external_pkg(
    info: PkgInfo,
    pub: ExternalPublisher,
    repo_arches: tuple[str, ...],
) -> list[str]:
    """校验外部软件包真实 .PKGINFO，返回违规原因列表（为空表示通过）。"""
    errors: list[str] = []
    label = info.filename or info.pkgname

    if info.pkgname not in pub.allowed_pkgs:
        errors.append(
            f"{label}: pkgname={info.pkgname!r} 不在允许列表 {list(pub.allowed_pkgs)} 中"
        )

    if info.arch not in pub.allowed_arches:
        errors.append(
            f"{label}: arch={info.arch!r} 不在允许列表 {list(pub.allowed_arches)} 中"
        )
    elif info.arch != "any" and info.arch not in repo_arches:
        errors.append(
            f"{label}: arch={info.arch!r} 不在仓库启用架构 {list(repo_arches)} 中"
        )

    allowed_replaces = set(pub.allowed_replaces)
    for rep in info.replaces:
        rep_name = strip_dep_version(rep)
        if rep_name not in allowed_replaces:
            errors.append(f"{label}: 禁止 replaces={rep!r}（白名单: {list(pub.allowed_replaces)}）")

    allowed_provides = set(pub.allowed_provides) | set(pub.allowed_pkgs)
    for prov in info.provides:
        prov_name = strip_dep_version(prov)
        if prov_name not in allowed_provides:
            errors.append(
                f"{label}: 禁止 provides={prov!r}（白名单: {sorted(allowed_provides)}）"
            )

    return errors


class _CrossHostStripAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """跨主机重定向时剥离 Authorization 头，防止向对象存储预签名 URL 泄露 GitHub Token。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        old_host = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
        new_host = (urllib.parse.urlsplit(newurl).hostname or "").lower()
        if old_host != new_host:
            new_req.remove_header("Authorization")
        return new_req


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_CrossHostStripAuthRedirectHandler())


def _github_headers(github_token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "pacman-ltd-repo-tool",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"
    return headers


def _fetch_json(url: str, opener: urllib.request.OpenerDirector, github_token: str | None) -> dict:
    req = urllib.request.Request(url, headers=_github_headers(github_token))
    with opener.open(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download_to_temp(
    url: str,
    opener: urllib.request.OpenerDirector,
    github_token: str | None,
    tmp_dir: Path,
    max_bytes: int,
) -> Path:
    req = urllib.request.Request(url, headers=_github_headers(github_token))
    fd, tmp_name = tempfile.mkstemp(prefix="ext-art-", dir=tmp_dir)
    tmp_path = Path(tmp_name)
    total = 0
    try:
        with opener.open(req, timeout=120) as resp, open(fd, "wb") as out:
            while True:
                chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"artifact 实际大小超过上限 {max_bytes} 字节")
                out.write(chunk)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return tmp_path


def _extract_artifact_pkgs(
    raw_file: Path,
    artifact_name: str,
    dest_dir: Path,
) -> list[Path]:
    """根据魔数解包 ZIP artifact，或直接落盘 archive:false 的原始包文件。"""
    with raw_file.open("rb") as fp:
        magic = fp.read(4)

    extracted: list[Path] = []
    if magic == b"PK\x03\x04":
        with zipfile.ZipFile(raw_file, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                # 仅取 basename，防止 ZIP 条目路径穿越（Zip Slip）
                safe_name = Path(member.filename).name
                if not is_pkg_filename(safe_name):
                    continue
                target = dest_dir / safe_name
                with zf.open(member, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                extracted.append(target)
        raw_file.unlink(missing_ok=True)
        return extracted

    safe_name = Path(artifact_name).name
    if is_pkg_filename(safe_name):
        target = dest_dir / safe_name
        shutil.move(str(raw_file), str(target))
        return [target]

    raw_file.unlink(missing_ok=True)
    return []


def fetch_github_run_packages(
    pub: ExternalPublisher,
    run_id: str,
    dest_dir: Path,
    repo_arches: tuple[str, ...],
    github_token: str | None = None,
    api_base: str = "https://api.github.com",
) -> list[Path]:
    """从外部公开 GitHub Actions run 拉取并强校验候选 Arch 软件包。"""
    if not run_id.isdigit():
        raise ValueError(f"非法的 run_id: {run_id!r}")

    dest_dir.mkdir(parents=True, exist_ok=True)
    base = api_base.rstrip("/")
    opener = _build_opener()

    # 1. 二次校验 workflow run 来源，不单信 Worker 传入参数
    run = _fetch_json(f"{base}/repos/{pub.github_repo}/actions/runs/{run_id}", opener, github_token)
    repo_full = str(run.get("repository", {}).get("full_name", ""))
    if repo_full.lower() != pub.github_repo.lower():
        raise ValueError(f"run 仓库不匹配: 期望 {pub.github_repo}, 实际 {repo_full}")

    event = str(run.get("event", ""))
    if event not in ALLOWED_GITHUB_EVENTS:
        raise ValueError(f"不允许的 GitHub event: {event!r}")

    # publish-repo 可能在同 run 其他并行 job 尚未结束时触发，因此仅拒绝 cancelled
    status = str(run.get("status", ""))
    if status == "cancelled":
        raise ValueError(f"run {run_id} 已被取消")

    wf_path = str(run.get("path", ""))
    if pub.allowed_workflows and wf_path not in pub.allowed_workflows:
        raise ValueError(f"不允许的 workflow: {wf_path!r}")

    head_branch = str(run.get("head_branch", ""))
    if not head_branch:
        raise ValueError(f"run {run_id} 缺少 head_branch")
    ref_candidates = (f"refs/heads/{head_branch}", f"refs/tags/{head_branch}")
    if pub.allowed_refs and not any(match_glob(ref, pub.allowed_refs) for ref in ref_candidates):
        raise ValueError(f"分支/标签 {head_branch!r} 不匹配 allowed_refs={list(pub.allowed_refs)}")

    # 2. 分页枚举匹配 artifact
    matched_artifacts: list[dict] = []
    page = 1
    while True:
        listing = _fetch_json(
            f"{base}/repos/{pub.github_repo}/actions/runs/{run_id}/artifacts?per_page=100&page={page}",
            opener,
            github_token,
        )
        items = listing.get("artifacts", [])
        if not isinstance(items, list) or not items:
            break
        for art in items:
            if art.get("expired"):
                continue
            name = str(art.get("name", ""))
            if pub.artifact_patterns and not match_glob(name, pub.artifact_patterns):
                continue
            size = int(art.get("size_in_bytes", 0))
            if size > pub.max_artifact_bytes:
                raise ValueError(f"artifact {name!r} 大小 {size} 超过上限 {pub.max_artifact_bytes}")
            matched_artifacts.append(art)
        if len(items) < 100:
            break
        page += 1

    if not matched_artifacts:
        raise RuntimeError(f"run {run_id} 未找到匹配 {list(pub.artifact_patterns)} 的可用 artifact")

    # 3. 下载、解压并强校验 .PKGINFO
    pkg_paths: list[Path] = []
    with tempfile.TemporaryDirectory(prefix="pacman-ext-dl-") as tmp_str:
        dl_dir = Path(tmp_str)
        for art in matched_artifacts:
            name = str(art.get("name", ""))
            dl_url = str(art.get("archive_download_url", ""))
            if not dl_url:
                continue
            raw_file = _download_to_temp(dl_url, opener, github_token, dl_dir, pub.max_artifact_bytes)
            pkg_paths.extend(_extract_artifact_pkgs(raw_file, name, dest_dir))

    if not pkg_paths:
        raise RuntimeError(f"run {run_id} 的匹配 artifact 中未提取到任何软件包")

    violations: list[str] = []
    for pkg_path in pkg_paths:
        info = read_pkginfo(pkg_path)
        violations.extend(validate_external_pkg(info, pub, repo_arches))

    if violations:
        for pkg_path in pkg_paths:
            pkg_path.unlink(missing_ok=True)
        raise ValueError("外部软件包校验失败:\n- " + "\n- ".join(violations))

    return pkg_paths
