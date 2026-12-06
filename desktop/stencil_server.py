#!/usr/bin/env python3
"""Stencil on this PC: serves the app from docs/ to the browser and drives the TP88 over USB.

usage: stencil_server.py [--no-browser] [--port 8088]

The printer freezes if a job arrives all at once, and leaves blank bands if it arrives too slowly.
Jobs are re-cut into 32-row strips and sent at 30 KB/s, the pace verified on 2026-12-05.

Everything that happens (helper, printer and the app in the browser) is recorded, one JSON object
per line, in ~/.local/state/stencil/events.jsonl, so problems can be diagnosed afterwards without
anyone copying logs by hand.
"""
import argparse, glob, http.server, json, os, re, secrets, select, socket, subprocess, sys, threading, time, traceback, tty, webbrowser
from urllib.parse import unquote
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


# ---- designs from the phone --------------------------------------------------------------------
# An upload page on the home network, switched on from the app. Its address carries a random code,
# it turns itself off after IDLE_STOP seconds without use, and it only accepts images.

PHONE_PORT = 8765
PICTURES = os.path.join(os.path.expanduser("~/Pictures"), "Stencil")
IDLE_STOP = 15 * 60
MAX_UPLOAD = 40 * 1024 * 1024
IMAGE_TYPES = {b"\xff\xd8\xff": ".jpg", b"\x89PNG": ".png", b"GIF8": ".gif", b"RIFF": ".webp"}

