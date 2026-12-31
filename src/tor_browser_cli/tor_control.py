"""Managed Tor daemon, persistent ControlPort listener, and fast stdlib SOCKS5h fetch."""

from __future__ import annotations

import http.client
import os
import platform
import queue
import re
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections import deque
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

CACHE_BASE = Path.home() / ".tor-browser-agent" / "tor-cache"


def find_tor_browser_layout() -> dict[str, Path | None]:
    """Locate stock Tor Browser binaries, profile template, and GeoIP files on macOS or Linux."""
    override = os.environ.get("TOR_BROWSER_APP") or os.environ.get("TOR_BROWSER_DIR")
    system = platform.system()

    if system == "Darwin":
        candidates = (
            [Path(override).expanduser()]
            if override
            else [
                Path("/Applications/Tor Browser.app"),
                Path.home() / "Applications" / "Tor Browser.app",
            ]
        )
        for app in candidates:
            if not app.exists():
                continue
            ff = app / "Contents" / "MacOS" / "firefox"
            tor = app / "Contents" / "MacOS" / "Tor" / "tor"
            res_tor = app / "Contents" / "Resources" / "TorBrowser" / "Tor"
            prof_candidates = [
                app / "Contents" / "Resources" / "TorBrowser" / "Data" / "Browser" / "profile.default",
                Path.home() / "Library" / "Application Support" / "TorBrowser-Data" / "Browser" / "profile.default",
            ]
            prof = next((p for p in prof_candidates if p.exists()), None)
            if ff.exists():
                return {
                    "root": app,
                    "browser_dir": ff.parent,
                    "firefox": ff,
                    "tor": tor if tor.exists() else None,
                    "geoip": (res_tor / "geoip") if (res_tor / "geoip").exists() else None,
                    "geoip6": (res_tor / "geoip6") if (res_tor / "geoip6").exists() else None,
                    "profile_default": prof,
                    "fontconfig_dir": None,
                }
        raise FileNotFoundError(
            "Tor Browser.app not found in /Applications or ~/Applications. "
            "Install Tor Browser or set TOR_BROWSER_APP."
        )

    # Linux layout
    linux_candidates = (
        [Path(override).expanduser()]
        if override
        else [
            Path.home() / ".local" / "share" / "torbrowser" / "tbb" / "x86_64" / "tor-browser",
            Path.home() / ".local" / "share" / "torbrowser" / "tbb" / "aarch64" / "tor-browser",
            Path.home() / "tor-browser",
            Path("/opt/tor-browser"),
        ]
    )
    for root in linux_candidates:
        bdir = root / "Browser" if (root / "Browser").exists() else root
        ff = bdir / "firefox.real" if (bdir / "firefox.real").exists() else (bdir / "firefox")
        tor = bdir / "TorBrowser" / "Tor" / "tor"
        data_tor = bdir / "TorBrowser" / "Data" / "Tor"
        prof = bdir / "TorBrowser" / "Data" / "Browser" / "profile.default"
        fc = bdir / "TorBrowser" / "Data" / "fontconfig"
        if ff.exists():
            return {
                "root": root,
                "browser_dir": bdir,
                "firefox": ff,
                "tor": tor if tor.exists() else None,
                "geoip": (data_tor / "geoip") if (data_tor / "geoip").exists() else None,
                "geoip6": (data_tor / "geoip6") if (data_tor / "geoip6").exists() else None,
                "profile_default": prof if prof.exists() else None,
                "fontconfig_dir": fc if fc.exists() else None,
            }
    raise FileNotFoundError(
        "Tor Browser not found. Install Tor Browser or set TOR_BROWSER_DIR to its installation path."
    )


