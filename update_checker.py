"""GitHub release update checker for Clock/Alarm."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QObject, QThread, pyqtSignal

logger = logging.getLogger(__name__)

DEFAULT_REPO = "100142armin-lgtm/dashizhong"
GITHUB_API_URL = f"https://api.github.com/repos/{DEFAULT_REPO}/releases/latest"
GITHUB_RAW_VERSION_URL = f"https://raw.githubusercontent.com/{DEFAULT_REPO}/main/VERSION"


def parse_semver(version_str: str) -> tuple[int, ...]:
    """Parse a version string like 'v1.0.17' or '1.0.17-rc1' into a numeric tuple."""
    cleaned = re.sub(r"^[vV]", "", version_str.strip())
    match = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", cleaned)
    if not match:
        return (0, 0, 0)
    parts = [int(p) if p is not None else 0 for p in match.groups()]
    return tuple(parts)


def is_newer_version(latest: str, current: str) -> bool:
    """Return True if latest version is strictly newer than current version."""
    t_latest = parse_semver(latest)
    t_current = parse_semver(current)
    return t_latest > t_current


@dataclass
class UpdateInfo:
    has_update: bool
    latest_version: str
    current_version: str
    title: str = ""
    body: str = ""
    html_url: str = ""
    published_at: str = ""
    download_urls: dict[str, str] = field(default_factory=dict)
    checked_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))


def _create_request(url: str, current_version: str, timeout: float = 6.0) -> urllib.request.Request:
    headers = {
        "User-Agent": f"ClockAlarm/{current_version}",
        "Accept": "application/vnd.github.v3+json",
    }
    return urllib.request.Request(url, headers=headers)


def _get_opener() -> urllib.request.OpenerDirector:
    """Create an opener that uses local proxy if available."""
    try:
        from yt_feed_monitor import detect_local_proxy
        proxy_url = detect_local_proxy()
        if proxy_url:
            proxy_handler = urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
            return urllib.request.build_opener(proxy_handler)
    except Exception as exc:
        logger.debug("Failed to detect local proxy for update check: %s", exc)
    return urllib.request.build_opener()


def check_update_sync(
    current_version: str,
    repo: str = DEFAULT_REPO,
    timeout: float = 6.0,
) -> UpdateInfo:
    """Synchronously check for new release from GitHub API with fallback to raw VERSION."""
    opener = _get_opener()
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    raw_version_url = f"https://raw.githubusercontent.com/{repo}/main/VERSION"

    # 1. Try GitHub Releases API
    try:
        req = _create_request(api_url, current_version, timeout)
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read(5_000_000).decode("utf-8", errors="replace"))

        tag_name = data.get("tag_name", "").strip()
        latest_clean = re.sub(r"^[vV]", "", tag_name)
        has_update = is_newer_version(latest_clean, current_version)

        downloads: dict[str, str] = {}
        for asset in data.get("assets", []):
            name = asset.get("name", "")
            dl_url = asset.get("browser_download_url", "")
            if not dl_url:
                continue
            low = name.lower()
            if "setup" in low and low.endswith(".exe"):
                downloads["installer"] = dl_url
            elif "setup" in low and low.endswith(".exe.sha256"):
                downloads["installer_sha256"] = dl_url
            elif "portable" in low and low.endswith(".zip"):
                downloads["portable"] = dl_url
            elif "portable" in low and low.endswith(".zip.sha256"):
                downloads["portable_sha256"] = dl_url

        return UpdateInfo(
            has_update=has_update,
            latest_version=latest_clean,
            current_version=current_version,
            title=data.get("name") or f"Clock/Alarm v{latest_clean}",
            body=data.get("body", "").strip(),
            html_url=data.get("html_url") or f"https://github.com/{repo}/releases/tag/{tag_name}",
            published_at=data.get("published_at", ""),
            download_urls=downloads,
        )
    except Exception as api_err:
        logger.warning("GitHub Releases API check failed: %s, trying raw VERSION", api_err)

    # 2. Fallback to raw VERSION file
    try:
        req = _create_request(raw_version_url, current_version, timeout)
        with opener.open(req, timeout=timeout) as resp:
            raw_ver = resp.read(5_000_000).decode("utf-8", errors="replace").strip()

        latest_clean = re.sub(r"^[vV]", "", raw_ver)
        has_update = is_newer_version(latest_clean, current_version)

        return UpdateInfo(
            has_update=has_update,
            latest_version=latest_clean,
            current_version=current_version,
            title=f"Clock/Alarm v{latest_clean}",
            body="检测到新版本发布，请前往 GitHub Releases 页面查看完整更新日志并下载安装。",
            html_url=f"https://github.com/{repo}/releases",
            published_at="",
            download_urls={},
        )
    except Exception as raw_err:
        logger.error("Raw VERSION update check failed: %s", raw_err)
        raise RuntimeError(f"无法连接更新服务器，请检查网络或稍后重试: {raw_err}") from raw_err


class UpdateCheckWorker(QThread):
    check_finished = pyqtSignal(object)  # UpdateInfo
    check_failed = pyqtSignal(str)       # Error message

    def __init__(
        self,
        current_version: str,
        repo: str = DEFAULT_REPO,
        timeout: float = 6.0,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.current_version = current_version
        self.repo = repo
        self.timeout = timeout

    def run(self) -> None:
        try:
            info = check_update_sync(
                current_version=self.current_version,
                repo=self.repo,
                timeout=self.timeout,
            )
            self.check_finished.emit(info)
        except Exception as exc:
            self.check_failed.emit(str(exc))


_TRUSTED_UPDATE_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "raw.githubusercontent.com",
})
MAX_INSTALLER_DOWNLOAD_BYTES = 500 * 1024 * 1024  # 500 MB hard cap


def is_trusted_release_download_url(url: str) -> bool:
    """Validate that an update download URL is HTTPS on an official GitHub release host."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme.lower() != "https":
        return False
    host = (parsed.hostname or "").lower()
    return host in _TRUSTED_UPDATE_HOSTS


