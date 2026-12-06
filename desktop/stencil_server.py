#!/usr/bin/env python3
"""Stencil on this PC: serves the app from docs/ to the browser and drives the TP88 over USB.

usage: stencil_server.py [--no-browser] [--port 8088]

The printer freezes if a job arrives all at once, and leaves blank bands if it arrives too slowly.
Jobs are re-cut into 32-row strips and sent at 30 KB/s, the pace verified on 2026-12-05.

Everything that happens (helper, printer and the app in the browser) is recorded, one JSON object
per line, in ~/.local/state/stencil/events.jsonl, so problems can be diagnosed afterwards without
anyone copying logs by hand.
"""
import argparse, glob, http.server, json, os, select, subprocess, sys, threading, time, traceback, tty, webbrowser
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.normpath(os.path.join(HERE, "..", "docs"))
WIDTH_BYTES = 208
DPI = 203
BAND_ROWS = 32
RATE = 30_000                                   # bytes per second
QUERIES = [b"\x1f\x11\x08", b"\x1f\x11\x11", b"\x1f\x11\x12"]   # battery, paper, cover
MSG_LEN = {0x04: 3, 0x05: 3, 0x06: 3, 0x07: 5, 0x0f: 3}
SETUP_HINT = "run the one-time setup in a terminal: sudo sh ~/projects/stencil/desktop/setup-usb.sh"
JOB_DONE_WAIT = 20

LOG_DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "stencil")
LOG_FILE = os.path.join(LOG_DIR, "events.jsonl")
LOG_MAX_BYTES = 5 * 1024 * 1024                 # then rotate to events.1.jsonl (one old file kept)


# ---- event log ---------------------------------------------------------------------------------

class EventLog:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def write(self, src, event, **fields):
        rec = {"t": datetime.now().isoformat(timespec="milliseconds"), "src": src, "event": event, **fields}
        line = json.dumps(rec, default=str) + "\n"
        with self.lock:
            try:
                if os.path.exists(self.path) and os.path.getsize(self.path) > LOG_MAX_BYTES:
                    os.replace(self.path, self.path.replace(".jsonl", ".1.jsonl"))
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line)
            except OSError as e:                # never let logging take the printer down
                print(f"log write failed: {e}", file=sys.stderr)


LOG = EventLog(LOG_FILE)
log = lambda event, **f: LOG.write("helper", event, **f)


def code_version():
    try:
        rev = subprocess.run(["git", "-C", HERE, "describe", "--always", "--dirty"],
                             capture_output=True, text=True, timeout=3).stdout.strip()
    except Exception:
        rev = ""
    return rev or "unknown"


# ---- job handling ------------------------------------------------------------------------------

def reband(job):
    """Split a job into (head, rows, tail) so it can be re-sent in short strips. None if it isn't plain raster."""
    if job[:2] != b"\x1b\x40" or job[2:4] != b"\x1d\x28":
        return None
    i, rows = 9, bytearray()
    while job[i:i + 4] == b"\x1d\x76\x30\x00":
        w = job[i + 4] | job[i + 5] << 8
        h = job[i + 6] | job[i + 7] << 8
        if w != WIDTH_BYTES or len(job) < i + 8 + w * h:
            return None
        rows += job[i + 8:i + 8 + w * h]
        i += 8 + w * h
    return job[:9], bytes(rows), job[i:]


def describe_job(job):
    """Facts about a job for the log: total rows, how many blank rows lead in, how many are blank overall."""
    parts = reband(job)
    if parts is None:
        return {"raster": False}
    _, rows, _ = parts
    n = len(rows) // WIDTH_BYTES
    blank = [not any(rows[y * WIDTH_BYTES:(y + 1) * WIDTH_BYTES]) for y in range(n)]
    lead = next((y for y, b in enumerate(blank) if not b), n)
    return {"raster": True, "rows": n, "height_in": round(n / DPI, 2), "lead_blank_rows": lead,
            "lead_blank_in": round(lead / DPI, 2), "blank_rows": sum(blank), "density": job[8]}


def strips(job):
    """The pieces to send, each followed by a pause proportional to its size."""
    step = BAND_ROWS * WIDTH_BYTES
    parts = reband(job)
    if parts is None:
        return [job[i:i + step] for i in range(0, len(job), step)]
    head, rows, tail = parts
    out = [head]
    for y in range(0, len(rows), step):
        chunk = rows[y:y + step]
        n = len(chunk) // WIDTH_BYTES
        out.append(b"\x1d\x76\x30\x00" + WIDTH_BYTES.to_bytes(2, "little") + n.to_bytes(2, "little") + chunk)
    out.append(tail)
    return out


# ---- printer -----------------------------------------------------------------------------------

