#!/usr/bin/env python3
"""Stencil on this PC: serves the app from docs/ to the browser and drives the TP88 over USB.

usage: stencil_server.py [--no-browser] [--port 8088]

The printer freezes if a job arrives all at once, and leaves blank bands if it arrives too slowly.
Jobs are re-cut into 32-row strips and sent at 30 KB/s, the pace verified on 2026-12-05.
"""
import argparse, glob, http.server, json, os, select, socket, sys, threading, time, tty, webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.normpath(os.path.join(HERE, "..", "docs"))
WIDTH_BYTES = 208
BAND_ROWS = 32
RATE = 30_000                                   # bytes per second
QUERIES = [b"\x1f\x11\x08", b"\x1f\x11\x11", b"\x1f\x11\x12"]   # battery, paper, cover
MSG_LEN = {0x04: 3, 0x05: 3, 0x06: 3, 0x07: 5, 0x0f: 3}
SETUP_HINT = "run the one-time setup in a terminal: sudo sh ~/projects/stencil/desktop/setup-usb.sh"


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


def strips(job):
    """The pieces to send, each followed by a pause proportional to its size."""
    parts = reband(job)
    if parts is None:
        step = BAND_ROWS * WIDTH_BYTES
        return [job[i:i + step] for i in range(0, len(job), step)]
    head, rows, tail = parts
    out = [head]
    step = BAND_ROWS * WIDTH_BYTES
    for y in range(0, len(rows), step):
        chunk = rows[y:y + step]
        n = len(chunk) // WIDTH_BYTES
        out.append(b"\x1d\x76\x30\x00" + WIDTH_BYTES.to_bytes(2, "little") + n.to_bytes(2, "little") + chunk)
    out.append(tail)
    return out


class UsbPrinter:
    def __init__(self):
        self.fd = None
        self.port = None
        self.lock = threading.Lock()            # one writer at a time
        self.status = {}
        self.job = {"state": "idle", "sent": 0, "total": 0, "error": None}
        self.job_done = threading.Event()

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
            self._close()
            port = self.find()
            if not port:
                raise RuntimeError("Printer not found. Check the USB cable and that the printer is switched on.")
            real = os.path.realpath(port)
            try:
                fd = os.open(real, os.O_RDWR | os.O_NOCTTY)
            except PermissionError:
                raise RuntimeError(f"This PC isn't allowed to use the printer yet: {SETUP_HINT}")
            tty.setraw(fd)
            self.fd, self.port = fd, real
            threading.Thread(target=self._read_loop, args=(fd,), daemon=True).start()

    def _close(self):
        fd, self.fd = self.fd, None
        self.status = {}
        if fd is not None:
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
            self._close()
            raise RuntimeError(f"Printer disconnected ({e.strerror})")

    def _read_loop(self, fd):
        buf = b""
        while self.fd == fd:
            try:
                ready, _, _ = select.select([fd], [], [], 0.5)
                if not ready:
                    continue
                chunk = os.read(fd, 256)
            except (OSError, ValueError):
                chunk = b""
            if not chunk:                       # unplugged or switched off
                if self.fd == fd:
                    with self.lock: self._close()
                return
            buf += chunk
            while buf:
                if buf[0] != 0x1a:
                    buf = buf[1:]; continue
                if len(buf) < 2: break
                n = MSG_LEN.get(buf[1], len(buf))
                if len(buf) < n: break
                self._on_message(buf[:n]); buf = buf[n:]

    def _on_message(self, m):
        kind, v = m[1], m[2] if len(m) > 2 else None
        if kind == 0x04: self.status["battery"] = v
        elif kind == 0x06: self.status["paper"] = bool(v & 1)
        elif kind == 0x05: self.status.update(coverClosed=v == 0x98, coverRaw=v)
        elif kind == 0x0f: self.job_done.set()

    def refresh(self):
        """Ask for battery, paper and cover while idle. Replies land in self.status."""
        if self.fd is not None and not self.busy:
            with self.lock:
                for q in QUERIES: self._write(q)
            time.sleep(0.35)
        return dict(self.status)

    def start_print(self, job):
        if self.busy:
            raise RuntimeError("Already printing")
        if self.fd is None:
            raise RuntimeError("Printer not connected")
        self.job = {"state": "sending", "sent": 0, "total": len(job), "error": None}
        threading.Thread(target=self._print, args=(job,), daemon=True).start()

    def _print(self, job):
        try:
            self.job_done.clear()
            with self.lock:
                for piece in strips(job):
                    self._write(piece)
                    self.job["sent"] = min(self.job["total"], self.job["sent"] + len(piece))
                    time.sleep(len(piece) / RATE)
            self.job["state"] = "finishing"
            self.job_done.wait(20)              # the printer says 1a 0f when it's done; don't hang if it doesn't
            self.job["state"] = "done"
        except Exception as e:
            self.job.update(state="error", error=str(e))


PRINTER = UsbPrinter()


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=DOCS, **kw)

    def log_message(self, *a):
        pass

    def _local_only(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("localhost", "127.0.0.1"):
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

    def do_GET(self):
        if not self._local_only(): return
        p = self.path.split("?")[0]
        if p == "/api/usb":
            return self._json({"usb": True})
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

    def do_POST(self):
        if not self._local_only(): return
        p = self.path.split("?")[0]
        try:
            if p == "/api/usb/connect":
                PRINTER.open()
                return self._json({"port": PRINTER.port, "status": PRINTER.refresh()})
            if p == "/api/usb/print":
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 < n <= 8 * 1024 * 1024:
                    return self._json({"error": "bad print job"}, 400)
                PRINTER.start_print(self.rfile.read(n))
                return self._json({"ok": True}, 202)
        except RuntimeError as e:
            return self._json({"error": str(e)}, 409)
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
    print(f"Stencil running at {url}", flush=True)
    if not a.no_browser:
        threading.Timer(0.3, webbrowser.open, args=(url,)).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
