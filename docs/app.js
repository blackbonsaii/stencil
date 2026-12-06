import { buildJob, DPI, FEED_LINES, INTER_JOB_GAP_DOTS, WIDTH_DOTS } from "./protocol.js?v=2.2";
import { Printer } from "./printer.js?v=2.2";
import { UsbPrinter, usbAvailable } from "./usbprinter.js?v=2.2";
import { loadDesign, cropDesign, designBlob, designThumb, grayAtSize, previewBitmap, ghostThumb, packRows, mergeRows,
         calibrationGray, sizeCheckDesign } from "./imaging.js?v=2.2";
import { listRecent, getRecent, touchRecent, removeRecent } from "./library.js?v=2.2";
import { openCrop } from "./crop.js?v=2.2";
const VERSION = "2.2";
import { SheetView, PRINT_X0, SHEET_H, fmtIn } from "./sheet.js?v=2.2";

const $ = id => document.getElementById(id);
const store = {
  get(k, d) { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} },
};

const settings = Object.assign({ threshold: 160, density: 4, mirror: false, topMarginIn: 0.25 },
                               store.get("settings", {}));
// On this PC the desktop helper serves the app and prints over USB; everywhere else it's Bluetooth.
const printer = (await usbAvailable()) ? new UsbPrinter() : new Printer();
const sheet = new SheetView($("sheet"));
applyCalibration();
const saved = store.get("sheet", { cursor: 0, ghosts: [] });
sheet.cursor = Math.max(sheet.topMargin, saved.cursor);
sheet.ghosts = saved.ghosts;

function applyCalibration() {
  sheet.topMargin = Math.round(settings.topMarginIn * DPI);
  sheet.bottom = SHEET_H;
}
const freshCursor = () => sheet.topMargin;


// ---- settings ---------------------------------------------------------------

$("thr").value = settings.threshold;
$("dens").value = settings.density;
$("mirror").checked = settings.mirror;
const showSettings = () => {
  $("thr-out").textContent = settings.threshold < 110 ? "thin" : settings.threshold > 190 ? "bold" : "normal";
  $("dens-out").textContent = `${settings.density} / 8`;
};
showSettings();

$("thr").addEventListener("input", e => { settings.threshold = +e.target.value; saveSettings(); refreshPreviews(); });
$("dens").addEventListener("input", e => { settings.density = +e.target.value; saveSettings(); });
$("mirror").addEventListener("change", e => { settings.mirror = e.target.checked; saveSettings(); refreshPreviews(); });
function saveSettings() { store.set("settings", settings); showSettings(); }

// ---- designs on the sheet ------------------------------------------------------

/** Put a design on the sheet. `recentId` links it to its entry in the recent list. */
function addDesign(design, widthIn, { recentId, keep = true } = {}) {
  const it = sheet.add(design, widthIn, recentId);
  it.keep = keep;               // false for test patterns, which don't go in the recent list
  $("empty-hint").hidden = true;
  return it;
}

$("size-check").addEventListener("click", () => {
  addDesign(sizeCheckDesign(DPI), 4, { keep: false });
  say("4 × 4 in size check placed. Print it, then measure the square's height and width.");
});

/** Open picture files (chosen, dropped, pasted or sent from the phone) and put each on the sheet. */
async function addFiles(files, from) {
  const pics = [...files].filter(f => !f.type || f.type.startsWith("image/"));
  if (!pics.length) return say("That isn't a picture. Use a PNG or JPEG of the design.", true);
  say("Loading…");
  for (const f of pics) {
    try {
      addDesign(await loadDesign(f, f.name || "design"));
      record(`design added (${from}): ${f.name || "pasted image"}, ${Math.round(f.size / 1024)} KB`, "design");
      say("");
    } catch (err) {
      say(`${f.name || "That image"}: ${err.message || "couldn't open it."}`, true);
    }
  }
}