def parse_sha256_text(text: str) -> str | None:
    """Extract a 64-hex-character SHA-256 digest from a .sha256 checksum file."""
    if not text:
        return None
    m = re.search(r"\b([0-9a-fA-F]{64})\b", text.strip())
    return m.group(1).lower() if m else None


class UpdateDownloadWorker(QThread):
    """Background downloader for verified one-click installer updates."""

    progress_changed = pyqtSignal(int, str)  # percent (0..100), status label
    download_finished = pyqtSignal(str)      # verified local installer path
    download_failed = pyqtSignal(str)        # error message

    def __init__(
        self,
        installer_url: str,
        sha256_url: str = "",
        version: str = "",
        current_version: str = "1.0.0",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.installer_url = str(installer_url or "").strip()
        self.sha256_url = str(sha256_url or "").strip()
        self.version = re.sub(r"[^0-9A-Za-z._-]", "", str(version or "latest")) or "latest"
        self.current_version = current_version
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        dest_path: Path | None = None
        try:
            if not is_trusted_release_download_url(self.installer_url):
                raise RuntimeError("拒绝下载：更新链接不属于受信任的 GitHub 官方发布域名")

            opener = _get_opener()

            # 1. Fetch official SHA-256 checksum first (if published alongside release)
            expected_sha: str | None = None
            if self.sha256_url:
                if not is_trusted_release_download_url(self.sha256_url):
                    raise RuntimeError("校验文件链接不受信任")
                self.progress_changed.emit(2, "正在获取官方 SHA-256 校验文件...")
                req_sha = _create_request(self.sha256_url, self.current_version, timeout=15.0)
                with opener.open(req_sha, timeout=15.0) as resp_sha:
                    final_sha_url = resp_sha.geturl()
                    if final_sha_url and not is_trusted_release_download_url(final_sha_url):
                        raise RuntimeError("校验文件重定向至非受信任域名")
                    raw_sha = resp_sha.read(4096).decode("utf-8", errors="replace")
                expected_sha = parse_sha256_text(raw_sha)
                if not expected_sha:
                    raise RuntimeError("官方 SHA-256 校验文件格式异常")

            if self._cancelled:
                return

            # 2. Stream installer into private temp directory while hashing
            tmp_dir = Path(tempfile.mkdtemp(prefix="ClockAlarm-upd-"))
            dest_path = tmp_dir / f"Clock-Alarm-{self.version}-windows-setup.exe"

            req = urllib.request.Request(
                self.installer_url,
                headers={"User-Agent": f"ClockAlarm/{self.current_version}"},
            )
            self.progress_changed.emit(5, "正在连接 GitHub 下载服务器...")
            hasher = hashlib.sha256()
            downloaded = 0

            with opener.open(req, timeout=30.0) as resp:
                final_url = resp.geturl()
                if final_url and not is_trusted_release_download_url(final_url):
                    raise RuntimeError("安装包下载被重定向至非受信任域名，已中止")
                total_hdr = resp.headers.get("Content-Length")
                total_bytes = int(total_hdr) if (total_hdr and total_hdr.isdigit()) else 0
                if total_bytes > MAX_INSTALLER_DOWNLOAD_BYTES:
                    raise RuntimeError("安装包大小超出安全上限，已中止")

                with dest_path.open("wb") as fh:
                    while True:
                        if self._cancelled:
                            raise RuntimeError("__CANCELLED__")
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > MAX_INSTALLER_DOWNLOAD_BYTES:
                            raise RuntimeError("下载数据超出安全上限，已中止")
                        fh.write(chunk)
                        hasher.update(chunk)
                        mb = downloaded / (1024 * 1024)
                        if total_bytes > 0:
                            tot_mb = total_bytes / (1024 * 1024)
                            pct = min(98, max(5, int(downloaded * 95 / total_bytes) + 3))
                            self.progress_changed.emit(pct, f"正在下载新版安装程序... {mb:.1f} / {tot_mb:.1f} MB ({pct}%)")
                        else:
                            self.progress_changed.emit(50, f"正在下载新版安装程序... {mb:.1f} MB")

            if downloaded < 1024 * 100:
                raise RuntimeError("下载文件不完整，请重试")

            # 3. Verify SHA-256 integrity
            actual_sha = hasher.hexdigest().lower()
            if expected_sha and actual_sha != expected_sha:
                raise RuntimeError("安装包 SHA-256 完整性校验失败（文件可能损坏或被篡改），已拒绝执行")

            self.progress_changed.emit(100, "✅ 下载并校验通过，即将启动安装...")
            self.download_finished.emit(str(dest_path))
        except Exception as exc:
            if dest_path is not None and dest_path.exists():
                try:
                    dest_path.unlink(missing_ok=True)
                except OSError:
                    pass
            msg = str(exc)
            if msg == "__CANCELLED__":
                self.download_failed.emit("已取消下载")
            else:
                self.download_failed.emit(msg)
