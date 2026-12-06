"""A fake device for the parts of nxctl/nxreport that talk to hdc.

The tools make a small, fixed set of shell calls. Answering those from a dict is enough to run a
whole command end to end off-device, which is what the integration tests need; the unit tests use
the narrower fakes they already had where a single method is the subject.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import nxctl

TID = "01002B30028F6000"
DEFAULT_LOG = ("[dm] [vk] fps: 46 frames/s, avg 22.4 ms, max 28.0 ms, 0 slow (>33.3 ms)\n"
               "[dm] [vk] fps: 58 frames/s, avg 17.2 ms, max 21.0 ms, 1 slow (>33.3 ms)\n")


class FakeDevice:
    """A device whose answers are configured, not probed."""

    def __init__(self, *, games=None, log="", crash_text="", layout=None, pids=None, pid="",
                 connected=True, model="HBN-AL80",
                 bm='"versionCode": 2099942482,\n"versionName": "1.0.0"\n',
                 target="192.0.2.10:5555", stamp="3beef8693428d8", meta=None,
                 reports=None, report_listing=None, marker=None, auto_marker=True,
                 receivers=None, launch="start ability successfully",
                 install="install bundle successfully", write_recv=True,
                 alive_value=None, capture_bytes=b"\xff\xd8 fake jpeg",
                 marker_ok=True, marker_error=None):
        self.games = games if games is not None else [{"id": TID, "name": "Celeste"}]
        self.log = log
        self.crash_text = crash_text
        self._layout = layout
        self.pid_reads = list(pids or [])
        self.pid_value = pid
        self.connected = connected
        self.model = model
        self.bm = bm
        self.target = target
        self.stamp = stamp
        self.meta = meta if meta is not None else {"name": "Celeste", "name_zh": "蔚蓝",
                                                   "version": "v589824", "display": "1.4.1"}
        self.reports = reports or []
        self.report_listing = report_listing or {}
        self.marker = marker
        self.auto_marker = auto_marker
        self.marker_ok = marker_ok
        self.marker_error = marker_error
        self.receivers = receivers or {}
        self.launch = launch
        self.install = install
        self.write_recv = write_recv
        self.alive_value = alive_value
        self.capture_bytes = capture_bytes
        self.commands = []
        self.runs = []
        self.hdc = "hdc"

    # ── Device surface ──────────────────────────────────────────────────────────────────────────

    def connect(self, tries: int = 3) -> bool:
        return self.connected

    def pid(self) -> str:
        if self.pid_reads:
            return self.pid_reads.pop(0)
        return self.pid_value

    def alive(self, retry: float = 1.5) -> bool:
        if self.alive_value is not None:
            return self.alive_value
        return bool(self.pid())

    def layout(self):
        value = self._layout
        if callable(value):
            return value()
        if isinstance(value, list):
            return value.pop(0) if value else None
        return value

    def foreground_bundle(self):
        tree = self.layout()
        return nxctl.screen_bundle(tree) if tree else None

    def wake(self) -> None:
        pass

    def tap(self, x, y) -> None:
        self.commands.append(f"tap {x} {y}")

    def swipe(self, x1, y1, x2, y2, ms=300) -> None:
        self.commands.append(f"swipe {x1} {y1} {x2} {y2} {ms}")

    def key(self, code) -> None:
        self.commands.append(f"key {code}")

    def device_model(self):
        return self.shell("param get const.product.model 2>/dev/null").strip() or None

    def app_version(self) -> dict:
        return nxctl.Device.app_version(self)

    # ── the shell ───────────────────────────────────────────────────────────────────────────────

    def shell(self, cmd: str, timeout: int = 60) -> str:
        self.commands.append(cmd)
        if cmd.startswith("aa start"):
            if "--ps nx2a.seq" in cmd:
                seq = cmd.split("--ps nx2a.seq ", 1)[1].split()[0]
                if self.auto_marker:
                    self.marker = {"seq": seq, "ok": self.marker_ok,
                                   "error": self.marker_error, "files": 2, "bytes": 100}
            return self.launch
        if "bm install" in cmd:
            return self.install
        if cmd.startswith("aa force-stop") or cmd.startswith("rm -f") or "power-shell" in cmd:
            return ""
        if cmd.startswith("pidof"):
            return self.pid()
        if cmd.startswith("hilog"):
            return self.log
        if "/crash.txt" in cmd:
            return self.crash_text
        if ".nx2a-diag.json" in cmd:
            return json.dumps(self.marker) if self.marker is not None else ""
        if "nx2a-data.json" in cmd:
            return json.dumps(self.meta)
        if cmd.strip().endswith("/.stamp 2>/dev/null"):
            return self.stamp
        if cmd.startswith("ls -1") and "/reports/" in cmd:
            remote = cmd.split("ls -1 ", 1)[1].split(" 2>/dev/null")[0]
            return "\n".join(self.report_listing.get(remote.rsplit("/", 1)[-1], []))
        if cmd.startswith("ls -1") and "/reports" in cmd:
            return "\n".join(self.reports)
        if cmd.startswith("ls -1"):
            return "\n".join(g["id"].lower() for g in self.games)
        if cmd.startswith("du -sh"):
            return "1.2G\n"
        if "param get const.product.model" in cmd:
            return self.model
        if "bm dump" in cmd:
            return self.bm
        if "dumpLayout" in cmd:
            return ""
        if cmd.startswith("cat /data/local/tmp/nxctl-layout.json"):
            return "not json" if self._current_layout() is None else json.dumps(self._current_layout())
        if cmd.startswith("cat "):
            return ""
        return ""

    def _current_layout(self):
        value = self._layout
        if isinstance(value, list):
            return value[-1] if value else None
        return value

    # ── the file channel ───────────────────────────────────────────────────────────────────────

    def run(self, *args, timeout: int = 60, check: bool = False):
        self.runs.append(args)
        if args[:2] == ("file", "recv"):
            remote, local = args[2], Path(args[3])
            data = self.payload_for(remote)
            if data is not None:
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_bytes(data)
        return subprocess.CompletedProcess(list(args), 0, "", "")

    def payload_for(self, remote: str) -> bytes | None:
        if not self.write_recv:
            return None
        for key, data in self.receivers.items():
            if key in remote:
                return data
        if "save" in remote:
            return b"NXSAVE\x00\x00" + b"\x00" * 40
        if "input.keys" in remote:
            return b"f0:A~f2,\nf2:B~f1,\n"
        if "frame" in remote:
            return b""
        if remote.endswith(".jpeg") or "shot" in remote:
            return self.capture_bytes
        return None