$("file").addEventListener("change", e => {
  const files = [...e.target.files];
  e.target.value = "";
  if (files.length) addFiles(files, "chosen");
});

// Drop picture files anywhere on the window, or paste one (Ctrl+V) copied from another app.
addEventListener("dragover", e => { if (e.dataTransfer?.types.includes("Files")) { e.preventDefault(); document.body.classList.add("dropping"); } });
addEventListener("dragleave", e => { if (!e.relatedTarget) document.body.classList.remove("dropping"); });
addEventListener("drop", e => {
  document.body.classList.remove("dropping");
  if (!e.dataTransfer?.files.length) return;
  e.preventDefault();
  addFiles(e.dataTransfer.files, "dropped");
});
addEventListener("paste", e => {
  if (e.target.closest?.("input, textarea")) return;     // pasting a number into a size box
  const files = [...(e.clipboardData?.items ?? [])].filter(i => i.kind === "file").map(i => i.getAsFile()).filter(Boolean);
  if (files.length) { e.preventDefault(); addFiles(files, "pasted"); }
});

/** Each design's preview: exactly the dots that will print, at its current size. */
const INK = [91, 63, 217];   // stencil-transfer purple, how the lines look on skin
function refreshPreview(it) {
  const key = `${it.w}x${it.h}`;
  if (key !== it.grayKey) { it.gray = grayAtSize(it.design, it.w, it.h); it.grayKey = key; }
  it.bitmap = previewBitmap(it.gray, it.w, it.h, settings.threshold, settings.mirror, INK);
}
function refreshPreviews() {
  for (const it of sheet.items) refreshPreview(it);
  sheet.draw();
}

sheet.addEventListener("change", e => {
  if (e.detail.final) refreshPreviews();
  showSize();
  updatePrintButton();
});
sheet.addEventListener("select", showSize);

function showSize() {
  const it = sheet.selected, n = sheet.items.length;
  $("size-group").hidden = !it;
  $("empty-hint").hidden = n > 0;
  if (!it) return;
  $("sel-name").textContent = n > 1 ? `${n} designs on the sheet · tap one to select it` : "";
  $("sel-name").hidden = n < 2;
  if (document.activeElement !== $("w-in")) $("w-in").value = (it.w / DPI).toFixed(2);
  if (document.activeElement !== $("h-in")) $("h-in").value = (it.h / DPI).toFixed(2);
  const cm = d => (d / DPI * 2.54).toFixed(1);
  const note = $("size-note");
  const v = sheet.visibleOf(it);
  if (sheet.printArea.h < DPI / 4) {
    note.textContent = `No room left on this sheet (${fmtIn(sheet.bottom - sheet.cursor)} below the last print). Put it back in at the top or use a new sheet.`;
    note.classList.add("bad");
  } else if (sheet.croppedOf(it)) {
    note.textContent = `Only the bright part prints: ${fmtIn(v.w)} × ${fmtIn(v.h)}. The faded part is outside the printable area.`;
    note.classList.remove("bad");
  } else {
    note.textContent = `${cm(it.w)} × ${cm(it.h)} cm · pinch the sheet to resize, drag to move`;
    note.classList.remove("bad");
  }
}

for (const [id, axis] of [["w-in", "w"], ["h-in", "h"]]) {
  $(id).addEventListener("change", e => {
    const v = parseFloat(e.target.value), it = sheet.selected;
    if (!(v > 0) || !it) return showSize();
    const dots = v * DPI;
    sheet.setWidth(axis === "w" ? dots : dots / it.aspect);
    e.target.blur();
  });
}
$("smaller").addEventListener("click", () => sheet.scale(1 / 1.1));
$("bigger").addEventListener("click", () => sheet.scale(1.1));
$("remove").addEventListener("click", () => { if (sheet.selected) sheet.remove(sheet.selected); });

