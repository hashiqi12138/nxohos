# Consumer-grade desktop Game Library & Wireless Distribution Studio (`python -m porter gui`).
# Powered by PyQt-Fluent-Widgets (Windows 11 / Apple Fluent Design) with clean fallback to PyQt5/tkinter.
# Pure helper functions stay display-independent so all unit tests run cleanly headless.

from __future__ import annotations

import hashlib
import math
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
import json
import webbrowser
from pathlib import Path
from typing import Any

from porter import __version__ as PORTER_VERSION
from porter import config, platform_ohos, toolchain, updater
from porter.paths import NXNATIVE, user_dir

DEFAULT_SERVER_PORT = 28899

# Cover art palette mirrored from nxnative/dm/ohos/hap/entry/src/main/ets/theme/Tokens.ets
COVER_GRADIENTS = (
    ("#0F3460", "#1D4E89"),  # deep ocean blue
    ("#3B1C5A", "#6D28D9"),  # twilight violet
    ("#0E4B3B", "#10B981"),  # wild emerald
    ("#6B3510", "#D97706"),  # amber bronze
    ("#6E1728", "#E11D48"),  # crimson
    ("#0F4C5C", "#06B6D4"),  # deep cyan
)


def detect_local_ip() -> str:
    """Best-effort LAN IPv4 address for showing the pack_server.py download URL."""
    for dst in ("223.5.5.5", "8.8.8.8", "192.168.1.1"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((dst, 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        except OSError:
            pass
        finally:
            sock.close()
    return "127.0.0.1"


def _porter_prefix() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--internal-porter"]
    return [sys.executable, "-m", "porter"]


def build_inspect_cmd(folder: str, keys: str = "") -> list[str]:
    cmd = [*_porter_prefix(), "inspect", folder]
    if keys.strip():
        cmd += ["-k", keys.strip()]
    return cmd


def build_port_cmd(
    folder: str,
    keys: str = "",
    out: str = "",
    language: str = "",
    device: str = "",
    install: bool = False,
    fps60: bool = False,
    experimental: bool = False,
    debug: bool = False,
    dry_run: bool = False,
    platform: str = "hap",
    nxpk_only: bool = False,
) -> list[str]:
    """Build the `python -m porter port` command line for OHOS .nxpk / HAP packaging."""
    cmd = [*_porter_prefix(), "port", folder, "--platform", platform, "--progress", "lines"]
    if nxpk_only:
        cmd.append("--nxpk-only")
    if keys.strip():
        cmd += ["-k", keys.strip()]
    if out.strip():
        cmd += ["-o", out.strip()]
    if language.strip():
        cmd += ["-l", language.strip()]
    if device.strip():
        cmd += ["--device", device.strip()]
    if install:
        cmd.append("--install")
    if fps60:
        cmd.append("--fps60")
    if experimental:
        cmd.append("--experimental")
    if debug:
        cmd.append("--debug")
    if dry_run:
        cmd.append("--dry-run")
    return cmd


def build_pack_cmd(pack_dir: str, title_id: str, out_nxpk: str) -> list[str]:
    """Build the standalone `.nxpk` container packing command (`dm/tools/pack_game.py`)."""
    return [
        sys.executable,
        str(NXNATIVE / "dm" / "tools" / "pack_game.py"),
        "--pack",
        pack_dir,
        "--title",
        title_id.strip().upper(),
        "--out",
        out_nxpk,
    ]


def default_library_dir(cfg: dict[str, Any] | None = None) -> Path:
    """Default folder holding `.nxpk` packs served to HarmonyOS devices (created on demand)."""
    cfg = cfg if cfg is not None else config.load()
    saved_out = str(cfg.get("out") or "").strip()
    if saved_out and Path(saved_out).is_dir():
        return Path(saved_out)
    d = Path.home() / "nx2ohos_games"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_nxpk_meta(path: Path) -> tuple[str, bytes]:
    """Fast scan of the first 512 KB of a .nxpk container for nx2a-data.json display name and icon.jpg."""
    name = ""
    icon = b""
    try:
        with path.open("rb") as f:
            hdr = f.read(80)
            if len(hdr) < 80 or hdr[:4] != b"NXPK":
                return "", b""
            chunk = f.read(512 * 1024)
        import io

        with tarfile.open(fileobj=io.BytesIO(chunk), mode="r:*") as tf:
            for m in tf:
                leaf = m.name.rstrip("/").rsplit("/", 1)[-1]
                if leaf == "nx2a-data.json" and m.isfile() and not name:
                    raw = tf.extractfile(m)
                    if raw:
                        meta = json.loads(raw.read().decode("utf-8", "replace"))
                        name = str(meta.get("name_zh") or meta.get("name") or "").strip()
                elif leaf in ("icon.jpg", "icon.png") and m.isfile() and not icon:
                    raw = tf.extractfile(m)
                    if raw:
                        icon = raw.read()
                if name and icon:
                    break
    except Exception:
        pass
    if not icon:
        sidecar = path.parent / f"{path.stem}-data-ohos" / "icon.jpg"
        if sidecar.is_file():
            try:
                icon = sidecar.read_bytes()
            except OSError:
                pass
    return name, icon


def _read_nxpk_display_name(path: Path) -> str:
    """Fast scan of the first 512 KB of a .nxpk container for nx2a-data.json display name."""
    return _read_nxpk_meta(path)[0]


def scan_nxpk_library(folder: Path | str) -> list[dict[str, Any]]:
    """Scan a directory for `.nxpk` game containers."""
    root = Path(folder)
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(root.iterdir(), key=lambda x: x.name.lower()):
        if not p.is_file() or p.suffix.lower() != ".nxpk":
            continue
        title = ""
        try:
            with p.open("rb") as f:
                hdr = f.read(80)
            if len(hdr) >= 24 and hdr[:4] == b"NXPK":
                title = hdr[8:24].split(b"\0")[0].decode("ascii", "replace").strip()
        except OSError:
            continue
        meta_name, icon_bytes = _read_nxpk_meta(p)
        display = meta_name or p.stem
        console = "Switch 2" if title.upper().startswith("0400") else ("Switch 1" if title.upper().startswith("0100") else "")
        out.append(
            {
                "path": str(p),
                "file": p.name,
                "name": display,
                "title": title,
                "console": console,
                "bytes": p.stat().st_size,
                "icon_bytes": icon_bytes,
            }
        )
    return out


def add_nxpk_files(paths: list[str], library_dir: Path | str) -> list[Path]:
    """Add one or more `.nxpk` files into `library_dir` (hard-link first, copy fallback)."""
    dest_dir = Path(library_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    added: list[Path] = []
    for raw in paths:
        src = Path(raw)
        if not src.is_file() or src.suffix.lower() != ".nxpk":
            continue
        dst = dest_dir / src.name
        try:
            if dst.exists() and dst.resolve() == src.resolve():
                added.append(dst)
                continue
        except OSError:
            pass
        if dst.exists():
            dst.unlink()
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)
        added.append(dst)
    return added


def build_server_cmd(
    games_dir: str = "",
    port: int = DEFAULT_SERVER_PORT,
    bind: str = "0.0.0.0",
    single_nxpk: str = "",
) -> list[str]:
    """Build the LAN/rport HTTP pack server command (`dm/tools/pack_server.py`)."""
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--internal-pack-server"]
    else:
        cmd = [sys.executable, str(NXNATIVE / "dm" / "tools" / "pack_server.py")]
    if single_nxpk.strip():
        cmd += ["--nxpk", single_nxpk.strip()]
    elif games_dir.strip():
        cmd += ["--games-dir", games_dir.strip()]
    cmd += ["--port", str(int(port)), "--bind", bind]
    return cmd


def build_ohos_hap_cmd(
    out_dir: str,
    install: bool = False,
    lib_path: str = "",
) -> list[str]:
    """Build the signed OHOS runtime HAP packaging command (`dm/ohos/mkhap.py`)."""
    cmd = [sys.executable, str(NXNATIVE / "dm" / "ohos" / "mkhap.py"), "--out", out_dir]
    if lib_path.strip():
        cmd += ["--lib", lib_path.strip()]
    if install:
        cmd.append("--install")
    return cmd


def check_environment(keys: str = "") -> list[dict[str, Any]]:
    """Run `porter.toolchain.checks` and return JSON-friendly dictionaries."""
    rows = toolchain.checks(keys=keys.strip() or None)
    return [r.as_dict() for r in rows]


def list_hdc_devices() -> list[str]:
    """Return connected OHOS device keys from `hdc list targets` (empty list if hdc unavailable)."""
    hdc = platform_ohos.find_hdc()
    if not hdc:
        return []
    try:
        proc = subprocess.run(
            [str(hdc), "list", "targets"],
            capture_output=True,
            text=True,
            timeout=15,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    out: list[str] = []
    for line in proc.stdout.splitlines():
        item = line.strip()
        if item and item.lower() != "[empty]":
            out.append(item)
    return out


def subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def detect_pipeline_stage(line: str) -> int | None:
    """Map porter log lines to 4-stage visual stepper index (0..3)."""
    low = line.lower()
    if "extract" in low:
        return 0
    if "rewrite" in low or "patch_nso" in low:
        return 1
    if "shader" in low or "dmsv" in low or "spir-v" in low:
        return 2
    if "datapack" in low or "pack_game" in low or ".nxpk" in low or "nxpk" in low:
        return 3
    return None


def parse_progress_fraction(line: str) -> float | None:
    """Extract a 0.0..1.0 fraction from porter progress lines (e.g. `42%` or `120/400`)."""
    m_pct = re.search(r"(\d{1,3}(?:\.\d+)?)%", line)
    if m_pct:
        val = float(m_pct.group(1))
        if 0.0 <= val <= 100.0:
            return val / 100.0
    m_frac = re.search(r"\b(\d+)\s*/\s*(\d+)\b", line)
    if m_frac:
        a, b = int(m_frac.group(1)), int(m_frac.group(2))
        if b > 0 and 0 <= a <= b:
            return a / b
    return None


def probe_active_build_bytes(game_folder: str, library_dir: Path | str) -> tuple[int, str]:
    """Return `(bytes_written, label)` of the currently growing `.partial` or `.nxpk` build artifact."""
    candidates: list[tuple[float, int, str]] = []
    gf = Path(game_folder) if game_folder else None
    if gf and gf.is_dir():
        for bdir in gf.glob("*_build"):
            ex = bdir / "extract"
            if ex.is_dir():
                for part in ex.glob("*.partial/RomFS.img.part"):
                    try:
                        st = part.stat()
                        candidates.append((st.st_mtime, st.st_size, "解包 RomFS"))
                    except OSError:
                        pass
    ld = Path(library_dir)
    if ld.is_dir():
        for nxpk in ld.glob("*.nxpk*"):
            try:
                st = nxpk.stat()
                if time.time() - st.st_mtime < 30:
                    candidates.append((st.st_mtime, st.st_size, f"写入 {nxpk.name}"))
            except OSError:
                pass
    if not candidates:
        return 0, ""
    candidates.sort(key=lambda x: x[0], reverse=True)
    _, sz, lbl = candidates[0]
    return sz, lbl


def quick_scan_game_folder(folder: str, keys: str = "") -> dict[str, Any]:
    """Fast metadata probe for a selected/dropped Switch game folder (non-destructive)."""
    p = Path(folder)
    exts = {".nsp", ".xci", ".nsz", ".xcz"}
    files = sorted(f.name for f in p.iterdir() if f.is_file() and f.suffix.lower() in exts) if p.is_dir() else []
    out: dict[str, Any] = {
        "name": p.name or folder,
        "title_id": "",
        "console": "",
        "file_count": len(files),
        "supported": None,
        "hint": f"检测到 {len(files)} 个游戏文件，可直接制作入库" if files else "未发现游戏文件，请确认选择的文件夹",
    }
    try:
        from porter import pipeline

        info = pipeline.inspect(folder, keys.strip() or None)
        tid = str(info.get("title_id") or "").upper()
        out["title_id"] = tid
        if info.get("name"):
            out["name"] = str(info["name"])
        if tid.startswith("0400"):
            out["console"] = "Switch 2"
        elif tid.startswith("0100"):
            out["console"] = "Switch 1"
        out["supported"] = bool(info.get("supported"))
        upd = len(info.get("updates") or [])
        dlc = len(info.get("dlc") or [])
        parts = ["游戏本体"]
        if upd:
            parts.append(f"{upd} 个更新")
        if dlc:
            parts.append(f"{dlc} 个 DLC")
        status_note = "已支持，点击下方按钮即可制作入库" if out["supported"] else "可开启「尝试未收录游戏」进行制作"
        out["hint"] = f"{' · '.join(parts)}  |  {status_note}"
    except Exception:
        pass
    return out


def _human_size(num_bytes: int) -> str:
    gb = num_bytes / (1024 ** 3)
    if gb >= 0.1:
        return f"{gb:.2f} GB"
    return f"{num_bytes / (1024 ** 2):.1f} MB"


def _cover_colors(seed: str) -> tuple[str, str]:
    idx = int(hashlib.md5(seed.encode("utf-8", "ignore")).hexdigest()[:8], 16) % len(COVER_GRADIENTS)
    return COVER_GRADIENTS[idx]


def _launch_fluent_gui() -> int:
    from PyQt5.QtCore import QLineF, QPoint, QRectF, QSize, Qt, QTimer, pyqtSignal
    from PyQt5.QtGui import QColor, QFont, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
    from PyQt5.QtWidgets import (
        QApplication,
        QDialog,
        QFileDialog,
        QFrame,
        QHBoxLayout,
        QLabel,
        QScrollArea,
        QVBoxLayout,
        QWidget,
    )
    from qfluentwidgets import (
        BodyLabel,
        CaptionLabel,
        CardWidget,
        ElevatedCardWidget,
        FlowLayout,
        FluentIcon as FIF,
        FluentWindow,
        InfoBar,
        InfoBarPosition,
        LineEdit,
        NavigationItemPosition,
        PlainTextEdit,
        PrimaryPushButton,
        ProgressBar,
        PushButton,
        SearchLineEdit,
        StrongBodyLabel,
        SubtitleLabel,
        SwitchButton,
        Theme,
        TitleLabel,
        TransparentToolButton,
        setTheme,
        setThemeColor,
    )

    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("nx2ohos.porter.studio.2")
        except Exception:
            pass

    def make_brand_pixmap(size: int = 48) -> QPixmap:
        pm = QPixmap(size * 2, size * 2)
        pm.setDevicePixelRatio(2.0)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        s = float(size)
        cx, cy = s / 2.0, s / 2.0
        r = s * 0.44
        pts = [
            QPoint(int(round(cx + r * math.cos(math.radians(a)))), int(round(cy + r * math.sin(math.radians(a)))))
            for a in (-90, -30, 30, 90, 150, 210)
        ]
        hex_path = QPainterPath()
        hex_path.moveTo(pts[0])
        for pt in pts[1:]:
            hex_path.lineTo(pt)
        hex_path.closeSubpath()

        bg = QLinearGradient(0, 0, s, s)
        bg.setColorAt(0.0, QColor("#10223E"))
        bg.setColorAt(0.55, QColor("#0B1326"))
        bg.setColorAt(1.0, QColor("#21122E"))
        p.setBrush(bg)

        rim = QLinearGradient(0, 0, s, s)
        rim.setColorAt(0.0, QColor("#38BDF8"))
        rim.setColorAt(0.5, QColor("#818CF8"))
        rim.setColorAt(1.0, QColor("#FB7185"))
        p.setPen(QPen(rim, max(1.6, s * 0.055), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(hex_path)

        stroke = max(1.8, s * 0.068)
        m = s * 0.29
        p.setPen(QPen(QColor("#38BDF8"), stroke, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawLine(QLineF(cx - m * 0.72, cy - m * 0.55, cx - m * 0.12, cy))
        p.drawLine(QLineF(cx - m * 0.12, cy, cx - m * 0.72, cy + m * 0.55))
        p.setPen(QPen(QColor("#FB7185"), stroke, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawLine(QLineF(cx + m * 0.72, cy - m * 0.55, cx + m * 0.12, cy))
        p.drawLine(QLineF(cx + m * 0.12, cy, cx + m * 0.72, cy + m * 0.55))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#F8FAFC"))
        dot = max(2.2, s * 0.08)
        p.drawEllipse(QRectF(cx - dot / 2, cy - dot / 2, dot, dot))
        p.end()
        return pm

    def make_app_icon() -> QIcon:
        ic = QIcon()
        for sz in (16, 24, 32, 48, 64, 128, 256):
            ic.addPixmap(make_brand_pixmap(sz))
        return ic

    class GameCoverBanner(QWidget):
        """Game cover art (real icon.jpg from .nxpk when present, else vibrant gradient monogram) with Switch 1/2 pill."""

        def __init__(self, title: str, console: str, pinned: bool, icon_bytes: bytes = b"", parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self._title = title
            self._console = console
            self._pinned = pinned
            self._c1, self._c2 = _cover_colors(title)
            self._pixmap = QPixmap()
            if icon_bytes:
                self._pixmap.loadFromData(icon_bytes)
            self.setFixedHeight(104)

        def paintEvent(self, _ev: Any) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            r = QRectF(0, 0, self.width(), self.height())
            path = QPainterPath()
            path.addRoundedRect(r, 10, 10)
            p.setClipPath(path)

            if not self._pixmap.isNull():
                scaled = self._pixmap.scaled(
                    self.width(),
                    self.height(),
                    Qt.KeepAspectRatioByExpanding,
                    Qt.SmoothTransformation,
                )
                sx = max(0, (scaled.width() - self.width()) // 2)
                sy = max(0, (scaled.height() - self.height()) // 2)
                p.drawPixmap(0, 0, scaled, sx, sy, self.width(), self.height())
                # Subtle top/bottom vignette so badges remain crisp on bright artwork
                vignette = QLinearGradient(0, 0, 0, self.height())
                vignette.setColorAt(0.0, QColor(8, 12, 24, 72))
                vignette.setColorAt(0.45, QColor(8, 12, 24, 0))
                vignette.setColorAt(1.0, QColor(8, 12, 24, 96))
                p.fillRect(r, vignette)
                p.setPen(Qt.NoPen)
            else:
                grad = QLinearGradient(0, 0, self.width(), self.height())
                grad.setColorAt(0.0, QColor(self._c1))
                grad.setColorAt(1.0, QColor(self._c2))
                p.fillRect(r, grad)

                # Soft decorative glow orb
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 26))
                p.drawEllipse(QRectF(self.width() - 78, -24, 108, 108))

                # Oversized subtle initial monogram
                initial = (self._title.strip()[:1] or "G").upper()
                p.setFont(QFont("Microsoft YaHei UI", 36, QFont.Bold))
                p.setPen(QColor(255, 255, 255, 58))
                p.drawText(QRectF(14, 6, 90, 90), Qt.AlignLeft | Qt.AlignVCenter, initial)

            # Platform badge
            if self._console:
                badge_bg = QColor(244, 63, 94, 195) if self._console == "Switch 2" else QColor(14, 165, 233, 195)
                b_rect = QRectF(self.width() - 76, 10, 66, 22)
                p.setBrush(badge_bg)
                p.drawRoundedRect(b_rect, 11, 11)
                p.setFont(QFont("Microsoft YaHei UI", 8, QFont.Bold))
                p.setPen(QColor("#FFFFFF"))
                p.drawText(b_rect, Qt.AlignCenter, self._console)

            # Pinned highlight ribbon
            if self._pinned:
                p_rect = QRectF(10, 10, 74, 22)
                p.setBrush(QColor(16, 185, 129, 220))
                p.drawRoundedRect(p_rect, 11, 11)
                p.setFont(QFont("Microsoft YaHei UI", 8, QFont.Bold))
                p.setPen(QColor("#04130D"))
                p.drawText(p_rect, Qt.AlignCenter, "当前只传此款")
            p.end()

    class DropCard(CardWidget):
        """Clean drag-and-drop surface for `.nxpk` files or Switch game folders."""

        dropped = pyqtSignal(list)
        clicked = pyqtSignal()

        def __init__(self, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self.setAcceptDrops(True)
            self.setCursor(Qt.PointingHandCursor)

        def dragEnterEvent(self, ev: Any) -> None:
            if ev.mimeData().hasUrls():
                ev.acceptProposedAction()

        def dropEvent(self, ev: Any) -> None:
            paths = [u.toLocalFile() for u in ev.mimeData().urls() if u.toLocalFile()]
            if paths:
                self.dropped.emit(paths)

        def mousePressEvent(self, ev: Any) -> None:
            if ev.button() == Qt.LeftButton:
                self.clicked.emit()
            super().mousePressEvent(ev)

    saved = config.load()
    porter_cwd = Path(__file__).resolve().parent.parent

    class StudioWindow(FluentWindow):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("nx2ohos Studio")
            self.setWindowIcon(make_app_icon())
            self.resize(1080, 720)
            self.setMinimumSize(900, 600)

            self.library_dir: Path = default_library_dir(saved)
            self.pinned_nxpk: str = ""
            self.keys_path: str = saved.get("keys", "")
            self.server_port: int = DEFAULT_SERVER_PORT
            self.folder_path: str = ""
            self.worker_proc: subprocess.Popen[str] | None = None
            self.server_proc: subprocess.Popen[str] | None = None
            self.pack_started_at: float = 0.0
            self.pack_stage_idx: int = -1
            self.pack_pct: int = 0
            self.last_red_error: str = ""
            self.last_io_bytes: int = 0
            self.last_io_time: float = 0.0
            self.expected_extract_bytes: int = 0
            self.log_q: queue.Queue[str] = queue.Queue()
            self.status_q: queue.Queue[tuple[str, bool]] = queue.Queue()
            self.connected_client: str = ""
            self.all_games: list[dict[str, Any]] = []
            self.update_release: dict[str, Any] | None = None
            self.update_checking: bool = False

            self._build_library_page()
            self._build_import_page()
            self._build_settings_page()

            self.addSubInterface(self.library_page, FIF.GAME, "我的游戏库")
            self.addSubInterface(self.import_page, FIF.ADD_TO, "添加游戏")
            self.addSubInterface(self.settings_page, FIF.SETTING, "设置", NavigationItemPosition.BOTTOM)

            self.timer = QTimer(self)
            self.timer.timeout.connect(self._drain_queues)
            self.timer.start(80)

            self.io_timer = QTimer(self)
            self.io_timer.timeout.connect(self._tick_pack_progress)
            self.io_timer.start(1000)

            QTimer.singleShot(200, self._refresh_library)
            QTimer.singleShot(360, lambda: self._start_server(silent=True))
            QTimer.singleShot(540, self._maybe_show_onboarding)
            QTimer.singleShot(1200, lambda: self._check_updates_async(force=False))

        # ── Page 1: 我的游戏库 (Player-first Game Cover Grid) ──
        def _build_library_page(self) -> None:
            self.library_page = QWidget()
            self.library_page.setObjectName("library_page")
            v = QVBoxLayout(self.library_page)
            v.setContentsMargins(28, 24, 28, 20)
            v.setSpacing(16)

            # Header row
            hdr = QHBoxLayout()
            hdr.setSpacing(12)
            left = QVBoxLayout()
            left.setSpacing(2)
            left.addWidget(TitleLabel("我的游戏库"))
            self.lib_subtitle = CaptionLabel("手机与电脑连同一 Wi-Fi，打开 App「下载库」即可直接下载以下游戏")
            self.lib_subtitle.setTextColor(QColor("#94A3B8"), QColor("#94A3B8"))
            left.addWidget(self.lib_subtitle)
            hdr.addLayout(left, 1)

            self.phone_pill = QLabel("●  等待手机连接")
            self.phone_pill.setStyleSheet(
                "background:rgba(56,189,248,0.14);color:#7DD3FC;border:1px solid rgba(56,189,248,0.38);"
                "border-radius:14px;padding:6px 14px;font-size:12px;font-weight:600;"
            )
            hdr.addWidget(self.phone_pill)
            v.addLayout(hdr)

            # Non-blocking In-App Update Banner (hidden until a newer GitHub release is found)
            self.update_banner = CardWidget()
            self.update_banner.setStyleSheet(
                "CardWidget { background: rgba(56,189,248,0.12); border: 1px solid rgba(56,189,248,0.38); border-radius: 10px; }"
            )
            ubl = QHBoxLayout(self.update_banner)
            ubl.setContentsMargins(16, 10, 14, 10)
            ubl.setSpacing(10)
            self.update_banner_lbl = BodyLabel("发现新版本")
            self.update_banner_lbl.setStyleSheet("color: #E0F2FE; font-weight: 600;")
            ubl.addWidget(self.update_banner_lbl, 1)
            b_upd_open = PrimaryPushButton(FIF.DOWNLOAD, "查看并下载")
            b_upd_open.clicked.connect(self._show_update_dialog)
            b_upd_hide = PushButton("忽略")
            b_upd_hide.clicked.connect(self._dismiss_update_banner)
            ubl.addWidget(b_upd_open)
            ubl.addWidget(b_upd_hide)
            self.update_banner.hide()
            v.addWidget(self.update_banner)

            # Action & search toolbar
            bar = QHBoxLayout()
            bar.setSpacing(10)
            self.search_box = SearchLineEdit()
            self.search_box.setPlaceholderText("搜索库里的游戏…")
            self.search_box.setFixedWidth(260)
            self.search_box.textChanged.connect(self._render_game_cards)

            btn_add_nxpk = PrimaryPushButton(FIF.ADD, "添加游戏包")
            btn_add_nxpk.clicked.connect(self._add_nxpk_dialog)

            btn_pin = PushButton(FIF.PIN, "指定单个游戏")
            btn_pin.clicked.connect(self._pin_single_nxpk_dialog)

            self.btn_unpin = PushButton(FIF.CANCEL, "恢复全部游戏")
            self.btn_unpin.clicked.connect(self._clear_pinned)
            self.btn_unpin.hide()

            btn_dir = PushButton(FIF.FOLDER, "切换目录")
            btn_dir.clicked.connect(self._pick_library_dir)

            btn_guide = TransparentToolButton(FIF.HELP)
            btn_guide.setToolTip("查看 3 步新手引导")
            btn_guide.clicked.connect(self._show_onboarding_wizard)

            bar.addWidget(self.search_box)
            bar.addStretch()
            bar.addWidget(self.btn_unpin)
            bar.addWidget(btn_dir)
            bar.addWidget(btn_pin)
            bar.addWidget(btn_add_nxpk)
            bar.addWidget(btn_guide)
            v.addLayout(bar)

            # Scrollable Game Cover Grid (also accepts .nxpk drag-and-drop!)
            self.lib_scroll = QScrollArea()
            self.lib_scroll.setWidgetResizable(True)
            self.lib_scroll.setFrameShape(QFrame.NoFrame)
            self.lib_scroll.setStyleSheet("background:transparent;")
            self.lib_scroll.setAcceptDrops(True)
            self.lib_scroll.dragEnterEvent = lambda ev: ev.acceptProposedAction() if ev.mimeData().hasUrls() else None  # type: ignore[method-assign]
            self.lib_scroll.dropEvent = self._on_library_drop  # type: ignore[method-assign]

            self.grid_container = QWidget()
            self.grid_container.setStyleSheet("background:transparent;")
            self.grid_layout = FlowLayout(self.grid_container, needAni=False)
            self.grid_layout.setContentsMargins(0, 4, 0, 12)
            self.grid_layout.setHorizontalSpacing(16)
            self.grid_layout.setVerticalSpacing(16)
            self.lib_scroll.setWidget(self.grid_container)
            v.addWidget(self.lib_scroll, 1)

        # ── Page 2: 添加游戏 (Zero-jargon game conversion & import) ──
        def _build_import_page(self) -> None:
            self.import_page = QWidget()
            self.import_page.setObjectName("import_page")
            v = QVBoxLayout(self.import_page)
            v.setContentsMargins(28, 24, 28, 20)
            v.setSpacing(18)

            v.addWidget(TitleLabel("添加新游戏到库"))
            sub = CaptionLabel("已有 .nxpk 游戏包可直接拖入秒加；也可以拖入你的 Switch 游戏文件夹，一键转换加入游戏库")
            sub.setTextColor(QColor("#94A3B8"), QColor("#94A3B8"))
            v.addWidget(sub)

            # Hero Drag-and-Drop Card
            self.drop_card = DropCard()
            self.drop_card.setMinimumHeight(180)
            self.drop_card.clicked.connect(self._pick_game_folder)
            self.drop_card.dropped.connect(self._on_import_drop)
            dl = QVBoxLayout(self.drop_card)
            dl.setContentsMargins(28, 26, 28, 26)
            dl.setSpacing(8)
            dl.setAlignment(Qt.AlignCenter)

            self.drop_title = SubtitleLabel("拖入游戏文件夹，或点击这里选择")
            self.drop_title.setAlignment(Qt.AlignCenter)
            self.drop_meta = BodyLabel("支持包含游戏本体、更新补丁与 DLC 的文件夹（或直接拖入 .nxpk 文件）")
            self.drop_meta.setAlignment(Qt.AlignCenter)
            self.drop_meta.setTextColor(QColor("#94A3B8"), QColor("#94A3B8"))

            btn_row = QHBoxLayout()
            btn_row.setSpacing(12)
            btn_row.setAlignment(Qt.AlignCenter)
            b_pick_file = PrimaryPushButton(FIF.DOCUMENT, "选择游戏文件 (NSP/XCI)")
            b_pick_file.clicked.connect(self._pick_game_file)
            b_pick_dir = PushButton(FIF.FOLDER, "选择游戏文件夹")
            b_pick_dir.clicked.connect(self._pick_game_folder)
            b_pick_nxpk = PushButton(FIF.ADD, "直接添加 .nxpk")
            b_pick_nxpk.clicked.connect(self._add_nxpk_dialog)
            btn_row.addWidget(b_pick_file)
            btn_row.addWidget(b_pick_dir)
            btn_row.addWidget(b_pick_nxpk)

            dl.addWidget(self.drop_title)
            dl.addWidget(self.drop_meta)
            dl.addSpacing(6)
            dl.addLayout(btn_row)
            v.addWidget(self.drop_card)

            # Inline prod.keys reminder strip (auto-hides once prod.keys is configured)
            self.keys_hint_card = CardWidget()
            khl = QHBoxLayout(self.keys_hint_card)
            khl.setContentsMargins(18, 12, 18, 12)
            khl.setSpacing(12)
            self.keys_hint_lbl = BodyLabel("打包原始 Switch 游戏需要你的 prod.keys 密钥文件（设置一次后永久记住）")
            b_inline_keys = PushButton(FIF.VPN, "选择 prod.keys")
            b_inline_keys.clicked.connect(self._pick_keys)
            khl.addWidget(self.keys_hint_lbl, 1)
            khl.addWidget(b_inline_keys)
            self.keys_hint_card.setVisible(not bool(self.keys_path and Path(self.keys_path).is_file()))
            v.addWidget(self.keys_hint_card)

            # Simple player-friendly options card (with plain-Chinese descriptions)
            opt_card = CardWidget()
            ol = QVBoxLayout(opt_card)
            ol.setContentsMargins(22, 16, 22, 16)
            ol.setSpacing(14)

            row_fps = QHBoxLayout()
            fps_txt = QVBoxLayout()
            fps_txt.setSpacing(2)
            fps_txt.addWidget(StrongBodyLabel("解锁 60 帧（可选）"))
            fps_sub = CaptionLabel("尝试解除原版 30 帧上限，让画面更流畅；部分游戏可能变快或更耗电，不确定保持关闭即可")
            fps_sub.setTextColor(QColor("#94A3B8"), QColor("#94A3B8"))
            fps_txt.addWidget(fps_sub)
            self.sw_fps60 = SwitchButton()
            self.sw_fps60.setOffText("关闭")
            self.sw_fps60.setOnText("开启")
            row_fps.addLayout(fps_txt, 1)
            row_fps.addWidget(self.sw_fps60)
            ol.addLayout(row_fps)

            row_exp = QHBoxLayout()
            exp_txt = QVBoxLayout()
            exp_txt.setSpacing(2)
            exp_txt.addWidget(StrongBodyLabel("自动兼容新版本 / 未测试游戏（推荐）"))
            exp_sub = CaptionLabel("允许打包尚未在鸿蒙真机实测过的游戏或新版更新补丁（例如 1.9.0），保持开启更省心")
            exp_sub.setTextColor(QColor("#94A3B8"), QColor("#94A3B8"))
            exp_txt.addWidget(exp_sub)
            self.sw_exp = SwitchButton()
            self.sw_exp.setChecked(True)
            self.sw_exp.setOffText("关闭")
            self.sw_exp.setOnText("开启")
            row_exp.addLayout(exp_txt, 1)
            row_exp.addWidget(self.sw_exp)
            ol.addLayout(row_exp)

            row_cta = QHBoxLayout()
            row_cta.setSpacing(10)
            row_cta.addStretch()
            self.btn_stop_pack = PushButton(FIF.PAUSE, "停止")
            self.btn_stop_pack.setFixedHeight(40)
            self.btn_stop_pack.setEnabled(False)
            self.btn_stop_pack.clicked.connect(self._stop_worker)
            self.btn_start_pack = PrimaryPushButton(FIF.PLAY, "开始制作并加入游戏库")
            self.btn_start_pack.setFixedHeight(40)
            self.btn_start_pack.clicked.connect(self._run_port)
            row_cta.addWidget(self.btn_stop_pack)
            row_cta.addWidget(self.btn_start_pack)
            ol.addLayout(row_cta)
            v.addWidget(opt_card)

            # Rich live progress dashboard (percentage + elapsed time + 4-step pills + live I/O speed)
            prog_card = CardWidget()
            pl = QVBoxLayout(prog_card)
            pl.setContentsMargins(22, 16, 22, 18)
            pl.setSpacing(10)

            top_prog = QHBoxLayout()
            self.pack_stage_lbl = StrongBodyLabel("准备就绪")
            self.pack_pct_lbl = StrongBodyLabel("")
            self.pack_pct_lbl.setStyleSheet("color:#38BDF8;font-size:15px;")
            self.pack_elapsed_lbl = CaptionLabel("")
            self.pack_elapsed_lbl.setTextColor(QColor("#94A3B8"), QColor("#94A3B8"))
            top_prog.addWidget(self.pack_stage_lbl, 1)
            top_prog.addWidget(self.pack_elapsed_lbl)
            top_prog.addSpacing(12)
            top_prog.addWidget(self.pack_pct_lbl)
            pl.addLayout(top_prog)

            self.pack_bar = ProgressBar()
            self.pack_bar.setRange(0, 100)
            self.pack_bar.setValue(0)
            pl.addWidget(self.pack_bar)

            # 4-step status pills
            step_row = QHBoxLayout()
            step_row.setSpacing(8)
            self.step_pills: list[QLabel] = []
            for label in ("1. 解包游戏", "2. 优化程序", "3. 处理画面", "4. 打包入库"):
                pill = QLabel(label)
                pill.setAlignment(Qt.AlignCenter)
                pill.setStyleSheet(
                    "background:rgba(255,255,255,0.04);color:#64748B;border:1px solid rgba(255,255,255,0.08);"
                    "border-radius:10px;padding:4px 10px;font-size:11px;font-weight:600;"
                )
                step_row.addWidget(pill, 1)
                self.step_pills.append(pill)
            pl.addLayout(step_row)

            self.pack_hint_lbl = CaptionLabel("选择游戏后点击「开始制作并加入游戏库」，过程中会实时显示百分比、写入量与速度")
            self.pack_hint_lbl.setTextColor(QColor("#94A3B8"), QColor("#94A3B8"))
            pl.addWidget(self.pack_hint_lbl)
            v.addWidget(prog_card)
            v.addStretch()

        # ── Page 3: 设置 (Technical knobs tucked away cleanly) ──
        def _build_settings_page(self) -> None:
            self.settings_page = QWidget()
            self.settings_page.setObjectName("settings_page")
            v = QVBoxLayout(self.settings_page)
            v.setContentsMargins(28, 24, 28, 20)
            v.setSpacing(14)

            v.addWidget(TitleLabel("设置"))

            # Keys card
            c_keys = CardWidget()
            kl = QHBoxLayout(c_keys)
            kl.setContentsMargins(18, 14, 18, 14)
            kl.setSpacing(12)
            kt = QVBoxLayout()
            kt.addWidget(StrongBodyLabel("游戏密钥文件 (prod.keys)"))
            kt.addWidget(CaptionLabel("从原始 Switch 游戏文件夹制作 .nxpk 时需要；直接添加已有 .nxpk 无需配置"))
            self.keys_edit = LineEdit()
            self.keys_edit.setText(self.keys_path)
            self.keys_edit.setPlaceholderText("尚未选择 prod.keys")
            self.keys_edit.setFixedWidth(260)
            b_keys = PushButton("选择文件")
            b_keys.clicked.connect(self._pick_keys)
            kl.addLayout(kt, 1)
            kl.addWidget(self.keys_edit)
            kl.addWidget(b_keys)
            v.addWidget(c_keys)

            # Library folder card
            c_dir = CardWidget()
            dl = QHBoxLayout(c_dir)
            dl.setContentsMargins(18, 14, 18, 14)
            dl.setSpacing(12)
            dt = QVBoxLayout()
            dt.addWidget(StrongBodyLabel("游戏库存储位置"))
            self.settings_dir_lbl = CaptionLabel(str(self.library_dir))
            dt.addWidget(self.settings_dir_lbl)
            b_dir = PushButton("更改位置")
            b_dir.clicked.connect(self._pick_library_dir)
            dl.addLayout(dt, 1)
            dl.addWidget(b_dir)
            v.addWidget(c_dir)

            # Wireless server toggle card
            c_srv = CardWidget()
            sl = QHBoxLayout(c_srv)
            sl.setContentsMargins(18, 14, 18, 14)
            sl.setSpacing(12)
            st = QVBoxLayout()
            st.addWidget(StrongBodyLabel("无线传输服务"))
            self.srv_status_lbl = CaptionLabel("自动开启中 · 手机同 Wi-Fi 自动发现")
            st.addWidget(self.srv_status_lbl)
            self.sw_server = SwitchButton()
            self.sw_server.setChecked(True)
            self.sw_server.setOnText("已开启")
            self.sw_server.setOffText("已关闭")
            self.sw_server.checkedChanged.connect(self._on_server_switch)
            sl.addLayout(st, 1)
            sl.addWidget(self.sw_server)
            v.addWidget(c_srv)

            # Help & Logs row
            c_help = CardWidget()
            hl = QHBoxLayout(c_help)
            hl.setContentsMargins(18, 14, 18, 14)
            hl.setSpacing(10)
            hl.addWidget(StrongBodyLabel("帮助与诊断"))
            hl.addStretch()
            b_wiz = PushButton(FIF.HELP, "重看新手引导")
            b_wiz.clicked.connect(self._show_onboarding_wizard)
            b_doc = PushButton(FIF.BOOK_SHELF, "在线使用文档")
            b_doc.clicked.connect(self._open_guide_doc)
            self.b_toggle_log = PushButton(FIF.COMMAND_PROMPT, "展开运行日志")
            self.b_toggle_log.clicked.connect(self._toggle_log_box)
            hl.addWidget(b_wiz)
            hl.addWidget(b_doc)
            hl.addWidget(self.b_toggle_log)
            v.addWidget(c_help)

            # About & In-App Update row
            c_upd = CardWidget()
            ul = QHBoxLayout(c_upd)
            ul.setContentsMargins(18, 14, 18, 14)
            ul.setSpacing(10)
            uv = QVBoxLayout()
            uv.setSpacing(2)
            uv.addWidget(StrongBodyLabel(f"关于与更新 · nx2ohos Studio v{PORTER_VERSION}"))
            self.update_status_lbl = CaptionLabel("支持自动检查 GitHub Releases 最新版本")
            self.update_status_lbl.setTextColor(QColor("#94A3B8"), QColor("#94A3B8"))
            uv.addWidget(self.update_status_lbl)
            ul.addLayout(uv, 1)
            self.b_check_update = PushButton(FIF.SYNC, "检查更新")
            self.b_check_update.clicked.connect(lambda: self._check_updates_async(force=True))
            ul.addWidget(self.b_check_update)
            v.addWidget(c_upd)

            self.log_box = PlainTextEdit()
            self.log_box.setReadOnly(True)
            self.log_box.setPlaceholderText("仅排查问题时查看…")
            self.log_box.hide()
            v.addWidget(self.log_box, 1)
            v.addStretch()

        # ── Library Management ──
        def _refresh_library(self) -> None:
            self.all_games = scan_nxpk_library(self.library_dir)
            if self.pinned_nxpk and all(g["path"] != self.pinned_nxpk for g in self.all_games) and Path(self.pinned_nxpk).is_file():
                p = Path(self.pinned_nxpk)
                self.all_games.insert(
                    0,
                    {
                        "path": str(p),
                        "file": p.name,
                        "name": _read_nxpk_display_name(p) or p.stem,
                        "title": "",
                        "console": "",
                        "bytes": p.stat().st_size,
                    },
                )
            self.settings_dir_lbl.setText(str(self.library_dir))
            self.btn_unpin.setVisible(bool(self.pinned_nxpk))
            count = len(self.all_games)
            if self.pinned_nxpk:
                self.lib_subtitle.setText(f"当前仅向手机推送：{Path(self.pinned_nxpk).stem}（点「恢复全部游戏」可共享整个库）")
            else:
                self.lib_subtitle.setText(f"库内共 {count} 款游戏 · 手机连同一 Wi-Fi 打开 App「下载库」即可直接下载")
            self._render_game_cards()

        def _render_game_cards(self) -> None:
            self.grid_layout.takeAllWidgets()
            for child in self.grid_container.findChildren(QWidget, options=Qt.FindDirectChildrenOnly):
                child.deleteLater()

            q = self.search_box.text().strip().lower()
            shown = [g for g in self.all_games if not q or q in g["name"].lower() or q in g["title"].lower()]

            if not shown:
                empty = CardWidget()
                empty.setFixedSize(560, 210)
                el = QVBoxLayout(empty)
                el.setContentsMargins(28, 26, 28, 26)
                el.setSpacing(10)
                el.setAlignment(Qt.AlignCenter)
                t = SubtitleLabel("游戏库还是空的" if not q else "没有找到匹配的游戏")
                t.setAlignment(Qt.AlignCenter)
                d = BodyLabel("把 .nxpk 游戏包直接拖到这里，或者点下方按钮添加你的第一款游戏")
                d.setAlignment(Qt.AlignCenter)
                d.setTextColor(QColor("#94A3B8"), QColor("#94A3B8"))
                row = QHBoxLayout()
                row.setAlignment(Qt.AlignCenter)
                row.setSpacing(12)
                b1 = PrimaryPushButton(FIF.ADD, "添加 .nxpk 游戏")
                b1.clicked.connect(self._add_nxpk_dialog)
                b2 = PushButton(FIF.FOLDER_ADD, "从游戏文件夹制作")
                b2.clicked.connect(lambda: self.switchTo(self.import_page))
                row.addWidget(b1)
                row.addWidget(b2)
                el.addWidget(t)
                el.addWidget(d)
                el.addSpacing(4)
                el.addLayout(row)
                self.grid_layout.addWidget(empty)
                return

            for g in shown:
                is_pinned = self.pinned_nxpk == g["path"]
                card = ElevatedCardWidget()
                card.setFixedSize(226, 218)
                cl = QVBoxLayout(card)
                cl.setContentsMargins(10, 10, 10, 12)
                cl.setSpacing(8)

                cover = GameCoverBanner(g["name"], g["console"], is_pinned, g.get("icon_bytes", b""))
                cl.addWidget(cover)

                title = StrongBodyLabel(g["name"])
                title.setToolTip(g["name"])
                title.setWordWrap(False)
                cl.addWidget(title)

                meta = CaptionLabel(_human_size(g["bytes"]))
                meta.setTextColor(QColor("#94A3B8"), QColor("#94A3B8"))
                cl.addWidget(meta)

                act = QHBoxLayout()
                act.setSpacing(6)
                b_pin = PrimaryPushButton("取消指定") if is_pinned else PushButton("只传这款")
                b_pin.setFixedHeight(30)
                b_pin.clicked.connect(lambda _c, path=g["path"]: self._toggle_pin(path))
                act.addWidget(b_pin, 1)

                if str(Path(g["path"]).parent) == str(self.library_dir):
                    b_rm = TransparentToolButton(FIF.DELETE)
                    b_rm.setToolTip("从游戏库移除")
                    b_rm.clicked.connect(lambda _c, path=g["path"]: self._remove_game(path))
                    act.addWidget(b_rm)
                cl.addLayout(act)
                self.grid_layout.addWidget(card)

        def _toast(self, title: str, content: str = "", kind: str = "info") -> None:
            fn = {
                "ok": InfoBar.success,
                "warn": InfoBar.warning,
                "error": InfoBar.error,
            }.get(kind, InfoBar.info)
            fn(title=title, content=content, position=InfoBarPosition.TOP_RIGHT, duration=2800, parent=self)

        def _on_library_drop(self, ev: Any) -> None:
            paths = [u.toLocalFile() for u in ev.mimeData().urls() if u.toLocalFile()]
            nxpks = [p for p in paths if p.lower().endswith(".nxpk")]
            if nxpks:
                added = add_nxpk_files(nxpks, self.library_dir)
                self.pinned_nxpk = ""
                self._refresh_library()
                self._restart_server()
                self._toast("已加入游戏库", f"新增 {len(added)} 款游戏，手机端刷新即可下载", "ok")
            elif paths:
                p = Path(paths[0])
                target = str(p if p.is_dir() else p.parent)
                self._set_game_folder(target)
                self.switchTo(self.import_page)
                self._toast("已识别游戏目录", "点击「开始制作并加入游戏库」即可开始打包", "info")

        def _on_import_drop(self, paths: list[str]) -> None:
            nxpks = [p for p in paths if p.lower().endswith(".nxpk")]
            if nxpks:
                added = add_nxpk_files(nxpks, self.library_dir)
                self.pinned_nxpk = ""
                self._refresh_library()
                self._restart_server()
                self._toast("已直接加入游戏库", f"新增 {len(added)} 款游戏", "ok")
                self.switchTo(self.library_page)
                return
            first = Path(paths[0])
            self._set_game_folder(str(first if first.is_dir() else first.parent))

        def _add_nxpk_dialog(self) -> None:
            files, _ = QFileDialog.getOpenFileNames(self, "添加游戏包 (.nxpk)", "", "游戏包 (*.nxpk)")
            if not files:
                return
            added = add_nxpk_files(files, self.library_dir)
            self.pinned_nxpk = ""
            self._refresh_library()
            self._restart_server()
            self._toast("已加入游戏库", f"新增 {len(added)} 款游戏，手机端打开「下载库」即可下载", "ok")

        def _pin_single_nxpk_dialog(self) -> None:
            chosen, _ = QFileDialog.getOpenFileName(self, "指定单个游戏 (.nxpk)", "", "游戏包 (*.nxpk)")
            if chosen:
                self._toggle_pin(chosen)

        def _toggle_pin(self, path: str) -> None:
            self.pinned_nxpk = "" if self.pinned_nxpk == path else path
            self._refresh_library()
            self._restart_server()
            if self.pinned_nxpk:
                self._toast("已指定单款游戏", Path(self.pinned_nxpk).stem, "ok")
            else:
                self._toast("已恢复共享全部游戏", "", "info")

        def _clear_pinned(self) -> None:
            self.pinned_nxpk = ""
            self._refresh_library()
            self._restart_server()
            self._toast("已恢复共享全部游戏", "", "info")

        def _remove_game(self, path: str) -> None:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError as exc:
                self._toast("移除失败", str(exc), "error")
                return
            if self.pinned_nxpk == path:
                self.pinned_nxpk = ""
            self._refresh_library()
            self._restart_server()
            self._toast("已从游戏库移除", Path(path).stem, "info")

        def _pick_library_dir(self) -> None:
            chosen = QFileDialog.getExistingDirectory(self, "选择游戏库目录", str(self.library_dir))
            if not chosen:
                return
            self.library_dir = Path(chosen)
            self.pinned_nxpk = ""
            self._save_prefs()
            self._refresh_library()
            self._restart_server()
            self._toast("已切换游戏库目录", chosen, "ok")

        def _pick_keys(self) -> None:
            chosen, _ = QFileDialog.getOpenFileName(self, "选择 prod.keys", "", "密钥 (*.keys);;所有文件 (*.*)")
            if chosen:
                self.keys_path = chosen
                self.keys_edit.setText(chosen)
                self.keys_hint_card.hide()
                self._save_prefs()
                self._toast("已保存密钥路径", Path(chosen).name, "ok")

        def _save_prefs(self) -> None:
            try:
                cfg = config.load()
                cfg["keys"] = self.keys_edit.text().strip()
                cfg["out"] = str(self.library_dir)
                config.save(cfg)
            except OSError:
                pass

        # ── Add / Convert Game Flow ──
        def _pick_game_file(self) -> None:
            chosen, _ = QFileDialog.getOpenFileName(
                self, "选择 Switch 游戏文件", "", "Switch 游戏 (*.nsp *.xci *.nsz *.xcz);;所有文件 (*.*)"
            )
            if chosen:
                self._set_game_folder(str(Path(chosen).parent))

        def _pick_game_folder(self) -> None:
            chosen = QFileDialog.getExistingDirectory(self, "选择 Switch 游戏文件夹")
            if chosen:
                self._set_game_folder(chosen)

        def _set_game_folder(self, folder: str) -> None:
            self.folder_path = folder
            self.drop_title.setText(Path(folder).name or folder)
            self.drop_meta.setText("正在识别游戏信息…")

            def scan() -> None:
                info = quick_scan_game_folder(folder, self.keys_edit.text())

                def apply() -> None:
                    if self.folder_path != folder:
                        return
                    tag = f"  [{info['console']}]" if info["console"] else ""
                    self.drop_title.setText(f"{info['name']}{tag}")
                    self.drop_meta.setText(info["hint"])

                QTimer.singleShot(0, apply)

            threading.Thread(target=scan, daemon=True).start()

        def _run_port(self) -> None:
            if not self.folder_path:
                self._toast("请先选择游戏文件夹", "拖入包含游戏文件的文件夹，或点击卡片选择", "warn")
                return
            if self.worker_proc is not None and self.worker_proc.poll() is None:
                self._toast("正在制作中", "请等待当前游戏制作完成", "warn")
                return
            keys = self.keys_edit.text().strip()
            if not keys:
                self._toast("需要先选择 prod.keys", "请在左下角「设置」中选择密钥文件", "warn")
                self.switchTo(self.settings_page)
                return
            self._save_prefs()
            self.pack_started_at = time.monotonic()
            self.pack_stage_idx = 0
            self.pack_pct = 2
            self.last_red_error = ""
            self.last_io_bytes = 0
            self.last_io_time = time.monotonic()
            try:
                self.expected_extract_bytes = sum(
                    p.stat().st_size for p in Path(self.folder_path).iterdir()
                    if p.is_file() and p.suffix.lower() in (".nsp", ".xci", ".nsz", ".xcz")
                )
            except OSError:
                self.expected_extract_bytes = 0
            self._update_step_pills(0)
            cmd = build_port_cmd(
                folder=self.folder_path,
                keys=keys,
                out=str(self.library_dir),
                fps60=self.sw_fps60.isChecked(),
                experimental=self.sw_exp.isChecked(),
                platform="hap",
                nxpk_only=True,
            )
            self.status_q.put(("正在准备游戏文件…", True))
            self.log_q.put(f"\n=== 制作游戏 ===\n$ {' '.join(cmd)}\n")

            def work() -> None:
                try:
                    proc = subprocess.Popen(
                        cmd,
                        cwd=str(porter_cwd),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=subprocess_env(),
                    )
                    self.worker_proc = proc
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        self.log_q.put(line)
                    rc = proc.wait()
                    self.status_q.put(("制作完成，已自动加入游戏库！" if rc == 0 else "制作未完成，可在「设置 → 运行日志」查看详情", False))
                except Exception as exc:
                    self.log_q.put(f"[RED] {exc}\n")
                    self.status_q.put(("启动失败", False))
                finally:
                    self.worker_proc = None

            threading.Thread(target=work, daemon=True).start()

        def _stop_worker(self) -> None:
            if self.worker_proc is not None and self.worker_proc.poll() is None:
                self.worker_proc.terminate()
                self.status_q.put(("已停止制作", False))

        # ── Background Wireless Distribution Server ──
        def _on_server_switch(self, on: bool) -> None:
            if on:
                self._start_server(silent=False)
            else:
                self._stop_server(silent=False)

        def _stop_server(self, silent: bool = False) -> None:
            if self.server_proc is not None and self.server_proc.poll() is None:
                self.server_proc.terminate()
                try:
                    self.server_proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.server_proc.kill()
            self.server_proc = None
            self.phone_pill.setText("●  无线传输已暂停")
            self.phone_pill.setStyleSheet(
                "background:rgba(148,163,184,0.12);color:#94A3B8;border:1px solid rgba(148,163,184,0.28);"
                "border-radius:14px;padding:6px 14px;font-size:12px;font-weight:600;"
            )
            self.srv_status_lbl.setText("已暂停")
            if not silent:
                self._toast("已暂停无线传输", "", "info")

        def _start_server(self, silent: bool = False) -> None:
            if self.server_proc is not None and self.server_proc.poll() is None:
                return
            self.library_dir.mkdir(parents=True, exist_ok=True)
            cmd = build_server_cmd(
                games_dir=str(self.library_dir),
                port=self.server_port,
                bind="0.0.0.0",
                single_nxpk=self.pinned_nxpk,
            )
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(NXNATIVE),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=subprocess_env(),
                )
            except Exception as exc:
                self.log_q.put(f"[RED] 无线服务启动失败: {exc}\n")
                return
            self.server_proc = proc
            self.phone_pill.setText("●  等待手机连接")
            self.phone_pill.setStyleSheet(
                "background:rgba(56,189,248,0.14);color:#7DD3FC;border:1px solid rgba(56,189,248,0.38);"
                "border-radius:14px;padding:6px 14px;font-size:12px;font-weight:600;"
            )
            self.srv_status_lbl.setText("运行中 · 手机同 Wi-Fi 打开 App「下载库」自动发现")
            if not silent:
                self._toast("无线传输已开启", "手机端打开「下载库」即可自动发现", "ok")

            def pump() -> None:
                assert proc.stdout is not None
                for line in proc.stdout:
                    self.log_q.put(f"[server] {line}")

            threading.Thread(target=pump, daemon=True).start()

        def _restart_server(self) -> None:
            if self.sw_server.isChecked():
                self._stop_server(silent=True)
                self._start_server(silent=True)

        def _update_step_pills(self, active: int, done_all: bool = False) -> None:
            names = ("1. 解包游戏", "2. 优化程序", "3. 处理画面", "4. 打包入库")
            for i, pill in enumerate(self.step_pills):
                if done_all or i < active:
                    pill.setText(f"✓ {names[i]}")
                    pill.setStyleSheet(
                        "background:rgba(52,211,153,0.14);color:#34D399;border:1px solid rgba(52,211,153,0.40);"
                        "border-radius:10px;padding:4px 10px;font-size:11px;font-weight:700;"
                    )
                elif i == active:
                    pill.setText(f"● {names[i]}")
                    pill.setStyleSheet(
                        "background:rgba(56,189,248,0.18);color:#7DD3FC;border:1px solid rgba(56,189,248,0.55);"
                        "border-radius:10px;padding:4px 10px;font-size:11px;font-weight:700;"
                    )
                else:
                    pill.setText(names[i])
                    pill.setStyleSheet(
                        "background:rgba(255,255,255,0.04);color:#64748B;border:1px solid rgba(255,255,255,0.08);"
                        "border-radius:10px;padding:4px 10px;font-size:11px;font-weight:600;"
                    )

        def _tick_pack_progress(self) -> None:
            if self.worker_proc is None or self.worker_proc.poll() is not None:
                return
            elapsed = int(max(0.0, time.monotonic() - self.pack_started_at))
            mm, ss = divmod(elapsed, 60)
            self.pack_elapsed_lbl.setText(f"已用时 {mm:02d}:{ss:02d}")

            written, label = probe_active_build_bytes(self.folder_path, self.library_dir)
            if written > 0:
                now = time.monotonic()
                dt = max(0.1, now - self.last_io_time)
                speed_mb = max(0.0, (written - self.last_io_bytes) / (1024 * 1024) / dt) if self.last_io_bytes > 0 else 0.0
                self.last_io_bytes = written
                self.last_io_time = now
                spd_txt = f" · {speed_mb:.1f} MB/s" if speed_mb > 0.2 else ""
                self.pack_hint_lbl.setText(f"实时进度：{label} · 已写入 {_human_size(written)}{spd_txt}")
                if self.pack_stage_idx == 0 and self.expected_extract_bytes > 0:
                    frac = min(0.98, written / max(1, self.expected_extract_bytes))
                    pct = max(self.pack_pct, int(2 + frac * 43))
                    self.pack_pct = min(45, pct)
                    self.pack_bar.setValue(self.pack_pct)
                    self.pack_pct_lbl.setText(f"{self.pack_pct}%")

        def _drain_queues(self) -> None:
            stage_texts = (
                "第 1/4 步 · 正在解包并合并游戏文件…",
                "第 2/4 步 · 正在优化游戏程序…",
                "第 3/4 步 · 正在处理画面着色器…",
                "第 4/4 步 · 正在打包并加入游戏库…",
            )
            stage_ranges = ((2, 45), (46, 62), (63, 86), (87, 98))
            while not self.log_q.empty():
                chunk = self.log_q.get_nowait()
                self.log_box.appendPlainText(chunk.rstrip("\n"))
                for line in chunk.splitlines():
                    clean = line.strip()
                    if self.worker_proc is not None and clean and not clean.startswith("[server]"):
                        st = detect_pipeline_stage(clean)
                        if st is not None and st >= self.pack_stage_idx:
                            self.pack_stage_idx = st
                            self.pack_stage_lbl.setText(stage_texts[st])
                            self._update_step_pills(st)
                            lo, _hi = stage_ranges[st]
                            if self.pack_pct < lo:
                                self.pack_pct = lo
                        frac = parse_progress_fraction(clean)
                        if frac is not None and 0 <= self.pack_stage_idx < 4:
                            lo, hi = stage_ranges[self.pack_stage_idx]
                            pct = int(lo + frac * (hi - lo))
                            if pct > self.pack_pct:
                                self.pack_pct = pct
                        self.pack_bar.setValue(self.pack_pct)
                        self.pack_pct_lbl.setText(f"{self.pack_pct}%")
                        if "[red]" in clean.lower():
                            self.last_red_error = re.sub(r"^\[RED\]\s*", "", clean, flags=re.IGNORECASE)
                        if not clean.startswith("$ "):
                            self.pack_hint_lbl.setText(clean[:110])
                    if line.startswith("[server]"):
                        m = re.search(r"\[(discover|client)\]\s+(?:client\s+)?(\d+\.\d+\.\d+\.\d+)", line)
                        if m:
                            cip = m.group(2)
                            is_new = cip != self.connected_client
                            self.connected_client = cip
                            self.phone_pill.setText("●  已连接鸿蒙设备")
                            self.phone_pill.setStyleSheet(
                                "background:rgba(52,211,153,0.16);color:#34D399;border:1px solid rgba(52,211,153,0.45);"
                                "border-radius:14px;padding:6px 14px;font-size:12px;font-weight:600;"
                            )
                            if is_new:
                                self._toast("鸿蒙设备已自动连接", "现在可在手机「下载库」直接下载游戏", "ok")
            while not self.status_q.empty():
                msg, busy = self.status_q.get_nowait()
                self.pack_stage_lbl.setText(msg)
                self.btn_start_pack.setEnabled(not busy)
                self.btn_stop_pack.setEnabled(busy)
                if busy:
                    self.pack_bar.setValue(max(2, self.pack_pct))
                    self.pack_pct_lbl.setText(f"{max(2, self.pack_pct)}%")
                else:
                    if "加入游戏库" in msg:
                        self.pack_pct = 100
                        self.pack_bar.setValue(100)
                        self.pack_pct_lbl.setText("100%")
                        self._update_step_pills(3, done_all=True)
                        self.pack_hint_lbl.setText("已完成！手机打开 App「下载库」即可直接下载这款游戏")
                        self._refresh_library()
                        self._restart_server()
                        self._toast("新游戏已入库", "手机端打开「下载库」即可下载", "ok")
                    else:
                        self.pack_pct_lbl.setText("")
                        if self.last_red_error:
                            self.pack_hint_lbl.setText(f"失败原因：{self.last_red_error}")
                            self._toast("制作失败", self.last_red_error, "error")

        def _toggle_log_box(self) -> None:
            vis = not self.log_box.isVisible()
            self.log_box.setVisible(vis)
            self.b_toggle_log.setText("收起运行日志" if vis else "展开运行日志")

        def _open_guide_doc(self) -> None:
            import webbrowser

            webbrowser.open("https://github.com/hashiqi12138/nxohos/blob/main/docs/STUDIO_GUIDE.md")

        # ── First-Launch 3-Step Interactive Onboarding Wizard ──
        def _onboarding_marker(self) -> Path:
            return user_dir() / "studio_onboarding_done"

        def _maybe_show_onboarding(self) -> None:
            if not self._onboarding_marker().exists():
                self._show_onboarding_wizard()

        def _show_onboarding_wizard(self) -> None:
            steps = [
                (
                    "欢迎使用 nx2ohos Studio",
                    "这里是你的鸿蒙游戏库管家：选好游戏放进库里，手机就能无线下载开玩。",
                    [
                        "• 首页「我的游戏库」一目了然展示所有可传给手机的游戏",
                        "• 无线传输服务随软件自动开启，无需手动配置任何网络地址",
                        "• 点击任意游戏卡片的「只传这款」可单独推送给手机",
                    ],
                ),
                (
                    "两种方式把游戏放进库里",
                    "无论你手里是成品包还是原始游戏文件，都很简单：",
                    [
                        "• 已有 .nxpk 游戏包：直接拖进「我的游戏库」或点「+ 添加游戏包」",
                        "• 原始 Switch 游戏文件夹：切到左侧「添加游戏」拖入一键制作入库",
                        "• 密钥与高级设置统一收纳在左下角「设置」，平时无需关心",
                    ],
                ),
                (
                    "拿起手机，自动发现下载",
                    "最后一步，在你的鸿蒙设备上：",
                    [
                        "• 确保手机与电脑连在同一个 Wi-Fi 下",
                        "• 打开鸿蒙端 nx2ohos App → 进入顶部「下载库」",
                        "• 手机会自动发现本机并展示库内游戏，点击即可断点续传下载",
                    ],
                ),
            ]
            dlg = QDialog(self)
            dlg.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
            dlg.setModal(True)
            dlg.setFixedSize(540, 360)
            dlg.setStyleSheet("QDialog{background:#181C24;border:1px solid rgba(255,255,255,0.14);border-radius:14px;}")

            lay = QVBoxLayout(dlg)
            lay.setContentsMargins(28, 22, 28, 22)
            lay.setSpacing(14)

            top = QHBoxLayout()
            badge = QLabel("新手引导 · 第 1 / 3 步")
            badge.setStyleSheet("background:rgba(56,189,248,0.16);color:#7DD3FC;border-radius:10px;padding:4px 10px;font-size:11px;font-weight:700;")
            skip = PushButton("跳过")
            skip.setFixedHeight(28)
            top.addWidget(badge)
            top.addStretch()
            top.addWidget(skip)
            lay.addLayout(top)

            t_lbl = SubtitleLabel("")
            s_lbl = BodyLabel("")
            s_lbl.setWordWrap(True)
            s_lbl.setTextColor(QColor("#94A3B8"), QColor("#94A3B8"))
            lay.addWidget(t_lbl)
            lay.addWidget(s_lbl)

            box = CardWidget()
            bl = QVBoxLayout(box)
            bl.setContentsMargins(16, 14, 16, 14)
            bl.setSpacing(8)
            b_lbls = [BodyLabel("") for _ in range(3)]
            for lb in b_lbls:
                lb.setWordWrap(True)
                bl.addWidget(lb)
            lay.addWidget(box)
            lay.addStretch()

            foot = QHBoxLayout()
            prev_btn = PushButton("上一步")
            next_btn = PrimaryPushButton("下一步")
            foot.addWidget(prev_btn)
            foot.addStretch()
            foot.addWidget(next_btn)
            lay.addLayout(foot)

            st = {"i": 0}

            def finish() -> None:
                try:
                    self._onboarding_marker().write_text("done\n", encoding="utf-8")
                except OSError:
                    pass
                dlg.accept()

            def render() -> None:
                i = st["i"]
                t, s, items = steps[i]
                badge.setText(f"新手引导 · 第 {i + 1} / 3 步")
                t_lbl.setText(t)
                s_lbl.setText(s)
                for k, lb in enumerate(b_lbls):
                    lb.setText(items[k])
                prev_btn.setVisible(i > 0)
                next_btn.setText("下一步" if i < 2 else "开始使用")

            prev_btn.clicked.connect(lambda: (st.__setitem__("i", max(0, st["i"] - 1)), render()))
            next_btn.clicked.connect(lambda: finish() if st["i"] >= 2 else (st.__setitem__("i", st["i"] + 1), render()))
            skip.clicked.connect(finish)
            render()
            dlg.exec_()

        def _check_updates_async(self, force: bool = False) -> None:
            if self.update_checking:
                return
            self.update_checking = True
            if force:
                self.b_check_update.setEnabled(False)
                self.update_status_lbl.setText("正在检查最新版本…")

            def _worker() -> None:
                res = updater.fetch_latest_release(PORTER_VERSION, force=force)
                QTimer.singleShot(0, lambda r=res, f=force: self._on_update_result(r, f))

            threading.Thread(target=_worker, daemon=True).start()

        def _on_update_result(self, res: dict[str, Any], force: bool) -> None:
            self.update_checking = False
            self.b_check_update.setEnabled(True)
            if not res.get("ok"):
                err = str(res.get("error") or "检查更新失败")
                if force:
                    self.update_status_lbl.setText(err)
                    self._toast("检查更新失败", err, "warning")
                return
            rel = res.get("release")
            if res.get("has_update") and isinstance(rel, dict):
                self.update_release = rel
                ver = str(rel.get("version") or "")
                title = str(rel.get("title") or f"v{ver}")
                self.update_banner_lbl.setText(f"发现新版本 v{ver} · {title}")
                self.update_banner.show()
                self.update_status_lbl.setText(f"发现新版本 v{ver}（当前 v{PORTER_VERSION}）")
                if force:
                    self._show_update_dialog()
            elif force:
                self.update_status_lbl.setText(f"当前已是最新版本 (v{PORTER_VERSION})")
                self._toast("已是最新版本", f"nx2ohos Studio v{PORTER_VERSION} 已是最新。", "success")

        def _dismiss_update_banner(self) -> None:
            self.update_banner.hide()
            if isinstance(self.update_release, dict):
                ver = str(self.update_release.get("version") or "")
                if ver:
                    updater.dismiss_version(ver)

        def _show_update_dialog(self) -> None:
            rel = self.update_release
            if not isinstance(rel, dict):
                return
            dlg = QDialog(self)
            dlg.setWindowTitle(f"发现新版本 v{rel.get('version', '')}")
            dlg.setFixedSize(500, 360)
            dlg.setStyleSheet("QDialog { background: #181C24; color: #F1F5F9; }")
            lay = QVBoxLayout(dlg)
            lay.setContentsMargins(24, 20, 24, 20)
            lay.setSpacing(12)
            lay.addWidget(SubtitleLabel(str(rel.get("title") or f"nx2ohos Studio v{rel.get('version', '')}")))
            meta = CaptionLabel(
                f"当前版本 v{PORTER_VERSION}  →  最新版本 v{rel.get('version', '')}"
                + (f"  ·  {rel.get('published_at')}" if rel.get("published_at") else "")
            )
            meta.setTextColor(QColor("#94A3B8"), QColor("#94A3B8"))
            lay.addWidget(meta)

            notes_box = PlainTextEdit()
            notes_box.setReadOnly(True)
            notes_box.setPlainText(str(rel.get("notes") or "包含性能改进与稳定性修复。"))
            lay.addWidget(notes_box, 1)

            foot = QHBoxLayout()
            b_ign = PushButton("忽略此版本")
            b_ign.clicked.connect(lambda: (self._dismiss_update_banner(), dlg.reject()))
            b_dl = PrimaryPushButton(FIF.DOWNLOAD, "前往下载更新")
            b_dl.clicked.connect(
                lambda: (
                    webbrowser.open(str(rel.get("download_url") or updater.RELEASES_PAGE_URL)),
                    dlg.accept(),
                )
            )
            foot.addWidget(b_ign)
            foot.addStretch()
            foot.addWidget(b_dl)
            lay.addLayout(foot)
            dlg.exec_()

        def closeEvent(self, event: Any) -> None:
            self._stop_worker()
            self._stop_server(silent=True)
            event.accept()

    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)
    app = QApplication.instance() or QApplication(sys.argv)
    setTheme(Theme.DARK)
    setThemeColor("#38BDF8")
    app.setWindowIcon(make_app_icon())
    win = StudioWindow()
    win.show()
    win.raise_()
    win.activateWindow()
    return int(app.exec_())


def launch_gui() -> int:
    """Launch the Fluent Design Game Library Studio."""
    try:
        import qfluentwidgets  # noqa: F401
    except ImportError as exc:
        print(f"[RED] PyQt-Fluent-Widgets not installed: {exc}", file=sys.stderr)
        print("Install with: pip install PyQt-Fluent-Widgets", file=sys.stderr)
        return 1
    return _launch_fluent_gui()
