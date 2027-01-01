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

For a smooth two-window macOS recording, run
`python3 demos/record_windows_native.py --output-dir /path/to/recordings`.
It uses ScreenCaptureKit to capture the Pi Terminal and Tor Browser windows
independently at up to 60 fps, follows a replacement Tor window after a
browser restart, and combines both tracks into a 60 fps MP4 after you stop
it with Ctrl+C. It also retains the two source MOV files for editing.
Use `--seconds 5` for a short verification recording before a demo. The
older `record_current_windows.py` is a 1 fps fallback only.

Review and redact the resulting recording before sharing it: Terminal may
display account details or other private data during an agent run.
