#!/usr/bin/env python3
"""
BarkPi  -  bark listener for a Raspberry Pi Zero W with a USB microphone
------------------------------------------------------------------------
A Python copy of the Bark Stick listener (stick/BarkListener/BarkListener.ino).
It uses the same website API, so app.barkmeter.com treats it exactly like a Stick.

  Recording rules (same as the Stick)
    * a bark = a short, sharp, high-pitched spike: loud for 0.1-0.3 s above the
      noise floor, then quiet again (a truck or a long rumble is not a bark)
    * barking = 3 or more bark spikes within 5 s
    * starts after 10 s of barking
    * while barking continues, each recording is max 5 minutes, then a new one starts
    * stops after 30 s of quiet (rounded up to the next 10 s file)
  Audio is sent as 10-second WAV files (8 kHz, 16-bit mono).

  Pairing
    The 6-character code is the end of the Pi's Wi-Fi MAC address. It is printed
    at start-up and written to /var/lib/barkpi/code. Type it on
    app.barkmeter.com > Bark Stick listeners. The Pi makes its own secret key on
    first start and keeps it in /var/lib/barkpi/key.

  Green LED
    slow blink = not linked yet / website not reachable
    solid      = linked and listening
    flickering = barking heard / recording (mostly lit, quick dark blinks)

  Updates
    Once an hour (when not recording) it downloads pi/barkpi.py from the
    bark-listener GitHub repo. If that copy has a higher VERSION and is valid
    Python, it replaces this file and restarts (the barkpi service brings it back).

  Run:  sudo python3 barkpi.py          (root is needed for the LED only)
  Settings (optional) in /etc/barkpi.conf, one per line:  sens=1  mic=plughw:0,0
"""

import array, json, math, os, queue, secrets, subprocess, sys, threading, time
import urllib.request, urllib.error

UPLOAD_HOST = "app.barkmeter.com"
VERSION = 2

SAMPLE_RATE = 8000
BLOCK_SAMPLES = 800                 # 100 ms
SEG_BLOCKS = 100                    # 10 s per file
MAX_PARTS = 30                      # 30 x 10 s = 5 min
TRIGGER_MS = 10000
GAP_MS = 3000
STOP_QUIET_MS = 30000
MIN_TRIGGER_DB = -50.0
SENS_DB = [10.0, 15.0, 20.0]
SENS_HZ = [1200.0, 1500.0, 1700.0]
SPIKE_MAX_BLOCKS = 3
SPIKES_NEEDED = 3
SPIKE_WINDOW_MS = 5000
HELLO_EVERY = 300
UPDATE_URL = "https://raw.githubusercontent.com/jrehagen1-sudo/bark-listener/main/pi/barkpi.py"
UPDATE_EVERY = 3600                 # look for a newer barkpi.py once an hour

STATE_DIR = "/var/lib/barkpi"
CONF_FILE = "/etc/barkpi.conf"


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------- settings, code and key ----------------
def read_conf():
    conf = {"sens": "1", "mic": "plughw:0,0"}
    try:
        for line in open(CONF_FILE):
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip()
    except OSError:
        pass
    return conf


def device_code():
    for iface in ("wlan0", "eth0"):
        try:
            mac = open(f"/sys/class/net/{iface}/address").read().strip()
            return mac.replace(":", "")[-6:].upper()
        except OSError:
            continue
    raise SystemExit("No network interface found")


def device_key():
    os.makedirs(STATE_DIR, exist_ok=True)
    path = os.path.join(STATE_DIR, "key")
    try:
        k = open(path).read().strip()
        if len(k) == 32:
            return k
    except OSError:
        pass
    k = secrets.token_hex(16)
    with open(path, "w") as f:
        f.write(k)
    os.chmod(path, 0o600)
    return k