UPLOAD_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Send to Stencil Print Studio</title>
<style>body{margin:0;background:#0b0b0e;color:#f2f0f8;font:17px/1.4 system-ui,-apple-system,sans-serif;padding:28px 20px}
h1{font-size:22px;margin:0 0 6px}p{color:#a39fb5;margin:0 0 22px}
label{display:block;background:#5b3fd9;color:#fff;text-align:center;border-radius:12px;padding:18px;font-weight:600}
input{display:none}ul{list-style:none;padding:0;margin:22px 0 0}li{padding:10px 0;border-bottom:1px solid #2a2933}
.ok{color:#6ee7a0}.bad{color:#ff8a80}</style></head><body>
<h1>Send to Stencil Print Studio</h1><p>Pick one or more designs. They appear on the sheet on the computer.</p>
<label>Choose designs<input id="f" type="file" accept="image/*" multiple></label><ul id="l"></ul>
<script>
f.onchange = async () => {
  for (const file of f.files) {
    const li = document.createElement("li"); li.textContent = file.name + " … sending"; l.prepend(li);
    try {
      const r = await fetch(location.pathname.replace(/\\/?$/, "/upload"), { method: "POST", body: file,
        headers: { "X-Filename": encodeURIComponent(file.name) } });
      li.textContent = file.name + (r.ok ? " ✓ sent" : " ✕ " + await r.text()); li.className = r.ok ? "ok" : "bad";
    } catch (e) { li.textContent = file.name + " ✕ couldn't reach the computer"; li.className = "bad"; }
  }
  f.value = "";
};
</script></body></html>"""


def lan_address():
    """This computer's address on the home network (no packet is actually sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
        try:
            sk.connect(("192.0.2.1", 9)); return sk.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def qr_svg(text):
    try:
        import qrcode, qrcode.image.svg
        img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, border=2)
        return img.to_string(encoding="unicode")
    except Exception as e:
        log("warning", what=f"couldn't make a QR code: {e!r}")
        return None


class PhoneInbox:
    def __init__(self):
        self.lock = threading.Lock()
        self.items = []                         # [{id, name, path, type}]
        self.server = None
        self.token = None
        self.last_use = 0.0

    def start(self):
        with self.lock:
            if self.server is None:
                self.token = secrets.token_urlsafe(9)
                srv = http.server.ThreadingHTTPServer(("0.0.0.0", PHONE_PORT), PhoneHandler)
                self.server = srv
                threading.Thread(target=srv.serve_forever, daemon=True, name="phone").start()
                threading.Thread(target=self._idle_watch, args=(srv,), daemon=True, name="phone-idle").start()
                log("phone_receive_on", port=PHONE_PORT)
            self.last_use = time.monotonic()
            url = f"http://{lan_address()}:{PHONE_PORT}/u/{self.token}"
        return {"url": url, "qr": qr_svg(url), "stopsAfterIdleMin": IDLE_STOP // 60}

    def stop(self, why="stopped from the app"):
        with self.lock:
            srv, self.server, self.token = self.server, None, None
        if srv:
            threading.Thread(target=lambda: (srv.shutdown(), srv.server_close()), daemon=True).start()
            log("phone_receive_off", reason=why)

    def _idle_watch(self, srv):
        while self.server is srv:
            time.sleep(10)
            if self.server is srv and time.monotonic() - self.last_use > IDLE_STOP:
                self.stop(f"unused for {IDLE_STOP // 60} minutes")

    def save(self, name, data):
        ext = next((e for magic, e in IMAGE_TYPES.items() if data.startswith(magic)), None)
        if ext == ".webp" and data[8:12] != b"WEBP": ext = None
        if not ext:
            raise ValueError("That isn't a picture the app can use (JPEG, PNG, GIF or WebP).")
        stem = re.sub(r"[^A-Za-z0-9 ._-]", "_", os.path.splitext(os.path.basename(name))[0]).strip(" .") or "design"
        os.makedirs(PICTURES, exist_ok=True)
        path, n = os.path.join(PICTURES, stem + ext), 2
        while os.path.exists(path):
            path, n = os.path.join(PICTURES, f"{stem}-{n}{ext}"), n + 1
        with open(path, "wb") as f: f.write(data)
        with self.lock:
            self.last_use = time.monotonic()
            item = {"id": len(self.items) + 1, "name": os.path.basename(path), "path": path,
                    "type": {".jpg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}[ext]}
            self.items.append(item)
        log("phone_received", file=path, bytes=len(data))
        return item

    @property
    def receiving(self):
        return self.server is not None


INBOX = PhoneInbox()


class PhoneHandler(http.server.BaseHTTPRequestHandler):
    """The upload page the phone sees. Nothing else of the app is reachable from the network."""
    def log_message(self, *a): pass

    def _token_ok(self):
        m = re.fullmatch(r"/u/([A-Za-z0-9_-]+)(/upload)?/?", self.path.split("?")[0])
        return m if m and INBOX.token and secrets.compare_digest(m.group(1), INBOX.token) else None

    def _reply(self, code, body, ctype="text/plain; charset=utf-8"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b))); self.send_header("Cache-Control", "no-store")
        self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        m = self._token_ok()
        if not m or m.group(2):
            log("phone_refused", path=self.path[:80], client=self.client_address[0]); return self._reply(404, "Not found")
        INBOX.last_use = time.monotonic()
        self._reply(200, UPLOAD_PAGE, "text/html; charset=utf-8")

    def do_POST(self):
        m = self._token_ok()
        if not m or not m.group(2):
            log("phone_refused", path=self.path[:80], client=self.client_address[0]); return self._reply(404, "Not found")
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= MAX_UPLOAD: raise ValueError("The picture is too big (40 MB at most).")
            INBOX.save(unquote(self.headers.get("X-Filename", "design")), self.rfile.read(n))
            self._reply(200, "ok")
        except ValueError as e:
            log("phone_upload_rejected", error=str(e)); self._reply(400, str(e))
        except Exception as e:
            log("crash", where="phone upload", error=repr(e), trace=traceback.format_exc()); self._reply(500, "The computer couldn't save it.")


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
        except (BrokenPipeError, ConnectionResetError):
            pass                                # the browser closed the page mid-reply: nothing wrong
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
        if p == "/api/inbox":
            after = int((self.path.split("after=")[1:] or ["0"])[0].split("&")[0] or 0)
            with INBOX.lock:
                items = [{"id": i["id"], "name": i["name"]} for i in INBOX.items if i["id"] > after]
            return self._json({"receiving": INBOX.receiving, "items": items})
        m = re.fullmatch(r"/api/inbox/(\d+)", p)
        if m:
            item = next((i for i in INBOX.items if i["id"] == int(m.group(1))), None)
            if not item: return self._json({"error": "no such design"}, 404)
            with open(item["path"], "rb") as f: data = f.read()
            self.send_response(200); self.send_header("Content-Type", item["type"])
            self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
            return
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
            if p == "/api/phone/start":
                try:
                    return self._json(INBOX.start())
                except OSError as e:
                    log("phone_receive_failed", error=str(e))
                    return self._json({"error": f"Couldn't open the upload page ({e.strerror or e})."}, 409)
            if p == "/api/phone/stop":
                INBOX.stop(); return self._json({"ok": True})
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
    pid_file = os.path.join(LOG_DIR, "helper.pid")     # lets tools restart exactly this process
    with open(pid_file, "w") as f: f.write(str(os.getpid()))
    try:
        srv.serve_forever()
    finally:
        log("helper_stop")
        try:
            with open(pid_file) as f:
                if f.read().strip() == str(os.getpid()): os.remove(pid_file)
        except OSError:
            pass


if __name__ == "__main__":
    main()
