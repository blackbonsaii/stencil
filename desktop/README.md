# Stencil on this PC (USB)

The same app as the phone version, opened in the browser on this computer, printing over USB.

- **Start:** double-click **Stencil** on the desktop (or in the app menu). The browser opens at http://localhost:8088.
- **One-time setup** (already done on this PC): `sudo sh desktop/setup-usb.sh` lets the app use the printer without sudo.
- **Pacing:** jobs are re-cut into 32-row strips and sent at 30 KB/s. Faster freezes the printer; much slower leaves blank bands.

## Diagnostics

Everything is recorded automatically in `~/.local/state/stencil/events.jsonl`, one JSON object per line
(the file rotates to `events.1.jsonl` at 5 MB):

- `src: "helper"`: helper start/stop, printer connect/disconnect and why, battery/paper/cover changes,
  every print (`print_start` with size, blank lead rows and status; `print_end` with timing, effective
  rate, and whether the printer said it finished), a warning if the printer stops answering after a
  print, and any crash with its traceback.
- `src: "app"`: the app's own log from the browser: what was printed and where on the sheet, every error
  message shown on screen, and any error inside the app.

The app also keeps its last 2000 log lines in the browser (phone too), so they survive restarts.
