# Pi browser run checks

- Use `tor-browser open URL --timeout 90` for navigation. `snapshot` has no `--timeout`; use `tor-browser wait --load --timeout 90` before `tor-browser snapshot` when a page is still loading.
- Check each command's exit status. A failed CLI command is not evidence that a page loaded or a challenge passed.
- Use the `solve_entry` and `solve_login_captcha` tools for their respective visible challenges. The login tool fills the captcha field only. Check the page title and URL after submitting a form before claiming login succeeded.
- At each stage, record the observed title and URL: queue, entry challenge, login, logged-in page, and final page. Stop or recover explicitly when a stage changes unexpectedly.
- For research, define the pages and pagination range before crawling. Keep a source URL for each extracted fact, distinguish title/author search from full-body search, and label uncovered areas as incomplete. Do not claim complete coverage from a partial crawl.
- Do not print passwords, PINs, tokens, or recovery phrases in Terminal output or report files intended for sharing.
