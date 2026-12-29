# tor-browser-cli

Minimal CLI + persistent Unix-socket daemon that lets AI coding agents (**Pi**, Claude Code, Codex, etc.) control a **live, visible stock Tor Browser window**, modeled on [`vercel-labs/agent-browser`](https://github.com/vercel-labs/agent-browser).

## Architecture

```text
Agent (Pi / Claude / Codex)  ──bash + read──▶  tor-browser CLI
                                                    │ Unix socket (~/.tor-browser-agent/daemon.sock)
                                                    ▼
                                             tor-browser-daemon
                                               ├── Bundled tor daemon (IsolateSOCKSAuth + ControlPort)
                                               └── Stock Tor Browser GUI via geckodriver (Marionette)
```

- **Real stock Tor Browser GUI** (not Chromium with a proxy flag): preserves Tor Browser's fingerprint, letterboxing, remote DNS (`socks_remote_dns`), WebRTC disabled, and native `.onion` resolution.
- **Zero port conflicts:** launches Tor Browser's bundled `tor` binary on dedicated local ports with an ephemeral data directory, so it never collides with a manually opened Tor Browser.
- **Persistent session:** first command auto-starts Tor + visible Tor Browser; subsequent `snapshot` / `click` / `fill` / `screenshot` calls run against the live window in milliseconds.
- **Compact refs + vision:** `snapshot` emits short `@e1`, `@e2`, … handles (with an HTML fallback if JS is disabled); `screenshot` writes a PNG path that multimodal agents can view directly with their `read` tool.

## Prerequisites (macOS)

1. **Tor Browser** in `/Applications/Tor Browser.app` (or set `TOR_BROWSER_APP`):
   ```bash
   brew install --cask tor-browser
   ```
2. **`geckodriver`** in `PATH` (or `~/.local/bin/geckodriver`):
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

Or editable from a local clone:

```bash
git clone https://github.com/nickita-khylkouski/tor-browser-cli.git
cd tor-browser-cli
uv tool install --editable .
```

### Install the Pi Skill

```bash
mkdir -p ~/.pi/agent/skills/tor-browser
cp skills/tor-browser/SKILL.md ~/.pi/agent/skills/tor-browser/SKILL.md
```

If using a multimodal OpenAI-compatible model in `~/.pi/agent/models.json`, make sure `"input": ["text", "image"]` is set so Pi passes screenshots directly to the model when it calls `read`.

## Usage

```bash
tor-browser open https://check.torproject.org
tor-browser open http://duckduckgogg42xjoc72x3sjasowoarfbgcmvfimaftt6twagswzczad.onion

tor-browser snapshot                  # interactive @e1..@eN refs + visible text
tor-browser snapshot -i               # interactive elements only
tor-browser screenshot                # saves /tmp/tor-browser-agent/latest.png

tor-browser fill @e29 "tor onion" --submit
tor-browser click @e3                 # click by ref
tor-browser click --xy 420 310        # click by viewport coordinates
tor-browser select @e4 "Option"
tor-browser press Enter
tor-browser scroll down
tor-browser back

tor-browser tabs
tor-browser new-tab <url>
tor-browser tab 0
tor-browser close-tab

tor-browser new-circuit               # Tor ControlPort SIGNAL NEWNYM
tor-browser status
tor-browser close                     # cleanly stops Tor Browser + tor daemon
```

Pass `--json` before any subcommand for machine-readable output, or `--headless` on `start`/`open` to run without a visible window.

## License

MIT