$("crop").addEventListener("click", async () => {
  const it = sheet.selected;
  if (!it) return;
  const rect = await openCrop($("crop-dialog"), it.design, settings.mirror);
  if (!rect) return;
  const cut = cropDesign(it.design, rect);
  if (!cut) return say("There are no lines inside that box.", true);
  // Keep the cropped part exactly where it was on the sheet, at the same scale.
  const k = it.w / it.design.width, d = cut.design;
  const ox = settings.mirror ? it.design.width - cut.offset.x - d.width : cut.offset.x;
  it.id = crypto.randomUUID?.() ?? String(Math.random());   // a new design for the recent list
  it.grayKey = "";
  sheet.replace(it, d, { x: Math.round(it.x + ox * k), y: Math.round(it.y + cut.offset.y * k),
                         w: Math.round(d.width * k), h: Math.round(d.height * k) });
  say("");
});

// ---- recent designs ---------------------------------------------------------------

let recentEditing = false;
async function showRecent() {
  let list = [];
  try { list = await listRecent(); } catch (err) { printer.log(`recent designs unavailable: ${err.message || err}`); }
  $("recent-group").hidden = list.length === 0;
  if (!list.length) recentEditing = false;
  $("recent-edit").textContent = recentEditing ? "Done" : "Edit";
  const box = $("recent");
  box.replaceChildren(...list.map(r => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "recent-item" + (recentEditing ? " editing" : "");
    b.title = r.name;
    b.dataset.id = r.id;
    const img = document.createElement("img");
    img.src = r.thumb; img.alt = r.name;
    const cap = document.createElement("span");
    cap.textContent = `${r.widthIn.toFixed(1)}″ wide`;
    b.append(img, cap);
    if (recentEditing) {
      const x = document.createElement("span");
      x.className = "recent-x"; x.textContent = "×"; x.setAttribute("aria-label", "Remove");
      b.append(x);
    }
    return b;
  }));
}
$("recent").addEventListener("click", async e => {
  const b = e.target.closest(".recent-item");
  if (!b) return;
  const id = b.dataset.id;
  try {
    if (recentEditing) { await removeRecent(id); return showRecent(); }
    say("Loading…");
    const r = await getRecent(id);
    if (!r) return showRecent();
    addDesign(await loadDesign(r.blob, r.name), r.widthIn, { recentId: r.id });
    say("");
  } catch (err) {
    say(err.message || "Couldn't open that design.", true);
  }
});
$("recent-edit").addEventListener("click", () => { recentEditing = !recentEditing; showRecent(); });
showRecent();

/** Remember printed designs and the size they were printed at. */
async function rememberPrinted(items) {
  for (const it of items) {
    if (!it.keep) continue;
    try {
      await touchRecent({ id: it.id, name: it.design.name || "design", widthIn: it.w / DPI,
                          thumb: designThumb(it.design), makeBlob: () => designBlob(it.design) });
    } catch (err) {
      printer.log(`couldn't save to recent designs: ${err.message || err}`);
    }
  }
  showRecent();
}

// ---- sheet state --------------------------------------------------------------

function saveSheet() {
  store.set("sheet", { cursor: sheet.cursor, ghosts: sheet.ghosts });
  const n = sheet.ghosts.length;
  $("sheet-note").textContent = n === 0 ? "Fresh sheet"
    : `${n} print${n > 1 ? "s" : ""} on this sheet` +
      (sheet.cursor > sheet.topMargin ? ` · ${fmtIn(sheet.bottom - sheet.cursor)} left below the last one` : " · sheet back at the top");
  sheet.refit();
  showSize();
  updatePrintButton();
}

$("new-sheet").addEventListener("click", () => { sheet.ghosts = []; sheet.cursor = freshCursor(); saveSheet(); });
$("reinserted").addEventListener("click", () => { sheet.cursor = freshCursor(); saveSheet(); });
saveSheet();

// ---- printer --------------------------------------------------------------------

