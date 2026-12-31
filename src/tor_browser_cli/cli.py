"""Thin agent-browser-style CLI client for tor-browser-daemon."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .daemon import session_paths


def _send_raw(sock_path: Path, payload: dict[str, Any], timeout: float = 160.0) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock_path))
        s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            data = s.recv(65536)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        return {"ok": False, "error": "Empty response from daemon"}
    return json.loads(raw.splitlines()[0])


def _ping_daemon(sock_path: Path) -> dict[str, Any] | None:
    if not sock_path.exists():
        return None
    try:
        res = _send_raw(sock_path, {"cmd": "ping"}, timeout=3.0)
        return res if res.get("ok") else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _tail_file(path: Path, max_bytes: int = 1800) -> str:
    if not path.exists():
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            sz = f.tell()
            f.seek(max(0, sz - max_bytes))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _kill_pid_file(pid_path: Path) -> None:
    if not pid_path.exists():
        return
    try:
        pid = int(pid_path.read_text().strip())
        if pid <= 1:
            return
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return
            time.sleep(0.1)
        os.kill(pid, signal.SIGKILL)
    except Exception:
        pass


def _ensure_daemon(session: str, headless: bool = False, startup_timeout: float = 120.0) -> Path:
    paths = session_paths(session)
    paths["dir"].mkdir(parents=True, exist_ok=True)
    os.chmod(paths["dir"], 0o700)

    # Fast warm path (lock-free ping!)
    ping = _ping_daemon(paths["sock"])
    if ping and ping.get("version") == __version__:
        return paths["sock"]

    # Serialized cold-start under flock on never-unlinked .lock file
    with open(paths["lock"], "a+b") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        ping = _ping_daemon(paths["sock"])
        if ping:
            if ping.get("version") == __version__:
                return paths["sock"]
            # Version upgraded — cleanly shut down old daemon before restarting
            try:
                _send_raw(paths["sock"], {"cmd": "close"}, timeout=15.0)
            except Exception:
                _kill_pid_file(paths["pid"])

        if paths["sock"].exists():
            try:
                paths["sock"].unlink()
            except OSError:
                pass

        cmd = [sys.executable, "-m", "tor_browser_cli.daemon", "--session", session]
        if headless:
            cmd.append("--headless")

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )

        deadline = time.monotonic() + startup_timeout
        delay = 0.05
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err_out = ""
                if proc.stderr:
                    try:
                        err_out = proc.stderr.read().decode("utf-8", errors="replace")[-1500:]
                    except Exception:
                        pass
                tail = _tail_file(paths["log"])
                raise RuntimeError(f"Daemon exited early (code {proc.returncode}).\n{err_out}\n{tail}".strip())
            if _ping_daemon(paths["sock"]):
                if proc.stderr:
                    proc.stderr.close()
                return paths["sock"]
            time.sleep(delay)
            delay = min(0.35, delay * 1.35)

        if proc.stderr:
            proc.stderr.close()
        raise RuntimeError(f"Timed out waiting for Tor daemon to bootstrap.\n{_tail_file(paths['log'])}")


def _format_human(cmd: str, res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"ERROR: {res.get('error', 'unknown error')}"

    if cmd == "snapshot":
        hdr = f"URL: {res.get('url', '')}\nTITLE: {res.get('title', '')}"
        meta_bits = [f"VIEWPORT: {res.get('viewport', '')}", f"SCROLL: {res.get('scroll', '')}", f"REFS: {res.get('ref_count', 0)}"]
        if res.get("modal_scoped"):
            meta_bits.append("MODAL_SCOPED")
        lines = [hdr, " | ".join(meta_bits)]
        for d in res.get("dialogs") or []:
            lines.append(d)
        if res.get("hint"):
            lines.append(f"HINT: {res['hint']}")
        lines.append("---")
        lines.append(res.get("content", ""))
        if res.get("console_errors"):
            lines.append("\nCONSOLE ERRORS:")
            for e in res["console_errors"]:
                lines.append(f"  - {e}")
        return "\n".join(lines)

    if cmd == "screenshot":
        ann = " (annotated)" if res.get("annotated") else ""
        return (
            f"SCREENSHOT{ann}: {res.get('path')}\n"
            f"VIEWPORT: {res.get('width')}x{res.get('height')}\n"
            f"URL: {res.get('url', '')}\n"
            f"TITLE: {res.get('title', '')}"
        )

    if cmd == "fetch":
        lines = [f"URL: {res.get('url', '')} (HTTP {res.get('status')})"]
        if res.get("title"):
            lines.append(f"TITLE: {res['title']}")
        if res.get("redirects"):
            lines.append(f"REDIRECTS: {len(res['redirects'])}")
        if res.get("text"):
            lines.append("\n" + res["text"])
        links = res.get("links") or []
        if links:
            lines.append(f"\nLINKS ({len(links)}):")
            for lk in links[:30]:
                lbl = lk.get("label") or "(no text)"
                lines.append(f'  - "{lbl}" -> {lk.get("href")}')
        return "\n".join(lines)

    if cmd == "circuit":
        lines = [
            f"TOR_SOCKS: {res.get('socks_addr')}",
            f"TOR_BOOTSTRAP: {res.get('bootstrap')}",
            "BUILT CIRCUITS:",
        ]
        for c in res.get("circuits") or []:
            hops = " -> ".join(c.get("hops") or [])
            ex = f" [exit: {c['exit_ip']} {c['exit_country']}]".strip() if c.get("exit_ip") else ""
            lines.append(f"  #{c['id']} ({c['purpose']}): {hops} {ex}".rstrip())
        if res.get("recent_hs_desc"):
            lines.append("RECENT HS_DESC:")
            for ev in res["recent_hs_desc"]:
                lines.append(f"  {ev}")
        return "\n".join(lines)

    if cmd == "tabs":
        lines = ["TABS:"]
        for t in res.get("tabs", []):
            marker = "*" if t.get("active") else " "
            lines.append(f"  {marker} [{t['index']}] {t.get('title', '')} — {t.get('url', '')}")
        return "\n".join(lines)

    if cmd == "status":
        return "\n".join(
            [
                f"SESSION: {res.get('session', 'default')}",
                f"RUNNING: {res.get('running')}",
                f"TOR_SOCKS: {res.get('socks_addr')}",
                f"TOR_BOOTSTRAP: {res.get('bootstrap')}",
                f"BROWSER_OPEN: {res.get('browser_open')}",
                f"URL: {res.get('url', '')}",
                f"TITLE: {res.get('title', '')}",
                f"TABS: {res.get('tab_count', 0)}",
            ]
        )

    if cmd == "eval":
        if res.get("undefined"):
            return str(res.get("message") or "undefined")
        val = res.get("result")
        if val is None:
            return "null"
        return json.dumps(val, ensure_ascii=False, indent=2) if isinstance(val, (dict, list)) else str(val)

    parts = []
    if res.get("message"):
        parts.append(str(res["message"]))
    if res.get("url"):
        parts.append(f"URL: {res['url']}")
    if res.get("title"):
        parts.append(f"TITLE: {res['title']}")
    for d in res.get("dialogs") or []:
        parts.append(d)
    if res.get("pending_dialog"):
        dlg = res["pending_dialog"]
        parts.append(f'OPEN DIALOG ({dlg["type"]}): "{dlg["message"]}" -> run `tor-browser dialog accept|dismiss`')
    if res.get("console_errors"):
        parts.append("CONSOLE ERRORS: " + " | ".join(res["console_errors"][:3]))
    if "result" in res and res["result"] is not None:
        parts.append(json.dumps(res["result"], ensure_ascii=False, indent=2) if isinstance(res["result"], (dict, list)) else str(res["result"]))
    return "\n".join(parts) if parts else "OK"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tor-browser",
        description="Control a visible stock Tor Browser window via WebDriver BiDi + persistent daemon.",
    )
    p.add_argument("--session", default=os.environ.get("TOR_BROWSER_SESSION", "default"), help="Isolated session name")
    p.add_argument("--json", action="store_true", dest="as_json", help="Output raw JSON")
    p.add_argument("--headless", action="store_true", help="Launch headless if starting a new daemon")
    p.add_argument("--pace", type=float, help="Minimum seconds between browser navigations in this session; 0 disables")
    p.add_argument("--site-config", type=Path, help="JSON mapping hosts to block_title/block_text patterns")
    sub = p.add_subparsers(dest="command", required=True)

    s_start = sub.add_parser("start", help="Start Tor + visible Tor Browser window")
    s_start.add_argument("--headless", action="store_true", dest="sub_headless")

    s_open = sub.add_parser("open", help="Open a URL in Tor Browser (auto-starts Tor + GUI)")
    s_open.add_argument("url", help="URL to open")
    s_open.add_argument("--timeout", type=int, default=90, help="Page load timeout in seconds")
    s_open.add_argument("--headless", action="store_true", dest="sub_headless")

    s_snap = sub.add_parser("snapshot", help="Interleaved reading-order snapshot with sticky @eN refs")
    s_snap.add_argument("-i", "--interactive", action="store_true", help="Interactive elements only")
    s_snap.add_argument("-s", "--selector", default=None, help="Scope snapshot to a CSS selector")
    s_snap.add_argument("--viewport", action="store_true", help="Only elements currently in the viewport")
    s_snap.add_argument("--max-chars", type=int, default=6000, help="Max output characters (80/20 truncation)")
    s_snap.add_argument("--structured", action="store_true", help="Include untruncated element text, title, href and bounds in JSON output")

    s_shot = sub.add_parser("screenshot", help="Save PNG screenshot and print its path")
    s_shot.add_argument("path", nargs="?", default=None, help="Output PNG path")
    s_shot.add_argument("--full", action="store_true", help="Capture full page")
    s_shot.add_argument("--annotate", action="store_true", help="Overlay @eN ref labels on the screenshot")
    s_shot.add_argument("--region", nargs=4, type=float, metavar=("X", "Y", "W", "H"), help="Crop in viewport CSS pixels")

    s_click = sub.add_parser("click", help="Click element ref (@e3) or viewport coordinates (--xy X Y)")
    s_click.add_argument("ref", nargs="?", default=None, help="Element ref (@e3)")
    s_click.add_argument("--xy", nargs=2, type=int, metavar=("X", "Y"), help="Viewport coordinates")
    s_click.add_argument("--force", action="store_true", help="Bypass occlusion check")

    s_hover = sub.add_parser("hover", help="Hover over element ref (@e3)")
    s_hover.add_argument("ref", help="Element ref (@e3)")

    s_fill = sub.add_parser("fill", help="Type into input/textarea/select/date element (@e2)")
    s_fill.add_argument("ref", help="Element ref (@e2)")
    s_fill.add_argument("text", help="Text or option value/label")
    s_fill.add_argument("--submit", action="store_true", help="Press Enter after typing")
    s_fill.add_argument("--no-clear", action="store_true", help="Append instead of clearing first")
    s_fill.add_argument("--button", help="Click this submit button ref after filling")

    s_sel = sub.add_parser("select", help="Select option on <select> element (@e4)")
    s_sel.add_argument("ref", help="Element ref")
    s_sel.add_argument("value", help="Visible label, prefix, or value")

    s_up = sub.add_parser("upload", help="Upload a local file to an <input type=file> ref")
    s_up.add_argument("ref", help="File input ref (@eN)")
    s_up.add_argument("file_path", help="Local file path")

    s_press = sub.add_parser("press", help="Press key or chord (Enter, Escape, Meta+a, Shift+Tab)")
    s_press.add_argument("key", help="Key or chord")

    s_scroll = sub.add_parser("scroll", help="Scroll viewport")
    s_scroll.add_argument("direction", choices=["down", "up", "top", "bottom"], default="down", nargs="?")
    s_scroll.add_argument("--px", type=int, default=650, help="Pixels to scroll")

    s_wait = sub.add_parser("wait", help="Wait for seconds, text (OR across multiple --text), selector, URL, or load")
    s_wait.add_argument("seconds", type=float, nargs="?", default=None, help="Seconds to sleep (if no condition flag)")
    s_wait.add_argument("--text", action="append", dest="texts", help="Wait until text appears (repeatable for OR)")
    s_wait.add_argument("--selector", default=None, help="Wait until CSS selector matches")
    s_wait.add_argument("--url", dest="url_substr", default=None, help="Wait until URL contains substring")
    s_wait.add_argument("--load", action="store_true", help="Wait until document.readyState === 'complete'")
    s_wait.add_argument("--timeout", type=float, default=30.0, help="Condition wait timeout in seconds")

    s_dlg = sub.add_parser("dialog", help="Accept or dismiss an open JS confirm/prompt dialog")
    s_dlg.add_argument("action", choices=["accept", "dismiss"])
    s_dlg.add_argument("--text", default=None, help="Prompt input text when accepting")

    s_eval = sub.add_parser("eval", help="Evaluate JS expression in isolated BiDi sandbox")
    s_eval.add_argument("expr", help="JS expression or statements")
    s_eval.add_argument("--retry-safe", action="store_true", help="Retry once on SyntaxError; only for read-only expressions")

    s_fetch = sub.add_parser("fetch", help="Fast Tor-only HTTP(S) fetch over socks5h:// (no browser needed)")
    s_fetch.add_argument("url", help="URL to fetch")
    s_fetch.add_argument("--new-circuit", action="store_true", help="Use a fresh isolated Tor circuit immediately")
    s_fetch.add_argument("--method", default="GET", help="HTTP method")
    s_fetch.add_argument("--data", default=None, help="Request body")
    s_fetch.add_argument("--raw", action="store_true", help="Return raw response body without HTML stripping")
    s_fetch.add_argument("--max-chars", type=int, default=8000, help="Max text characters")
    s_fetch.add_argument("--timeout", type=float, default=45.0, help="Socket timeout in seconds")
    s_fetch.add_argument("--session", action="store_true", dest="browser_session", help="Send same-origin cookies from the visible browser")

    sub.add_parser("circuit", help="Show active Tor circuits, exit IPs, countries, and recent HS_DESC events")

    s_nc = sub.add_parser("new-circuit", help="Rotate Tor circuit (SIGNAL NEWNYM)")
    s_nc.add_argument("--clear", action="store_true", help="Full New Identity: also wipe cookies/storage & close old circuits")
    s_cookies = sub.add_parser("cookies", help="Save or restore browser cookies for the current origin")
    s_cookies.add_argument("action", choices=["save", "restore"])
    s_cookies.add_argument("path", type=Path)
    s_challenge = sub.add_parser("challenge", help="Detect or solve a visible image challenge")
    s_challenge.add_argument("action", choices=["detect", "solve"])
    s_challenge.add_argument("--mode", choices=["auto", "six", "text", "click"], default="auto")
    s_challenge.add_argument("--input-selector", help="CSS selector for answer input(s)")
    s_challenge.add_argument("--image-selector", help="CSS selector for challenge image or canvas")
    s_challenge.add_argument("--region", nargs=4, type=float, metavar=("X", "Y", "W", "H"))
    s_challenge.add_argument("--submit-selector", help="CSS selector to click after filling")
    s_challenge.add_argument("--model", default=os.environ.get("TOR_BROWSER_VISION_MODEL", "gpt-6.3-astra"))
    s_challenge.add_argument("--key-file", type=Path, help="Private file containing OpenAI API key")

    sub.add_parser("back", help="Navigate back")
    sub.add_parser("forward", help="Navigate forward")
    sub.add_parser("reload", help="Reload current page")
    sub.add_parser("tabs", help="List open tabs")
    s_nt = sub.add_parser("new-tab", help="Open a new tab")
    s_nt.add_argument("url", nargs="?", default=None)
    s_tab = sub.add_parser("tab", help="Switch to tab by index")
    s_tab.add_argument("index", type=int)
    s_ct = sub.add_parser("close-tab", help="Close current or indexed tab")
    s_ct.add_argument("index", nargs="?", type=int, default=None)
    s_status = sub.add_parser("status", help="Show session, Tor, and browser status")
    s_status.add_argument("--expect-title", help="Require this substring in the current title")
    s_status.add_argument("--expect-url", help="Require this substring in the current URL")
    sub.add_parser("close", help="Shut down Tor Browser and Tor daemon cleanly")
    return p


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command
    session = args.session
    paths = session_paths(session)

    if cmd == "close":
        if not _ping_daemon(paths["sock"]):
            _kill_pid_file(paths["pid"])
            msg = {"ok": True, "message": "Daemon is not running."}
            print(json.dumps(msg) if args.as_json else msg["message"])
            return
        try:
            res = _send_raw(paths["sock"], {"cmd": "close"}, timeout=25.0)
        except Exception:
            _kill_pid_file(paths["pid"])
            res = {"ok": True, "message": "Daemon forcefully stopped."}
        print(json.dumps(res, indent=2) if args.as_json else _format_human("close", res))
        return

    if cmd == "status" and not _ping_daemon(paths["sock"]):
        res = {
            "ok": not (args.expect_title or args.expect_url),
            "error": "Browser is not running" if (args.expect_title or args.expect_url) else None,
            "session": session,
            "running": False,
            "tor_running": False,
            "browser_open": False,
            "socks_addr": None,
            "bootstrap": "stopped",
            "url": "",
            "title": "",
            "tab_count": 0,
        }
        print(json.dumps(res, indent=2) if args.as_json else _format_human("status", res))
        if not res["ok"]:
            sys.exit(1)
        return

    if cmd == "wait" and args.seconds is not None and not (args.texts or args.selector or args.url_substr or args.load):
        time.sleep(max(0.0, float(args.seconds)))
        res = {"ok": True, "message": f"Waited {args.seconds:.1f}s."}
        print(json.dumps(res) if args.as_json else res["message"])
        return

    headless = bool(args.headless or getattr(args, "sub_headless", False))
    try:
        sock_path = _ensure_daemon(session=session, headless=headless)
    except Exception as e:
        err = {"ok": False, "error": str(e)}
        print(json.dumps(err) if args.as_json else f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)

    if cmd == "start":
        payload: dict[str, Any] = {"cmd": "start_browser"}
        fmt_cmd = "status"
    elif cmd == "open":
        payload = {"cmd": "open", "url": args.url, "timeout": args.timeout}
        fmt_cmd = "open"
    elif cmd == "snapshot":
        if args.structured and not args.as_json:
            parser.error("snapshot --structured requires global --json")
        payload = {
            "cmd": "snapshot",
            "interactive_only": args.interactive,
            "selector": args.selector,
            "viewport_only": args.viewport,
            "max_chars": args.max_chars,
            "structured": args.structured,
        }
        fmt_cmd = "snapshot"
    elif cmd == "screenshot":
        payload = {"cmd": "screenshot", "path": args.path, "full_page": args.full, "annotate": args.annotate, "region": args.region}
        fmt_cmd = "screenshot"
    elif cmd == "click":
        if args.xy:
            payload = {"cmd": "click", "x": args.xy[0], "y": args.xy[1], "force": args.force}
        elif args.ref:
            payload = {"cmd": "click", "ref": args.ref, "force": args.force}
        else:
            parser.error("click requires either a ref (@e3) or --xy X Y")
        fmt_cmd = "click"
    elif cmd == "hover":
        payload = {"cmd": "hover", "ref": args.ref}
        fmt_cmd = "hover"
    elif cmd == "fill":
        payload = {
            "cmd": "fill",
            "ref": args.ref,
            "text": args.text,
            "submit": args.submit,
            "clear": not args.no_clear,
            "button": args.button,
        }
        fmt_cmd = "fill"
    elif cmd == "select":
        payload = {"cmd": "select", "ref": args.ref, "value": args.value}
        fmt_cmd = "select"
    elif cmd == "upload":
        payload = {"cmd": "upload", "ref": args.ref, "file_path": args.file_path}
        fmt_cmd = "upload"
    elif cmd == "press":
        payload = {"cmd": "press", "key": args.key}
        fmt_cmd = "press"
    elif cmd == "scroll":
        payload = {"cmd": "scroll", "direction": args.direction, "px": args.px}
        fmt_cmd = "scroll"
    elif cmd == "wait":
        payload = {
            "cmd": "wait",
            "seconds": args.seconds,
            "texts": args.texts,
            "selector": args.selector,
            "url_substr": args.url_substr,
            "load": args.load,
            "timeout": args.timeout,
        }
        fmt_cmd = "wait"
    elif cmd == "dialog":
        payload = {"cmd": "dialog", "action": args.action, "text": args.text}
        fmt_cmd = "dialog"
    elif cmd == "eval":
        payload = {"cmd": "eval", "expr": args.expr, "retry_safe": args.retry_safe}
        fmt_cmd = "eval"
    elif cmd == "fetch":
        payload = {
            "cmd": "fetch",
            "url": args.url,
            "new_circuit": args.new_circuit,
            "method": args.method,
            "data": args.data,
            "raw": args.raw,
            "max_chars": args.max_chars,
            "timeout": args.timeout,
            "browser_session": args.browser_session,
        }
        fmt_cmd = "fetch"
    elif cmd in ("circuit", "back", "forward", "reload", "tabs", "status"):
        payload = {"cmd": cmd}
        if cmd == "status":
            payload.update(expect_title=args.expect_title, expect_url=args.expect_url)
        fmt_cmd = cmd
    elif cmd == "cookies":
        payload = {"cmd": "cookies", "action": args.action, "path": str(args.path)}
        fmt_cmd = "cookies"
    elif cmd == "challenge":
        payload = {"cmd": "challenge", "action": args.action, "mode": args.mode,
                   "input_selector": args.input_selector, "image_selector": args.image_selector,
                   "region": args.region, "submit_selector": args.submit_selector,
                   "model": args.model, "key_file": str(args.key_file) if args.key_file else None}
        fmt_cmd = "challenge"
    elif cmd == "new-circuit":
        payload = {"cmd": "new_circuit", "clear_state": args.clear}
        fmt_cmd = "new_circuit"
    elif cmd == "new-tab":
        payload = {"cmd": "new_tab", "url": args.url}
        fmt_cmd = "new_tab"
    elif cmd == "tab":
        payload = {"cmd": "switch_tab", "index": args.index}
        fmt_cmd = "switch_tab"
    elif cmd == "close-tab":
        payload = {"cmd": "close_tab", "index": args.index}
        fmt_cmd = "close_tab"
    else:
        parser.error(f"Unknown command: {cmd}")
        return

    if args.pace is not None and args.pace < 0:
        parser.error("--pace must be nonnegative")
    if args.pace is not None:
        payload["pace"] = args.pace
    if args.site_config:
        try:
            config = json.loads(args.site_config.read_text())
            if not isinstance(config, dict):
                raise ValueError("site config must be a JSON object")
            payload["site_config"] = config
        except (OSError, ValueError) as exc:
            parser.error(f"invalid --site-config: {exc}")
    try:
        res = _send_raw(sock_path, payload, timeout=180.0)
    except Exception as e:
        err = {"ok": False, "error": str(e)}
        print(json.dumps(err) if args.as_json else f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)

    if args.as_json:
        print(json.dumps(res, indent=2))
    else:
        print(_format_human(fmt_cmd, res))

    if not res.get("ok"):
        sys.exit(1)


if __name__ == "__main__":
    main()