class UsbPrinter:
    def __init__(self):
        self.fd = None
        self.port = None
        self.lock = threading.Lock()            # one writer at a time
        self.status = {}
        self.job = {"state": "idle", "sent": 0, "total": 0, "error": None}
        self.job_done = threading.Event()
        self.last_reply = 0.0                   # when the printer last said anything

    @staticmethod
    def find():
        return (sorted(glob.glob("/dev/serial/by-id/*TP88*")) or sorted(glob.glob("/dev/ttyACM*")) or [None])[0]

    @property
    def busy(self):
        return self.job["state"] in ("sending", "finishing")

    def open(self):
        with self.lock:
            if self.fd is not None and os.path.exists(self.port):
                return
            self._close(None)
            port = self.find()
            if not port:
                raise RuntimeError("Printer not found. Check the USB cable and that the printer is switched on.")
            real = os.path.realpath(port)
            try:
                fd = os.open(real, os.O_RDWR | os.O_NOCTTY)
            except PermissionError:
                raise RuntimeError(f"This PC isn't allowed to use the printer yet: {SETUP_HINT}")
            except OSError as e:
                raise RuntimeError(f"Couldn't open the printer ({e.strerror})")
            tty.setraw(fd)
            self.fd, self.port = fd, real
            log("connected", port=real, by_id=port)
            threading.Thread(target=self._read_loop, args=(fd,), daemon=True, name="reader").start()

    def _close(self, why):
        fd, self.fd = self.fd, None
        self.status = {}
        if fd is not None:
            if why: log("disconnected", reason=why, port=self.port)
            try: os.close(fd)
            except OSError: pass

    def _write(self, data):
        fd = self.fd
        if fd is None:
            raise RuntimeError("Printer disconnected")
        view = memoryview(data)
        try:
            while view:
                view = view[os.write(fd, view):]
        except OSError as e:
            self._close(f"write failed: {e.strerror}")
            raise RuntimeError(f"Printer disconnected ({e.strerror})")

    def _read_loop(self, fd):
        buf = b""
        while self.fd == fd:
            try:
                ready, _, _ = select.select([fd], [], [], 0.5)
                if not ready:
                    continue
                chunk = os.read(fd, 256)
                why = "unplugged or switched off"
            except (OSError, ValueError) as e:
                chunk, why = b"", f"read failed: {e}"
            if not chunk:
                if self.fd == fd:
                    with self.lock: self._close(why)
                return
            self.last_reply = time.monotonic()
            buf += chunk
            while buf:
                if buf[0] != 0x1a:
                    log("printer_unrecognised", bytes=buf.hex(" ")); buf = b""; break
                if len(buf) < 2: break
                n = MSG_LEN.get(buf[1], len(buf))
                if len(buf) < n: break
                self._on_message(buf[:n]); buf = buf[n:]

    def _on_message(self, m):
        kind, v = m[1], m[2] if len(m) > 2 else None
        old = dict(self.status)
        if kind == 0x04:
            self.status["battery"] = v
            b = old.get("battery")
            if b is None or abs(v - b) >= 5 or v > 100:   # ignore 1% jitter; >100 is a glitch worth seeing
                log("battery", percent=v, was=b)
        elif kind == 0x06:
            self.status["paper"] = bool(v & 1)
            if old.get("paper") != self.status["paper"]:
                log("paper", loaded=self.status["paper"], was=old.get("paper"), raw=f"{v:02x}")
        elif kind == 0x05:
            self.status.update(coverClosed=v == 0x98, coverRaw=v)
            if old.get("coverRaw") != v:
                log("cover", closed=v == 0x98, raw=f"{v:02x}")
        elif kind == 0x0f:
            self.job_done.set()
            log("printer_job_done", raw=f"{v:02x}")
        else:
            log("printer_message", bytes=m.hex(" "))

    def refresh(self, wait=0.35):
        """Ask for battery, paper and cover while idle. Replies land in self.status."""
        if self.fd is not None and not self.busy:
            with self.lock:
                for q in QUERIES: self._write(q)
            time.sleep(wait)
        return dict(self.status)

    def start_print(self, job):
        if self.busy:
            raise RuntimeError("Already printing")
        if self.fd is None:
            raise RuntimeError("Printer not connected")
        self.job = {"state": "sending", "sent": 0, "total": len(job), "error": None}
        threading.Thread(target=self._print, args=(job,), daemon=True, name="print").start()

    def _print(self, job):
        pieces = strips(job)
        log("print_start", bytes=len(job), strips=len(pieces), rate=RATE, band_rows=BAND_ROWS,
            status=dict(self.status), **describe_job(job))
        t0 = time.monotonic()
        try:
            self.job_done.clear()
            with self.lock:
                for piece in pieces:
                    self._write(piece)
                    self.job["sent"] = min(self.job["total"], self.job["sent"] + len(piece))
                    time.sleep(len(piece) / RATE)
            sent_s = time.monotonic() - t0
            self.job["state"] = "finishing"
            got_done = self.job_done.wait(JOB_DONE_WAIT)
            finish_s = time.monotonic() - t0 - sent_s
            self.job["state"] = "done"
            log("print_end", ok=True, send_seconds=round(sent_s, 2), effective_rate=round(len(job) / sent_s),
                printer_said_done=got_done, done_after_seconds=round(finish_s, 2))
            if not got_done:
                log("warning", what=f"printer never said the job was finished ({JOB_DONE_WAIT}s)")
            self._check_alive()
        except Exception as e:
            self.job.update(state="error", error=str(e))
            log("print_end", ok=False, error=str(e), sent=self.job["sent"], total=len(job),
                seconds=round(time.monotonic() - t0, 2))

    def _check_alive(self):
        """After a print, the printer should still answer. Earlier freezes showed up exactly here."""
        before = self.last_reply
        try:
            self.refresh(wait=1.0)
        except RuntimeError as e:
            log("warning", what=f"printer gone after print: {e}"); return
        if self.last_reply == before:
            log("warning", what="printer stopped answering after the print (froze?)")