$("connect").addEventListener("click", async () => {
  if (printer.connected) return printer.refreshStatus().catch(() => {});
  try {
    say("");
    await printer.connect(step => { if (step) $("connect-label").textContent = step; });
  } catch (err) {
    if (err.name !== "NotFoundError") say(err.message || String(err), true);   // NotFound = user cancelled
    showPrinter();
  }
});

function showPrinter() {
  const chip = $("connect"), s = printer.status;
  chip.classList.toggle("on", printer.connected && s.paper !== false && s.coverClosed !== false);
  chip.classList.toggle("warn", printer.connected && (s.paper === false || s.coverClosed === false));
  if (!printer.connected) $("connect-label").textContent = printer.device ? "Reconnect printer" : "Connect printer";
  else {
    const bits = ["TP88"];
    if (s.battery != null) bits.push(`${s.battery}%`);
    if (s.coverClosed === false) bits.push("check cover");
    else if (s.paper === false) bits.push("no paper?");
    $("connect-label").textContent = bits.join(" · ");
  }
  updatePrintButton();
}
printer.addEventListener("connection", showPrinter);

// Diagnostics log. Kept across restarts (the last LOG_KEEP lines), and on this PC also written to
// the desktop helper's log file, so problems can be looked into afterwards without copying anything.
const LOG_KEY = "log", LOG_KEEP = 2000, LOG_SHOW = 300;
const logLines = (() => { const l = store.get(LOG_KEY, []); return Array.isArray(l) ? l : []; })();
let logSaveTimer = null;
function record(text, kind = "log") {
  const stamp = new Date().toLocaleString("sv-SE", { hour12: false });   // 2026-12-05 21:14:03
  logLines.push(`${stamp}  ${kind === "log" ? "" : kind + ": "}${text}`);
  if (logLines.length > LOG_KEEP) logLines.splice(0, logLines.length - LOG_KEEP);
  $("log").textContent = logLines.slice(-LOG_SHOW).join("\n");
  clearTimeout(logSaveTimer);                                    // batch the storage writes
  logSaveTimer = setTimeout(() => store.set(LOG_KEY, logLines), 500);
  printer.report?.(kind, text);
}
printer.addEventListener("log", e => record(e.detail));
// Anything that goes wrong in the app itself, not just printing.
addEventListener("error", e => record(`${e.message} (${(e.filename || "").split("/").pop()}:${e.lineno})`, "app error"));
addEventListener("unhandledrejection", e => record(String(e.reason?.stack || e.reason), "app error"));
addEventListener("pagehide", () => store.set(LOG_KEY, logLines));
record(`app started: Stencil Print Studio v${VERSION}, ${printer.isUsb ? "USB" : "Bluetooth"}, ${navigator.userAgent}`, "start");
$("copy-log").addEventListener("click", async () => {
  const text = `Stencil Print Studio v${VERSION} · ${navigator.userAgent}\n${logLines.join("\n")}`;
  try { await navigator.clipboard.writeText(text); $("copy-log").textContent = "Copied"; }
  catch {
    const r = document.createRange(); r.selectNodeContents($("log"));
    getSelection().removeAllRanges(); getSelection().addRange(r);
    $("copy-log").textContent = "Selected, tap Copy";
  }
  setTimeout(() => { $("copy-log").textContent = "Copy log"; }, 2500);
});
printer.addEventListener("status", showPrinter);

function updatePrintButton() {
  $("print").disabled = !sheet.fits || printer.busy;
  $("print").textContent = printer.connected ? "Print" : "Connect & print";
  if (sheet.items.length > 1) $("print").textContent += ` ${sheet.items.length} designs`;
}

