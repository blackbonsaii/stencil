"""Read-only status check for the TP88 over USB on Linux. Prints nothing on paper."""
import os, sys, time, tty

port = sys.argv[1] if len(sys.argv) > 1 else "/dev/ttyACM0"
fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
tty.setraw(fd)

def query(cmd):
    try:
        while os.read(fd, 256):
            pass
    except BlockingIOError:
        pass
    os.write(fd, bytes(cmd))
    time.sleep(0.4)
    try:
        return os.read(fd, 256)
    except BlockingIOError:
        return b""

r = query([0x1f, 0x11, 0x08]); print("battery: ", f"{r[2]}%" if len(r) >= 3 else f"no reply {r.hex(' ')}")
r = query([0x1f, 0x11, 0x07]); print("firmware:", f"{r[2]}.{r[3]}.{r[4]}" if len(r) >= 5 else f"no reply {r.hex(' ')}")
r = query([0x1f, 0x11, 0x11]); print("paper:   ", ("loaded" if r[2] & 1 else "EMPTY") if len(r) >= 3 else f"no reply {r.hex(' ')}")
r = query([0x1f, 0x11, 0x12]); print("cover:   ", ("closed" if r[2] == 0x98 else f"unusual value {r[2]:02x}") if len(r) >= 3 else f"no reply {r.hex(' ')}")
os.close(fd)
