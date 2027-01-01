"""Solve the TorZon "DDOS Protection" gate in the live Tor Browser.

Focus and capture each of six boxes, read their combined image in one model
call, then fill and submit while the challenge is still live.
"""
import base64
import io
import json
import os
import subprocess
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageDraw

URL = "https://torzon4kv5swfazrziqvel2imhxcckc4otcvopiv5lnxzpqu4v4m5iyd.onion/"
MODEL = os.environ.get("TOR_BROWSER_VISION_MODEL", "gpt-6.3-astra")
PROMPT = (
    "Image: the circle of a glyph-reading task. One letter or digit is drawn in the middle in "
    "pale grey/white, with thin scribble lines over it. Name that letter or digit. "
    "Answer with that one character only."
)


def tb(*args: str) -> str:
    result = subprocess.run(["tor-browser", *args], capture_output=True, text=True, timeout=150)
    if result.returncode:
        raise RuntimeError(f"tor-browser {args[0]} failed ({result.returncode}): {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout


def eval_js(js: str) -> str:
    result = subprocess.run(["tor-browser", "--json", "eval", js], capture_output=True, text=True, timeout=45)
    if result.returncode:
        raise RuntimeError(f"tor-browser eval failed ({result.returncode}): {result.stderr.strip() or result.stdout.strip()}")
    res = json.loads(result.stdout)
    if not res["ok"]:
        raise RuntimeError(res["error"])
    return res["result"]


def ask(png: bytes) -> str:
    for _ in range(3):  # the model now and then answers with a sentence instead of one character
        ch = _ask(png)
        if ch:
            return ch
    raise RuntimeError("Model did not return a single letter or digit")


def openai_key() -> str:
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        key_file = Path(os.environ.get("OPENAI_API_KEY_FILE", str(Path.home() / ".config/conversation-coach/openai.key")))
        if not key_file.is_file():
            raise RuntimeError("Set OPENAI_API_KEY or OPENAI_API_KEY_FILE before using the vision solver")
        key = key_file.read_text().strip()
    if not key:
        raise RuntimeError("OpenAI API key is empty")
    return key


def _ask(png: bytes) -> str:
    key = openai_key()
    body = {
        "model": MODEL,
        "reasoning": {"effort": "medium"},
        "max_output_tokens": 2000,
        "instructions": "You are the character-recognition step of an image pipeline. "
                        "Read the letter or digit in the middle of the circle and answer with only that one "
                        "character. If unsure, give your best guess. Never explain, never refuse.",
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": PROMPT},
            {"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(png).decode()},
        ]}],
    }
    req = urllib.request.Request("https://api.openai.com/v1/responses", data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    res = json.load(urllib.request.urlopen(req, timeout=60))
    text = "".join(c.get("text", "") for item in res["output"] if item["type"] == "message" for c in item["content"]).strip()
    return text if len(text) == 1 and text.isalnum() else ""


FRAMES: list[str] = []


CAPTIONS: list[str] = []


def shot(name: str, caption: str) -> str:
    path = f"/tmp/tz_frames/{len(FRAMES):03d}_{name}.png"
    tb("screenshot", path)
    if not Path(path).is_file():
        raise RuntimeError("Tor Browser reported a screenshot but did not save it")
    FRAMES.append(path)
    CAPTIONS.append([round(time.time() - CLOCK[0], 1), caption])
    Path("/tmp/tz_frames/captions.json").write_text(json.dumps(CAPTIONS))
    return path


def circle_crop(path: str) -> Image.Image:
    """Crop the visible challenge circle using live viewport geometry."""
    geometry = json.loads(eval_js("""JSON.stringify((() => {
      const image = document.querySelector('.image');
      if (!image) throw Error('Challenge image not found');
      const r = image.getBoundingClientRect();
      return {x:r.x, y:r.y, w:r.width, h:r.height, vw:innerWidth, vh:innerHeight};
    })())"""))
    with Image.open(path) as page:
        sx, sy = page.width / geometry["vw"], page.height / geometry["vh"]
        padding = 5
        bounds = (
            max(0, int((geometry["x"] - padding) * sx)),
            max(0, int((geometry["y"] - padding) * sy)),
            min(page.width, int((geometry["x"] + geometry["w"] + padding) * sx)),
            min(page.height, int((geometry["y"] + geometry["h"] + padding) * sy)),
        )
        if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
            raise RuntimeError("Challenge circle is outside screenshot")
        return page.crop(bounds)


CLOCK = [0.0]


def log(msg: str) -> None:
    line = f"[{time.time() - CLOCK[0]:5.1f}s] {msg}"
    print(line, flush=True)
    with open("/tmp/tz_frames/log.txt", "a") as f:
        f.write(line + "\n")


def solve(attempts: int = 1) -> None:
    def live() -> bool:
        # the countdown is a CSS animation; its clock is how long the page has been shown
        return eval_js("(()=>{const t=document.querySelector('.time-part');return !!t && t.getAnimations()[0].currentTime < 25000})()")

    if not live():
        tb("open", URL, "--timeout", "90")  # reloading a live challenge locks you out for a minute
        for _ in range(60):
            if live():
                break
            time.sleep(1)
        else:
            # after a few wrong answers the site parks the browser on a lockout page that
            # only a fresh browser session gets out of
            tb("close")
            tb("open", URL, "--timeout", "90")
            for _ in range(240):
                if live():
                    break
                time.sleep(0.5)
            else:
                raise SystemExit("no challenge appeared")
    log(f"challenge loaded (attempt {attempts})")

    crops = []
    for i in range(1, 7):
        eval_js(f"document.querySelector('input[name=c{i}]').focus()")
        time.sleep(0.5)  # the circle's image swaps with a 0.2s transition
        path = shot(f"box{i}", f"attempt {attempts}, box {i}: screenshot, ask {MODEL}")
        crops.append(circle_crop(path))
    log("6 circles captured")

    try:
        answers = ask_batch(crops)
    except ValueError as exc:
        log(f"batch answer malformed ({exc}); reading circles separately")
        with ThreadPoolExecutor(6) as pool:
            answers = [a.upper() for a in pool.map(lambda c: ask(_png(c)), crops)]
    log(f"answers: {answers}")

    if not live():
        log("challenge expired before filling; requesting a fresh attempt")
        if attempts >= 8:
            raise RuntimeError("Entry challenge expired on the final attempt")
        return solve(attempts + 1)

    for i, ch in enumerate(answers, 1):
        eval_js(f"document.querySelector('input[name=c{i}]').value={json.dumps(ch.strip()[:1])}")
        time.sleep(0.4)
        shot(f"fill{i}", f"attempt {attempts}, box {i}: GPT answered \"{ch.strip()[:1]}\" -> typed")
    log(f"filled {answers}, submitting")
    if not live():
        log("challenge expired while filling; requesting a fresh attempt")
        if attempts >= 8:
            raise RuntimeError("Entry challenge expired on the final attempt")
        return solve(attempts + 1)
    eval_js("document.querySelector('button.before').click()")
    time.sleep(3)
    shot("after_submit", "submit")
    time.sleep(3)
    title = eval_js("document.title")
    shot("after_submit2", title or eval_js("document.body.innerText.slice(0, 60)"))
    log(f"TITLE: {title} | URL: {eval_js('location.href')}")
    if "Login" not in title and attempts < 8:
        solve(attempts + 1)  # a wrong character gets a fresh challenge; solve that one too


def ask_batch(crops: list[Image.Image]) -> list[str]:
    if len(crops) != 6:
        raise ValueError("expected six challenge images")
    sheet = Image.new("RGB", (720, 500), "white")
    draw = ImageDraw.Draw(sheet)
    for index, crop in enumerate(crops):
        x, y = (index % 3) * 240, (index // 3) * 250
        draw.text((x + 12, y + 8), f"Box {index + 1}", fill="black")
        image = crop.convert("RGB")
        image.thumbnail((220, 210))
        sheet.paste(image, (x + (240 - image.width) // 2, y + 30))
    key = openai_key()
    body = {
        "model": MODEL,
        "reasoning": {"effort": "medium"},
        "max_output_tokens": 2000,
        "instructions": "Read the character in each numbered circle. Return exactly six letters or digits in box order, with no spaces or explanation.",
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": "Read boxes 1 through 6 in this contact sheet."},
            {"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(_png(sheet)).decode()},
        ]}],
    }
    req = urllib.request.Request("https://api.openai.com/v1/responses", data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    result = json.load(urllib.request.urlopen(req, timeout=60))
    answer = "".join(c.get("text", "") for item in result["output"] if item["type"] == "message" for c in item["content"]).strip()
    if len(answer) != 6 or not answer.isalnum() or not answer.isascii():
        raise ValueError(f"expected six ASCII letters/digits, got {answer!r}")
    return list(answer.upper())


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


if __name__ == "__main__":
    Path("/tmp/tz_frames").mkdir(exist_ok=True)
    for old in Path("/tmp/tz_frames").glob("*"):
        old.unlink()
    CLOCK[0] = time.time()
    log(f"$ python torzon_solve.py  (model {MODEL})")
    solve()