$("print").addEventListener("click", async () => {
  if (!sheet.fits) return;
  try {
    if (!printer.connected) await printer.connect(step => { if (step) $("connect-label").textContent = step; });
    const opts = { lead: 0, maxRows: sheet.bottom - sheet.cursor, threshold: settings.threshold, mirror: settings.mirror };
    const printed = [];
    const parts = sheet.items.map(it => {
      refreshPreview(it);
      const part = packRows(it.gray, it.w, it.h, { ...opts, x: it.x - PRINT_X0, lead: it.y - sheet.cursor });
      if (part.height) printed.push(it);
      return part;
    });
    // One job for every design: overlapping boxes just add their lines together.
    const { rows, height } = mergeRows(parts);
    if (!height) return say(sheet.items.some(it => sheet.croppedOf(it))
      ? "Nothing to print in the bright part. Move the design so its lines are inside the printable area."
      : "Nothing to print. Try a bolder line thickness.", true);
    const job = buildJob(rows, height, settings.density);
    const ghosts = printed.map(it => {
      const v = sheet.visibleOf(it);   // only this part prints when a design hangs off the print area
      return { ...v, thumb: ghostThumb(it.bitmap, { x: v.x - it.x, y: v.y - it.y, w: v.w, h: v.h }) };
    });
    const endCursor = sheet.cursor + height + FEED_LINES + INTER_JOB_GAP_DOTS;

    $("progress").hidden = false;
    $("progress").value = 0;
    updatePrintButton();
    record(`printing ${printed.length} design(s) from ${fmtIn(sheet.cursor)} down the sheet, ${fmtIn(height)} of rows, ` +
           `${job.length} bytes: ` + printed.map(it => `${fmtIn(it.w)} × ${fmtIn(it.h)} at ${fmtIn(it.y)} down`).join("; ") +
           `; threshold ${settings.threshold}, darkness ${settings.density}`, "print");
    say("Printing…");
    await printer.print(job, f => { $("progress").value = f; });
    // The sheet stays where the print stopped; the paper sensor resets this when it's taken out.
    sheet.ghosts.push(...ghosts);
    sheet.cursor = Math.min(sheet.bottom, endCursor);
    // Keep the designs, moved below what just printed, so the same layout can be resized and
    // printed again straight away.
    const top = Math.min(...sheet.items.map(it => it.y));
    if (top < sheet.cursor) sheet.shiftAll(sheet.cursor - top);
    saveSheet();
    say("Printed. The next print goes below this one, or take the sheet out and back in to start at the top.");
    rememberPrinted(printed);
  } catch (err) {
    if (err.name !== "NotFoundError") say(err.message || String(err), true);
  } finally {
    $("progress").hidden = true;
    updatePrintButton();
  }
});

/**
 * Ask what happened to the sheet. With `canBeIn` false (the sensor just saw a sheet go in) the
 * only question is whether it's the same sheet, so its earlier outlines should stay.
 */
function askSheet({ title, text, canBeIn }) {
  const dlg = $("sheet-ask");
  if (dlg.open) dlg.close("cancel");
  $("sheet-ask-title").textContent = title;
  $("sheet-ask-text").textContent = text;
  $("sheet-ask-in").hidden = !canBeIn;
  dlg.addEventListener("close", () => {
    const where = dlg.returnValue;
    if (where === "done") { sheet.ghosts = []; sheet.cursor = freshCursor(); }
    else if (where === "top") sheet.cursor = freshCursor();
    else if (where === "in" || where === "cancel") return;
    saveSheet();
  }, { once: true });
  dlg.returnValue = canBeIn ? "in" : "top";
  dlg.showModal();
}

// The paper sensor tells us when a sheet comes out or goes in, so the app always knows where
// the next print starts instead of relying on someone remembering to tap "New sheet".
printer.addEventListener("paper", e => {
  if (!e.detail.loaded) return say("Sheet out. The next one you put in starts at the top.");
  sheet.cursor = freshCursor();
  saveSheet();
  say("");
  if (sheet.ghosts.length) {
    askSheet({ title: "Sheet loaded", text: "Is it the same sheet again? Its earlier prints will show as outlines.", canBeIn: false });
  }
});

