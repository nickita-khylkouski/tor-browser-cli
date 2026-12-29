"""Persistent Unix-socket daemon holding a live Tor Browser session."""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from .browser import TorBrowserController

STATE_DIR = Path.home() / ".tor-browser-agent"
SOCK_PATH = STATE_DIR / "daemon.sock"
PID_PATH = STATE_DIR / "daemon.pid"


def _dispatch(ctrl: TorBrowserController, req: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    cmd = req.get("cmd")
    if cmd == "ping":
        return {"ok": True, "pong": True}, False
    if cmd == "status":
        return ctrl.status(), False
    if cmd == "open":
        return ctrl.open(req["url"], timeout=int(req.get("timeout", 90))), False
    if cmd == "snapshot":
        return ctrl.snapshot(
            interactive_only=bool(req.get("interactive_only", False)),
            max_chars=int(req.get("max_chars", 6000)),
        ), False
    if cmd == "screenshot":
        return ctrl.screenshot(
            path=req.get("path"),
            full_page=bool(req.get("full_page", False)),
        ), False
    if cmd == "click":
        return ctrl.click(ref=req.get("ref"), x=req.get("x"), y=req.get("y")), False
    if cmd == "fill":
        return ctrl.fill(
            ref=req["ref"],
            text=req["text"],
            submit=bool(req.get("submit", False)),
            clear=bool(req.get("clear", True)),
        ), False
    if cmd == "select":
        return ctrl.select(ref=req["ref"], value=req["value"]), False
    if cmd == "press":
        return ctrl.press(key=req["key"]), False
    if cmd == "scroll":
        return ctrl.scroll(direction=req.get("direction", "down"), px=int(req.get("px", 650))), False
    if cmd == "back":
        return ctrl.back(), False
    if cmd == "forward":
        return ctrl.forward(), False
    if cmd == "reload":
        return ctrl.reload(), False
    if cmd == "tabs":
        return ctrl.tabs(), False
    if cmd == "new_tab":
        return ctrl.new_tab(url=req.get("url")), False
    if cmd == "switch_tab":
        return ctrl.switch_tab(index=int(req["index"])), False
    if cmd == "close_tab":
        return ctrl.close_tab(index=req.get("index")), False
    if cmd == "new_circuit":
        return ctrl.new_circuit(), False
    if cmd == "close":
        ctrl.close()
        return {"ok": True, "message": "Tor Browser closed cleanly."}, True
    return {"ok": False, "error": f"Unknown command: {cmd}"}, False


def run_daemon(headless: bool = False, idle_timeout_s: float = 7200.0) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if SOCK_PATH.exists():
        SOCK_PATH.unlink()

    ctrl = TorBrowserController(headless=headless)
    stopping = False

    def _handle_sig(_signum: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    print(f"[tor-browser-daemon] Starting Tor + Tor Browser (headless={headless})...", flush=True)
    ctrl.start()
    print(f"[tor-browser-daemon] Ready. SOCKS=127.0.0.1:{ctrl.tor.socks_port}", flush=True)

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(SOCK_PATH))
    os.chmod(SOCK_PATH, 0o600)
    srv.listen(8)
    srv.settimeout(1.0)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")

    last_active = time.monotonic()
    try:
        while not stopping:
            if time.monotonic() - last_active > idle_timeout_s:
                print("[tor-browser-daemon] Idle timeout reached; shutting down.", flush=True)
                break
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            last_active = time.monotonic()
            should_stop = False
            with conn:
                conn.settimeout(10.0)
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                raw = buf.decode("utf-8", errors="replace").strip()
                if not raw:
                    continue
                try:
                    req = json.loads(raw.splitlines()[0])
                    res, should_stop = _dispatch(ctrl, req)
                except Exception as exc:
                    traceback.print_exc(file=sys.stderr)
                    res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                try:
                    conn.sendall((json.dumps(res) + "\n").encode("utf-8"))
                except OSError:
                    pass
            if should_stop:
                break
    finally:
        srv.close()
        ctrl.close()
        for p in (SOCK_PATH, PID_PATH):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        print("[tor-browser-daemon] Exited cleanly.", flush=True)


def main() -> None:
    p = argparse.ArgumentParser(description="Persistent Tor Browser daemon")
    p.add_argument("--headless", action="store_true")
    p.add_argument("--idle-timeout", type=float, default=7200.0)
    args = p.parse_args()
    run_daemon(headless=args.headless, idle_timeout_s=args.idle_timeout)


if __name__ == "__main__":
    main()