class _SimpleHTMLTextExtractor(HTMLParser):
    """Compact HTML -> visible text + links extractor for fast Tor-only fetch."""

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self._skip_depth = 0
        self._in_title = False
        self._in_a = False
        self._href = ""
        self._a_parts: list[str] = []
        self.title = ""
        self.text_parts: list[str] = []
        self.links: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style", "svg", "template"):
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
        elif t in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"):
            self.text_parts.append("\n")
        elif t == "a":
            ad = dict(attrs)
            href = (ad.get("href") or "").strip()
            if href and not href.startswith(("javascript:", "#")):
                self._in_a = True
                self._href = urllib.parse.urljoin(self.base_url, href)
                self._a_parts = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "svg", "template"):
            self._skip_depth = max(0, self._skip_depth - 1)
        elif t == "title":
            self._in_title = False
        elif t == "a" and self._in_a:
            label = re.sub(r"\s+", " ", "".join(self._a_parts)).strip()[:100]
            self.links.append((label, self._href))
            self._in_a = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title += data
            return
        if self._in_a:
            self._a_parts.append(data)
        s = re.sub(r"[ \t\r\f]+", " ", data)
        if s.strip():
            self.text_parts.append(s)


def _socks5h_connect(
    proxy_host: str,
    proxy_port: int,
    dest_host: str,
    dest_port: int,
    username: str | None = None,
    password: str | None = None,
    timeout: float = 45.0,
) -> socket.socket:
    """Open a TCP tunnel through SOCKS5 with ATYP=0x03 remote DNS (socks5h) + optional RFC 1929 auth."""
    s = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    s.settimeout(timeout)
    try:
        if username is not None:
            s.sendall(b"\x05\x02\x00\x02")
        else:
            s.sendall(b"\x05\x01\x00")
        ver, method = struct.unpack("!BB", _recv_exact(s, 2))
        if ver != 5 or method == 0xFF:
            raise OSError(f"SOCKS5 handshake rejected (ver={ver}, method={method})")
        if method == 0x02:
            ub = (username or "").encode("utf-8")[:255]
            pb = (password or "").encode("utf-8")[:255]
            s.sendall(struct.pack("!BB", 1, len(ub)) + ub + struct.pack("!B", len(pb)) + pb)
            aver, status = struct.unpack("!BB", _recv_exact(s, 2))
            if aver != 1 or status != 0:
                raise OSError(f"SOCKS5 auth failed (status={status})")

        host_b = dest_host.encode("idna")
        if len(host_b) > 255:
            raise ValueError(f"Hostname too long for SOCKS5: {dest_host}")
        req = struct.pack("!BBBB", 5, 1, 0, 3) + struct.pack("!B", len(host_b)) + host_b + struct.pack("!H", dest_port)
        s.sendall(req)
        rver, rep, _rsv, atyp = struct.unpack("!BBBB", _recv_exact(s, 4))
        if rver != 5 or rep != 0:
            reasons = {
                1: "general SOCKS failure",
                2: "connection not allowed",
                3: "network unreachable",
                4: "host unreachable (onion offline or descriptor not found)",
                5: "connection refused",
                6: "TTL expired (circuit timed out)",
            }
            raise OSError(f"SOCKS5 connect to {dest_host}:{dest_port} failed: {reasons.get(rep, f'code {rep}')}")
        if atyp == 1:
            _recv_exact(s, 6)
        elif atyp == 3:
            alen = _recv_exact(s, 1)[0]
            _recv_exact(s, alen + 2)
        elif atyp == 4:
            _recv_exact(s, 18)
        return s
    except Exception:
        s.close()
        raise