// While disconnected the sheet may have been swapped unseen. If the app thinks it's partway down
// a sheet, ask on reconnect (but not after the brief drop iOS does right after pairing).
let linked = false, disconnectedAt = 0;
printer.addEventListener("connection", () => {
  if (printer.connected === linked) return;      // fires more than once per connect
  linked = printer.connected;
  if (!linked) { disconnectedAt = Date.now(); return; }
  const unseen = !disconnectedAt || Date.now() - disconnectedAt > 10000;
  if (unseen && sheet.cursor > freshCursor()) {
    askSheet({ title: "Where's the sheet?", canBeIn: true,
      text: `The last print stopped ${fmtIn(sheet.cursor - freshCursor())} down the sheet. If the sheet hasn't moved, the next print goes below it.` });
  }
});

// ---- view: whole sheet, true size, every dot ---------------------------------------

// Screen calibration is kept in device pixels, so browser zoom (Ctrl +/-) doesn't spoil it.
const screenPxPerIn = () => settings.devPxPerIn ? settings.devPxPerIn / devicePixelRatio : null;
const ZOOM_NOTES = {
  fit: "",
  actual: "True size: 1 inch on screen is 1 inch on paper. Scroll or drag the paper to look around.",
  dots: "Dot view: every square is one dot the printer will burn. Scroll or drag the paper to look around.",
};
function setView(mode) {
  if (mode === "actual" && !screenPxPerIn()) return openScreenCal(true);
  sheet.setZoom(mode, screenPxPerIn() ?? 96);
}
for (const m of ["fit", "actual", "dots"]) $(`view-${m}`).addEventListener("click", () => setView(m));
sheet.addEventListener("zoom", () => {
  for (const m of ["fit", "actual", "dots"]) $(`view-${m}`).setAttribute("aria-pressed", String(sheet.zoom === m));
  $("zoom-note").textContent = ZOOM_NOTES[sheet.zoom];
  $("zoom-note").hidden = sheet.zoom === "fit";
  record(`view: ${sheet.zoom}${sheet.zoom === "actual" ? ` at ${sheet.cssPxPerIn.toFixed(1)} px/in` : ""}`, "view");
});
addEventListener("resize", () => {                     // browser zoom changes CSS pixels per inch
  if (sheet.zoom === "actual" && screenPxPerIn()) { sheet.cssPxPerIn = screenPxPerIn(); sheet.draw(); }
});

const CARD_W = 3.370, CARD_H = 2.125;                   // a bank card: the same size everywhere
function openScreenCal(thenTrueSize = false) {
  const d = $("screen-cal");
  let ppi = screenPxPerIn() ?? 96;
  const show = () => {
    $("cal-card").style.width = `${ppi * CARD_W}px`;
    $("cal-card").style.height = `${ppi * CARD_H}px`;
    $("cal-ppi").value = ppi.toFixed(1);
  };
  $("cal-ppi").oninput = e => { ppi = +e.target.value; show(); };
  $("cal-less").onclick = () => { ppi = Math.max(40, ppi - 0.5); show(); };
  $("cal-more").onclick = () => { ppi = Math.min(300, ppi + 0.5); show(); };
  d.onclose = () => {
    if (d.returnValue !== "save") return;
    settings.devPxPerIn = ppi * devicePixelRatio;
    store.set("settings", settings);
    record(`screen calibrated: ${ppi.toFixed(1)} px per inch at ${devicePixelRatio}× (${screen.width}×${screen.height})`, "view");
    if (thenTrueSize || sheet.zoom === "actual") sheet.setZoom("actual", ppi);
  };
  show();
  d.returnValue = "";
  d.showModal();
}
$("screen-cal-open").addEventListener("click", () => openScreenCal(false));

// ---- designs from the phone (desktop helper only) -----------------------------------

