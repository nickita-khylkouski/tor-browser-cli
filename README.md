# tor-browser-cli

Minimal CLI + persistent **WebDriver BiDi** daemon that lets AI agents (**Pi**, Claude Code, Codex, etc.) control a **live, visible stock Tor Browser window**—combining the best engineering patterns from `browser-use/ax.py`, `vercel-labs/agent-browser`, `microsoft/playwright-mcp`, and `tor-browser-mcp` with a single Python dependency (`selenium`).

## Architecture

```text
Agent (Pi / Claude / Codex)  ──bash + read──▶  tor-browser CLI (--session)
                                                    │ Unix socket (0600, lock-free ping)
                                                    ▼
                                             tor-browser-daemon
                                               ├── Bundled tor daemon (IsolateSOCKSAuth + ControlPort HS_DESC/GeoIP + warm cache)
                                               ├── Fast Tor-only stdlib socks5h:// fetch (no GUI needed)
                                               └── Stock Tor Browser GUI via WebDriver BiDi (zero DOM mutation)
```

### What's Under the Hood (v0.2)
- **Native WebDriver BiDi (`enable_bidi=True`):** In-memory `(contextId, sharedId)` monotonic sticky refs (`@e1`, `@e2`, …) across nested iframes and open Shadow DOM—**zero DOM mutation**, works even when page JS is disabled (`sandbox="tor-agent"`).
- **Interleaved reading-order snapshots (`browser-use/ax.py` format):** Unified stream of `##` headings, visible text, and inline `@eN` controls with real ARIA/form states (`checked`/`unchecked`, `expanded`, `disabled`, collapsed `<select>` options, hidden `<input type=file>`), `*@eN` new-element diff markers, modal auto-scoping, and **80/20 head+tail truncation**.
- **Actionability + DOM settle:** Pre-click `checkVisibility` + `elementFromPoint` occlusion checks with automatic center-scroll retry and named blocker errors (`Target covered by <div#banner>`), `MutationObserver` + BiDi network settle returning `navigated to ...` / `page changed` / `no change`, and BiDi dialog gating (auto-accepts `alert`/`beforeunload`, never freezes Marionette on `confirm`/`prompt`).
- **Real Tor Browser hygiene:** Clones stock `profile.default`, wires `TOR_CONTROL_COOKIE_AUTH_FILE` cleanly (zero cookie warnings, zero `TOR_TRANSPROXY` bug), persists Tor consensus cache for 2–5s warm restarts, inspects live circuits + GeoIP countries + `HS_DESC` failures (`NOT_FOUND` vs slow PoW), and auto-recovers if the window is closed manually.
- **Two-lane race-free daemon:** Lock-free `<1ms` `ping`, `flock` startup mutex, atomic `.tmp`→`.sock` publish, HTTP-smuggling guard, rotating 1 MB logs, and multi-session isolation (`--session`).

## Prerequisites (macOS & Linux)

1. **Tor Browser** (`/Applications/Tor Browser.app` on macOS, or standard Linux paths / `TOR_BROWSER_DIR`):
   ```bash
   brew install --cask tor-browser
   ```
2. **`geckodriver`** in `PATH` or `~/.local/bin/geckodriver`:
   ```bash
   brew install geckodriver
   ```
3. **`uv`** (Python 3.11+):
   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

## Install

```bash
uv tool install git+https://github.com/nickita-khylkouski/tor-browser-cli.git
```

### Install the Pi Skill

```bash
mkdir -p ~/.pi/agent/skills/tor-browser
cp skills/tor-browser/SKILL.md ~/.pi/agent/skills/tor-browser/SKILL.md
```

## Usage

```bash
# Fast Tor-only read (no browser window launched)
tor-browser fetch http://2gzyxa5ihm7nsggfxnu52rck2vv4rvmdlkiu3zzui5du4xyclen53wid.onion
tor-browser circuit

# Live visible Tor Browser GUI
tor-browser open https://check.torproject.org
tor-browser open http://duckduckgogg42xjoc72x3sjasowoarfbgcmvfimaftt6twagswzczad.onion

tor-browser snapshot                      # interleaved reading order + sticky @eN + *@eN diff
tor-browser snapshot -i --viewport        # interactive elements currently on screen
tor-browser screenshot --annotate         # PNG with @eN labels overlaid

tor-browser fill @e29 "tor onion" --submit
tor-browser wait --text "Onion Services" --text "Error"
tor-browser click @e3                     # occlusion-checked BiDi click (--force to override)
tor-browser hover @e4
tor-browser select @e5 "Option"
tor-browser upload @e7 ./file.txt
tor-browser press Meta+a
tor-browser scroll down
tor-browser dialog accept                 # handle open confirm/prompt

tor-browser tabs | new-tab <url> | tab 0 | close-tab
tor-browser new-circuit --clear           # full New Identity (cookies/storage + fresh circuits)
tor-browser close
```

## Long-running collection

Use a site configuration file to detect server-side queue or block pages. Patterns are regular expressions and match the page title or the first 20,000 characters of body text:

```json
{
  "example.onion": {
    "block_title": ["Access Queue", "Temporarily blocked"],
    "block_text": ["try again later"]
  }
}
```

```bash
tor-browser --pace 2 --site-config site.json open https://example.onion/
tor-browser --site-config site.json status --expect-title "Listings"
tor-browser cookies save ~/.tor-browser-agent/listings-cookies.json
tor-browser --json snapshot --structured
tor-browser screenshot crop.png --region 100 150 300 120
tor-browser fetch --session https://example.onion/listings
```

`--pace` persists a minimum interval between browser navigation actions and fetches in the daemon session; use `--pace 0` to disable it. A detected block or an unexpected title exits nonzero. If a site maintains a server-side block, `new-circuit --clear` cannot reset it: stop the crawl, close Tor Browser, reopen the site, clear its entry challenge, log in, then verify `status --expect-title` before resuming. Cookie restore only helps while the server still accepts that session. `fetch --session` sends same-origin browser cookies and uses Tor's browser SOCKS isolation, but a site may still require a full browser page load.

`fill --submit` presses Enter. For button-driven forms, use `fill @e2 "query" --button @e5` to click an explicit button. The CLI does not guess a button.
`eval` only falls back to statement-body parsing for a reported syntax error. Use `eval --retry-safe` on read-only expressions if a transient BiDi syntax error occurs; it retries once before that fallback. It is opt-in so an expression with side effects is never repeated silently.

## Image challenges

`challenge detect` reports a proposed mode and CSS-pixel crop without solving. `challenge solve` accepts `--mode six|text|click`, `--input-selector`, `--image-selector` or `--region`, and an optional `--submit-selector`. The six-box mode captures the image after focusing each box, combines six labeled crops, and makes one vision request. The text mode fills a nearby captcha field. The click mode requests normalized coordinates for an open-ring image. Omit `--submit-selector` to leave a filled challenge unsubmitted.

```bash
tor-browser --json challenge detect
tor-browser challenge solve --mode six --input-selector 'input[maxlength="1"]' --image-selector .image --submit-selector 'button[type=submit]' --key-file ~/.secrets/openai-key
```

The solver reads `OPENAI_API_KEY` from the daemon environment or `--key-file`; it never prints the key. Detection is based on page structure. When detection misses, an agent can supply the mode, selectors, and region explicitly.

Pass `--session <name>` for isolated parallel sessions, `--json` for machine output, or `--headless` for headless runs.

## License

MIT