def _recv_exact(s: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise EOFError("Unexpected EOF on SOCKS5 connection")
        buf.extend(chunk)
    return bytes(buf)


class _SocksHTTPConnection(http.client.HTTPConnection):
    def __init__(
        self,
        host: str,
        port: int,
        proxy_host: str,
        proxy_port: int,
        socks_user: str | None,
        socks_pass: str | None,
        timeout: float,
    ) -> None:
        super().__init__(host, port, timeout=timeout)
        self._proxy_host = proxy_host
        self._proxy_port = proxy_port
        self._socks_user = socks_user
        self._socks_pass = socks_pass

    def connect(self) -> None:
        self.sock = _socks5h_connect(
            self._proxy_host,
            self._proxy_port,
            self.host,
            self.port,
            self._socks_user,
            self._socks_pass,
            timeout=float(self.timeout or 45.0),
        )


class _SocksHTTPSConnection(_SocksHTTPConnection):
    def connect(self) -> None:
        raw = _socks5h_connect(
            self._proxy_host,
            self._proxy_port,
            self.host,
            self.port,
            self._socks_user,
            self._socks_pass,
            timeout=float(self.timeout or 45.0),
        )
        ctx = ssl.create_default_context()
        self.sock = ctx.wrap_socket(raw, server_hostname=self.host)


class TorController:
    """Manages an isolated tor 0.4.9+ process with warm cache, persistent ControlPort, and HS_DESC tracking."""

    def __init__(self, session_name: str = "default") -> None:
        self.session_name = session_name
        self.socks_port: int = 0
        self.control_port: int = 0
        self._tmp_dir: Path | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._cookie_path: Path | None = None
        self._log_path: Path | None = None
        self._last_newnym: float = 0.0
        self._fetch_epoch: int = 1
        self.bootstrap_line: str = "not started"

        # Persistent ControlPort socket + background event reader
        self._ctrl_sock: socket.socket | None = None
        self._ctrl_lock = threading.Lock()
        self._reply_queue: queue.Queue[list[str]] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._closing = False

        # Live HS_DESC diagnostics per onion host (without .onion)
        self._events_lock = threading.Lock()
        self._hs_desc: dict[str, dict[str, Any]] = {}
        self._recent_hs: deque[str] = deque(maxlen=30)

    @property
    def cookie_path(self) -> Path | None:
        return self._cookie_path

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    def start(self, timeout: float = 90.0) -> None:
        layout = find_tor_browser_layout()
        tor_bin = layout.get("tor")
        if tor_bin is None:
            sys_tor = shutil.which("tor")
            if not sys_tor:
                raise FileNotFoundError("No tor binary found in Tor Browser or PATH.")
            tor_bin = Path(sys_tor)

        self._tmp_dir = Path(tempfile.mkdtemp(prefix=f"tor-browser-agent-{self.session_name}-"))
        os.chmod(self._tmp_dir, 0o700)

        # Persistent consensus cache cuts restarts from 20-35s down to ~2-5s
        data_dir = CACHE_BASE / self.session_name
        data_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(data_dir, 0o700)

        self._cookie_path = self._tmp_dir / "control_auth_cookie"
        ctrl_port_file = self._tmp_dir / "control.port"
        torrc = self._tmp_dir / "torrc"
        self._log_path = self._tmp_dir / "tor.log"

        lines = [
            "SocksPort 127.0.0.1:auto IsolateSOCKSAuth IsolateDestAddr IsolateDestPort",
            "ControlPort 127.0.0.1:auto",
            f"ControlPortWriteToFile {ctrl_port_file}",
            "CookieAuthentication 1",
            f"CookieAuthFile {self._cookie_path}",
            f"DataDirectory {data_dir}",
            f"Log notice file {self._log_path}",
            "AvoidDiskWrites 1",
            "LearnCircuitBuildTimeout 1",
        ]
        if layout.get("geoip"):
            lines.append(f"GeoIPFile {layout['geoip']}")
        if layout.get("geoip6"):
            lines.append(f"GeoIPv6File {layout['geoip6']}")

        torrc.write_text("\n".join(lines) + "\n", encoding="utf-8")

        env = os.environ.copy()
        tor_lib_dir = str(tor_bin.parent)
        lib_var = "DYLD_LIBRARY_PATH" if platform.system() == "Darwin" else "LD_LIBRARY_PATH"
        existing = env.get(lib_var, "")
        env[lib_var] = f"{tor_lib_dir}:{existing}" if existing else tor_lib_dir

        self._closing = False
        self._proc = subprocess.Popen(
            [str(tor_bin), "-f", str(torrc)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )

        deadline = time.monotonic() + timeout
        # Wait for ControlPortWriteToFile and cookie
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                err_tail = self._log_path.read_text(errors="replace")[-1000:] if self._log_path.exists() else ""
                raise RuntimeError(f"Tor exited early (code {self._proc.returncode}):\n{err_tail}")
            if ctrl_port_file.exists() and self._cookie_path.exists():
                txt = ctrl_port_file.read_text(encoding="utf-8", errors="replace").strip()
                m = re.search(r"PORT=127\.0\.0\.1:(\d+)", txt)
                if m:
                    self.control_port = int(m.group(1))
                    break
            time.sleep(0.15)

        if not self.control_port:
            tail = self._log_path.read_text(errors="replace")[-1000:] if self._log_path.exists() else ""
            self.stop()
            raise TimeoutError(f"Tor did not open ControlPort within {timeout}s.\n{tail}")

        self._connect_control()

        # Discover assigned SocksPort
        socks_reply = self._cmd("GETINFO net/listeners/socks")
        sm = re.search(r"127\.0\.0\.1:(\d+)", socks_reply)
        if not sm:
            self.stop()
            raise RuntimeError(f"Could not determine Tor SocksPort from: {socks_reply}")
        self.socks_port = int(sm.group(1))

        # Subscribe to HS_DESC for live onion diagnostics
        try:
            self._cmd("SETEVENTS HS_DESC")
        except Exception:
            pass

        # Wait for bootstrap 100%
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                err_tail = self._log_path.read_text(errors="replace")[-1000:] if self._log_path.exists() else ""
                self.stop()
                raise RuntimeError(f"Tor exited during bootstrap (code {self._proc.returncode}):\n{err_tail}")
            info = self.get_bootstrap_status()
            if "PROGRESS=100" in info:
                return
            time.sleep(0.4)

        tail = self._log_path.read_text(errors="replace")[-1000:] if self._log_path.exists() else ""
        self.stop()
        raise TimeoutError(f"Tor failed to bootstrap within {timeout}s ({self.bootstrap_line}).\n{tail}")

    def _connect_control(self) -> None:
        assert self._cookie_path is not None
        s = socket.create_connection(("127.0.0.1", self.control_port), timeout=10.0)
        s.settimeout(None)
        self._ctrl_sock = s
        self._reader_thread = threading.Thread(target=self._control_reader, daemon=True)
        self._reader_thread.start()

        cookie_hex = self._cookie_path.read_bytes().hex()
        reply = self._cmd(f"AUTHENTICATE {cookie_hex}")
        if "250 OK" not in reply:
            raise RuntimeError(f"Tor ControlPort AUTHENTICATE failed: {reply}")

    def _control_reader(self) -> None:
        """Spec-compliant Tor ControlPort reader handling 250-, 250+ dot-blocks, 250 , and 650 events."""
        sock = self._ctrl_sock
        if sock is None:
            return
        f = sock.makefile("rb", buffering=0)
        in_data = False
        buf: list[str] = []
        is_async = False

        try:
            while not self._closing:
                raw = f.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")

                if in_data:
                    if line == ".":
                        in_data = False
                        continue
                    buf.append(line[1:] if line.startswith("..") else line)
                    continue

                if len(line) < 4 or not line[:3].isdigit():
                    buf.append(line)
                    continue

                code = line[:3]
                sep = line[3]
                if not buf:
                    is_async = code == "650"
                buf.append(line)

                if sep == "+":
                    in_data = True
                elif sep == " ":
                    completed = buf
                    buf = []
                    if is_async:
                        self._handle_async_event(completed)
                    else:
                        self._reply_queue.put(completed)
                    is_async = False
        except OSError:
            pass
        finally:
            if not self._closing:
                self._reply_queue.put(["500 ControlPort disconnected"])

    def _handle_async_event(self, lines: list[str]) -> None:
        for line in lines:
            if not line.startswith("650 HS_DESC "):
                continue
            parts = line.split()
            # 650 HS_DESC <Action> <HSAddress> <AuthType> <HsDir> [DescriptorID] [REASON=...]
            if len(parts) < 4:
                continue
            action = parts[2]
            addr = parts[3].lower().removesuffix(".onion")
            reason = ""
            for p in parts[4:]:
                if p.startswith("REASON="):
                    reason = p.split("=", 1)[1]
            with self._events_lock:
                self._hs_desc[addr] = {
                    "action": action,
                    "reason": reason,
                    "ts": time.monotonic(),
                }
                self._recent_hs.append(f"{action} {addr[:12]}... {reason}".strip())

    def _cmd(self, command: str, timeout: float = 10.0) -> str:
        with self._ctrl_lock:
            if self._ctrl_sock is None:
                raise RuntimeError("Tor ControlPort is not connected")
            while not self._reply_queue.empty():
                try:
                    self._reply_queue.get_nowait()
                except queue.Empty:
                    break
            self._ctrl_sock.sendall((command + "\r\n").encode("ascii"))
            try:
                lines = self._reply_queue.get(timeout=timeout)
            except queue.Empty as exc:
                raise TimeoutError(f"Tor ControlPort timed out on: {command}") from exc
            return "\n".join(lines)

    def get_bootstrap_status(self) -> str:
        reply = self._cmd("GETINFO status/bootstrap-phase")
        m = re.search(r"PROGRESS=\d+[^\r\n]*", reply)
        self.bootstrap_line = m.group(0) if m else reply.splitlines()[0]
        return self.bootstrap_line

    def diagnose_host(self, url_or_host: str, max_age_s: float = 120.0) -> str | None:
        """Return actionable HS_DESC diagnosis for a .onion host if available."""
        host = urllib.parse.urlparse(url_or_host).hostname or url_or_host
        host = host.lower().strip()
        if not host.endswith(".onion"):
            return None
        addr = host.removesuffix(".onion")
        with self._events_lock:
            ev = self._hs_desc.get(addr)
        if not ev or (time.monotonic() - ev["ts"]) > max_age_s:
            return None
        action = ev["action"]
        reason = ev["reason"]
        if action == "FAILED":
            if reason == "NOT_FOUND":
                return "HS_DESC NOT_FOUND — onion service appears offline or unreachable."
            if reason in ("BAD_DESC", "MISSING_CLIENT_AUTH", "QUERY_REJECTED"):
                return f"HS_DESC FAILED ({reason}) — onion may require v3 client authorization."
            return f"HS_DESC FAILED ({reason or 'unknown'}) — circuit/descriptor lookup failed."
        if action == "RECEIVED":
            return "HS_DESC RECEIVED — onion is online; slow response likely due to PoW or congested rendezvous."
        return f"HS_DESC {action} {reason}".strip()

    def clear_host_diag(self, url_or_host: str) -> None:
        host = urllib.parse.urlparse(url_or_host).hostname or url_or_host
        addr = host.lower().strip().removesuffix(".onion")
        with self._events_lock:
            self._hs_desc.pop(addr, None)

    def circuits(self, limit: int = 8) -> dict[str, Any]:
        """Return structured built Tor circuits with exit IP and GeoIP country (zero external requests)."""
        raw = self._cmd("GETINFO circuit-status")
        built: list[dict[str, Any]] = []
        for line in raw.splitlines():
            if line.startswith(("250+", "250-", "250 ")):
                continue
            parts = line.split()
            if len(parts) < 3 or not parts[0].isdigit() or parts[1] != "BUILT":
                continue
            cid = parts[0]
            path_tokens = parts[2].split(",")
            purpose = ""
            for p in parts[3:]:
                if p.startswith("PURPOSE="):
                    purpose = p.split("=", 1)[1]
            hops = []
            for tok in path_tokens:
                if "~" in tok or "=" in tok:
                    fp_raw, nick = re.split(r"[~=]", tok, maxsplit=1)
                else:
                    fp_raw, nick = tok, ""
                hops.append({"fp": fp_raw.lstrip("$"), "nick": nick})
            exit_ip = ""
            exit_cc = ""
            if hops and purpose == "GENERAL":
                try:
                    ns = self._cmd(f"GETINFO ns/id/{hops[-1]['fp']}")
                    for nl in ns.splitlines():
                        if nl.startswith("r "):
                            nparts = nl.split()
                            if len(nparts) >= 7:
                                exit_ip = nparts[6]
                                break
                    if exit_ip:
                        cc_raw = self._cmd(f"GETINFO ip-to-country/{exit_ip}")
                        cm = re.search(r"ip-to-country/[^=]+=([a-zA-Z?]{2})", cc_raw)
                        if cm:
                            exit_cc = cm.group(1).upper()
                except Exception:
                    pass
            built.append({
                "id": cid,
                "purpose": purpose or "GENERAL",
                "hops": [h["nick"] or h["fp"][:8] for h in hops],
                "exit_ip": exit_ip,
                "exit_country": exit_cc,
            })
            if len(built) >= limit:
                break
        with self._events_lock:
            recent_hs = list(self._recent_hs)[-6:]
        return {
            "bootstrap": self.get_bootstrap_status(),
            "socks_addr": f"127.0.0.1:{self.socks_port}",
            "circuits": built,
            "recent_hs_desc": recent_hs,
        }

    def new_circuit(self, close_built: bool = False) -> str:
        """Rotate Tor circuit (SIGNAL NEWNYM) + optionally close existing GENERAL circuits."""
        self._fetch_epoch += 1
        now = time.monotonic()
        elapsed = now - self._last_newnym
        waited = 0.0
        if self._last_newnym > 0 and elapsed < 10.0:
            waited = 10.0 - elapsed
            time.sleep(waited)
        reply = self._cmd("SIGNAL NEWNYM")
        self._last_newnym = time.monotonic()
        if "250 OK" not in reply:
            raise RuntimeError(f"SIGNAL NEWNYM failed: {reply}")
        closed = 0
        if close_built:
            try:
                raw = self._cmd("GETINFO circuit-status")
                for line in raw.splitlines():
                    parts = line.split()
                    if len(parts) >= 3 and parts[0].isdigit() and parts[1] == "BUILT" and "PURPOSE=GENERAL" in line:
                        self._cmd(f"CLOSECIRCUIT {parts[0]}")
                        closed += 1
            except Exception:
                pass
        extra = f" Closed {closed} old exit circuit(s)." if closed else ""
        return f"Tor circuit rotated (SIGNAL NEWNYM).{extra}"

    def fetch(
        self,
        url: str,
        *,
        new_circuit: bool = False,
        method: str = "GET",
        data: str | None = None,
        headers: dict[str, str] | None = None,
        raw: bool = False,
        max_chars: int = 8000,
        max_bytes: int = 2_000_000,
        timeout: float = 45.0,
        allowed_origin: str | None = None,
        browser_session: bool = False,
    ) -> dict[str, Any]:
        """Fast Tor-only HTTP(S) fetch over socks5h:// with IsolateSOCKSAuth and manual redirect guard."""
        if new_circuit:
            self._fetch_epoch += 1
        current = url.strip()
        if not current.startswith(("http://", "https://")):
            current = ("http://" if ".onion" in current else "https://") + current

        socks_user = None if browser_session else f"fetch-{self.session_name}-{self._fetch_epoch}"
        socks_pass = None if browser_session else str(self._fetch_epoch)
        req_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; rv:140.0) Gecko/20100101 Firefox/140.0",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "Connection": "close",
        }
        if headers:
            req_headers.update(headers)

        redirects: list[str] = []
        status = 0
        content_type = ""
        body = b""
        truncated_bytes = False

        for _ in range(10):
            parsed = urllib.parse.urlparse(current)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise ValueError(f"Blocked non-http(s) URL: {current}")
            if allowed_origin and f"{parsed.scheme}://{parsed.netloc}" != allowed_origin:
                raise ValueError("Session fetch redirected outside the browser origin")
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            conn_cls = _SocksHTTPSConnection if parsed.scheme == "https" else _SocksHTTPConnection
            conn = conn_cls(
                parsed.hostname,
                port,
                "127.0.0.1",
                self.socks_port,
                socks_user,
                socks_pass,
                timeout,
            )
            try:
                req_body = data.encode("utf-8") if (data is not None and method.upper() != "GET") else None
                conn.request(method.upper(), path, body=req_body, headers=req_headers)
                resp = conn.getresponse()
                status = resp.status
                content_type = resp.getheader("Content-Type", "")
                loc = resp.getheader("Location")
                if status in (301, 302, 303, 307, 308) and loc:
                    next_url = urllib.parse.urljoin(current, loc)
                    next_scheme = urllib.parse.urlparse(next_url).scheme
                    if next_scheme not in ("http", "https"):
                        raise ValueError(f"Blocked redirect to non-http(s) scheme: {next_url}")
                    redirects.append(current)
                    current = next_url
                    if status == 303:
                        method = "GET"
                        data = None
                    continue
                chunk = resp.read(max_bytes + 1)
                if len(chunk) > max_bytes:
                    truncated_bytes = True
                    body = chunk[:max_bytes]
                else:
                    body = chunk
                break
            finally:
                conn.close()

        text_decoded = body.decode("utf-8", errors="replace")
        if raw or "html" not in content_type.lower():
            out_text = text_decoded[:max_chars]
            if len(text_decoded) > max_chars:
                out_text += f"\n... [truncated, {len(text_decoded)} chars total]"
            return {
                "ok": True,
                "url": current,
                "status": status,
                "content_type": content_type,
                "redirects": redirects,
                "truncated_bytes": truncated_bytes,
                "text": out_text,
            }

        parser = _SimpleHTMLTextExtractor(current)
        parser.feed(text_decoded)
        clean_text = re.sub(r"\n{3,}", "\n\n", "".join(parser.text_parts)).strip()
        if len(clean_text) > max_chars:
            head = int(max_chars * 0.8)
            tail = max_chars - head
            clean_text = (
                clean_text[:head]
                + f"\n... [{len(clean_text) - max_chars} chars omitted — 80/20 truncation] ...\n"
                + clean_text[-tail:]
            )
        seen: set[str] = set()
        uniq_links = []
        for lbl, href in parser.links:
            if href not in seen:
                seen.add(href)
                uniq_links.append({"label": lbl, "href": href})
            if len(uniq_links) >= 60:
                break
        return {
            "ok": True,
            "url": current,
            "title": re.sub(r"\s+", " ", parser.title).strip(),
            "status": status,
            "content_type": content_type,
            "redirects": redirects,
            "truncated_bytes": truncated_bytes,
            "links": uniq_links,
            "text": clean_text,
        }

    def stop(self) -> None:
        self._closing = True
        if self._ctrl_sock is not None:
            try:
                self._ctrl_sock.sendall(b"QUIT\r\n")
            except OSError:
                pass
            try:
                self._ctrl_sock.close()
            except OSError:
                pass
            self._ctrl_sock = None
        if self._proc is not None:
            try:
                os.killpg(self._proc.pid, 15)
            except OSError:
                try:
                    self._proc.terminate()
                except OSError:
                    pass
            try:
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    os.killpg(self._proc.pid, 9)
                except OSError:
                    try:
                        self._proc.kill()
                    except OSError:
                        pass
            self._proc = None
        if self._tmp_dir and self._tmp_dir.exists():
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
            self._tmp_dir = None
