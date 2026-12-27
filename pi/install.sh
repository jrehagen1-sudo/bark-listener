#!/bin/sh
# Installs or reinstalls BarkPi on a Raspberry Pi.  Run:  curl -fsSL https://app.barkmeter.com/pi/install.sh | sudo sh
set -e
BASE=https://app.barkmeter.com/pi
echo "Installing numpy if needed (can take a few minutes on a Pi Zero)..."
apt-get install -y -q python3-numpy libopenblas0-pthread > /dev/null
mkdir -p /opt/barkpi
for f in barkpi.py yamnet_np.py yamnet_pi.npz barkpi.service; do
  curl -fsSL --retry 3 "$BASE/$f" -o "/opt/barkpi/$f.dl"
done
python3 -c "compile(open('/opt/barkpi/barkpi.py.dl').read(), 'barkpi.py', 'exec')"
for f in barkpi.py yamnet_np.py yamnet_pi.npz barkpi.service; do mv "/opt/barkpi/$f.dl" "/opt/barkpi/$f"; done
cp /opt/barkpi/barkpi.service /etc/systemd/system/barkpi.service
systemctl daemon-reload
systemctl enable barkpi
systemctl restart barkpi
sleep 3
echo
echo "BarkPi is installed and running."
cat /var/lib/barkpi/code 2>/dev/null | sed 's/^/Device code: /'
