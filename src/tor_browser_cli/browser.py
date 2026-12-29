"""Visible stock Tor Browser controller via geckodriver (Marionette)."""

from __future__ import annotations

import os
import shutil
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from selenium import webdriver
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    JavascriptException,
    NoSuchElementException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.actions.action_builder import ActionBuilder
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.support.ui import Select

from .tor_control import TorController, find_tor_browser_app

SCREENSHOT_DIR = Path("/tmp/tor-browser-agent")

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
}

SNAPSHOT_JS = r"""
const interactiveOnly = arguments[0];
const maxChars = arguments[1];

// Clear previous transient refs
document.querySelectorAll('[data-tb-ref]').forEach(el => el.removeAttribute('data-tb-ref'));

const selector = [
  'a[href]',
  'button',
  'input',
  'textarea',
  'select',
  'summary',
  '[role="button"]',
  '[role="link"]',
  '[role="textbox"]',
  '[role="searchbox"]',
  '[role="combobox"]',
  '[role="checkbox"]',
  '[role="radio"]',
  '[role="tab"]',
  '[role="menuitem"]',
  '[contenteditable="true"]',
  '[onclick]'
].join(',');

function isVisible(el) {
  if (!el) return false;
  const style = window.getComputedStyle(el);
  if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
    return false;
  }
  const rect = el.getBoundingClientRect();
  if (rect.width < 2 || rect.height < 2) return false;
  return true;
}

function getLabel(el) {
  const aria = el.getAttribute('aria-label');
  if (aria && aria.trim()) return aria.trim();
  const title = el.getAttribute('title');
  const placeholder = el.getAttribute('placeholder');
  const alt = el.getAttribute('alt') || (el.querySelector('img[alt]') && el.querySelector('img[alt]').getAttribute('alt'));
  let txt = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  if (!txt && el.id) {
    const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
    if (lbl) txt = (lbl.innerText || lbl.textContent || '').replace(/\s+/g, ' ').trim();
  }
  if (!txt && el.tagName === 'INPUT' && el.value && ['submit', 'button', 'reset'].includes((el.type || '').toLowerCase())) {
    txt = el.value.trim();
  }
  const out = txt || placeholder || alt || title || el.getAttribute('name') || '';
  return out.slice(0, 100);
}

const rawNodes = Array.from(document.querySelectorAll(selector));
const elements = [];
let idx = 1;

for (const el of rawNodes) {
  if (elements.length >= 250) break;
  if (el.tagName === 'INPUT' && (el.type || '').toLowerCase() === 'hidden') continue;
  if (!isVisible(el)) continue;

  const ref = 'e' + idx++;
  el.setAttribute('data-tb-ref', ref);

  const tag = el.tagName.toLowerCase();
  const role = el.getAttribute('role') || '';
  const type = tag === 'input' ? ((el.type || 'text').toLowerCase()) : '';
  const label = getLabel(el);
  let href = '';
  if (tag === 'a' && el.href) {
    href = el.href.slice(0, 140);
  }
  let value = '';
  if ((tag === 'input' && !['password', 'submit', 'button', 'hidden'].includes(type)) || tag === 'textarea' || tag === 'select') {
    value = String(el.value || '').slice(0, 80);
  }
  elements.push({ ref, tag, role, type, label, href, value });
}

let text = '';
if (!interactiveOnly && document.body) {
  text = (document.body.innerText || '').replace(/\n{3,}/g, '\n\n').trim();
  if (text.length > maxChars) {
    text = text.slice(0, maxChars) + `\n... [truncated, ${text.length} total chars]`;
  }
}

return {
  url: window.location.href,
  title: document.title || '',
  elements,
  text,
};
"""


class _NoJsFallbackParser(HTMLParser):
    """Minimal HTML text/link extractor if JS is disabled on a page."""

    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self._in_a = False
        self._href = ""
        self._a_text: list[str] = []
        self.links: list[dict[str, str]] = []
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript"):
            self._skip = True
        elif t == "a":
            ad = dict(attrs)
            if ad.get("href"):
                self._in_a = True
                self._href = ad["href"] or ""
                self._a_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript"):
            self._skip = False
        elif t == "a" and self._in_a:
            self.links.append({"label": " ".join(self._a_text).strip()[:100], "href": self._href[:140]})
            self._in_a = False

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        s = data.strip()
        if not s:
            return
        self.text_parts.append(s)
        if self._in_a:
            self._a_text.append(s)


def _find_geckodriver() -> str:
    found = shutil.which("geckodriver")
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / "geckodriver"
    if local_bin.exists():
        return str(local_bin)
    raise FileNotFoundError("geckodriver not found in PATH or ~/.local/bin/geckodriver")


