#!/usr/bin/env python3
"""One-shot upload page: serves a picker on the LAN, saves the first image sent, then exits."""
import http.server, os, re, sys, threading, time

DEST = os.path.expanduser("~/stencil-uploads")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
MAX = 40 * 1024 * 1024

PAGE = b"""<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Send stencil</title><style>body{font:18px system-ui;margin:2em;max-width:30em}
button,input{font-size:1.1em;margin:.5em 0}#s{font-weight:bold}</style></head><body>
<h2>Send a design to the computer</h2>
<input type="file" id="f" accept="image/*"><br><button id="b">Send</button><p id="s"></p>
<script>
b.onclick = async () => {
  const file = f.files[0]; if (!file) { s.textContent = "Pick an image first."; return; }
  s.textContent = "Sending...";
  try {
    const r = await fetch("/upload", { method: "POST", body: file,
      headers: { "X-Filename": encodeURIComponent(file.name) } });
    s.textContent = r.ok ? "Sent! You can close this page." : "Failed: " + await r.text();
  } catch (e) { s.textContent = "Failed: " + e; }
};
</script></body></html>"""

class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
        self.wfile.write(PAGE)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if self.path != "/upload" or not 0 < n <= MAX:
            self.send_response(400); self.end_headers(); self.wfile.write(b"bad upload"); return
        data = self.rfile.read(n)
        from urllib.parse import unquote
        name = os.path.basename(unquote(self.headers.get("X-Filename", "design")))
        name = re.sub(r"[^A-Za-z0-9._-]", "_", name) or "design"
        os.makedirs(DEST, exist_ok=True)
        path = os.path.join(DEST, f"{int(time.time())}-{name}")
        with open(path, "wb") as fh: fh.write(data)
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
        print(f"SAVED {path} ({n} bytes)", flush=True)
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def log_message(self, *a): pass

srv = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), H)
print(f"listening on port {PORT}", flush=True)
srv.serve_forever()
