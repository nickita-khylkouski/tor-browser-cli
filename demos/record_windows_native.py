#!/usr/bin/env python3
"""Record Pi and Tor with ScreenCaptureKit, then combine at 60 fps."""

import argparse
import json
import signal
import subprocess
from datetime import datetime
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=Path.cwd())
    parser.add_argument("--seconds", type=float, help="Duration for a short verification capture")
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    stem = "pi-tor-native-" + datetime.now().strftime("%Y-%m-%d-%H%M%S")
    source = Path(__file__).with_suffix(".swift")
    binary = args.output_dir / ".record_windows_native"
    tor = args.output_dir / f"{stem}-tor.mov"
    terminal = args.output_dir / f"{stem}-terminal.mov"
    combined = args.output_dir / f"{stem}.mp4"

    subprocess.run(["swiftc", "-parse-as-library", str(source), "-o", str(binary)], check=True)
    command = [str(binary), str(tor), str(terminal)]
    if args.seconds is not None:
        command.append(str(args.seconds))
    process = subprocess.Popen(command)
    try:
        code = process.wait()
    except KeyboardInterrupt:
        process.send_signal(signal.SIGINT)
        code = process.wait(timeout=20)
    if code:
        raise RuntimeError(f"Native recorder exited with {code}")

    filter_graph = (
        "[0:v]fps=60,scale=1280:900:force_original_aspect_ratio=decrease,"
        "pad=1280:900:(ow-iw)/2:(oh-ih)/2[t];"
        "[1:v]fps=60,scale=1280:900:force_original_aspect_ratio=decrease,"
        "pad=1280:900:(ow-iw)/2:(oh-ih)/2[p];"
        "[t][p]hstack=inputs=2[v]"
    )
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(tor), "-i", str(terminal),
        "-filter_complex", filter_graph, "-map", "[v]", "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "23", "-pix_fmt", "yuv420p", "-shortest", str(combined),
    ], check=True)
    print(json.dumps({"video": str(combined), "tor_source": str(tor), "terminal_source": str(terminal)}))


if __name__ == "__main__":
    main()
