"""WebDriver BiDi Tor Browser controller (Browser Use ax.py + agent-browser patterns on Gecko)."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import tempfile
import threading
import time
import warnings
from urllib.parse import urlsplit
from pathlib import Path
from typing import Any

from selenium import webdriver
from selenium.common.exceptions import (
    InvalidSessionIdException,
    NoSuchWindowException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.remote.webelement import WebElement

from .dom_scripts import (
    ACTIVE_VALUE_JS,
    ANNOTATE_JS,
    CENTER_JS,
    DATE_JS,
    KIND_JS,
    MOVED_JS,
    POINT_JS,
    PROBE_JS,
    SELECT_JS,
    SET_VALUE_FALLBACK_JS,
    SNAPSHOT_WALK_FN,
    UNANNOTATE_JS,
    VALUE_JS,
)
from .tor_control import TorController, find_tor_browser_layout

SANDBOX = "tor-agent"
NATIVE_DATE_TYPES = {"date", "time", "datetime-local", "month", "week"}
BLOCK_PAGE_RE = re.compile(
    r"Access Denied|429 Too Many Requests|Pardon Our Interruption|Attention Required|Just a moment\.\.\.",
    re.IGNORECASE,
)
ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")

KEY_MAP: dict[str, str] = {
    "enter": Keys.RETURN,
    "return": Keys.RETURN,
    "tab": Keys.TAB,
    "escape": Keys.ESCAPE,
    "esc": Keys.ESCAPE,
    "backspace": Keys.BACKSPACE,
    "delete": Keys.DELETE,
    "space": Keys.SPACE,
    "arrowdown": Keys.ARROW_DOWN,
    "down": Keys.ARROW_DOWN,
    "arrowup": Keys.ARROW_UP,
    "up": Keys.ARROW_UP,
    "arrowleft": Keys.ARROW_LEFT,
    "left": Keys.ARROW_LEFT,
    "arrowright": Keys.ARROW_RIGHT,
    "right": Keys.ARROW_RIGHT,
    "pagedown": Keys.PAGE_DOWN,
    "pageup": Keys.PAGE_UP,
    "home": Keys.HOME,
    "end": Keys.END,
    "control": Keys.CONTROL,
    "ctrl": Keys.CONTROL,
    "meta": Keys.META,
    "cmd": Keys.META,
    "command": Keys.META,
    "alt": Keys.ALT,
    "option": Keys.ALT,
    "shift": Keys.SHIFT,
}


def sanitize_terminal_text(s: str) -> str:
    """Strip ANSI/OSC escapes and control chars so hostile pages cannot spoof terminal output."""
    s = ANSI_RE.sub("", s)
    return CTRL_RE.sub("", s)


def _find_geckodriver() -> str:
    found = shutil.which("geckodriver")
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / "geckodriver"
    if local_bin.exists():
        return str(local_bin)
    raise FileNotFoundError("geckodriver not found in PATH or ~/.local/bin/geckodriver")


def _extract_remote_val(res: Any) -> Any:
    """Extract Python primitive/list from Selenium BiDi script.evaluate/call_function response."""
    if not isinstance(res, dict):
        return res
    if res.get("type") == "exception" or "exceptionDetails" in res:
        details = res.get("exceptionDetails") or {}
        text = details.get("text") or str(details)
        raise RuntimeError(f"Browser script error: {text}")
    val = res.get("result", res)
    if not isinstance(val, dict):
        return val
    t = val.get("type")
    if t in ("string", "number", "boolean"):
        return val.get("value")
    if t in ("null", "undefined"):
        return None
    if t == "array":
        return val.get("value") or []
    return val


def _quote_js_pref(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(str(v))


def _fit_lines(lines: list[str], budget: int) -> int:
    used = 0
    for i, ln in enumerate(lines):
        used += len(ln) + 1
        if used > budget:
            return i
    return len(lines)


class TorBrowserController:
    """Owns one managed Tor daemon + one lazily launched WebDriver BiDi stock Tor Browser."""

    def __init__(self, session_name: str = "default", headless: bool = False, session_dir: Path | None = None) -> None:
        self.session_name = session_name
        self.headless = headless
        self.session_dir = session_dir or (Path.home() / ".tor-browser-agent" / "sessions" / session_name)
        self.shots_dir = self.session_dir / "shots"
        self.downloads_dir = self.session_dir / "downloads"
        self.tor = TorController(session_name=session_name)

        self.driver: webdriver.Firefox | None = None
        self._profile_tmp: Path | None = None

        # Monotonic sticky in-memory ref table (ZERO DOM mutation!)
        self._next_ref: int = 1
        self._node_to_ref: dict[tuple[str, str], str] = {}  # (context_id, shared_id) -> "eN"
        self._refs: dict[str, dict[str, Any]] = {}  # "eN" -> {context, shared_id, role, name, doc_url}
        self._prev_snapshot_refs: set[str] = set()
        self._last_snapshot_url: str = ""
        self._block_hinted_hosts: set[str] = set()
        self._site_config: dict[str, Any] = {}
        self._pace_seconds = 0.0
        self._last_navigation = 0.0

        # BiDi live event state
        self._ev_lock = threading.Lock()
        self._inflight: dict[str, float] = {}
        self._last_net: float = 0.0
        self._pending_dialog: dict[str, Any] | None = None
        self._dialog_log: list[str] = []
        self._console_errors: list[str] = []

    def configure(self, pace: float | None = None, site_config: dict[str, Any] | None = None) -> None:
        if pace is not None:
            if pace < 0:
                raise ValueError("pace must be nonnegative")
            self._pace_seconds = pace
        if site_config is not None:
            if not isinstance(site_config, dict):
                raise ValueError("site config must be an object")
            self._site_config = site_config

    def _pace_navigation(self) -> None:
        remaining = self._pace_seconds - (time.monotonic() - self._last_navigation)
        if remaining > 0:
            time.sleep(remaining)
        self._last_navigation = time.monotonic()

    def _health(self, url: str, title: str, body: str = "") -> dict[str, Any]:
        host = urlsplit(url).hostname or ""
        rules = self._site_config.get(host, {})
        if not isinstance(rules, dict):
            return {"blocked": False}
        for field, value in (("title", title), ("text", body)):
            patterns = rules.get(f"block_{field}", [])
            if isinstance(patterns, str):
                patterns = [patterns]
            for pattern in patterns:
                if re.search(pattern, value, re.IGNORECASE):
                    return {"blocked": True, "block_match": {"field": field, "pattern": pattern}}
        return {"blocked": False}

    def start_tor(self) -> None:
        if self.tor.socks_port == 0:
            self.tor.start(timeout=90.0)

    def start(self) -> None:
        """Start Tor + launch visible Tor Browser immediately."""
        self.start_tor()
        self._launch_browser()

    def _launch_browser(self) -> None:
        layout = find_tor_browser_layout()
        ff_bin = layout["firefox"]
        assert ff_bin is not None

        self.shots_dir.mkdir(parents=True, exist_ok=True)
        self.downloads_dir.mkdir(parents=True, exist_ok=True)

        options = Options()
        options.binary_location = str(ff_bin)
        options.enable_bidi = True
        options.unhandled_prompt_behavior = "ignore"
        if self.headless:
            options.add_argument("-headless")

        prefs: dict[str, Any] = {
            "torbrowser.settings.quickstart.enabled": True,
            "network.proxy.type": 1,
            "network.proxy.socks": "127.0.0.1",
            "network.proxy.socks_port": self.tor.socks_port,
            "network.proxy.socks_version": 5,
            "network.proxy.socks_remote_dns": True,
            "network.proxy.no_proxies_on": "",
            "network.dns.blockDotOnion": False,
            "network.security.ports.banned.override": f"{self.tor.socks_port},{self.tor.control_port}",
            "media.peerconnection.enabled": False,
            "browser.startup.homepage": "about:blank",
            "browser.startup.page": 0,
            "browser.shell.checkDefaultBrowser": False,
            "browser.aboutwelcome.enabled": False,
            "browser.startup.homepage_override.mstone": "ignore",
            "intl.language_notification.shown": True,
            "app.update.enabled": False,
            "dom.disable_beforeunload": True,
            "pdfjs.disabled": True,
            "browser.download.folderList": 2,
            "browser.download.dir": str(self.downloads_dir),
            "browser.download.useDownloadDir": True,
            "browser.download.manager.showWhenStarting": False,
        }

        # Clone stock Tor Browser profile.default if present so RFP/letterboxing/FPI stay intact
        prof_src = layout.get("profile_default")
        if prof_src and prof_src.exists():
            self._profile_tmp = Path(tempfile.mkdtemp(prefix=f"tb-profile-{self.session_name}-"))
            os.chmod(self._profile_tmp, 0o700)
            prof_dst = self._profile_tmp / "profile"
            shutil.copytree(prof_src, prof_dst, symlinks=True, ignore_dangling_symlinks=True)
            user_js = "\n".join(f'user_pref({json.dumps(k)}, {_quote_js_pref(v)});' for k, v in prefs.items()) + "\n"
            (prof_dst / "user.js").write_text(user_js, encoding="utf-8")
            options.add_argument("-profile")
            options.add_argument(str(prof_dst))
        else:
            for k, v in prefs.items():
                options.set_preference(k, v)

        env = os.environ.copy()
        # CRITICAL Tor Browser 16.0.4 fix: TorLauncherUtil checks env.exists("TOR_TRANSPROXY"), NOT =="1"!
        env.pop("TOR_TRANSPROXY", None)
        env["TOR_SKIP_LAUNCH"] = "1"
        env["TOR_SOCKS_HOST"] = "127.0.0.1"
        env["TOR_SOCKS_PORT"] = str(self.tor.socks_port)
        env["TOR_CONTROL_PORT"] = str(self.tor.control_port)
        if self.tor.cookie_path:
            env["TOR_CONTROL_COOKIE_AUTH_FILE"] = str(self.tor.cookie_path)

        if platform.system() == "Linux":
            if layout.get("tor"):
                tor_dir = str(layout["tor"].parent)
                env["LD_LIBRARY_PATH"] = f"{tor_dir}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
            fc = layout.get("fontconfig_dir")
            if fc:
                env["FONTCONFIG_PATH"] = str(fc)
                env["FONTCONFIG_FILE"] = str(fc / "fonts.conf")
            if "XAUTHORITY" not in env and "HOME" in env:
                env["XAUTHORITY"] = str(Path(env["HOME"]) / ".Xauthority")

        service = Service(executable_path=_find_geckodriver(), env=env)
        try:
            self.driver = webdriver.Firefox(service=service, options=options)
            self.driver.set_page_load_timeout(90)
            self.driver.set_script_timeout(30)
            try:
                # 1200x800 aligns cleanly with Tor Browser's 200x100 letterboxing grid
                self.driver.set_window_size(1220, 890)
            except WebDriverException:
                pass
            self._attach_bidi_handlers()
        except Exception:
            self._close_browser_only()
            raise

    def _attach_bidi_handlers(self) -> None:
        drv = self.driver
        if drv is None:
            return
        self._inflight.clear()
        self._pending_dialog = None
        self._dialog_log.clear()
        self._console_errors.clear()

        def _on_prompt_opened(ev: Any) -> None:
            ctx = getattr(ev, "context", None) or (ev.get("context") if isinstance(ev, dict) else None)
            ptype = getattr(ev, "type", None) or (ev.get("type") if isinstance(ev, dict) else "alert")
            msg = getattr(ev, "message", None) or (ev.get("message") if isinstance(ev, dict) else "")
            default = getattr(ev, "default_value", None) or (ev.get("defaultValue") if isinstance(ev, dict) else "")
            if ptype in ("alert", "beforeunload") and ctx:
                try:
                    drv.browsing_context.handle_user_prompt(context=ctx, accept=True)
                    with self._ev_lock:
                        self._dialog_log.append(f'[dialog {ptype}] "{sanitize_terminal_text(str(msg))[:200]}" (auto-accepted)')
                except Exception:
                    with self._ev_lock:
                        self._pending_dialog = {"context": ctx, "type": ptype, "message": str(msg), "default": str(default or "")}
            else:
                with self._ev_lock:
                    self._pending_dialog = {"context": ctx, "type": ptype, "message": str(msg), "default": str(default or "")}

        def _on_prompt_closed(_ev: Any) -> None:
            with self._ev_lock:
                self._pending_dialog = None

        def _on_req_sent(ev: Any) -> None:
            req = ev.get("request", {}) if isinstance(ev, dict) else getattr(ev, "request", {})
            rid = req.get("request") if isinstance(req, dict) else getattr(req, "request", None)
            if rid:
                with self._ev_lock:
                    self._inflight[str(rid)] = time.monotonic()
                    self._last_net = time.monotonic()

        def _on_req_done(ev: Any) -> None:
            req = ev.get("request", {}) if isinstance(ev, dict) else getattr(ev, "request", {})
            rid = req.get("request") if isinstance(req, dict) else getattr(req, "request", None)
            with self._ev_lock:
                if rid:
                    self._inflight.pop(str(rid), None)
                self._last_net = time.monotonic()

        try:
            drv.browsing_context.add_event_handler("user_prompt_opened", _on_prompt_opened)
            drv.browsing_context.add_event_handler("user_prompt_closed", _on_prompt_closed)
            drv.network.add_event_handler("before_request_sent", _on_req_sent)
            drv.network.add_event_handler("response_completed", _on_req_done)
            drv.network.add_event_handler("fetch_error", _on_req_done)
        except Exception:
            pass

        try:
            def _on_console(entry: Any) -> None:
                level = getattr(entry, "level", "") or ""
                if str(level).lower() == "error":
                    txt = getattr(entry, "text", "") or str(entry)
                    with self._ev_lock:
                        self._console_errors.append(sanitize_terminal_text(str(txt))[:240])
                        if len(self._console_errors) > 50:
                            del self._console_errors[:-50]

            drv.script.add_console_message_handler(_on_console)
        except Exception:
            pass

    def _browser_alive(self) -> bool:
        if self.driver is None:
            return False
        try:
            handles = self.driver.window_handles
            if not handles:
                return False
            if self.driver.current_window_handle not in handles:
                self.driver.switch_to.window(handles[-1])
            return True
        except (InvalidSessionIdException, NoSuchWindowException, WebDriverException):
            return False

    def _drv(self) -> webdriver.Firefox:
        self.start_tor()
        if not self._browser_alive():
            self._close_browser_only()
            self._refs.clear()
            self._node_to_ref.clear()
            self._prev_snapshot_refs.clear()
            self._launch_browser()
        assert self.driver is not None
        return self.driver

    def _active_context(self) -> str:
        drv = self._drv()
        return drv.current_window_handle

    def _call_fn(
        self,
        fn_decl: str,
        *,
        context: str | None = None,
        this_shared_id: str | None = None,
        arguments: list[dict[str, Any]] | None = None,
        sandbox: str | None = SANDBOX,
    ) -> Any:
        drv = self._drv()
        ctx = context or self._active_context()
        target: dict[str, Any] = {"context": ctx}
        if sandbox:
            target["sandbox"] = sandbox
        kwargs: dict[str, Any] = {
            "function_declaration": fn_decl,
            "await_promise": False,
            "target": target,
        }
        if this_shared_id:
            kwargs["this"] = {"sharedId": this_shared_id}
        if arguments:
            kwargs["arguments"] = arguments
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            return drv.script.call_function(**kwargs)

    def _check_dialog_gate(self) -> None:
        with self._ev_lock:
            dlg = self._pending_dialog
        if dlg:
            raise RuntimeError(
                f'Blocked by open "{dlg["type"]}" dialog: "{dlg["message"]}". '
                f"Run `tor-browser dialog accept` or `tor-browser dialog dismiss` first."
            )

    def _drain_dialogs_and_errors(self) -> tuple[list[str], list[str]]:
        with self._ev_lock:
            dlgs = list(self._dialog_log)
            self._dialog_log.clear()
            errs = list(self._console_errors)
            self._console_errors.clear()
        return dlgs, errs

    def _probe(self) -> dict[str, Any] | None:
        try:
            raw = _extract_remote_val(self._call_fn(PROBE_JS))
            return json.loads(raw) if isinstance(raw, str) else None
        except Exception:
            return None

    def _settle(self, cap_ms: int = 2200, quiet_ms: int = 120) -> dict[str, Any]:
        """Browser Use ax.py settle(): wait for DOM quiet + active network drain."""
        start = time.monotonic() * 1000.0
        limit = float(cap_ms)
        probe: dict[str, Any] | None = None

        while (time.monotonic() * 1000.0 - start) < limit:
            with self._ev_lock:
                if self._pending_dialog:
                    return {"why": "dialog", "probe": probe}
                now_s = time.monotonic()
                pending = sum(1 for t in self._inflight.values() if (now_s - t) < 1.8)
                net_quiet = ((now_s - self._last_net) * 1000.0) >= quiet_ms
            probe = self._probe()
            if probe is not None:
                if probe.get("ready") == "loading":
                    limit = max(limit, 4000.0)
                idle = min(float(probe.get("idle", 0)), time.monotonic() * 1000.0 - start)
                if probe.get("ready") != "loading" and idle >= quiet_ms and pending == 0 and net_quiet:
                    return {"why": "quiet", "probe": probe}
            time.sleep(0.05)
        return {"why": "cap", "probe": probe or self._probe()}

    def _classify_outcome(
        self,
        before_probe: dict[str, Any] | None,
        before_handles: list[str],
    ) -> dict[str, Any]:
        drv = self._drv()
        settled = self._settle()
        with self._ev_lock:
            pending_dlg = self._pending_dialog
        dlgs, errs = self._drain_dialogs_and_errors()
        if pending_dlg:
            res: dict[str, Any] = {
                "outcome": f'opened {pending_dlg["type"]} dialog: "{pending_dlg["message"]}"',
                "url": (before_probe or {}).get("url", ""),
                "title": (before_probe or {}).get("title", ""),
                "pending_dialog": pending_dlg,
            }
            if dlgs:
                res["dialogs"] = dlgs
            return res

        after_probe = settled.get("probe")
        after_handles = list(drv.window_handles)
        new_handles = [h for h in after_handles if h not in before_handles]
        new_tab_idx: int | None = None
        active_tab_idx: int | None = None

        outcome = "page changed"
        if new_handles:
            new_tab_idx = after_handles.index(new_handles[-1])
            try:
                active_tab_idx = after_handles.index(drv.current_window_handle)
            except ValueError:
                active_tab_idx = 0
            if active_tab_idx != new_tab_idx:
                outcome = (
                    f"opened new tab [{new_tab_idx}] "
                    f"(still on tab [{active_tab_idx}]; run `tor-browser tab {new_tab_idx}` to switch)"
                )
            else:
                outcome = f"opened new tab [{new_tab_idx}]"
        elif before_probe and after_probe:
            if after_probe.get("doc") != before_probe.get("doc") or after_probe.get("url") != before_probe.get("url"):
                outcome = f'navigated to {after_probe.get("url", drv.current_url)}'
            elif after_probe.get("n") != before_probe.get("n"):
                outcome = "page changed"
            else:
                outcome = "no change"

        res = {
            "outcome": outcome,
            "url": (after_probe or {}).get("url") or drv.current_url,
            "title": (after_probe or {}).get("title") or drv.title,
        }
        if new_tab_idx is not None:
            res["new_tab"] = new_tab_idx
            res["active_tab"] = active_tab_idx
        if dlgs:
            res["dialogs"] = dlgs
        if errs:
            res["console_errors"] = errs[-5:]
        if self._site_config:
            try:
                body = str(_extract_remote_val(self._call_fn("function(){ return document.body?.innerText.slice(0, 20000) || ''; }")))
            except Exception:
                body = ""
            res.update(self._health(res["url"], res["title"], body))
            if res["blocked"]:
                res.update(ok=False, error="Blocked page matched site configuration")
        return res

    # --- Public Commands ---

    def status(self, expect_title: str | None = None, expect_url: str | None = None) -> dict[str, Any]:
        tor_running = self.tor.socks_port > 0
        browser_open = self._browser_alive()
        bootstrap = "stopped"
        if tor_running:
            try:
                bootstrap = self.tor.get_bootstrap_status()
            except Exception as e:
                bootstrap = f"unknown ({e})"
        url, title, tab_count = "", "", 0
        if browser_open and self.driver is not None:
            try:
                url = self.driver.current_url
                title = self.driver.title
                tab_count = len(self.driver.window_handles)
            except Exception:
                pass
        expected = (not expect_title or expect_title in title) and (not expect_url or expect_url in url)
        body = ""
        if browser_open and self.driver is not None and self._site_config:
            try:
                body = str(_extract_remote_val(self._call_fn("function(){ return document.body?.innerText.slice(0, 20000) || ''; }")))
            except Exception:
                pass
        health = self._health(url, title, body)
        error = ("Blocked page matched site configuration" if health["blocked"] else
                 "Current page does not match expected title/URL" if not expected else None)
        return {
            "ok": bool(expected and not health["blocked"]),
            "error": error,
            "running": True,
            "session": self.session_name,
            "tor_running": tor_running,
            "browser_open": browser_open,
            "socks_addr": f"127.0.0.1:{self.tor.socks_port}" if tor_running else None,
            "bootstrap": bootstrap,
            "url": url,
            "title": title,
            "tab_count": tab_count,
            "expected": expected,
            **health,
        }

    def circuit(self) -> dict[str, Any]:
        self.start_tor()
        return {"ok": True, **self.tor.circuits()}

    def fetch(self, browser_session: bool = False, **kwargs: Any) -> dict[str, Any]:
        if browser_session and kwargs.get("new_circuit"):
            raise ValueError("fetch --session cannot be combined with --new-circuit")
        self.start_tor()
        self._pace_navigation()
        if browser_session:
            drv = self._drv()
            origin = urlsplit(drv.current_url)
            target = urlsplit(kwargs["url"])
            if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
                raise ValueError("fetch --session requires the current browser origin")
            cookies = [c for c in drv.get_cookies() if c.get("name") and c.get("domain", "").lstrip(".") == origin.hostname]
            headers = dict(kwargs.get("headers") or {})
            headers["Cookie"] = "; ".join(f'{c["name"]}={c["value"]}' for c in cookies)
            headers["User-Agent"] = str(_extract_remote_val(self._call_fn("function(){ return navigator.userAgent; }")))
            kwargs.update(headers=headers, allowed_origin=f"{origin.scheme}://{origin.netloc}", browser_session=True)
        result = self.tor.fetch(**kwargs)
        result.update(self._health(result.get("url", ""), result.get("title", ""), result.get("text", "")))
        if result["blocked"]:
            result.update(ok=False, error="Blocked response matched site configuration")
        return result

    def open(self, url: str, timeout: int = 90) -> dict[str, Any]:
        self._check_dialog_gate()
        drv = self._drv()
        clean = url.strip()
        if not clean.startswith(("http://", "https://", "about:", "file://", "view-source:", "data:")):
            clean = ("http://" if ".onion" in clean else "https://") + clean

        self.tor.clear_host_diag(clean)
        self._pace_navigation()
        old_timeout = 90
        timed_out = False
        nav_err: str | None = None
        try:
            drv.set_page_load_timeout(max(10, int(timeout)))
            try:
                drv.get(clean)
            except TimeoutException:
                timed_out = True
                try:
                    self._call_fn("function(){ window.stop(); }")
                except Exception:
                    pass
            except WebDriverException as exc:
                nav_err = str(exc).splitlines()[0]
        finally:
            try:
                drv.set_page_load_timeout(old_timeout)
            except Exception:
                pass

        diag = self.tor.diagnose_host(clean)
        cur_url = ""
        title = ""
        try:
            cur_url = drv.current_url
            title = drv.title
        except Exception:
            pass

        is_neterror = cur_url.startswith("about:neterror") or (nav_err is not None)
        if is_neterror:
            msg = nav_err or f"Browser navigation error ({cur_url})"
            if diag:
                msg = f"{msg} | Tor: {diag}"
            return {"ok": False, "error": msg, "url": cur_url, "title": title}

        # Brief settle on successful load
        self._settle(cap_ms=1500, quiet_ms=100)
        dlgs, errs = self._drain_dialogs_and_errors()
        msg = "Page load timed out (stopped and returned partial page)." if timed_out else "Opened page."
        if timed_out and diag:
            msg += f" Tor: {diag}"
        out: dict[str, Any] = {"ok": True, "message": msg, "url": cur_url, "title": title}
        try:
            body = str(_extract_remote_val(self._call_fn("function(){ return document.body?.innerText.slice(0, 20000) || ''; }")))
        except Exception:
            body = ""
        out.update(self._health(cur_url, title, body))
        if out["blocked"]:
            out["ok"] = False
            out["error"] = "Blocked page matched site configuration"
        if dlgs:
            out["dialogs"] = dlgs
        if errs:
            out["console_errors"] = errs[-5:]
        return out

    def snapshot(
        self,
        interactive_only: bool = False,
        max_chars: int = 6000,
        selector: str | None = None,
        viewport_only: bool = False,
        structured: bool = False,
    ) -> dict[str, Any]:
        if structured:
            return self.structured_snapshot(selector=selector)
        self._check_dialog_gate()
        drv = self._drv()
        top_ctx = self._active_context()
        self._settle(cap_ms=1800, quiet_ms=100)

        # Walk top frame + child iframes via WebDriver BiDi get_tree()
        frames: list[tuple[str, str, int]] = []  # (ctx_id, url, depth)
        try:
            tree = drv.browsing_context.get_tree(root=top_ctx, max_depth=3)

            def _collect(nodes: list[Any], depth: int) -> None:
                for info in nodes or []:
                    if len(frames) >= 9:
                        return
                    frames.append((info.context, info.url or "", depth))
                    if info.children:
                        _collect(info.children, depth + 1)

            _collect(tree, 0)
        except Exception:
            frames = [(top_ctx, drv.current_url, 0)]

        cur_url = drv.current_url
        same_url = cur_url == self._last_snapshot_url
        prev_refs = set(self._prev_snapshot_refs) if same_url else set()
        if not same_url:
            self._node_to_ref.clear()
            self._refs.clear()

        current_refs: set[str] = set()
        lines: list[str] = []
        top_meta: dict[str, Any] = {"url": cur_url, "title": drv.title, "viewport": [0, 0], "scrollY": 0, "maxScroll": 0}
        modal_scoped = False

        for f_idx, (f_ctx, f_url, _depth) in enumerate(frames):
            try:
                args = [
                    {"type": "boolean", "value": bool(interactive_only)},
                    {"type": "string", "value": selector} if (selector and f_idx == 0) else {"type": "null"},
                    {"type": "boolean", "value": bool(viewport_only)},
                ]
                raw_res = self._call_fn(SNAPSHOT_WALK_FN, context=f_ctx, arguments=args)
                arr = _extract_remote_val(raw_res)
                if not isinstance(arr, list) or not arr:
                    continue
                meta_str = _extract_remote_val(arr[0])
                if not isinstance(meta_str, str):
                    continue
                meta = json.loads(meta_str)
                node_items = arr[1:]
            except Exception:
                continue

            if f_idx == 0:
                top_meta = meta
                modal_scoped = bool(meta.get("modalScoped"))
            elif meta.get("items"):
                lines.append(f"--- iframe {sanitize_terminal_text(f_url)[:120]} ---")

            for item in meta.get("items", []):
                kind = item.get("kind")
                if kind == "heading":
                    hashes = "#" * min(3, max(1, int(item.get("level", 2))))
                    lines.append(f"{hashes} {sanitize_terminal_text(item.get('text', ''))}")
                elif kind == "text":
                    lines.append(sanitize_terminal_text(item.get("text", "")))
                elif kind == "control":
                    idx = int(item["idx"])
                    shared_id = None
                    if 0 <= idx < len(node_items) and isinstance(node_items[idx], dict):
                        shared_id = node_items[idx].get("sharedId")
                    if not shared_id:
                        continue
                    key = (f_ctx, shared_id)
                    ref = self._node_to_ref.get(key)
                    if not ref:
                        ref = f"e{self._next_ref}"
                        self._next_ref += 1
                        self._node_to_ref[key] = ref
                    current_refs.add(ref)
                    is_new = bool(prev_refs) and (ref not in prev_refs)
                    role = item.get("role", "button")
                    name = sanitize_terminal_text(item.get("name", ""))
                    val = sanitize_terminal_text(item.get("value", ""))
                    states = item.get("states") or []
                    href = sanitize_terminal_text(item.get("href", ""))
                    opts = item.get("options")
                    hint = sanitize_terminal_text(item.get("hint", ""))

                    self._refs[ref] = {
                        "context": f_ctx,
                        "shared_id": shared_id,
                        "role": role,
                        "name": name,
                        "url": cur_url,
                    }

                    prefix = "*" if is_new else ""
                    parts = [f"{prefix}@{ref}", f"[{role}]"]
                    if name:
                        parts.append(json.dumps(name, ensure_ascii=False))
                    if val:
                        parts.append(f"= {json.dumps(val, ensure_ascii=False)}")
                    if states:
                        parts.append(" ".join(states))
                    if hint:
                        parts.append(f"({hint})")
                    if href:
                        parts.append(f"-> {href}")
                    if opts:
                        parts.append("options: " + " | ".join(opts))
                    lines.append(" ".join(parts))

        # Garbage-collect refs from previous snapshot no longer present
        self._prev_snapshot_refs = current_refs
        self._last_snapshot_url = cur_url
        stale_keys = [k for k, r in self._node_to_ref.items() if r not in current_refs]
        for k in stale_keys:
            r = self._node_to_ref.pop(k)
            self._refs.pop(r, None)

        # 80/20 head+tail truncation (keeps bottom Submit/Next buttons!)
        budget = max(500, int(max_chars))
        if _fit_lines(lines, budget) < len(lines):
            head_n = _fit_lines(lines, int(budget * 0.8))
            tail_n = _fit_lines(list(reversed(lines)), int(budget * 0.2))
            cut = max(0, len(lines) - head_n - tail_n)
            if cut > 0:
                lines = [
                    *lines[:head_n],
                    f"... {cut} lines omitted (80/20 truncation; pass --max-chars {budget * 3} to see more) ...",
                    *lines[len(lines) - tail_n :],
                ]

        dlgs, errs = self._drain_dialogs_and_errors()
        body_text = "\n".join(lines) if lines else "(empty page — try `tor-browser screenshot` to inspect visually)"

        # Inline block-page hint once per host
        hint_msg = ""
        host = cur_url.split("/")[2] if "://" in cur_url else ""
        if host and host not in self._block_hinted_hosts and BLOCK_PAGE_RE.search(body_text):
            self._block_hinted_hosts.add(host)
            hint_msg = "Possible exit-node block detected. Try `tor-browser new-circuit`."

        vp = top_meta.get("viewport") or [0, 0]
        scroll_y = int(top_meta.get("scrollY", 0))
        max_scroll = int(top_meta.get("maxScroll", 0))
        pct = int((scroll_y / max_scroll) * 100) if max_scroll > 0 else 0

        out: dict[str, Any] = {
            "ok": True,
            "url": top_meta.get("url") or cur_url,
            "title": sanitize_terminal_text(top_meta.get("title") or drv.title),
            "viewport": f"{vp[0]}x{vp[1]}",
            "scroll": f"{scroll_y}/{max_scroll}px ({pct}%)",
            "ref_count": len(current_refs),
            "modal_scoped": modal_scoped,
            "content": body_text,
        }
        if dlgs:
            out["dialogs"] = dlgs
        if errs:
            out["console_errors"] = errs[-5:]
        if hint_msg:
            out["hint"] = hint_msg
        out.update(self._health(out["url"], out["title"], body_text))
        if out["blocked"]:
            out.update(ok=False, error="Blocked page matched site configuration")
        return out

    def structured_snapshot(self, selector: str | None = None) -> dict[str, Any]:
        """Machine-readable DOM inventory, independent of human snapshot truncation."""
        script = """function(selector) {
          const root = selector ? document.querySelector(selector) : document.documentElement;
          if (!root) throw Error('Snapshot selector not found');
          const elements = [root, ...root.querySelectorAll('*')].map((el) => {
            const r = el.getBoundingClientRect();
            return {tag: el.localName, text: (el.innerText || '').trim(),
              title: el.getAttribute('title') || '', href: el.getAttribute('href') || '',
              bounds: {x:r.x, y:r.y, width:r.width, height:r.height}};
          });
          return JSON.stringify({url:location.href, title:document.title, elements});
        }"""
        raw = _extract_remote_val(self._call_fn(script, arguments=[{"type": "string", "value": selector}] if selector else [{"type": "null"}]))
        out = {"ok": True, **json.loads(raw)}
        body = " ".join(element.get("text", "") for element in out["elements"] if element.get("tag") == "body")
        out.update(self._health(out["url"], out["title"], body[:20000]))
        if out["blocked"]:
            out.update(ok=False, error="Blocked page matched site configuration")
        return out

    def screenshot(self, path: str | None = None, full_page: bool = False, annotate: bool = False, region: list[float] | None = None) -> dict[str, Any]:
        if full_page and region:
            raise ValueError("--full and --region cannot be combined")
        drv = self._drv()
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        out_path = Path(path).expanduser().resolve() if path else (self.shots_dir / "latest.png")
        out_path.parent.mkdir(parents=True, exist_ok=True)

        top_ctx = self._active_context()
        annotated = False
        if annotate:
            # Ensure fresh refs if none exist
            if not self._refs:
                self.snapshot(interactive_only=True, viewport_only=True)
            top_pairs = [
                (ref, info["shared_id"])
                for ref, info in self._refs.items()
                if info.get("context") == top_ctx
            ][:80]
            if top_pairs:
                labels = [p[0] for p in top_pairs]
                args: list[dict[str, Any]] = [{"type": "string", "value": json.dumps(labels)}]
                args.extend({"sharedId": p[1]} for p in top_pairs)
                try:
                    self._call_fn(ANNOTATE_JS, context=top_ctx, arguments=args)
                    annotated = True
                except Exception:
                    annotated = False

        try:
            if full_page:
                drv.save_full_page_screenshot(str(out_path))
            else:
                drv.save_screenshot(str(out_path))
        finally:
            if annotated:
                try:
                    self._call_fn(UNANNOTATE_JS, context=top_ctx)
                except Exception:
                    pass

        try:
            dims = _extract_remote_val(self._call_fn("function(){ return JSON.stringify([window.innerWidth, window.innerHeight]); }"))
            w, h = json.loads(dims)
        except Exception:
            sz = drv.get_window_size()
            w, h = int(sz.get("width", 0)), int(sz.get("height", 0))

        pixel_width = pixel_height = 0
        if region:
            from PIL import Image
            with Image.open(out_path) as image:
                if w <= 0 or h <= 0:
                    raise RuntimeError("Cannot map CSS region without viewport size")
                x, y, rw, rh = map(float, region)
                if rw <= 0 or rh <= 0:
                    raise ValueError("Region width and height must be positive")
                sx, sy = image.width / w, image.height / h
                box = (max(0, round(x * sx)), max(0, round(y * sy)),
                       min(image.width, round((x + rw) * sx)), min(image.height, round((y + rh) * sy)))
                if box[2] <= box[0] or box[3] <= box[1]:
                    raise ValueError("Region is outside the viewport")
                crop = image.crop(box)
                pixel_width, pixel_height = crop.size
                crop.save(out_path)
        else:
            from PIL import Image
            with Image.open(out_path) as image:
                pixel_width, pixel_height = image.size

        return {
            "ok": True,
            "path": str(out_path),
            "width": int(w),
            "height": int(h),
            "pixel_width": pixel_width,
            "pixel_height": pixel_height,
            "annotated": annotated,
            "url": drv.current_url,
            "title": drv.title,
        }

    def _resolve_ref(self, ref: str) -> tuple[str, dict[str, Any]]:
        clean = ref.strip().lstrip("@")
        m = re.search(r"ref=(e\d+)", clean)
        if m:
            clean = m.group(1)
        info = self._refs.get(clean)
        if not info:
            if not self._refs:
                raise ValueError(f"No snapshot captured yet. Run `tor-browser snapshot` before using @{clean}.")
            raise ValueError(f"Ref @{clean} not found in current snapshot. Run `tor-browser snapshot` to refresh refs.")
        return clean, info

    def _check_point(self, ctx: str, shared_id: str, editable_cover: bool = False) -> dict[str, Any]:
        """Browser Use POINT_JS + CENTER_JS 2-step occlusion & actionability check."""
        raw = _extract_remote_val(
            self._call_fn(
                POINT_JS,
                context=ctx,
                this_shared_id=shared_id,
                arguments=[{"type": "boolean", "value": editable_cover}],
            )
        )
        p = json.loads(raw)
        if p.get("err"):
            raise RuntimeError(p["err"])
        if p.get("needScroll") or p.get("covered"):
            self._call_fn(CENTER_JS, context=ctx, this_shared_id=shared_id)
            raw = _extract_remote_val(
                self._call_fn(
                    POINT_JS,
                    context=ctx,
                    this_shared_id=shared_id,
                    arguments=[{"type": "boolean", "value": editable_cover}],
                )
            )
            p = json.loads(raw)
            if p.get("err"):
                raise RuntimeError(p["err"])
        return p

    def _perform_actions_raced(self, ctx: str, actions: list[dict[str, Any]], timeout: float = 15.0) -> None:
        """Run BiDi input.perform_actions raced against user_prompt_opened (never hang on confirm/prompt!)."""
        drv = self._drv()
        done = threading.Event()
        err_box: list[BaseException] = []

        def _worker() -> None:
            try:
                drv.input.perform_actions(context=ctx, actions=actions)
            except BaseException as exc:
                err_box.append(exc)
            finally:
                done.set()

        threading.Thread(target=_worker, daemon=True).start()
        deadline = time.monotonic() + timeout
        while not done.is_set() and time.monotonic() < deadline:
            with self._ev_lock:
                if self._pending_dialog is not None:
                    return
            done.wait(0.03)
        with self._ev_lock:
            if self._pending_dialog is not None:
                return
        if err_box:
            raise err_box[0]
        if not done.is_set():
            raise TimeoutError("Timed out waiting for browser input action")

    def click(
        self,
        ref: str | None = None,
        x: int | None = None,
        y: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        self._check_dialog_gate()
        drv = self._drv()
        self._pace_navigation()
        before_probe = self._probe()
        before_handles = list(drv.window_handles)

        if x is not None and y is not None:
            ctx = self._active_context()
            self._perform_actions_raced(
                ctx,
                [
                    {
                        "type": "pointer",
                        "id": "mouse",
                        "parameters": {"pointerType": "mouse"},
                        "actions": [
                            {"type": "pointerMove", "x": int(x), "y": int(y), "origin": "viewport"},
                            {"type": "pointerDown", "button": 0},
                            {"type": "pointerUp", "button": 0},
                        ],
                    }
                ],
            )
            out = self._classify_outcome(before_probe, before_handles)
            return {"ok": True, "message": f"Clicked ({x}, {y}) -> {out['outcome']}", **out}

        if not ref:
            raise ValueError("Provide either a ref (@e3) or --xy X Y.")

        clean, info = self._resolve_ref(ref)
        ctx = info["context"]
        sid = info["shared_id"]

        if not force:
            p = self._check_point(ctx, sid, editable_cover=False)
            if p.get("covered"):
                raise RuntimeError(
                    f"Target @{clean} covered by {p.get('blocker', 'another element')}; "
                    f"nothing was clicked (resolve the overlay or pass --force)."
                )
        else:
            self._call_fn(CENTER_JS, context=ctx, this_shared_id=sid)

        # Native BiDi trusted click on sharedId (ZERO DOM mutation, works across iframes!)
        try:
            self._perform_actions_raced(
                ctx,
                [
                    {
                        "type": "pointer",
                        "id": "mouse",
                        "parameters": {"pointerType": "mouse"},
                        "actions": [
                            {"type": "pointerMove", "x": 0, "y": 0, "origin": {"type": "element", "element": {"sharedId": sid}}},
                            {"type": "pointerDown", "button": 0},
                            {"type": "pointerUp", "button": 0},
                        ],
                    }
                ],
            )
        except Exception:
            if force:
                self._call_fn("function(){ this.click(); }", context=ctx, this_shared_id=sid)
            else:
                raise

        out = self._classify_outcome(before_probe, before_handles)
        desc = f'@{clean} [{info["role"]}]' + (f' "{info["name"][:40]}"' if info.get("name") else "")
        return {"ok": True, "message": f"Clicked {desc} -> {out['outcome']}", **out}

    def hover(self, ref: str) -> dict[str, Any]:
        self._check_dialog_gate()
        drv = self._drv()
        clean, info = self._resolve_ref(ref)
        ctx, sid = info["context"], info["shared_id"]
        self._call_fn(CENTER_JS, context=ctx, this_shared_id=sid)
        before_probe = self._probe()
        before_handles = list(drv.window_handles)
        drv.input.perform_actions(
            context=ctx,
            actions=[
                {
                    "type": "pointer",
                    "id": "mouse",
                    "parameters": {"pointerType": "mouse"},
                    "actions": [
                        {"type": "pointerMove", "x": 0, "y": 0, "origin": {"type": "element", "element": {"sharedId": sid}}}
                    ],
                }
            ],
        )
        out = self._classify_outcome(before_probe, before_handles)
        return {"ok": True, "message": f"Hovered @{clean} -> {out['outcome']}", **out}

    def _send_bidi_keys(self, ctx: str, text: str) -> None:
        drv = self._drv()
        actions: list[dict[str, Any]] = []
        for ch in text:
            actions.append({"type": "keyDown", "value": ch})
            actions.append({"type": "keyUp", "value": ch})
        if actions:
            drv.input.perform_actions(context=ctx, actions=[{"type": "key", "id": "kbd", "actions": actions}])

    def _send_bidi_chord(self, ctx: str, keys: list[str]) -> None:
        drv = self._drv()
        actions: list[dict[str, Any]] = []
        for k in keys:
            actions.append({"type": "keyDown", "value": k})
        for k in reversed(keys):
            actions.append({"type": "keyUp", "value": k})
        drv.input.perform_actions(context=ctx, actions=[{"type": "key", "id": "kbd", "actions": actions}])

    def fill(self, ref: str, text: str, submit: bool = False, clear: bool = True, button: str | None = None) -> dict[str, Any]:
        if submit and button:
            raise ValueError("Use either --submit or --button")
        self._check_dialog_gate()
        drv = self._drv()
        clean, info = self._resolve_ref(ref)
        ctx, sid = info["context"], info["shared_id"]
        before_probe = self._probe()
        before_handles = list(drv.window_handles)

        kind = json.loads(_extract_remote_val(self._call_fn(KIND_JS, context=ctx, this_shared_id=sid)))
        if kind.get("err"):
            raise RuntimeError(kind["err"])

        tag = kind.get("tag", "")
        itype = kind.get("type", "")

        # Branch A: native <select> -> SELECT_JS (never click native select popups)
        if tag == "SELECT":
            res = json.loads(
                _extract_remote_val(
                    self._call_fn(SELECT_JS, context=ctx, this_shared_id=sid, arguments=[{"type": "string", "value": text}])
                )
            )
            if res.get("err"):
                raise RuntimeError(res["err"])
            out = self._classify_outcome(before_probe, before_handles)
            return {"ok": True, "message": f'Selected "{res["label"]}" on @{clean} -> {out["outcome"]}', **out}

        # Branch B: native date/time inputs -> DATE_JS
        if tag == "INPUT" and itype in NATIVE_DATE_TYPES:
            res = json.loads(
                _extract_remote_val(
                    self._call_fn(DATE_JS, context=ctx, this_shared_id=sid, arguments=[{"type": "string", "value": text}])
                )
            )
            if res.get("err"):
                raise RuntimeError(res["err"])
            out = self._classify_outcome(before_probe, before_handles)
            return {"ok": True, "message": f'Set @{clean} = "{text}" -> {out["outcome"]}', **out}

        # Branch C: regular text/textarea/contenteditable
        p = self._check_point(ctx, sid, editable_cover=True)
        if p.get("covered"):
            raise RuntimeError(f"Target @{clean} covered by {p.get('blocker', 'another element')}; nothing was typed.")

        drv.input.perform_actions(
            context=ctx,
            actions=[
                {
                    "type": "pointer",
                    "id": "mouse",
                    "parameters": {"pointerType": "mouse"},
                    "actions": [
                        {"type": "pointerMove", "x": 0, "y": 0, "origin": {"type": "element", "element": {"sharedId": sid}}},
                        {"type": "pointerDown", "button": 0},
                        {"type": "pointerUp", "button": 0},
                    ],
                }
            ],
        )

        moved = bool(_extract_remote_val(self._call_fn(MOVED_JS, context=ctx, this_shared_id=sid)))
        if not moved:
            self._call_fn("function(){ if (this.focus) this.focus(); }", context=ctx, this_shared_id=sid)

        if clear:
            mod = Keys.META if platform.system() == "Darwin" else Keys.CONTROL
            self._send_bidi_chord(ctx, [mod, "a"])
            self._send_bidi_chord(ctx, [Keys.BACKSPACE])

        if text:
            if len(text) <= 80:
                self._send_bidi_keys(ctx, text)
            else:
                # Fast set prefix + real last keystroke for autocomplete/validation triggers
                if not moved:
                    self._call_fn(
                        SET_VALUE_FALLBACK_JS,
                        context=ctx,
                        this_shared_id=sid,
                        arguments=[{"type": "string", "value": text[:-1]}],
                    )
                    self._send_bidi_keys(ctx, text[-1])
                else:
                    self._send_bidi_keys(ctx, text)

        # Readback verification (Browser Use ax.py pattern)
        actual = _extract_remote_val(
            self._call_fn(ACTIVE_VALUE_JS, context=ctx)
            if moved
            else self._call_fn(VALUE_JS, context=ctx, this_shared_id=sid)
        )
        if clear and not moved and isinstance(actual, str) and actual != text and len(text) > 0:
            # React/Vue controlled-input fallback if keyboard typing didn't stick
            self._call_fn(
                SET_VALUE_FALLBACK_JS,
                context=ctx,
                this_shared_id=sid,
                arguments=[{"type": "string", "value": text}],
            )
            actual = _extract_remote_val(self._call_fn(VALUE_JS, context=ctx, this_shared_id=sid))

        if submit:
            self._pace_navigation()
            self._send_bidi_chord(ctx, [Keys.RETURN])

        if button:
            clicked = self.click(button)
            return {"ok": clicked["ok"], "message": f"Filled @{clean}, clicked {button}: {clicked['message']}", **{k: v for k, v in clicked.items() if k not in ("ok", "message")}}

        out = self._classify_outcome(before_probe, before_handles)
        shown = f"<{len(text)} chars, hidden>" if itype == "password" else json.dumps(text, ensure_ascii=False)
        note = " (into overlay input)" if moved else ""
        if not submit and isinstance(actual, str) and actual != text and itype != "password":
            note += f" (field now shows {json.dumps(actual[:80], ensure_ascii=False)})"
        suffix = " + Enter" if submit else ""
        return {"ok": True, "message": f"Filled @{clean} = {shown}{suffix}{note} -> {out['outcome']}", **out}

    def select(self, ref: str, value: str) -> dict[str, Any]:
        return self.fill(ref, value, submit=False, clear=True)

    def upload(self, ref: str, file_path: str) -> dict[str, Any]:
        self._check_dialog_gate()
        drv = self._drv()
        p = Path(file_path).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"File not found: {p}")
        clean, info = self._resolve_ref(ref)
        ctx, sid = info["context"], info["shared_id"]
        kind = json.loads(_extract_remote_val(self._call_fn(KIND_JS, context=ctx, this_shared_id=sid)))
        if kind.get("tag") != "INPUT" or kind.get("type") != "file":
            raise ValueError(f"@{clean} is not an <input type=file>.")
        before_probe = self._probe()
        before_handles = list(drv.window_handles)
        WebElement(drv, sid).send_keys(str(p))
        out = self._classify_outcome(before_probe, before_handles)
        return {"ok": True, "message": f"Uploaded {p.name} to @{clean} -> {out['outcome']}", **out}

    def press(self, key: str) -> dict[str, Any]:
        self._check_dialog_gate()
        drv = self._drv()
        ctx = self._active_context()
        before_probe = self._probe()
        before_handles = list(drv.window_handles)

        parts = [p.strip() for p in key.split("+") if p.strip()]
        mapped = [KEY_MAP.get(p.lower(), p) for p in parts]
        self._send_bidi_chord(ctx, mapped)
        out = self._classify_outcome(before_probe, before_handles)
        return {"ok": True, "message": f"Pressed {key} -> {out['outcome']}", **out}

    def scroll(self, direction: str = "down", px: int = 650) -> dict[str, Any]:
        self._check_dialog_gate()
        if direction == "top":
            fn = "function(){ window.scrollTo(0, 0); return JSON.stringify([Math.round(window.scrollY), Math.max(0, document.documentElement.scrollHeight - window.innerHeight)]); }"
        elif direction == "bottom":
            fn = "function(){ window.scrollTo(0, document.documentElement.scrollHeight); return JSON.stringify([Math.round(window.scrollY), Math.max(0, document.documentElement.scrollHeight - window.innerHeight)]); }"
        else:
            delta = int(px) if direction == "down" else -int(px)
            fn = f"function(){{ window.scrollBy(0, {delta}); return JSON.stringify([Math.round(window.scrollY), Math.max(0, document.documentElement.scrollHeight - window.innerHeight)]); }}"
        raw = _extract_remote_val(self._call_fn(fn))
        sy, ms = json.loads(raw) if isinstance(raw, str) else (0, 0)
        pct = int((sy / ms) * 100) if ms > 0 else 0
        return {"ok": True, "message": f"Scrolled {direction} (scroll: {sy}/{ms}px, {pct}%)."}

    def wait_for(
        self,
        *,
        seconds: float | None = None,
        texts: list[str] | None = None,
        selector: str | None = None,
        url_substr: str | None = None,
        load: bool = False,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        if seconds is not None and not (texts or selector or url_substr or load):
            time.sleep(max(0.0, float(seconds)))
            return {"ok": True, "message": f"Waited {seconds:.1f}s."}

        drv = self._drv()
        deadline = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < deadline:
            if load:
                p = self._probe()
                if p and p.get("ready") == "complete":
                    return {"ok": True, "message": f'Page loaded ({p.get("url")}).', "url": p.get("url"), "title": p.get("title")}
            if url_substr:
                cur = drv.current_url
                if url_substr in cur:
                    return {"ok": True, "message": f"URL matched {url_substr!r}: {cur}", "url": cur, "title": drv.title}
            if selector:
                hit = _extract_remote_val(
                    self._call_fn(
                        "function(s){ return !!document.querySelector(s); }",
                        arguments=[{"type": "string", "value": selector}],
                    )
                )
                if hit:
                    return {"ok": True, "message": f"Selector {selector!r} appeared.", "url": drv.current_url, "title": drv.title}
            if texts:
                # Multi-string OR match across main frame + child frames
                top_ctx = self._active_context()
                ctxs = [top_ctx]
                try:
                    tree = drv.browsing_context.get_tree(root=top_ctx, max_depth=2)
                    for info in tree:
                        for ch in info.children or []:
                            ctxs.append(ch.context)
                except Exception:
                    pass
                for c in ctxs:
                    try:
                        body = _extract_remote_val(
                            self._call_fn("function(){ return document.body ? (document.body.innerText || '') : ''; }", context=c)
                        )
                        if isinstance(body, str):
                            for needle in texts:
                                if needle in body:
                                    return {"ok": True, "message": f"Matched text {needle!r}.", "url": drv.current_url, "title": drv.title}
                    except Exception:
                        pass
            time.sleep(0.25)

        hint = " (Note: --text matching is case-sensitive.)" if texts else ""
        raise TimeoutError(f"Timed out after {timeout:.0f}s waiting for condition.{hint}")

    def dialog(self, action: str, text: str | None = None) -> dict[str, Any]:
        drv = self._drv()
        with self._ev_lock:
            dlg = self._pending_dialog
        ctx = (dlg or {}).get("context") or self._active_context()
        accept = action.lower() == "accept"
        kwargs: dict[str, Any] = {"context": ctx, "accept": accept}
        if text is not None and accept:
            kwargs["user_text"] = text
        drv.browsing_context.handle_user_prompt(**kwargs)
        with self._ev_lock:
            self._pending_dialog = None
        return {"ok": True, "message": f"Dialog {'accepted' if accept else 'dismissed'}."}

    def eval_js(self, expr: str, retry_safe: bool = False) -> dict[str, Any]:
        self._check_dialog_gate()
        # Try as expression first; fall back to function body if it uses statements/return
        used_body = False
        try:
            raw = _extract_remote_val(
                self._call_fn(
                    f"function(){{ const __r = ({expr}); return __r === undefined ? '__TB_UNDEFINED__' : JSON.stringify(__r); }}"
                )
            )
        except RuntimeError as exc:
            if "SyntaxError" not in str(exc):
                raise
            if retry_safe:
                try:
                    raw = _extract_remote_val(self._call_fn(
                        f"function(){{ const __r = ({expr}); return __r === undefined ? '__TB_UNDEFINED__' : JSON.stringify(__r); }}"))
                except RuntimeError as retry_exc:
                    if "SyntaxError" not in str(retry_exc):
                        raise
                    used_body = True
            else:
                used_body = True
            if used_body:
                raw = _extract_remote_val(self._call_fn(
                    f"function(){{ const __r = (function(){{ {expr} }})(); return __r === undefined ? '__TB_UNDEFINED__' : JSON.stringify(__r); }}"))
        if raw == "__TB_UNDEFINED__":
            msg = (
                "undefined (statement body had no `return`; add `return ...` or pass an expression)"
                if used_body
                else "undefined"
            )
            return {"ok": True, "result": None, "undefined": True, "message": msg}
        val = json.loads(raw) if isinstance(raw, str) else raw
        return {"ok": True, "result": val, "undefined": False}

    def back(self) -> dict[str, Any]:
        self._check_dialog_gate()
        drv = self._drv()
        self._pace_navigation()
        try:
            drv.back()
        except TimeoutException:
            pass
        self._settle(cap_ms=1500, quiet_ms=100)
        return {"ok": True, "message": "Navigated back.", "url": drv.current_url, "title": drv.title}

    def forward(self) -> dict[str, Any]:
        self._check_dialog_gate()
        drv = self._drv()
        self._pace_navigation()
        try:
            drv.forward()
        except TimeoutException:
            pass
        self._settle(cap_ms=1500, quiet_ms=100)
        return {"ok": True, "message": "Navigated forward.", "url": drv.current_url, "title": drv.title}

    def reload(self) -> dict[str, Any]:
        self._check_dialog_gate()
        drv = self._drv()
        self._pace_navigation()
        try:
            drv.refresh()
        except TimeoutException:
            pass
        self._settle(cap_ms=1500, quiet_ms=100)
        return {"ok": True, "message": "Reloaded page.", "url": drv.current_url, "title": drv.title}

    def tabs(self) -> dict[str, Any]:
        drv = self._drv()
        current = drv.current_window_handle
        out = []
        try:
            for i, h in enumerate(drv.window_handles):
                drv.switch_to.window(h)
                out.append({"index": i, "active": h == current, "url": drv.current_url, "title": drv.title})
        finally:
            try:
                drv.switch_to.window(current)
            except Exception:
                pass
        return {"ok": True, "tabs": out}

    def new_tab(self, url: str | None = None) -> dict[str, Any]:
        drv = self._drv()
        # Open blank first, then navigate (avoids about:blank readyState race)
        drv.switch_to.new_window("tab")
        if url:
            return self.open(url)
        return {"ok": True, "message": "Opened new tab.", "url": drv.current_url, "title": drv.title}

    def switch_tab(self, index: int) -> dict[str, Any]:
        drv = self._drv()
        handles = drv.window_handles
        if index < 0 or index >= len(handles):
            raise ValueError(f"Tab index {index} out of range (0..{len(handles) - 1}).")
        drv.switch_to.window(handles[index])
        return {"ok": True, "message": f"Switched to tab [{index}].", "url": drv.current_url, "title": drv.title}

    def close_tab(self, index: int | None = None) -> dict[str, Any]:
        drv = self._drv()
        handles = drv.window_handles
        if len(handles) <= 1:
            raise ValueError("Cannot close the last remaining tab. Use `tor-browser close` to shut down.")
        if index is not None:
            if index < 0 or index >= len(handles):
                raise ValueError(f"Tab index {index} out of range.")
            drv.switch_to.window(handles[index])
        drv.close()
        drv.switch_to.window(drv.window_handles[-1])
        return {"ok": True, "message": "Closed tab.", "url": drv.current_url, "title": drv.title}

    def new_circuit(self, clear_state: bool = False) -> dict[str, Any]:
        self.start_tor()
        if clear_state and self._browser_alive() and self.driver is not None:
            try:
                self.driver.delete_all_cookies()
                self._call_fn("function(){ try{ localStorage.clear(); sessionStorage.clear(); }catch{} }")
            except Exception:
                pass
        msg = self.tor.new_circuit(close_built=clear_state)
        if clear_state:
            msg += " Cleared browser cookies/storage."
        return {"ok": True, "message": msg}

    def cookies(self, action: str, path: str) -> dict[str, Any]:
        drv = self._drv()
        origin = urlsplit(drv.current_url)
        if origin.scheme not in ("http", "https") or not origin.hostname:
            raise ValueError("Open the target site before saving or restoring cookies")
        dest = Path(path).expanduser().resolve()
        if action == "save":
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = {"origin": f"{origin.scheme}://{origin.netloc}", "cookies": drv.get_cookies()}
            tmp = dest.with_name(dest.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w") as file:
                json.dump(data, file)
            os.replace(tmp, dest)
            return {"ok": True, "message": f"Saved {len(data['cookies'])} cookies to {dest}."}
        if action == "restore":
            data = json.loads(dest.read_text())
            if data.get("origin") != f"{origin.scheme}://{origin.netloc}":
                raise ValueError("Cookie file origin does not match the current page")
            count = 0
            for cookie in data.get("cookies", []):
                domain = cookie.get("domain", "").lstrip(".")
                if domain != origin.hostname:
                    raise ValueError(f"Cookie domain {domain!r} does not match current host")
                drv.add_cookie(cookie)
                count += 1
            return {"ok": True, "message": f"Restored {count} cookies. Reload to test the session."}
        raise ValueError("Unknown cookies action")

    def _close_browser_only(self) -> None:
        if self.driver is not None:
            proc = getattr(getattr(self.driver, "service", None), "process", None)
            try:
                self.driver.quit()
            except Exception:
                if proc is not None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=3)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            self.driver = None
        if self._profile_tmp and self._profile_tmp.exists():
            shutil.rmtree(self._profile_tmp, ignore_errors=True)
            self._profile_tmp = None

    def close(self) -> None:
        self._close_browser_only()
        self.tor.stop()
