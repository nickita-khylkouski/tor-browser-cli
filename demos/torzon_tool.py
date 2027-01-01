"""Pi-callable commands for the two visible TorZon challenge screens.

Run with ``uv run --with pillow --no-project python demos/torzon_tool.py
solve-entry`` or ``solve-login-captcha``. The login captcha command only fills
the field; it never submits credentials or the login form.
"""

import argparse
import base64
import io
import json
import re
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from PIL import Image

import torzon_solve


def openai_key() -> str:
    return torzon_solve.openai_key()


def login_fields() -> dict:
    script = r"""(() => {
      const input = [...document.querySelectorAll('input')].find(el =>
        /captcha/i.test([el.name, el.id, el.placeholder, el.getAttribute('aria-label')].join(' ')));
      if (!input) return JSON.stringify({error: 'Captcha input not found'});
      const ir = input.getBoundingClientRect();
      const choices = [...document.querySelectorAll('img, canvas, svg')].map(el => {
        const r = el.getBoundingClientRect();
        return {x:r.x,y:r.y,w:r.width,h:r.height};
      }).filter(r => r.w >= 60 && r.w <= 350 && r.h >= 15 && r.h <= 120 &&
        r.y + r.h <= ir.y + 5 && ir.y - (r.y + r.h) <= 180 &&
        r.x < ir.right && r.x + r.w > ir.left)
        .sort((a,b) => (ir.y-a.y-a.h)-(ir.y-b.y-b.h));
      const box = choices[0] || {x: ir.x + ir.width/2-105, y: ir.y-85, w:210, h:65};
      return JSON.stringify({box, viewport:{w:innerWidth,h:innerHeight}});
    })()"""
    result = json.loads(torzon_solve.eval_js(script))
    if "error" in result:
        raise RuntimeError(result["error"])
    return result


def crop_login_captcha(screenshot: Path, fields: dict) -> bytes:
    with Image.open(screenshot) as page:
        box = fields["box"]
        viewport = fields["viewport"]
        sx = page.width / viewport["w"]
        sy = page.height / viewport["h"]
        padding = 12
        left = max(0, int((box["x"] - padding) * sx))
        top = max(0, int((box["y"] - padding) * sy))
        right = min(page.width, int((box["x"] + box["w"] + padding) * sx))
        bottom = min(page.height, int((box["y"] + box["h"] + padding) * sy))
        if right <= left or bottom <= top:
            raise RuntimeError("Captcha crop is outside screenshot")
        image = page.crop((left, top, right, bottom))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()


def read_login_captcha(png: bytes) -> str:
    key = openai_key()
    payload = {
        "model": torzon_solve.MODEL,
        "reasoning": {"effort": "medium"},
        "max_output_tokens": 2000,
        "instructions": "Read the characters displayed in the captcha image, left to right. "
                        "Reply with only the exact sequence of letters and digits, preserving case. "
                        "Do not add spaces, punctuation, or an explanation.",
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": "Transcribe the full captcha code in this image."},
            {"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(png).decode()},
        ]}],
    }
    request = urllib.request.Request(
        "https://api.openai.com/v1/responses", data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        result = json.load(response)
    answer = "".join(part.get("text", "") for item in result["output"]
                     if item["type"] == "message" for part in item["content"]).strip()
    if not re.fullmatch(r"[A-Za-z0-9]{4,8}", answer):
        raise RuntimeError(f"Model did not return a 4–8 character code: {answer!r}")
    return answer


def solve_login_captcha() -> None:
    title = torzon_solve.eval_js("document.title")
    if "Login" not in title:
        raise RuntimeError(f"Expected login page, got {title!r}")
    fields = login_fields()
    with tempfile.TemporaryDirectory(prefix="torzon_login_") as folder:
        screenshot = Path(folder) / "login.png"
        torzon_solve.tb("screenshot", str(screenshot))
        if not screenshot.is_file():
            raise RuntimeError("Tor Browser did not save the screenshot")
        answer = read_login_captcha(crop_login_captcha(screenshot, fields))
    script = """(() => {
      const el = [...document.querySelectorAll('input')].find(el =>
        /captcha/i.test([el.name, el.id, el.placeholder, el.getAttribute('aria-label')].join(' ')));
      if (!el) throw Error('Captcha input disappeared');
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
      setter.call(el, ANSWER);
      el.dispatchEvent(new Event('input', {bubbles:true}));
      el.dispatchEvent(new Event('change', {bubbles:true}));
      return el.value;
    })()""".replace("ANSWER", json.dumps(answer))
    filled = torzon_solve.eval_js(script)
    if filled != answer:
        raise RuntimeError("Captcha field did not retain model answer")
    print(f"Login captcha read and filled: {answer}", flush=True)
    print("Stopped before submitting the login form.", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("solve-entry", "solve-login-captcha"))
    args = parser.parse_args()
    if args.command == "solve-entry":
        frame_dir = Path("/tmp/tz_frames")
        frame_dir.mkdir(exist_ok=True)
        for previous in frame_dir.glob("*"):
            if previous.is_file():
                previous.unlink()
        torzon_solve.FRAMES.clear()
        torzon_solve.CAPTIONS.clear()
        torzon_solve.CLOCK[0] = time.time()
        print("Solving six-box entry challenge...", flush=True)
        torzon_solve.solve()
        title = torzon_solve.eval_js("document.title")
        if "Login" not in title:
            raise RuntimeError(f"Entry challenge did not reach login page: {title}")
        print("Entry solved; login page visible.", flush=True)
    else:
        solve_login_captcha()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
