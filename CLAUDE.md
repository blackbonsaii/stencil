# Stencil Print Studio: guide for Claude

Read this first. It's written so any Claude (the Claude app, claude.ai, or Claude Code) can help with this
project without having seen it before, including when the owner is away from the computer and only has a phone.

## What it is

A web app for sizing tattoo designs and printing them as thermal stencils on a **Phomemo TP88** (an A4/Letter
thermal printer, 203 dpi). The owner is a tattoo artist and is not a programmer: explain in plain words, give
exact steps, and don't assume they can edit code from their phone.

Two ways it runs:

| | Desktop (main way, since 2026-12) | Phone (original) |
|---|---|---|
| Where | Linux Mint PC, Firefox, http://localhost:8088 | iPhone, **Bluefy** browser, https://blackbonsaii.github.io/stencil/ |
| Printer link | USB cable, through a small Python helper | Bluetooth LE (Web Bluetooth) |
| Code | branch `usb-printing` (v2.2, "Stencil Print Studio") | branch `main` (v2.1, "Stencil"), served by GitHub Pages from `docs/` |

The desktop version is the same app plus `desktop/stencil_server.py`, which serves `docs/` and talks to the
printer over USB. `usb-printing` is deliberately **not merged** into `main` yet, so the live phone site is unchanged.

## Using it (desktop)

- Open **Stencil Print Studio** from the desktop or app menu. The helper starts by itself at login.
- Tool rail: **Add** (pick files; you can also drop or paste pictures), **Phone** (QR code to send designs from
  the phone), **Sheet** (whole sheet), **True size** (1 in on screen = 1 in on paper, after a one-time bank-card
  calibration), **Dots** (every dot the printer will burn).
- Right panel: width/height in inches, ±10%, Crop, Remove; Line thickness; Darkness; Mirror; sheet position;
  Print. Calibration and Diagnostics are at the bottom.
- Designs sent from the phone are saved in `~/Pictures/Stencil`.
- The owner prints at **low Darkness** on purpose: more heat can wrinkle the stencil sheet. Don't suggest
  raising Darkness as a fix.

## Troubleshooting (what actually happened, and what fixed it)

| Symptom | Cause | Fix |
|---|---|---|
| Print feeds a little (about an inch) then stops; printer stops answering | On USB: data sent too fast floods the printer and it freezes | The helper paces jobs at **30 KB/s in 32-row strips**. Turn the printer off and on to unfreeze it. Don't change the pace. |
| Even blank bands (about ½ in) across the print, design taller than it should be | Data sent too slowly (about 16 KB/s): the printer runs dry and feeds extra paper | Same: 30 KB/s. |
| Phone app: `print failed: printer stopped responding (N of M bytes sent)` | Bluetooth path; **not yet solved**. Suspects: low battery at the time, or the iPhone's saved pairing being stale | Charge the printer fully; on the iPhone: Settings › Bluetooth › TP88 › Forget This Device, then reconnect in the app. Or use the desktop (USB) version. |
| Phone app connects, disconnects, reconnects over and over | Same suspects (battery, stale pairing) | Same as above. |
| App shows **check cover** | Cover is open (status byte `99`; `98` = closed) | Close the cover fully. |
| App shows **no paper?** | Sheet not detected (paper byte `88`; `89` = loaded) | Reinsert the sheet straight until it grips. |
| Desktop app says printer not found / not allowed | USB cable is charge-only, printer off, or the one-time permission setup missing | Use a data USB cable, switch the printer on, try another port. Setup (once): `sudo sh ~/projects/stencil/desktop/setup-usb.sh`. |
| Desktop app won't open or shows an old version | Helper not running, or running old code | Run `sh ~/projects/stencil/desktop/restart-helper.sh`, then reload the page. |
| Phone can't open the QR upload page | Phone not on the same Wi-Fi, or the page timed out (it turns itself off after 15 idle minutes) | Same Wi-Fi; press Phone in the app again for a fresh code. |
| Print size looks wrong on screen | Screen not calibrated, or a different monitor | Calibration › Calibrate screen size, with a bank card. |
| Lines look thinner on screen than on paper | The Sheet view shrinks and smooths | Judge line thickness in **Dots** view, which is exact. |

Away from the computer with only a phone: the reliable fallback is the phone site in Bluefy. If that fails,
the owner can't fix the desktop remotely; help them with the steps above, and the cause can be read from the
logs once back at the PC.

## Diagnostics

Everything is recorded automatically; read the logs before asking the owner to copy anything:

- Desktop: `~/.local/state/stencil/events.jsonl` (one JSON object per line; `src` is `helper` or `app`).
  Key events: `print_start` (size, `lead_blank_in`, printer status), `print_end` (`effective_rate`,
  `printer_said_done`), `warning` (e.g. printer stopped answering after a print), `connected`/`disconnected`,
  `paper`, `cover`, `battery`, `phone_*`, `crash` (with traceback).
- Phone and desktop: the app keeps its last 2000 log lines in the browser; the **Diagnostics › Copy log** button copies them.

## Facts about the printer (verified)

- 203 dpi; print width **208 bytes = 1664 dots** per row (8.2 in); bands of at most 255 rows.
- Stencil sheets: 8.5 × 11 in overall, printable tissue **214 × 259 mm**; first printed row lands 0.25 in below
  the top of a freshly inserted sheet; it prints to the bottom edge. Scale verified true (4 in square = 4 in).
- The printer doesn't rewind: a second print on the same sheet starts where the last stopped, plus about 3.5 mm.
- Rows must be reversed (the head lays dots right to left as seen from the printed side).
- Full command and status reference: `PROTOCOL.md`.

## Map of the code

- `docs/`: the app (no build step). `app.js` UI; `sheet.js` sheet preview, zoom modes; `imaging.js` and
  `raster.js` image → printer dots; `protocol.js` command bytes; `printer.js` Bluetooth; `usbprinter.js` USB
  via the helper; `crop.js`, `library.js` (recent designs, IndexedDB); `sw.js` offline cache (phone).
- `desktop/stencil_server.py`: the helper (serves the app, USB printing with pacing, phone upload page on
  port 8765, event log). `setup-usb.sh`, `restart-helper.sh`, `README.md`.
- `usbprint.py`: command-line USB printing (`python3 usbprint.py IMAGE --width-in 4.41 --band 32 --pause 0.222`).
- `upload_server.py`: older one-shot phone upload page (the Phone tool in the app replaces it).
- `tools/release.sh VERSION`: stamps a version on every file. Bump it on any change that ships to the phone.
- `test/parity.test.mjs`: printer data tests (Node; needs `"type": "module"` or a copy as `.mjs`).

## Working on it

- Keep things robust and self-diagnosing: new features should log what they do and fail with a clear message.
- Never change the 30 KB/s / 32-row pacing without a real print test.
- Ask before merging into `main`: that changes the live phone app.
