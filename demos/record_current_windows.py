#!/usr/bin/env python3
"""Capture the frontmost live Pi Terminal and Tor Browser windows by title."""

import json
import signal
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps


FOLDER = Path(__file__).resolve().parent
STAMP = datetime.now().strftime("%Y-%m-%d-%H%M%S")
OUTPUT = FOLDER / f"pi-tor-live-{STAMP}.mp4"
LOG = FOLDER / f"pi-tor-live-{STAMP}.jsonl"
PREVIEW = FOLDER / f"pi-tor-live-{STAMP}-preview.png"
WIDTH, HEIGHT, FPS = 2560, 1440, 1
WINDOW_QUERY = '''import CoreGraphics
let items = CGWindowListCopyWindowInfo([.optionAll], kCGNullWindowID)! as! [[String: Any]]
for item in items {
  let owner = item[kCGWindowOwnerName as String] as? String ?? ""
  let name = item[kCGWindowName as String] as? String ?? ""
  let id = item[kCGWindowNumber as String] as? Int ?? 0
  if (owner == "Terminal" && name.contains("π")) || (owner == "Tor Browser" && !name.isEmpty) {
    print("\\(id)\\t\\(owner)\\t\\(name)")
  }
}'''
running = True
WINDOW_HELPER = None


def stop(*_args):
    global running
    running = False


def find_windows():
    result = subprocess.run([str(WINDOW_HELPER)], capture_output=True, text=True, timeout=8)
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    found = {}
    for line in result.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        ident, owner, title = parts
        if owner == "Tor Browser" and "tor" not in found:
            found["tor"] = (int(ident), title)
        elif owner == "Terminal" and ("terminal" not in found or
                                       ("tor-browser-cli — π" in title and
                                        "tor-browser-cli — π" not in found["terminal"][1])):
            found["terminal"] = (int(ident), title)
    return found


signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, stop)
encoder = subprocess.Popen(
    ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-y", "-f", "rawvideo",
     "-pixel_format", "rgb24", "-video_size", f"{WIDTH}x{HEIGHT}", "-framerate", str(FPS),
     "-i", "-", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24",
     "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(OUTPUT)], stdin=subprocess.PIPE,
)

with tempfile.TemporaryDirectory(prefix="pi-tor-live-") as tmp, LOG.open("w") as log:
    source = Path(tmp) / "windows.swift"
    source.write_text(WINDOW_QUERY)
    WINDOW_HELPER = Path(tmp) / "windows"
    subprocess.run(["swiftc", str(source), "-o", str(WINDOW_HELPER)], check=True,
                   capture_output=True, text=True)
    frame = 0
    repeated_frames = 0
    started = time.monotonic()
    selected = {}
    last_frame = None
    next_scan = 0.0
    while running:
        now = time.monotonic()
        if now >= next_scan:
            try:
                current = find_windows()
                if current != selected:
                    log.write(json.dumps({"elapsed": round(now - started, 2), "windows": current}) + "\n")
                    log.flush()
                selected = current
            except Exception as exc:
                log.write(json.dumps({"elapsed": round(now - started, 2), "scan_error": str(exc)}) + "\n")
                log.flush()
            next_scan = now + 1
        image = Image.new("RGB", (WIDTH, HEIGHT), "#12151b")
        draw = ImageDraw.Draw(image)
        for column, (key, label) in enumerate((("tor", "Tor Browser"), ("terminal", "Pi Terminal"))):
            draw.text((column * WIDTH // 2 + 20, 18), label, fill="white")
            window = selected.get(key)
            if not window:
                draw.text((column * WIDTH // 2 + 20, 55), "Window not found", fill="#ff6666")
                continue
            path = Path(tmp) / f"{key}.png"
            result = subprocess.run(["screencapture", "-x", "-l", str(window[0]), str(path)],
                                    capture_output=True)
            if result.returncode or not path.exists():
                draw.text((column * WIDTH // 2 + 20, 55), f"Window {window[0]} unavailable", fill="#ff6666")
                next_scan = 0
                continue
            with Image.open(path) as captured:
                tile = ImageOps.contain(captured.convert("RGB"), (WIDTH // 2 - 20, HEIGHT - 80))
            x = column * WIDTH // 2 + (WIDTH // 2 - tile.width) // 2
            y = 55 + (HEIGHT - 80 - tile.height) // 2
            image.paste(tile, (x, y))
        if frame == 0 or frame % (FPS * 10) == 0:
            image.save(PREVIEW)
        current_frame = image.tobytes()
        # The input is declared as 1 fps. Fill delayed seconds with the previous
        # frame so playback time continues to match wall time during capture stalls.
        missing = max(0, int(time.monotonic() - started) - frame)
        try:
            for _ in range(missing):
                encoder.stdin.write(last_frame or current_frame)
                frame += 1
                repeated_frames += 1
            encoder.stdin.write(current_frame)
        except BrokenPipeError:
            break
        frame += 1
        last_frame = current_frame
        deadline = started + frame / FPS
        if deadline > time.monotonic():
            time.sleep(deadline - time.monotonic())

encoder.stdin.close()
if encoder.wait():
    raise RuntimeError("ffmpeg did not finalize the recording")
print(json.dumps({"path": str(OUTPUT), "frames": frame, "repeated_frames": repeated_frames,
                  "log": str(LOG)}), flush=True)
