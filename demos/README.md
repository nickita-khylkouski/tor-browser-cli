# Pi challenge and recording demos

The TorZon demo extension at `.pi/extensions/torzon.ts` registers `solve_entry`
and `solve_login_captcha` in Pi when run from this checkout. The login tool
fills the captcha field and leaves form submission to the agent. Both tools
use the visible `tor-browser` CLI session.

Install `uv`, `ffmpeg`, and the Tor Browser CLI first. Set `OPENAI_API_KEY` or
`OPENAI_API_KEY_FILE` for the vision step. The model defaults to
`gpt-6.3-astra`; set `TOR_BROWSER_VISION_MODEL` to choose another compatible
vision model. The demo scripts also accept a local key file at
`~/.config/conversation-coach/openai.key` when no environment setting is given.

For a two-window macOS recording, run
`uv run --with pillow --no-project python demos/record_current_windows.py`.
It captures a Pi Terminal window and a visible Tor Browser window, following
new window IDs after browser restarts. The output MP4 and window log are
written beside the script. Stop with Ctrl+C to finalize the MP4.

Review and redact the resulting recording before sharing it: Terminal may
display account details or other private data during an agent run.
