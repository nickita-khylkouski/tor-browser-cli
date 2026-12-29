"""Managed Tor daemon + ControlPort client using Tor Browser's bundled tor binary."""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path


def find_tor_browser_app() -> Path:
    """Locate Tor Browser.app on macOS (or TOR_BROWSER_APP env override)."""
    env_override = os.environ.get("TOR_BROWSER_APP")
    if env_override:
        p = Path(env_override).expanduser()
        if p.exists():
            return p
        raise FileNotFoundError(f"TOR_BROWSER_APP does not exist: {p}")

    candidates = [
        Path("/Applications/Tor Browser.app"),
        Path.home() / "Applications" / "Tor Browser.app",
    ]
    for c in candidates:
        if c.exists():
            return c
    raise FileNotFoundError(
        "Tor Browser.app not found in /Applications or ~/Applications. "
        "Install Tor Browser or set TOR_BROWSER_APP."
    )


def find_tor_binary() -> tuple[Path, Path | None, Path | None]:
    """Return (tor_binary, geoip_path, geoip6_path)."""
    try:
        app = find_tor_browser_app()
        bundled = app / "Contents" / "MacOS" / "Tor" / "tor"
        if bundled.exists():
            res_tor = app / "Contents" / "Resources" / "TorBrowser" / "Tor"
            geoip = res_tor / "geoip"
            geoip6 = res_tor / "geoip6"
            return (
                bundled,
                geoip if geoip.exists() else None,
                geoip6 if geoip6.exists() else None,
            )
    except FileNotFoundError:
        pass

    sys_tor = shutil.which("tor")
    if sys_tor:
        return Path(sys_tor), None, None

    raise FileNotFoundError("No tor binary found (neither bundled in Tor Browser.app nor in PATH).")


def _pick_free_port(preferred: int) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return int(s.getsockname()[1])
            except OSError:
                continue
    raise RuntimeError("Could not allocate a free local TCP port")


class TorController:
    """Manages an isolated tor process and talks to its ControlPort over TCP."""

    def __init__(self, socks_port: int | None = None, control_port: int | None = None) -> None:
        self.socks_port = socks_port or _pick_free_port(9155)
        self.control_port = control_port or _pick_free_port(9156)
        self._tmp_dir: Path | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._cookie_path: Path | None = None
        self._last_newnym: float = 0.0
        self.bootstrap_line: str = "not started"

    def start(self, timeout: float = 90.0) -> None:
        tor_bin, geoip, geoip6 = find_tor_binary()
        self._tmp_dir = Path(tempfile.mkdtemp(prefix="tor-browser-agent-"))
        data_dir = self._tmp_dir / "tor-data"
        data_dir.mkdir(mode=0o700)
        self._cookie_path = data_dir / "control_auth_cookie"
        torrc = self._tmp_dir / "torrc"
        log_path = self._tmp_dir / "tor.log"

        lines = [
            f"SocksPort 127.0.0.1:{self.socks_port} IsolateSOCKSAuth",
            f"ControlPort 127.0.0.1:{self.control_port}",
            "CookieAuthentication 1",
            f"CookieAuthFile {self._cookie_path}",
            f"DataDirectory {data_dir}",
            f"Log notice file {log_path}",
            "AvoidDiskWrites 1",
        ]
        if geoip:
            lines.append(f"GeoIPFile {geoip}")
        if geoip6:
            lines.append(f"GeoIPv6File {geoip6}")

        torrc.write_text("\n".join(lines) + "\n", encoding="utf-8")

        env = os.environ.copy()
        tor_lib_dir = str(tor_bin.parent)
        existing_dyld = env.get("DYLD_LIBRARY_PATH", "")
        env["DYLD_LIBRARY_PATH"] = f"{tor_lib_dir}:{existing_dyld}" if existing_dyld else tor_lib_dir

        self._proc = subprocess.Popen(
            [str(tor_bin), "-f", str(torrc)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                err_tail = log_path.read_text(errors="replace")[-1000:] if log_path.exists() else ""
                raise RuntimeError(f"Tor exited early (code {self._proc.returncode}):\n{err_tail}")
            if self._cookie_path.exists():
                try:
                    info = self.get_bootstrap_status()
                    self.bootstrap_line = info
                    if "PROGRESS=100" in info:
                        return
                except OSError:
                    pass
            time.sleep(0.5)

        tail = log_path.read_text(errors="replace")[-1000:] if log_path.exists() else ""
        self.stop()
        raise TimeoutError(f"Tor failed to bootstrap within {timeout}s ({self.bootstrap_line}).\n{tail}")

    def _control_cmd(self, command: str) -> str:
        if not self._cookie_path or not self._cookie_path.exists():
            raise RuntimeError("Tor control cookie not available")
        cookie_hex = self._cookie_path.read_bytes().hex()
        with socket.create_connection(("127.0.0.1", self.control_port), timeout=5.0) as s:
            s.settimeout(5.0)
            f = s.makefile("rwb", buffering=0)

            def _read_reply() -> list[str]:
                out: list[str] = []
                while True:
                    line = f.readline().decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        break
                    out.append(line)
                    if len(line) >= 4 and line[:3].isdigit() and line[3] == " ":
                        break
                return out

            f.write(f"AUTHENTICATE {cookie_hex}\r\n".encode("ascii"))
            auth_reply = _read_reply()
            if not auth_reply or not auth_reply[-1].startswith("250"):
                raise RuntimeError(f"Tor ControlPort AUTHENTICATE failed: {auth_reply}")

            f.write(f"{command}\r\n".encode("ascii"))
            reply = _read_reply()
            f.write(b"QUIT\r\n")
            return "\n".join(reply)

    def get_bootstrap_status(self) -> str:
        reply = self._control_cmd("GETINFO status/bootstrap-phase")
        m = re.search(r"PROGRESS=\d+[^\r\n]*", reply)
        self.bootstrap_line = m.group(0) if m else reply.splitlines()[0]
        return self.bootstrap_line

    def new_circuit(self) -> str:
        now = time.monotonic()
        elapsed = now - self._last_newnym
        if self._last_newnym > 0 and elapsed < 10.0:
            wait_s = 10.0 - elapsed
            time.sleep(wait_s)
        reply = self._control_cmd("SIGNAL NEWNYM")
        self._last_newnym = time.monotonic()
        if "250 OK" not in reply:
            raise RuntimeError(f"SIGNAL NEWNYM failed: {reply}")
        return "Tor circuit rotated (SIGNAL NEWNYM succeeded; new connections will use a fresh circuit)."

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._tmp_dir and self._tmp_dir.exists():
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
            self._tmp_dir = None
