#!/bin/sh
# One-time setup so Stencil can use the TP88 over USB without sudo, and so ModemManager
# doesn't probe the printer as if it were a modem. Run with: sudo sh setup-usb.sh
set -e
cat > /etc/udev/rules.d/70-phomemo-tp88.rules <<'EOF'
# Phomemo TP88 (USB serial, maker string "QUIN"): usable by everyone, ignored by ModemManager
SUBSYSTEM=="tty", ATTRS{idVendor}=="0483", ATTRS{idProduct}=="5740", ATTRS{manufacturer}=="QUIN", MODE="0666", ENV{ID_MM_DEVICE_IGNORE}="1"
SUBSYSTEM=="usb", ATTRS{idVendor}=="0483", ATTRS{idProduct}=="5740", ATTRS{manufacturer}=="QUIN", ENV{ID_MM_DEVICE_IGNORE}="1"
EOF
udevadm control --reload-rules
udevadm trigger --subsystem-match=tty
echo "Done. The printer is usable without sudo, now and after every unplug or restart."
