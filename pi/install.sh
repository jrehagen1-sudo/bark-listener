#!/bin/sh
# Installs or reinstalls BarkPi on a Raspberry Pi.  Run:  curl -sL <raw url>/pi/install.sh | sudo sh
set -e
BASE=https://raw.githubusercontent.com/jrehagen1-sudo/bark-listener/main/pi
mkdir -p /opt/barkpi
curl -fsSL "$BASE/barkpi.py" -o /opt/barkpi/barkpi.py
curl -fsSL "$BASE/barkpi.service" -o /etc/systemd/system/barkpi.service
systemctl daemon-reload
systemctl enable barkpi
systemctl restart barkpi
sleep 3
echo
echo "BarkPi is installed and running."
cat /var/lib/barkpi/code 2>/dev/null | sed 's/^/Device code: /'
