"""Structure-based challenge detection with agent-overridable selectors and crop."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw


DETECT_JS = r"""(() => {
  const visible = el => { const r=el.getBoundingClientRect(); return r.width>0 && r.height>0; };
  const rect = el => { const r=el.getBoundingClientRect(); return [r.x,r.y,r.width,r.height]; };
  const singles=[...document.querySelectorAll('input[maxlength="1"]')].filter(visible);
  const captcha=[...document.querySelectorAll('input')].find(el =>
    visible(el) && /captcha/i.test([el.id,el.name,el.placeholder,el.getAttribute('aria-label')].join(' ')));
  const images=[...document.querySelectorAll('img,canvas,svg,.image')].filter(visible);
  if (singles.length>=6) {
    const near=images.find(el => { const r=el.getBoundingClientRect(); return r.width>=40 && r.width<=400 && r.top>=singles[0].getBoundingClientRect().bottom-20; });
    if (near) return {mode:'six',input_selector:'input[maxlength="1"]',region:rect(near)};
  }
  if (captcha) {
    const cr=captcha.getBoundingClientRect();
    const above=images.filter(el => { const r=el.getBoundingClientRect(); return r.height>=15 && r.height<=120 && r.bottom<=cr.top+5 && cr.top-r.bottom<=180; })
      .sort((a,b)=>b.getBoundingClientRect().bottom-a.getBoundingClientRect().bottom)[0];
    if (above) return {mode:'text',input_selector:captcha.id ? '#'+CSS.escape(captcha.id) : 'input[name="'+captcha.name+'"]',region:rect(above)};
  }
  if (/click the open circle/i.test(document.body?.innerText||'')) {
    const canvas=images.find(el=>el.localName==='canvas');
    if (canvas) return {mode:'click',region:rect(canvas)};
  }
  return {mode:null,reason:'No supported challenge structure found'};
})()"""


def _eval(ctrl: Any, expression: str) -> Any:
    return ctrl.eval_js(expression)["result"]


def _region(ctrl: Any, selector: str) -> list[float]:
    expression = f"""(() => {{ const el=document.querySelector({json.dumps(selector)});
      if (!el) throw Error('Image selector not found'); const r=el.getBoundingClientRect();
      return [r.x,r.y,r.width,r.height]; }})()"""
    return _eval(ctrl, expression)


def _image(ctrl: Any, region: list[float]) -> Image.Image:
    with tempfile.TemporaryDirectory(prefix="tor_challenge_") as folder:
        path = str(Path(folder) / "crop.png")
        ctrl.screenshot(path=path, region=region)
        with Image.open(path) as source:
            return source.convert("RGB")


def _answer(image: Image.Image, mode: str, model: str, key_file: str | None) -> str:
    key = Path(key_file).expanduser().read_text().strip() if key_file else os.environ.get("OPENAI_API_KEY", "")
    if not key:
        raise ValueError("Set OPENAI_API_KEY in the daemon environment or pass --key-file")
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    instruction = {
        "six": "Read the six numbered crops in order. Reply with exactly six letters or digits and nothing else.",
        "text": "Read the captcha image. Reply with only its exact letters and digits, preserving case.",
        "click": "Find the ring with an opening. Reply as JSON with x and y coordinates from 0 to 1 relative to this image, at the ring center.",
    }[mode]
    payload = {"model": model, "max_output_tokens": 1000, "instructions": instruction,
               "input": [{"role": "user", "content": [{"type": "input_text", "text": instruction},
                   {"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()}]}]}
    request = urllib.request.Request("https://api.openai.com/v1/responses", data=json.dumps(payload).encode(),
                                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=90) as response:
        result = json.load(response)
    return "".join(part.get("text", "") for item in result.get("output", []) if item.get("type") == "message"
                   for part in item.get("content", []) if part.get("type") == "output_text").strip()


def run_challenge(ctrl: Any, action: str, mode: str = "auto", input_selector: str | None = None,
                  image_selector: str | None = None, region: list[float] | None = None,
                  submit_selector: str | None = None, model: str = "gpt-6.3-astra",
                  key_file: str | None = None) -> dict[str, Any]:
    detected = _eval(ctrl, DETECT_JS)
    selected = detected.get("mode") if mode == "auto" else mode
    if image_selector:
        region = _region(ctrl, image_selector)
    region = region or detected.get("region")
    input_selector = input_selector or detected.get("input_selector")
    if not selected and mode == "auto" and input_selector:
        count = _eval(ctrl, f"document.querySelectorAll({json.dumps(input_selector)}).length")
        selected = "six" if count == 6 else "text"
    if not selected and mode == "auto" and region and not input_selector:
        selected = "click"
    if not selected or not region:
        return {"ok": False, "error": detected.get("reason", "No image region found"), "detected": detected}
    spec = {"mode": selected, "region": region, "input_selector": input_selector, "detected": detected}
    if action == "detect":
        return {"ok": True, **spec}
    if selected in ("six", "text") and not input_selector:
        raise ValueError("Text challenges require --input-selector")

    if selected == "six":
        count = _eval(ctrl, f"document.querySelectorAll({json.dumps(input_selector)}).length")
        if count != 6:
            raise ValueError(f"Expected six answer inputs; found {count}")
        tiles = []
        for index in range(6):
            _eval(ctrl, f"document.querySelectorAll({json.dumps(input_selector)})[{index}].focus()")
            time.sleep(0.25)
            tiles.append(_image(ctrl, region))
        width, height = max(t.width for t in tiles), max(t.height for t in tiles)
        sheet = Image.new("RGB", (width * 3, (height + 28) * 2), "white")
        draw = ImageDraw.Draw(sheet)
        for index, tile in enumerate(tiles):
            x, y = index % 3 * width, index // 3 * (height + 28)
            draw.text((x + 8, y + 5), str(index + 1), fill="black")
            sheet.paste(tile, (x, y + 28))
        answer = _answer(sheet, selected, model, key_file)
        if not re.fullmatch(r"[A-Za-z0-9]{6}", answer):
            raise ValueError(f"Model returned invalid six-character answer: {answer!r}")
        for index, character in enumerate(answer):
            _eval(ctrl, f"""(() => {{const el=document.querySelectorAll({json.dumps(input_selector)})[{index}];
                el.value={json.dumps(character)}; el.dispatchEvent(new Event('input',{{bubbles:true}}));}})()""")
    elif selected == "text":
        answer = _answer(_image(ctrl, region), selected, model, key_file)
        if not re.fullmatch(r"[A-Za-z0-9]{3,12}", answer):
            raise ValueError(f"Model returned invalid text answer: {answer!r}")
        _eval(ctrl, f"""(() => {{const el=document.querySelector({json.dumps(input_selector)});
            if (!el) throw Error('Answer input missing'); el.value={json.dumps(answer)};
            el.dispatchEvent(new Event('input',{{bubbles:true}}));}})()""")
    else:
        answer = _answer(_image(ctrl, region), selected, model, key_file)
        point = json.loads(answer)
        if not all(isinstance(point.get(k), (int, float)) and 0 <= point[k] <= 1 for k in ("x", "y")):
            raise ValueError("Model returned invalid click coordinates")
        ctrl.click(x=round(region[0] + point["x"] * region[2]), y=round(region[1] + point["y"] * region[3]))
    if submit_selector:
        _eval(ctrl, f"""(() => {{const el=document.querySelector({json.dumps(submit_selector)});
            if (!el) throw Error('Submit selector missing'); el.click();}})()""")
    return {"ok": True, "mode": selected, "answer": answer, "submitted": bool(submit_selector), "url": ctrl._drv().current_url}
