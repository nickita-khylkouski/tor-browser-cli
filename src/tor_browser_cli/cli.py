"""Thin CLI client for tor-browser-daemon (agent-browser style)."""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

STATE_DIR = Path.home() / ".tor-browser-agent"
SOCK_PATH = STATE_DIR / "daemon.sock"
PID_PATH = STATE_DIR / "daemon.pid"
LOG_PATH = STATE_DIR / "daemon.log"


def _send_raw(payload: dict[str, Any], timeout: float = 150.0) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(SOCK_PATH))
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


def _daemon_alive() -> bool:
    if not SOCK_PATH.exists():
        return False
    try:
        res = _send_raw({"cmd": "ping"}, timeout=2.0)
        return bool(res.get("ok"))
    except OSError:
        return False


def _ensure_daemon(headless: bool = False, startup_timeout: float = 120.0) -> None:
    if _daemon_alive():
        return

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if SOCK_PATH.exists():
        try:
            SOCK_PATH.unlink()
        except OSError:
            pass

    cmd = [sys.executable, "-m", "tor_browser_cli.daemon"]
    if headless:
        cmd.append("--headless")

    log_file = open(LOG_PATH, "ab")
    proc = subprocess.Popen(
        cmd,
        stdout=log_file,
        stderr=log_file,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )

    deadline = time.monotonic() + startup_timeout
    last_err = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            log_file.close()
            tail = ""
            if LOG_PATH.exists():
                tail = LOG_PATH.read_text(errors="replace")[-1500:]
            raise RuntimeError(f"Daemon exited early (code {proc.returncode}). Log:\n{tail}")
        if _daemon_alive():
            log_file.close()
            return
        time.sleep(0.4)

    log_file.close()
    tail = LOG_PATH.read_text(errors="replace")[-1500:] if LOG_PATH.exists() else last_err
    raise RuntimeError(f"Timed out waiting for Tor Browser daemon to start.\nLog:\n{tail}")


