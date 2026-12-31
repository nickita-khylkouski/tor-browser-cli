"""Two-lane persistent Unix-socket daemon (lock-free ping + serialized BiDi/Tor control)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import socket
import sys
import threading
import time
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from . import __version__
from .browser import TorBrowserController

SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
HTTP_PREFIXES = (b"GET ", b"POST ", b"PUT ", b"HEAD ", b"DELETE ", b"OPTIONS ", b"PATCH ")


def session_paths(session: str) -> dict[str, Path]:
    if not SESSION_RE.match(session):
        raise ValueError(f"Invalid session name {session!r} (use 1-32 alphanumeric/-/_ chars).")
    base = Path.home() / ".tor-browser-agent" / "sessions" / session
    return {
        "dir": base,
        "sock": base / "daemon.sock",
        "tmp_sock": base / "daemon.tmp",
        "pid": base / "daemon.pid",
        "lock": base / "daemon.lock",
        "log": base / "daemon.log",
    }


def _setup_logging(log_path: Path) -> logging.Logger:
    logger = logging.getLogger(f"tor_browser_daemon.{log_path.parent.name}")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = RotatingFileHandler(log_path, maxBytes=1_048_576, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


def _dispatch(ctrl: TorBrowserController, req: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    ctrl.configure(pace=float(req["pace"]) if "pace" in req else None, site_config=req.get("site_config"))
    cmd = req.get("cmd")
    if cmd == "status":
        return ctrl.status(expect_title=req.get("expect_title"), expect_url=req.get("expect_url")), False
    if cmd == "start_browser":
        ctrl.start()
        return ctrl.status(), False
    if cmd == "circuit":
        return ctrl.circuit(), False
    if cmd == "fetch":
        return ctrl.fetch(
            url=req["url"],
            new_circuit=bool(req.get("new_circuit", False)),
            method=str(req.get("method", "GET")),
            data=req.get("data"),
            headers=req.get("headers"),
            raw=bool(req.get("raw", False)),
            max_chars=int(req.get("max_chars", 8000)),
            timeout=float(req.get("timeout", 45.0)),
            browser_session=bool(req.get("browser_session", False)),
        ), False
    if cmd == "open":
        return ctrl.open(req["url"], timeout=int(req.get("timeout", 90))), False
    if cmd == "snapshot":
        return ctrl.snapshot(
            interactive_only=bool(req.get("interactive_only", False)),
            max_chars=int(req.get("max_chars", 6000)),
            selector=req.get("selector"),
            viewport_only=bool(req.get("viewport_only", False)),
            structured=bool(req.get("structured", False)),
        ), False
    if cmd == "screenshot":
        return ctrl.screenshot(
            path=req.get("path"),
            full_page=bool(req.get("full_page", False)),
            annotate=bool(req.get("annotate", False)),
            region=req.get("region"),
        ), False
    if cmd == "click":
        return ctrl.click(
            ref=req.get("ref"),
            x=req.get("x"),
            y=req.get("y"),
            force=bool(req.get("force", False)),
        ), False
    if cmd == "hover":
        return ctrl.hover(ref=req["ref"]), False
    if cmd == "fill":
        return ctrl.fill(
            ref=req["ref"],
            text=req["text"],
            submit=bool(req.get("submit", False)),
            clear=bool(req.get("clear", True)),
            button=req.get("button"),
        ), False
    if cmd == "select":
        return ctrl.select(ref=req["ref"], value=req["value"]), False
    if cmd == "upload":
        return ctrl.upload(ref=req["ref"], file_path=req["file_path"]), False
    if cmd == "press":
        return ctrl.press(key=req["key"]), False
    if cmd == "scroll":
        return ctrl.scroll(direction=req.get("direction", "down"), px=int(req.get("px", 650))), False
    if cmd == "wait":
        return ctrl.wait_for(
            seconds=req.get("seconds"),
            texts=req.get("texts"),
            selector=req.get("selector"),
            url_substr=req.get("url_substr"),
            load=bool(req.get("load", False)),
            timeout=float(req.get("timeout", 30.0)),
        ), False
    if cmd == "dialog":
        return ctrl.dialog(action=req["action"], text=req.get("text")), False
    if cmd == "eval":
        return ctrl.eval_js(expr=req["expr"], retry_safe=bool(req.get("retry_safe", False))), False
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
        return ctrl.new_circuit(clear_state=bool(req.get("clear_state", False))), False
    if cmd == "cookies":
        return ctrl.cookies(action=req["action"], path=req["path"]), False
    if cmd == "challenge":
        from .challenge import run_challenge
        return run_challenge(ctrl, **{k: req.get(k) for k in ("action", "mode", "input_selector", "image_selector", "region", "submit_selector", "model", "key_file")}), False
    if cmd == "close":
        return {"ok": True, "message": "Tor Browser closed cleanly."}, True
    return {"ok": False, "error": f"Unknown command: {cmd}"}, False


def run_daemon(session: str = "default", headless: bool = False, idle_timeout_s: float = 0.0) -> None:
    paths = session_paths(session)
    paths["dir"].mkdir(parents=True, exist_ok=True)
    os.chmod(paths["dir"], 0o700)

    sock_bytes = str(paths["sock"]).encode("utf-8")
    if len(sock_bytes) > 103:
        raise RuntimeError(f"Unix socket path exceeds 103 bytes ({len(sock_bytes)}): {paths['sock']}")

    logger = _setup_logging(paths["log"])
    ctrl = TorBrowserController(session_name=session, headless=headless, session_dir=paths["dir"])
    ctrl_lock = threading.Lock()
    stop_event = threading.Event()
    last_active = [time.monotonic()]
    srv_ref: list[socket.socket | None] = [None]

    def _handle_sig(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    try:
        logger.info("Starting Tor daemon (session=%s headless=%s)...", session, headless)
        ctrl.start_tor()
        logger.info("Tor ready on 127.0.0.1:%d (ControlPort %d)", ctrl.tor.socks_port, ctrl.tor.control_port)

        # Atomic socket publish: bind .tmp under 0o077 umask -> write .pid -> rename to .sock
        for p in (paths["tmp_sock"],):
            if p.exists():
                p.unlink()

        old_umask = os.umask(0o077)
        try:
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(paths["tmp_sock"]))
            srv.listen(16)
            srv.settimeout(0.5)
        finally:
            os.umask(old_umask)

        srv_ref[0] = srv
        paths["pid"].write_text(str(os.getpid()), encoding="utf-8")
        os.replace(paths["tmp_sock"], paths["sock"])
        logger.info("Listening on %s (pid=%d)", paths["sock"], os.getpid())

        def _handle_client(conn: socket.socket) -> None:
            try:
                with conn:
                    conn.settimeout(15.0)
                    buf = bytearray()
                    while b"\n" not in buf:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        buf.extend(chunk)
                        if len(buf) > 4 * 1024 * 1024:
                            conn.sendall((json.dumps({"ok": False, "error": "Request too large"}) + "\n").encode("utf-8"))
                            return
                    if not buf:
                        return
                    # Guard against HTTP smuggling / DNS rebinding
                    if any(bytes(buf).startswith(p) for p in HTTP_PREFIXES):
                        return
                    raw = buf.decode("utf-8", errors="replace").strip()
                    if not raw:
                        return
                    try:
                        req = json.loads(raw.splitlines()[0])
                    except json.JSONDecodeError as exc:
                        conn.sendall((json.dumps({"ok": False, "error": f"Invalid JSON: {exc}"}) + "\n").encode("utf-8"))
                        return

                    # Lane 1: lock-free instant ping (never blocked by slow 90s .onion loads!)
                    if req.get("cmd") == "ping":
                        resp = {
                            "ok": True,
                            "pong": True,
                            "pid": os.getpid(),
                            "version": __version__,
                            "session": session,
                            "headless": headless,
                        }
                        conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                        return

                    # Lane 2: serialized Tor / browser operations
                    last_active[0] = time.monotonic()
                    with ctrl_lock:
                        if req.get("cmd") == "close":
                            # CloseHandshake: unlink socket first so no new caller hits dying daemon
                            for p in (paths["sock"], paths["pid"]):
                                try:
                                    if p.exists():
                                        p.unlink()
                                except OSError:
                                    pass
                            ctrl.close()
                            res = {"ok": True, "message": "Tor Browser closed cleanly."}
                            stop_event.set()
                        else:
                            try:
                                res, should_stop = _dispatch(ctrl, req)
                                if should_stop:
                                    stop_event.set()
                            except Exception as exc:
                                logger.error("Command %s failed:\n%s", req.get("cmd"), traceback.format_exc())
                                res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    last_active[0] = time.monotonic()
                    try:
                        conn.sendall((json.dumps(res) + "\n").encode("utf-8"))
                    except OSError:
                        pass
            except OSError:
                return

        while not stop_event.is_set():
            if idle_timeout_s > 0 and (time.monotonic() - last_active[0]) > idle_timeout_s:
                logger.info("Idle timeout reached; shutting down.")
                break
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=_handle_client, args=(conn,), daemon=True).start()
    except Exception:
        logger.error("Daemon fatal error:\n%s", traceback.format_exc())
        raise
    finally:
        if srv_ref[0] is not None:
            try:
                srv_ref[0].close()
            except OSError:
                pass
        with ctrl_lock:
            ctrl.close()
        for p in (paths["sock"], paths["tmp_sock"], paths["pid"]):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        logger.info("Daemon exited cleanly.")


def main() -> None:
    p = argparse.ArgumentParser(description="Persistent WebDriver BiDi Tor Browser daemon")
    p.add_argument("--session", default="default")
    p.add_argument("--headless", action="store_true")
    p.add_argument("--idle-timeout", type=float, default=0.0)
    args = p.parse_args()
    # Exempt visible headed browsers from default idle shutdown; headless defaults to 1h
    idle = args.idle_timeout if args.idle_timeout > 0 else (3600.0 if args.headless else 0.0)
    run_daemon(session=args.session, headless=args.headless, idle_timeout_s=idle)


if __name__ == "__main__":
    main()