# ---------------- green LED ----------------
class Led(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.mode = "slow"
        self.path = None
        for name in ("ACT", "led0"):
            p = f"/sys/class/leds/{name}"
            if os.path.isdir(p):
                try:
                    open(p + "/trigger", "w").write("none")
                    self.path = p + "/brightness"
                except OSError:
                    pass
                break
        self.on_val, self.off_val = "1", "0"     # checked on a Zero W: 1 = lit

    def set(self, on):
        if self.path:
            try:
                open(self.path, "w").write(self.on_val if on else self.off_val)
            except OSError:
                pass

    def run(self):
        t = 0
        while True:
            m = self.mode
            if m == "solid":
                self.set(True)
            elif m == "fast":                       # barking: lit, with quick dark flickers
                self.set(t % 4 != 0)
            else:                                   # slow: 1 s on, 1 s off
                self.set((t // 10) % 2 == 0)
            t += 1
            time.sleep(0.1)


# ---------------- website ----------------
class Cloud:
    def __init__(self, code, key):
        self.code, self.key = code, key
        self.linked = False
        self.reachable = False
        self.q = queue.Queue(maxsize=200)
        threading.Thread(target=self.worker, daemon=True).start()

    def post(self, path, query, body=b"", ctype="text/plain"):
        url = f"https://{UPLOAD_HOST}{path}?code={self.code}" + (f"&{query}" if query else "")
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Authorization": "Bearer " + self.key, "Content-Type": ctype,
            "User-Agent": f"BarkPi/{VERSION}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                self.reachable = True
                return r.status, r.read(2000).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            self.reachable = True
            return e.code, e.read(2000).decode("utf-8", "replace")
        except Exception as e:
            self.reachable = False
            return -1, str(e)

    def hello(self):
        code, body = self.post("/api/stick/hello", "")
        if code == 200:
            try:
                j = json.loads(body)
                self.linked = bool((j.get("result") or {}).get("linked", False))
            except ValueError:
                pass
        elif code == 403:
            self.linked = False
        log(f"Check-in: HTTP {code}, linked={self.linked}")
        return code

    def worker(self):
        while True:
            path, query, body, ctype = self.q.get()
            for attempt in range(3):
                code, text = self.post(path, query, body, ctype)
                if 200 <= code < 300 or code in (400, 403):
                    break
                time.sleep(5 * (attempt + 1))
            if not 200 <= code < 300:
                log(f"Upload failed: HTTP {code} {text[:120]}")
            if code == 403:
                self.hello()

    def send(self, path, query, body=b"", ctype="text/plain"):
        try:
            self.q.put_nowait((path, query, body, ctype))
        except queue.Full:
            log("Upload queue full, dropping a file")


def wav_bytes(pcm):
    n = len(pcm)
    h = b"RIFF" + (36 + n).to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little")
    h += (1).to_bytes(2, "little") + (1).to_bytes(2, "little")
    h += SAMPLE_RATE.to_bytes(4, "little") + (SAMPLE_RATE * 2).to_bytes(4, "little")
    h += (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    h += b"data" + n.to_bytes(4, "little")
    return h + pcm


# ---------------- listener (same logic as the Stick) ----------------
class Listener:
    def __init__(self, cloud, led, sens):
        self.cloud, self.led, self.sens = cloud, led, sens
        self.floor = -60.0
        self.run_blocks = self.run_high = 0
        self.spikes = [0] * SPIKES_NEEDED
        self.spike_head = 0
        self.bark_active = False
        self.run_start = self.last_loud = 0
        self.recording = False
        self.barks = 0
        w = 2.0 * math.pi * SENS_HZ[sens] / SAMPLE_RATE
        self.high_ratio = 2.0 * (1.0 - math.cos(w))

    def start_clip(self, now):
        self.recording = True
        self.clip_id = time.strftime("%Y%m%d-%H%M%S") if time.time() > 1700000000 else f"boot-{int(now / 1000)}"
        self.part = 0
        self.seg = bytearray()
        self.seg_blocks = 0
        self.part_loud = 0
        self.loud_list = []
        self.clip_loud_blocks = 0
        self.clip_peak = -100.0
        log(f"Recording {self.clip_id}")

    def end_part(self, last):
        self.cloud.send("/api/stick/clip", f"clip={self.clip_id}&part={self.part}",
                        wav_bytes(bytes(self.seg)), "audio/wav")
        self.loud_list.append(min(255, self.part_loud))
        if last:
            q = (f"clip={self.clip_id}&end=1&parts={self.part + 1}&bark={self.clip_loud_blocks // 10}"
                 f"&peak={round(self.clip_peak)}&loud={','.join(map(str, self.loud_list))}")
            self.cloud.send("/api/stick/clip", q)
            log(f"Recording {self.clip_id} ended: {self.part + 1} parts")
        self.part += 1
        self.seg = bytearray()
        self.seg_blocks = 0
        self.part_loud = 0

    def add_block(self, raw, now, spike_blocks, db):
        if spike_blocks and self.bark_active:
            self.clip_loud_blocks += spike_blocks
            self.part_loud += spike_blocks
        self.clip_peak = max(self.clip_peak, db)
        self.seg += raw
        self.seg_blocks += 1
        if self.seg_blocks >= SEG_BLOCKS:
            quiet = now - self.last_loud >= STOP_QUIET_MS
            last = quiet or self.part + 1 >= MAX_PARTS
            self.end_part(last)
            if last:
                self.recording = False
                if not quiet:
                    self.start_clip(now)       # 5 minutes reached while barking goes on

    def process(self, raw, now):
        s = array.array("h", raw)
        if sys.byteorder != "little":
            s.byteswap()
        n = len(s)
        mean = sum(s) / n
        acc = sum(x * x for x in s) - n * mean * mean
        dacc = sum((b - a) * (b - a) for a, b in zip(s, s[1:]))
        rms = math.sqrt(max(acc, 0.0) / n)
        ratio = dacc / acc if acc > 0 else 0.0
        db = 20.0 * math.log10(rms / 32768.0 + 1e-6)

        f = self.floor
        f = f + (db - f) * 0.3 if db < f else f + 0.02
        self.floor = min(f, -25.0)
        trig = max(self.floor + SENS_DB[self.sens], MIN_TRIGGER_DB)
        loud = db > trig
        high = ratio >= self.high_ratio

        spike_blocks = 0
        if loud:
            self.run_blocks += 1
            if high:
                self.run_high += 1
        else:
            if 1 <= self.run_blocks <= SPIKE_MAX_BLOCKS and self.run_high * 2 >= self.run_blocks:
                spike_blocks = self.run_blocks
            self.run_blocks = self.run_high = 0
        if spike_blocks:
            self.barks += 1
            self.spikes[self.spike_head] = now
            self.spike_head = (self.spike_head + 1) % SPIKES_NEEDED
            oldest = self.spikes[self.spike_head]
            if oldest and now - oldest <= SPIKE_WINDOW_MS:
                if not self.bark_active:
                    self.bark_active = True
                    self.run_start = oldest
                self.last_loud = now
            elif self.bark_active:
                self.last_loud = now
        if self.bark_active and now - self.last_loud > GAP_MS:
            self.bark_active = False

        if not self.recording and self.bark_active and now - self.run_start >= TRIGGER_MS:
            self.start_clip(now)
        if self.recording:
            self.add_block(raw, now, spike_blocks, db)

        if self.recording or self.bark_active:
            self.led.mode = "fast"
        elif self.cloud.linked and self.cloud.reachable:
            self.led.mode = "solid"
        else:
            self.led.mode = "slow"


def try_update(lis):
    """Replace this file with a newer one from GitHub, then exit so systemd restarts it."""
    if lis.recording or lis.bark_active:
        return
    try:
        req = urllib.request.Request(UPDATE_URL, headers={"User-Agent": f"BarkPi/{VERSION}", "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=60) as r:
            new = r.read(500000)
        text = new.decode("utf-8")
        ver = 0
        for line in text.splitlines():
            if line.startswith("VERSION = "):
                ver = int(line.split("=", 1)[1].strip())
                break
        if ver <= VERSION:
            return
        compile(text, "barkpi.py", "exec")          # refuse a broken file
        me = os.path.realpath(__file__)
        tmp = me + ".new"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, me)
        log(f"Updated to version {ver}; restarting")
        os._exit(0)
    except Exception as e:
        log(f"Update check failed: {e}")


def main():
    conf = read_conf()
    sens = max(0, min(2, int(conf.get("sens", "1") or 1)))
    code, key = device_code(), device_key()
    try:
        open(os.path.join(STATE_DIR, "code"), "w").write(code + "\n")
    except OSError:
        pass
    log(f"BarkPi v{VERSION}  code {code}  sensitivity {['HIGH', 'MED', 'LOW'][sens]}")
    log(f"Link it: app.barkmeter.com > Bark Stick listeners > code {code}")

    led = Led()
    led.start()
    cloud = Cloud(code, key)

    def hello_loop():
        while True:
            cloud.hello()
            time.sleep(HELLO_EVERY if cloud.linked else 60)
    threading.Thread(target=hello_loop, daemon=True).start()

    lis = Listener(cloud, led, sens)

    def update_loop():
        time.sleep(120)
        while True:
            try_update(lis)
            time.sleep(UPDATE_EVERY)
    threading.Thread(target=update_loop, daemon=True).start()
    cmd = ["arecord", "-q", "-D", conf.get("mic", "plughw:0,0"), "-f", "S16_LE",
           "-r", str(SAMPLE_RATE), "-c", "1", "-t", "raw"]
    block_bytes = BLOCK_SAMPLES * 2
    while True:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE)
        log("Listening")
        t0 = time.monotonic()
        count = 0
        try:
            while True:
                raw = p.stdout.read(block_bytes)
                if len(raw) < block_bytes:
                    break
                count += 1
                # time from the sample count, so a slow moment can't stretch the rules
                lis.process(raw, int(t0 * 1000) + count * 100)
        finally:
            p.kill()
        log("Microphone stopped; restarting in 5 s")
        led.mode = "slow"
        time.sleep(5)


if __name__ == "__main__":
    main()
