// USB connection to the TP88 through the desktop helper (desktop/stencil_server.py).
// Same interface as Printer in printer.js, so the rest of the app doesn't care which one it has.
// Only used when the app is opened from that helper on this computer; elsewhere it's Bluetooth.

const POLL_MS = 1500;
const RECONNECT_MS = 3000;
const sleep = ms => new Promise(r => setTimeout(r, ms));

/** True when the page is served by the desktop helper. */
export async function usbAvailable() {
  if (!["localhost", "127.0.0.1"].includes(location.hostname)) return false;
  try {
    const r = await fetch("api/usb", { cache: "no-store" });
    return r.ok && (await r.json()).usb === true;
  } catch { return false; }
}

export class UsbPrinter extends EventTarget {
  isUsb = true;
  device = null;
  status = {};
  #connected = false;
  #busy = false;
  #pollTimer = null;
  #reconnectTimer = null;
  #paper;

  get connected() { return this.#connected; }
  get busy() { return this.#busy; }

  async #api(path, opts = {}) {
    const r = await fetch(`api/usb/${path}`, { cache: "no-store", ...opts });
    const j = await r.json().catch(() => ({ error: `${r.status} ${r.statusText}` }));
    if (!r.ok) throw new Error(j.error || `${r.status} ${r.statusText}`);
    return j;
  }

  async connect(onStep = () => {}) {
    onStep("Connecting over USB…");
    try {
      const j = await this.#api("connect", { method: "POST" });
      this.#online(j.port, j.status);
    } catch (e) {
      this.log(`USB connect failed: ${e.message}`);
      throw e;
    } finally {
      onStep("");
    }
  }

  disconnect() { this.#offline("disconnected"); }

  #online(port, status) {
    clearInterval(this.#reconnectTimer); this.#reconnectTimer = null;
    this.device = { port };
    const was = this.#connected;
    this.#connected = true;
    if (!was) { this.log(`connected over USB (${port})`); this.#emit("connection"); }
    this.#apply(status);
    clearInterval(this.#pollTimer);
    this.#pollTimer = setInterval(() => {
      if (this.#connected && !this.#busy) this.refreshStatus().catch(() => {});
    }, POLL_MS);
  }

  #offline(why) {
    clearInterval(this.#pollTimer);
    if (!this.#connected) return;
    this.#connected = false;
    this.#paper = undefined;     // a sheet may be swapped while we can't see it
    this.log(why);
    this.#emit("connection");
    // Plugging back in or switching on again reconnects without a click.
    if (!this.#reconnectTimer) this.#reconnectTimer = setInterval(async () => {
      try { const j = await this.#api("connect", { method: "POST" }); this.#online(j.port, j.status); } catch {}
    }, RECONNECT_MS);
  }

  async refreshStatus() {
    let j;
    try { j = await this.#api("status"); }
    catch (e) { this.#offline(`lost the helper: ${e.message}`); throw e; }
    if (!j.connected) { this.#offline("printer unplugged or switched off"); throw new Error("Printer disconnected"); }
    this.#apply(j.status);
  }

  #apply(s = {}) {
    Object.assign(this.status, s);
    this.#emit("status");
    if (s.paper != null && s.paper !== this.#paper) {
      const first = this.#paper === undefined;
      this.#paper = s.paper;
      if (!first) {
        this.log(`paper sensor: sheet ${s.paper ? "loaded" : "removed"}`);
        this.dispatchEvent(new CustomEvent("paper", { detail: { loaded: s.paper } }));
      }
    }
  }

  async print(job, onProgress) {
    if (this.#busy) throw new Error("Already printing");
    this.#busy = true;
    try {
      const t0 = performance.now();
      this.log(`print: ${job.length} bytes over USB, paced at 30 KB/s`);
      await this.#api("print", { method: "POST", body: job, headers: { "Content-Type": "application/octet-stream" } });
      for (;;) {
        await sleep(200);
        const p = await this.#api("progress");
        if (p.total) onProgress?.(p.sent / p.total);
        if (p.state === "error") throw new Error(p.error);
        if (p.state === "done") break;
      }
      this.log(`printed in ${((performance.now() - t0) / 1000).toFixed(1)}s`);
    } catch (e) {
      this.log(`print failed: ${e.message}`);
      throw e;
    } finally {
      this.#busy = false;
      this.refreshStatus().catch(() => {});
    }
  }

  #emit(type) { this.dispatchEvent(new Event(type)); }

  log(text) { this.dispatchEvent(new CustomEvent("log", { detail: text })); }

  // ---- forwarding the app's log to the helper's file on disk ----
  #outbox = [];
  #flushing = false;

  /** Queue one entry for the helper's log file. Kept and retried if the helper is briefly away. */
  report(kind, msg) {
    this.#outbox.push({ t: new Date().toISOString(), kind, msg });
    if (this.#outbox.length > 2000) this.#outbox.splice(0, this.#outbox.length - 2000);
    this.#flush();
  }

  async #flush() {
    if (this.#flushing || !this.#outbox.length) return;
    this.#flushing = true;
    try {
      while (this.#outbox.length) {
        const batch = this.#outbox.slice(0, 200);
        const r = await fetch("api/log", { method: "POST", headers: { "Content-Type": "application/json" },
                                           body: JSON.stringify({ entries: batch }) });
        if (!r.ok) throw new Error(`log upload ${r.status}`);
        this.#outbox.splice(0, batch.length);
      }
    } catch {
      setTimeout(() => this.#flush(), 5000);    // helper restarting or busy: try again shortly
    } finally {
      this.#flushing = false;
    }
  }
}