class TorBrowserController:
    """Owns one TorController + one visible stock Tor Browser Selenium session."""

    def __init__(self, headless: bool = False) -> None:
        self.headless = headless
        self.tor = TorController()
        self.driver: webdriver.Firefox | None = None

    def start(self) -> None:
        self.tor.start(timeout=90.0)

        app = find_tor_browser_app()
        ff_bin = app / "Contents" / "MacOS" / "firefox"
        if not ff_bin.exists():
            raise FileNotFoundError(f"Tor Browser firefox binary missing: {ff_bin}")

        options = Options()
        options.binary_location = str(ff_bin)
        if self.headless:
            options.add_argument("-headless")

        # Point Tor Browser at our managed Tor daemon & suppress the manual Connect prompt
        prefs: dict[str, Any] = {
            "extensions.torlauncher.start_tor": False,
            "extensions.torlauncher.prompt_at_startup": False,
            "torbrowser.settings.quickstart.enabled": True,
            "network.proxy.type": 1,
            "network.proxy.socks": "127.0.0.1",
            "network.proxy.socks_port": self.tor.socks_port,
            "network.proxy.socks_version": 5,
            "network.proxy.socks_remote_dns": True,
            "network.dns.blockDotOnion": False,
            "media.peerconnection.enabled": False,
            "browser.startup.homepage": "about:blank",
            "browser.startup.page": 0,
            "browser.shell.checkDefaultBrowser": False,
            "browser.aboutwelcome.enabled": False,
            "dom.disable_beforeunload": True,
        }
        for k, v in prefs.items():
            options.set_preference(k, v)

        env = os.environ.copy()
        env["TOR_SKIP_LAUNCH"] = "1"
        env["TOR_TRANSPROXY"] = "0"
        env["TOR_SOCKS_HOST"] = "127.0.0.1"
        env["TOR_SOCKS_PORT"] = str(self.tor.socks_port)
        env["TOR_CONTROL_PORT"] = str(self.tor.control_port)

        service = Service(executable_path=_find_geckodriver(), env=env)
        self.driver = webdriver.Firefox(service=service, options=options)
        self.driver.set_page_load_timeout(90)
        self.driver.set_script_timeout(30)
        try:
            self.driver.set_window_size(1280, 860)
        except WebDriverException:
            pass

    def _drv(self) -> webdriver.Firefox:
        if self.driver is None:
            raise RuntimeError("Tor Browser is not started")
        return self.driver

    def status(self) -> dict[str, Any]:
        drv = self._drv()
        try:
            bootstrap = self.tor.get_bootstrap_status()
        except Exception as e:
            bootstrap = f"unknown ({e})"
        return {
            "ok": True,
            "running": True,
            "socks_addr": f"127.0.0.1:{self.tor.socks_port}",
            "bootstrap": bootstrap,
            "url": drv.current_url,
            "title": drv.title,
            "tab_count": len(drv.window_handles),
        }

    def open(self, url: str, timeout: int = 90) -> dict[str, Any]:
        drv = self._drv()
        clean = url.strip()
        if not clean.startswith(("http://", "https://", "about:")):
            clean = ("http://" if ".onion" in clean else "https://") + clean
        drv.set_page_load_timeout(max(10, int(timeout)))
        timed_out = False
        try:
            drv.get(clean)
        except TimeoutException:
            timed_out = True
            try:
                drv.execute_script("window.stop();")
            except Exception:
                pass
        return {
            "ok": True,
            "message": "Page load timed out (stopped and returned partial page)." if timed_out else "Opened page.",
            "url": drv.current_url,
            "title": drv.title,
        }

    def snapshot(self, interactive_only: bool = False, max_chars: int = 6000) -> dict[str, Any]:
        drv = self._drv()
        try:
            data = drv.execute_script(SNAPSHOT_JS, interactive_only, max_chars)
            return {"ok": True, **data}
        except JavascriptException:
            parser = _NoJsFallbackParser()
            parser.feed(drv.page_source or "")
            elements = [
                {"ref": f"e{i+1}", "tag": "a", "role": "", "type": "", "label": lk["label"], "href": lk["href"], "value": ""}
                for i, lk in enumerate(parser.links[:150])
            ]
            body = "" if interactive_only else "\n".join(parser.text_parts)[:max_chars]
            return {
                "ok": True,
                "fallback_nojs": True,
                "url": drv.current_url,
                "title": drv.title,
                "elements": elements,
                "text": body,
            }

    def screenshot(self, path: str | None = None, full_page: bool = False) -> dict[str, Any]:
        drv = self._drv()
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        out_path = Path(path).expanduser().resolve() if path else (SCREENSHOT_DIR / "latest.png")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if full_page:
            drv.save_full_page_screenshot(str(out_path))
        else:
            drv.save_screenshot(str(out_path))
        try:
            dims = drv.execute_script("return [window.innerWidth, window.innerHeight];")
            w, h = int(dims[0]), int(dims[1])
        except Exception:
            sz = drv.get_window_size()
            w, h = int(sz.get("width", 0)), int(sz.get("height", 0))
        return {
            "ok": True,
            "path": str(out_path),
            "width": w,
            "height": h,
            "url": drv.current_url,
            "title": drv.title,
        }

    def _find_ref(self, ref: str):
        drv = self._drv()
        clean = ref.lstrip("@")
        try:
            return drv.find_element(By.CSS_SELECTOR, f'[data-tb-ref="{clean}"]')
        except NoSuchElementException as exc:
            raise ValueError(
                f"Element @{clean} not found. Run `tor-browser snapshot` first to refresh refs."
            ) from exc

    def click(self, ref: str | None = None, x: int | None = None, y: int | None = None) -> dict[str, Any]:
        drv = self._drv()
        if x is not None and y is not None:
            actions = ActionBuilder(drv)
            actions.pointer_action.move_to_location(int(x), int(y))
            actions.pointer_action.click()
            actions.perform()
            time.sleep(0.4)
            return {
                "ok": True,
                "message": f"Clicked coordinates ({x}, {y}).",
                "url": drv.current_url,
                "title": drv.title,
            }

        if not ref:
            raise ValueError("Provide either ref (@eN) or x, y coordinates.")

        el = self._find_ref(ref)
        try:
            drv.execute_script("arguments[0].scrollIntoView({block: 'center', inline: 'nearest'});", el)
        except Exception:
            pass
        try:
            el.click()
        except ElementClickInterceptedException:
            drv.execute_script("arguments[0].click();", el)
        time.sleep(0.4)
        return {
            "ok": True,
            "message": f"Clicked @{ref.lstrip('@')}.",
            "url": drv.current_url,
            "title": drv.title,
        }

    def fill(self, ref: str, text: str, submit: bool = False, clear: bool = True) -> dict[str, Any]:
        drv = self._drv()
        el = self._find_ref(ref)
        try:
            drv.execute_script("arguments[0].scrollIntoView({block: 'center', inline: 'nearest'});", el)
        except Exception:
            pass
        el.click()
        if clear:
            try:
                el.clear()
            except Exception:
                pass
        el.send_keys(text)
        if submit:
            el.send_keys(Keys.RETURN)
            time.sleep(0.5)
        return {
            "ok": True,
            "message": f"Filled @{ref.lstrip('@')}" + (" and pressed Enter." if submit else "."),
            "url": drv.current_url,
            "title": drv.title,
        }

    def select(self, ref: str, value: str) -> dict[str, Any]:
        el = self._find_ref(ref)
        sel = Select(el)
        try:
            sel.select_by_visible_text(value)
        except NoSuchElementException:
            sel.select_by_value(value)
        return {"ok": True, "message": f"Selected {value!r} on @{ref.lstrip('@')}."}

    def press(self, key: str) -> dict[str, Any]:
        drv = self._drv()
        mapped = KEY_MAP.get(key.lower(), key)
        ActionChains(drv).send_keys(mapped).perform()
        time.sleep(0.3)
        return {
            "ok": True,
            "message": f"Pressed {key}.",
            "url": drv.current_url,
            "title": drv.title,
        }

    def scroll(self, direction: str = "down", px: int = 650) -> dict[str, Any]:
        drv = self._drv()
        if direction == "top":
            drv.execute_script("window.scrollTo(0, 0);")
        elif direction == "bottom":
            drv.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        else:
            delta = int(px) if direction == "down" else -int(px)
            drv.execute_script("window.scrollBy(0, arguments[0]);", delta)
        return {"ok": True, "message": f"Scrolled {direction}."}

    def back(self) -> dict[str, Any]:
        drv = self._drv()
        drv.back()
        time.sleep(0.4)
        return {"ok": True, "message": "Navigated back.", "url": drv.current_url, "title": drv.title}

    def forward(self) -> dict[str, Any]:
        drv = self._drv()
        drv.forward()
        time.sleep(0.4)
        return {"ok": True, "message": "Navigated forward.", "url": drv.current_url, "title": drv.title}

    def reload(self) -> dict[str, Any]:
        drv = self._drv()
        drv.refresh()
        time.sleep(0.4)
        return {"ok": True, "message": "Reloaded page.", "url": drv.current_url, "title": drv.title}

    def tabs(self) -> dict[str, Any]:
        drv = self._drv()
        current = drv.current_window_handle
        out = []
        for i, h in enumerate(drv.window_handles):
            drv.switch_to.window(h)
            out.append({"index": i, "active": h == current, "url": drv.current_url, "title": drv.title})
        drv.switch_to.window(current)
        return {"ok": True, "tabs": out}

    def new_tab(self, url: str | None = None) -> dict[str, Any]:
        drv = self._drv()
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

    def new_circuit(self) -> dict[str, Any]:
        msg = self.tor.new_circuit()
        return {"ok": True, "message": msg}

    def close(self) -> None:
        if self.driver is not None:
            try:
                self.driver.quit()
            except Exception:
                pass
            self.driver = None
        self.tor.stop()
