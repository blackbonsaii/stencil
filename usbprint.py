#!/usr/bin/env python3
"""Print a stencil to the TP88 over USB on Linux, at a true physical size.

usage:
  usbprint.py status
  usbprint.py IMAGE --width-in 4            # design 4 inches wide, centred on the sheet
  usbprint.py IMAGE --height-in 5 --down-in 1 --threshold 140 --density 5
"""
import argparse, glob, os, sys, time, tty
from PIL import Image, ImageOps

DPI = 203
WIDTH_BYTES = 208
DOTS = WIDTH_BYTES * 8          # 1664 dots ≈ 8.2 in

def open_port(port):
    port = port or (sorted(glob.glob("/dev/serial/by-id/*TP88*")) or sorted(glob.glob("/dev/ttyACM*")) or [None])[0]
    if not port:
        sys.exit("TP88 not found: is the USB cable in and the printer on?")
    try:
        fd = os.open(port, os.O_RDWR | os.O_NOCTTY)
    except PermissionError:
        sys.exit(f"No permission for {port}. Run: sudo chmod 666 {os.path.realpath(port)}")
    tty.setraw(fd)
    return fd

def write_all(fd, data):
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]

def query(fd, cmd):
    os.set_blocking(fd, False)
    try:
        while os.read(fd, 256): pass
    except BlockingIOError: pass
    write_all(fd, bytes(cmd)); time.sleep(0.4)
    try: r = os.read(fd, 256)
    except BlockingIOError: r = b""
    os.set_blocking(fd, True)
    return r

def status(fd):
    b = query(fd, [0x1f, 0x11, 0x08]); print("battery:", f"{b[2]}%" if len(b) >= 3 else "no reply")
    p = query(fd, [0x1f, 0x11, 0x11]); print("paper:  ", ("loaded" if p[2] & 1 else "EMPTY") if len(p) >= 3 else "no reply")
    c = query(fd, [0x1f, 0x11, 0x12]); print("cover:  ", ("closed" if c[2] == 0x98 else f"{c[2]:02x}") if len(c) >= 3 else "no reply")

def build_bitmap(path, width_in, height_in, down_in, threshold, invert):
    img = ImageOps.exif_transpose(Image.open(path))
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGBA", img.size, "white"); bg.alpha_composite(img); img = bg
    img = img.convert("L")
    if invert: img = ImageOps.invert(img)
    if height_in:
        h = round(height_in * DPI); w = round(img.width * h / img.height)
    else:
        w = round(width_in * DPI); h = round(img.height * w / img.width)
    if w > DOTS:
        sys.exit(f"Design is {w / DPI:.2f} in wide; the printer's maximum is {DOTS / DPI:.2f} in.")
    img = img.resize((w, h), Image.LANCZOS)
    top = round(down_in * DPI)
    sheet = Image.new("L", (DOTS, top + h), 255)
    sheet.paste(img, ((DOTS - w) // 2, top))
    sheet = ImageOps.mirror(sheet)       # the head lays rows right-to-left as seen from the printed side
    bw = sheet.point(lambda p: 255 if p >= threshold else 0, "1")
    raw = bytes(~x & 0xFF for x in bw.tobytes())
    print(f"design {w / DPI:.2f} x {h / DPI:.2f} in, starting {down_in} in down")
    return raw, sheet.height

def print_bitmap(fd, raw, height, density, band=255, pause=0.05):
    """Send in bands of `band` rows, waiting `pause` seconds after each so the printer's buffer can drain."""
    write_all(fd, b"\x1b\x40")
    write_all(fd, b"\x1d\x28\x4b\x02\x00\x31" + bytes([density]))
    for y in range(0, height, band):
        h = min(band, height - y)
        write_all(fd, b"\x1d\x76\x30\x00" + WIDTH_BYTES.to_bytes(2, "little") + h.to_bytes(2, "little"))
        write_all(fd, raw[y * WIDTH_BYTES:(y + h) * WIDTH_BYTES])
        time.sleep(pause)
        print(f"\r{min(100, round((y + h) * 100 / height))}%", end="", flush=True)
    print()
    write_all(fd, b"\x1b\x64\x02")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image", help="image file, or 'status'")
    ap.add_argument("--width-in", type=float, help="design width in inches")
    ap.add_argument("--height-in", type=float, help="design height in inches (instead of width)")
    ap.add_argument("--down-in", type=float, default=0, help="blank space above the design, inches")
    ap.add_argument("--threshold", type=int, default=128, help="0-255; higher = more turns black")
    ap.add_argument("--density", type=int, default=4, help="darkness 1-8")
    ap.add_argument("--invert", action="store_true")
    ap.add_argument("--band", type=int, default=32, help="rows per strip sent (max 255)")
    ap.add_argument("--pause", type=float, default=0.4, help="seconds to wait after each strip")
    ap.add_argument("--port")
    a = ap.parse_args()
    fd = open_port(a.port)
    status(fd)
    if a.image == "status": return
    if not (a.width_in or a.height_in): sys.exit("Give --width-in or --height-in so it prints at the right size.")
    raw, h = build_bitmap(a.image, a.width_in, a.height_in, a.down_in, a.threshold, a.invert)
    print_bitmap(fd, raw, h, a.density, min(255, a.band), a.pause)
    print("sent")

if __name__ == "__main__":
    main()
