#!/bin/sh
# YAMNet speed test for BarkPi.  Run:  curl -sL <raw url>/pi/yamtest.sh | sh
set -e
BASE=https://raw.githubusercontent.com/jrehagen1-sudo/bark-listener/main/pi
echo "Installing numpy (can take a few minutes on a Pi Zero)..."
sudo apt-get install -y -q python3-numpy > /dev/null
mkdir -p ~/yamtest && cd ~/yamtest
for f in yamtest.py yamnet_np.py yamnet_pi.npz; do curl -fsSL "$BASE/$f" -o "$f"; done
echo "Running the test..."
python3 yamtest.py