PRINTER = UsbPrinter()


# ---- web server --------------------------------------------------------------------------------

class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=DOCS, **kw)

    def log_message(self, *a):
        pass

    def log_error(self, fmt, *args):
        log("http_error", detail=fmt % args, path=getattr(self, "path", None))

    def _local_only(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("localhost", "127.0.0.1"):
            log("refused", host=host, path=self.path)
            self.send_error(403); return False
        return True

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")   # pick up app updates straight away
        super().end_headers()

    def _body(self, limit):
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 < n <= limit:
            raise ValueError("bad request size")
        return self.rfile.read(n)

    def _guard(self, fn):
        try:
            fn()
        except Exception as e:                  # report, keep serving
            log("crash", where=f"{self.command} {self.path}", error=repr(e), trace=traceback.format_exc())
            try: self._json({"error": f"helper error: {e}"}, 500)
            except Exception: pass

    def do_GET(self):
        if self._local_only(): self._guard(self._get)

    def do_POST(self):
        if self._local_only(): self._guard(self._post)

    def _get(self):
        p = self.path.split("?")[0]
        if p == "/api/usb":
            return self._json({"usb": True, "log": LOG_FILE})
        if p == "/api/usb/status":
            if PRINTER.fd is None:
                return self._json({"connected": False})
            try:
                return self._json({"connected": True, "status": PRINTER.refresh()})
            except RuntimeError:
                return self._json({"connected": False})
        if p == "/api/usb/progress":
            return self._json(PRINTER.job)
        return super().do_GET()

    def _post(self):
        p = self.path.split("?")[0]
        try:
            if p == "/api/usb/connect":
                try:
                    PRINTER.open()
                except RuntimeError as e:
                    log("connect_failed", error=str(e)); raise
                return self._json({"port": PRINTER.port, "status": PRINTER.refresh()})
            if p == "/api/usb/print":
                PRINTER.start_print(self._body(8 * 1024 * 1024))
                return self._json({"ok": True}, 202)
            if p == "/api/log":
                data = json.loads(self._body(1024 * 1024))
                for e in data.get("entries", [])[:500]:
                    LOG.write("app", e.get("kind", "log"), msg=str(e.get("msg", ""))[:4000], app_time=e.get("t"))
                return self._json({"ok": True})
        except RuntimeError as e:
            return self._json({"error": str(e)}, 409)
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        self.send_error(404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8088)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    url = f"http://localhost:{a.port}/"
    try:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    except OSError:                             # already running: just open the app
        if not a.no_browser: webbrowser.open(url)
        return
    threading.excepthook = lambda h: log("crash", where=f"thread {h.thread.name if h.thread else '?'}",
                                         error=repr(h.exc_value),
                                         trace="".join(traceback.format_exception(h.exc_type, h.exc_value, h.exc_traceback)))
    import signal                               # log a normal stop (logout, shutdown, kill) too
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown, daemon=True).start())
    log("helper_start", version=code_version(), pid=os.getpid(), port=a.port, python=sys.version.split()[0])
    print(f"Stencil running at {url}\nlog: {LOG_FILE}", flush=True)
    if not a.no_browser:
        threading.Timer(0.3, webbrowser.open, args=(url,)).start()
    try:
        srv.serve_forever()
    finally:
        log("helper_stop")


if __name__ == "__main__":
    main()