let inboxAfter = 0, inboxTimer = null;
async function checkInbox(adopt = true) {
  try {
    const j = await (await fetch(`api/inbox?after=${inboxAfter}`, { cache: "no-store" })).json();
    for (const it of j.items) {
      inboxAfter = Math.max(inboxAfter, it.id);
      if (!adopt) continue;                              // on start-up: skip what arrived before
      const blob = await (await fetch(`api/inbox/${it.id}`, { cache: "no-store" })).blob();
      await addFiles([new File([blob], it.name, { type: blob.type })], "phone");
      $("phone-got").textContent = `Received ${it.name}`;
      say(`${it.name} arrived from your phone and is on the sheet.`);
    }
    $("phone").classList.toggle("live", j.receiving);
    clearTimeout(inboxTimer);
    if (j.receiving) inboxTimer = setTimeout(checkInbox, 1500);
  } catch (err) {
    record(`checking for phone designs failed: ${err.message}`, "phone");
    clearTimeout(inboxTimer);
    inboxTimer = setTimeout(checkInbox, 5000);
  }
}
$("phone").hidden = !printer.isUsb;
$("phone").addEventListener("click", async () => {
  const d = $("phone-dialog");
  $("phone-qr").innerHTML = ""; $("phone-url").textContent = "Starting…"; $("phone-got").textContent = "";
  d.showModal();
  try {
    const r = await fetch("api/phone/start", { method: "POST" });
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || r.statusText);
    if (j.qr) $("phone-qr").innerHTML = j.qr;      // SVG made by the helper on this computer
    $("phone-url").textContent = j.url;
    $("phone-idle").textContent = `It switches itself off after ${j.stopsAfterIdleMin} minutes without use.`;
    checkInbox();
  } catch (err) {
    $("phone-url").textContent = `Couldn't start: ${err.message}`;
    record(`phone receive failed to start: ${err.message}`, "phone");
  }
});
$("phone-stop").addEventListener("click", async () => {
  await fetch("api/phone/stop", { method: "POST" }).catch(() => {});
  $("phone").classList.remove("live");
  $("phone-dialog").close();
});
if (printer.isUsb) checkInbox(false);

// ---- calibration ------------------------------------------------------------------

$("cal-top").value = settings.topMarginIn.toFixed(2);
for (const id of ["cal-top"]) {
  $(id).addEventListener("change", () => {
    const top = parseFloat($("cal-top").value);
    if (top >= 0 && top < 4) settings.topMarginIn = top;
    store.set("settings", settings);
    applyCalibration();
    sheet.cursor = Math.max(sheet.cursor, freshCursor());
    saveSheet();
    say("Calibration saved.");
  });
}

$("cal-print").addEventListener("click", async () => {
  try {
    if (!printer.connected) await printer.connect(step => { if (step) $("connect-label").textContent = step; });
    const rows = SHEET_H;   // a full sheet's worth, so it shows where printing stops
    const { rows: data, height } = packRows(calibrationGray(WIDTH_DOTS, rows, DPI), WIDTH_DOTS, rows,
                                            { threshold: 128 });
    $("progress").hidden = false;
    say("Printing calibration page…");
    await printer.print(buildJob(data, height, settings.density), f => { $("progress").value = f; });
    say("Now measure from the top edge of the sheet to the 0 line, and note the last line number that printed.");
    sheet.ghosts = []; sheet.cursor = freshCursor(); saveSheet();
  } catch (err) {
    if (err.name !== "NotFoundError") say(err.message || String(err), true);
  } finally {
    $("progress").hidden = true;
  }
});

function say(text, bad = false) {
  $("message").textContent = text;
  $("message").classList.toggle("bad", bad);
  if (bad && text) record(text, "shown to user");   // every error message the user saw is on record
}

$("version").textContent = `Stencil Print Studio v${VERSION}${printer.isUsb ? " · USB" : " · Bluetooth"}`;
if (printer.isUsb) printer.connect().catch(err => say(err.message || String(err), true));

if ("serviceWorker" in navigator && location.protocol === "https:") {
  navigator.serviceWorker.register("sw.js?v=2.2").catch(() => {});
}