def _format_human(cmd: str, res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"ERROR: {res.get('error', 'unknown error')}"

    if cmd == "snapshot":
        lines = [
            f"URL: {res.get('url', '')}",
            f"TITLE: {res.get('title', '')}",
        ]
        if res.get("fallback_nojs"):
            lines.append("NOTE: Extracted from HTML (JS disabled or blocked on page)")
        elements = res.get("elements") or []
        lines.append(f"\nINTERACTIVE ELEMENTS ({len(elements)}):")
        for el in elements:
            tag = el.get("tag", "")
            role = el.get("role", "")
            etype = el.get("type", "")
            kind = role or (f"{tag}:{etype}" if etype else tag)
            label = el.get("label", "").strip()
            href = el.get("href", "")
            val = el.get("value", "")
            parts = [f"@{el['ref']}", f"[{kind}]"]
            if label:
                parts.append(f'"{label}"')
            if val:
                parts.append(f"value={val!r}")
            if href:
                parts.append(f"-> {href}")
            lines.append("  " + " ".join(parts))
        text = (res.get("text") or "").strip()
        if text:
            lines.append("\nVISIBLE TEXT:")
            lines.append(text)
        return "\n".join(lines)

    if cmd == "screenshot":
        return (
            f"SCREENSHOT: {res.get('path')}\n"
            f"VIEWPORT: {res.get('width')}x{res.get('height')}\n"
            f"URL: {res.get('url', '')}\n"
            f"TITLE: {res.get('title', '')}"
        )

    if cmd == "tabs":
        lines = ["TABS:"]
        for t in res.get("tabs", []):
            marker = "*" if t.get("active") else " "
            lines.append(f"  {marker} [{t['index']}] {t.get('title', '')} — {t.get('url', '')}")
        return "\n".join(lines)

    if cmd == "status":
        lines = [
            f"RUNNING: {res.get('running')}",
            f"TOR_SOCKS: {res.get('socks_addr')}",
            f"TOR_BOOTSTRAP: {res.get('bootstrap')}",
            f"URL: {res.get('url', '')}",
            f"TITLE: {res.get('title', '')}",
            f"TABS: {res.get('tab_count', 0)}",
        ]
        return "\n".join(lines)

    if cmd == "new_circuit":
        return res.get("message", "Tor circuit rotated (NEWNYM).")

    if cmd == "close":
        return res.get("message", "Tor Browser daemon closed.")

    parts = []
    if res.get("message"):
        parts.append(str(res["message"]))
    if res.get("url"):
        parts.append(f"URL: {res['url']}")
    if res.get("title"):
        parts.append(f"TITLE: {res['title']}")
    if res.get("result") is not None:
        parts.append(str(res["result"]))
    return "\n".join(parts) if parts else "OK"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tor-browser",
        description="Control a visible stock Tor Browser window via persistent daemon.",
    )
    p.add_argument("--json", action="store_true", dest="as_json", help="Output raw JSON")
    sub = p.add_subparsers(dest="command", required=True)

    s_start = sub.add_parser("start", help="Start Tor + visible Tor Browser daemon")
    s_start.add_argument("--headless", action="store_true", help="Run headless (default is visible GUI)")

    s_open = sub.add_parser("open", help="Open a URL (auto-starts Tor Browser if needed)")
    s_open.add_argument("url", help="URL to open (e.g. https://check.torproject.org or http://....onion)")
    s_open.add_argument("--timeout", type=int, default=90, help="Page load timeout in seconds")
    s_open.add_argument("--headless", action="store_true", help="Start headless if daemon not yet running")

    s_snap = sub.add_parser("snapshot", help="Get compact interactive refs (@e1, @e2...) and visible text")
    s_snap.add_argument("-i", "--interactive", action="store_true", help="Only return interactive elements (omit body text)")
    s_snap.add_argument("--max-chars", type=int, default=6000, help="Max body text characters")

    s_shot = sub.add_parser("screenshot", help="Save PNG screenshot and print its path")
    s_shot.add_argument("path", nargs="?", default=None, help="Output PNG path")
    s_shot.add_argument("--full", action="store_true", help="Capture full page instead of viewport")

    s_click = sub.add_parser("click", help="Click element ref (@e3) or viewport coordinates (--xy X Y)")
    s_click.add_argument("ref", nargs="?", default=None, help="Element ref like @e3 or e3")
    s_click.add_argument("--xy", nargs=2, type=int, metavar=("X", "Y"), help="Click viewport coordinates X Y")

    s_fill = sub.add_parser("fill", help="Type text into input element ref (@e2)")
    s_fill.add_argument("ref", help="Element ref like @e2")
    s_fill.add_argument("text", help="Text to type")
    s_fill.add_argument("--submit", action="store_true", help="Press Enter after typing")
    s_fill.add_argument("--no-clear", action="store_true", help="Append instead of clearing first")

    s_sel = sub.add_parser("select", help="Select dropdown option by visible text or value")
    s_sel.add_argument("ref", help="Select element ref like @e4")
    s_sel.add_argument("value", help="Option visible text or value")

    s_press = sub.add_parser("press", help="Press a keyboard key (Enter, Escape, Tab, PageDown, etc.)")
    s_press.add_argument("key", help="Key name")

    s_scroll = sub.add_parser("scroll", help="Scroll viewport")
    s_scroll.add_argument("direction", choices=["down", "up", "top", "bottom"], default="down", nargs="?")
    s_scroll.add_argument("--px", type=int, default=650, help="Pixels to scroll")

    sub.add_parser("back", help="Navigate back")
    sub.add_parser("forward", help="Navigate forward")
    sub.add_parser("reload", help="Reload current page")

    sub.add_parser("tabs", help="List open tabs")
    s_nt = sub.add_parser("new-tab", help="Open a new tab")
    s_nt.add_argument("url", nargs="?", default=None, help="Optional URL")
    s_tab = sub.add_parser("tab", help="Switch to tab by index")
    s_tab.add_argument("index", type=int, help="0-based tab index")
    s_ct = sub.add_parser("close-tab", help="Close current or indexed tab")
    s_ct.add_argument("index", nargs="?", type=int, default=None, help="Optional 0-based tab index")

    s_wait = sub.add_parser("wait", help="Wait N seconds")
    s_wait.add_argument("seconds", type=float, default=2.0, nargs="?")

    sub.add_parser("new-circuit", help="Rotate Tor circuit (SIGNAL NEWNYM)")
    sub.add_parser("status", help="Show daemon, Tor bootstrap, and current page status")
    sub.add_parser("close", help="Shut down Tor Browser and Tor daemon")

    return p


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command

    if cmd == "close":
        if not _daemon_alive():
            msg = {"ok": True, "message": "Daemon is not running."}
            print(json.dumps(msg) if args.as_json else msg["message"])
            return
        res = _send_raw({"cmd": "close"}, timeout=20.0)
        print(json.dumps(res, indent=2) if args.as_json else _format_human("close", res))
        return

    if cmd == "status" and not _daemon_alive():
        res = {"ok": True, "running": False, "socks_addr": None, "bootstrap": "stopped", "url": "", "title": "", "tab_count": 0}
        print(json.dumps(res, indent=2) if args.as_json else _format_human("status", res))
        return

    headless = bool(getattr(args, "headless", False))
    try:
        _ensure_daemon(headless=headless)
    except Exception as e:
        err = {"ok": False, "error": str(e)}
        print(json.dumps(err) if args.as_json else f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)

    if cmd == "start":
        payload: dict[str, Any] = {"cmd": "status"}
        fmt_cmd = "status"
    elif cmd == "open":
        payload = {"cmd": "open", "url": args.url, "timeout": args.timeout}
        fmt_cmd = "open"
    elif cmd == "snapshot":
        payload = {"cmd": "snapshot", "interactive_only": args.interactive, "max_chars": args.max_chars}
        fmt_cmd = "snapshot"
    elif cmd == "screenshot":
        payload = {"cmd": "screenshot", "path": args.path, "full_page": args.full}
        fmt_cmd = "screenshot"
    elif cmd == "click":
        if args.xy:
            payload = {"cmd": "click", "x": args.xy[0], "y": args.xy[1]}
        elif args.ref:
            payload = {"cmd": "click", "ref": args.ref.lstrip("@")}
        else:
            parser.error("click requires either a ref (@e3) or --xy X Y")
        fmt_cmd = "click"
    elif cmd == "fill":
        payload = {
            "cmd": "fill",
            "ref": args.ref.lstrip("@"),
            "text": args.text,
            "submit": args.submit,
            "clear": not args.no_clear,
        }
        fmt_cmd = "fill"
    elif cmd == "select":
        payload = {"cmd": "select", "ref": args.ref.lstrip("@"), "value": args.value}
        fmt_cmd = "select"
    elif cmd == "press":
        payload = {"cmd": "press", "key": args.key}
        fmt_cmd = "press"
    elif cmd == "scroll":
        payload = {"cmd": "scroll", "direction": args.direction, "px": args.px}
        fmt_cmd = "scroll"
    elif cmd in ("back", "forward", "reload", "tabs", "status"):
        payload = {"cmd": cmd}
        fmt_cmd = cmd
    elif cmd == "new-tab":
        payload = {"cmd": "new_tab", "url": args.url}
        fmt_cmd = "new_tab"
    elif cmd == "tab":
        payload = {"cmd": "switch_tab", "index": args.index}
        fmt_cmd = "switch_tab"
    elif cmd == "close-tab":
        payload = {"cmd": "close_tab", "index": args.index}
        fmt_cmd = "close_tab"
    elif cmd == "wait":
        time.sleep(max(0.0, args.seconds))
        res = {"ok": True, "message": f"Waited {args.seconds:.1f}s"}
        print(json.dumps(res) if args.as_json else res["message"])
        return
    elif cmd == "new-circuit":
        payload = {"cmd": "new_circuit"}
        fmt_cmd = "new_circuit"
    else:
        parser.error(f"Unknown command: {cmd}")
        return

    try:
        res = _send_raw(payload, timeout=180.0)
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
