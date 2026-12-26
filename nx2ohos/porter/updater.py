# Pure, display-independent update checker for nx2ohos Studio (Windows PC client).
# Checks GitHub Releases API (hashiqi12138/nxohos) with 24h auto-check cooldown and
# per-version ignore state persisted in <user_dir>/update_state.json.

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from porter.paths import user_dir

RELEASES_API_URL = "https://api.github.com/repos/hashiqi12138/nxohos/releases/latest"
RELEASES_PAGE_URL = "https://github.com/hashiqi12138/nxohos/releases/latest"
DEFAULT_CHECK_INTERVAL_SEC = 24 * 60 * 60


def normalize_version(raw: str) -> str:
    """Strip leading 'v'/'V' and any prerelease/build suffix ('v0.9.0-rc1' -> '0.9.0')."""
    s = (raw or "").strip()
    if s.startswith(("v", "V")):
        s = s[1:]
    for sep in ("-", "+"):
        if sep in s:
            s = s.split(sep, 1)[0]
    return s.strip()


def compare_versions(a: str, b: str) -> int:
    """Return >0 if a > b, <0 if a < b, 0 if equal."""
    pa = normalize_version(a).split(".")
    pb = normalize_version(b).split(".")
    n = max(len(pa), len(pb))
    for i in range(n):
        try:
            va = int(pa[i]) if i < len(pa) and pa[i] else 0
        except ValueError:
            va = 0
        try:
            vb = int(pb[i]) if i < len(pb) and pb[i] else 0
        except ValueError:
            vb = 0
        if va != vb:
            return 1 if va > vb else -1
    return 0


def summarize_notes(body: str, max_lines: int = 12, max_chars: int = 600) -> str:
    lines = [
        line.strip()
        for line in (body or "").splitlines()
        if line.strip() and not line.strip().startswith("<!--")
    ]
    if not lines:
        return "包含性能改进与稳定性修复。"
    text = "\n".join(lines[:max_lines])
    if len(text) > max_chars:
        text = text[: max_chars - 3] + "..."
    return text


def parse_github_release(
    payload: dict[str, Any],
    current_version: str,
    asset_suffixes: tuple[str, ...] = (".exe", ".zip"),
) -> dict[str, Any]:
    """Parse a GitHub /releases/latest JSON dict into a normalized update result."""
    tag = str(payload.get("tag_name") or "").strip()
    version = normalize_version(tag)
    cur = normalize_version(current_version)
    if not version:
        return {
            "ok": False,
            "has_update": False,
            "current_version": cur,
            "error": "版本信息缺失",
            "release": None,
        }

    title = str(payload.get("name") or "").strip() or f"nx2ohos {tag}"
    html_url = str(payload.get("html_url") or "").strip() or RELEASES_PAGE_URL
    published_at = str(payload.get("published_at") or "")[:10]
    notes = summarize_notes(str(payload.get("body") or ""))

    download_url = html_url
    assets = payload.get("assets")
    if isinstance(assets, list):
        for suffix in asset_suffixes:
            matched = ""
            for asset in assets:
                if not isinstance(asset, dict):
                    continue
                name = str(asset.get("name") or "").lower()
                url = str(asset.get("browser_download_url") or "").strip()
                if url and name.endswith(suffix.lower()):
                    matched = url
                    break
            if matched:
                download_url = matched
                break

    has_update = compare_versions(version, cur) > 0
    return {
        "ok": True,
        "has_update": has_update,
        "current_version": cur,
        "error": "",
        "release": {
            "version": version,
            "tag": tag,
            "title": title,
            "notes": notes,
            "html_url": html_url,
            "download_url": download_url,
            "published_at": published_at,
        },
    }


def state_file_path() -> Path:
    return user_dir() / "update_state.json"


def load_update_state(path: Path | None = None) -> dict[str, Any]:
    p = path or state_file_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"last_check_ts": 0.0, "dismissed_version": ""}


def save_update_state(data: dict[str, Any], path: Path | None = None) -> None:
    p = path or state_file_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def should_auto_check(
    state: dict[str, Any],
    now_ts: float | None = None,
    interval_sec: int = DEFAULT_CHECK_INTERVAL_SEC,
) -> bool:
    now = time.time() if now_ts is None else now_ts
    try:
        last = float(state.get("last_check_ts") or 0.0)
    except (TypeError, ValueError):
        last = 0.0
    return last <= 0.0 or (now - last) >= interval_sec


def is_version_dismissed(version: str, state: dict[str, Any]) -> bool:
    dismissed = normalize_version(str(state.get("dismissed_version") or ""))
    if not dismissed:
        return False
    return compare_versions(version, dismissed) <= 0


def dismiss_version(version: str, path: Path | None = None) -> None:
    st = load_update_state(path)
    st["dismissed_version"] = normalize_version(version)
    save_update_state(st, path)


def fetch_latest_release(
    current_version: str,
    api_url: str = RELEASES_API_URL,
    timeout: float = 8.0,
    force: bool = False,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """Query GitHub Releases API and apply cooldown/dismissal rules when force=False."""
    cur = normalize_version(current_version)
    st = load_update_state(state_path)
    if not force and not should_auto_check(st):
        return {
            "ok": True,
            "has_update": False,
            "current_version": cur,
            "error": "",
            "release": None,
            "skipped": True,
        }

    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"nx2ohos-studio/{cur}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("invalid json payload")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return {
            "ok": False,
            "has_update": False,
            "current_version": cur,
            "error": f"检查更新失败：{exc}",
            "release": None,
            "skipped": False,
        }

    st["last_check_ts"] = time.time()
    save_update_state(st, state_path)

    parsed = parse_github_release(payload, cur)
    release = parsed.get("release")
    dismissed = (
        not force
        and parsed.get("has_update")
        and isinstance(release, dict)
        and is_version_dismissed(str(release.get("version") or ""), st)
    )
    if dismissed:
        parsed["has_update"] = False
        parsed["skipped"] = True
    else:
        parsed["skipped"] = False
    return parsed
