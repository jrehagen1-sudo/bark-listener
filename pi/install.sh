#!/bin/sh
# Installs or reinstalls BarkPi on a Raspberry Pi.  Run:  curl -sL <raw url>/pi/install.sh | sudo sh
set -e
BASE=https://raw.githubusercontent.com/jrehagen1-sudo/bark-listener/main/pi
echo "Installing numpy if needed (can take a few minutes on a Pi Zero)..."
apt-get install -y -q python3-numpy libopenblas0-pthread > /dev/null
mkdir -p /opt/barkpi
for f in barkpi.py yamnet_np.py yamnet_pi.npz; do curl -fsSL "$BASE/$f" -o "/opt/barkpi/$f"; done
curl -fsSL "$BASE/barkpi.service" -o /etc/systemd/system/barkpi.service
systemctl daemon-reload
systemctl enable barkpi
systemctl restart barkpi
sleep 3
echo
echo "BarkPi is installed and running."
cat /var/lib/barkpi/code 2>/dev/null | sed 's/^/Device code: /'
