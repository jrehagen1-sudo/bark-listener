#!/usr/bin/env python3
"""
BarkPi  -  bark listener for a Raspberry Pi Zero W with a USB microphone
------------------------------------------------------------------------
A Python copy of the Bark Stick listener (stick/BarkListener/BarkListener.ino).
It uses the same website API, so app.barkmeter.com treats it exactly like a Stick.

  Recording rules (v17: same start rule as the Android listener)
    * a spike = a sharp jump in loudness, however long it rings on
    * 4 spikes within 10 s start a recording, which includes those 10 s
    * while barking continues, each recording is max 5 minutes, then a new one starts
    * stops after 30 s of quiet (rounded up to the next 10 s file)
    The spikes only decide what gets checked; YAMNet (below) decides what is barking.
  YAMNet check (Google's sound model, the same one the Android listener uses)
    Every 10 s part is kept in memory until YAMNet has checked it.
      Bark (Dog)                  YAMNet hears a dog bark -> uploaded.
      Bark (High-Pitched Animal)  YAMNet hears an animal sound (small dogs often come out as
                                  cat/turkey/fowl) -> uploaded only if a Bark (Dog) part was
                                  confirmed in the same barking run (this recording, or within 60 s).
      Anything else is deleted on the Pi and never sent.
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

  Wi-Fi setup (no card editing)
    If the Pi can't join a Wi-Fi network for 2 minutes, it opens its own open
    hotspot "BarkPi-XXXXXX". Join it with a phone; a setup page opens (or browse
    to 10.42.0.1). Pick your Wi-Fi, type the password, Save. The hotspot stays up
    10 minutes, then the Pi tries its saved networks again, and repeats.

  Learn this dog
    "Learn this dog" on the local page records 30 s while the dog barks, keeps only
    YAMNet fingerprints of its barks on the device (the audio is deleted, nothing is
    uploaded). Each window is first compared to them: a close match counts as
    Bark (Dog). No match -> the normal YAMNet rules below.

  Local page
    On the same Wi-Fi, open http://<hostname>.local (or the Pi's IP): live level,
    history graph, counters, sensitivity, "Check for update", "Change Wi-Fi", "Reboot".

  Listen live and mic boost
    "Listen live" on the local page plays what the mic hears on the phone (about 2 s behind,
    stops by itself after 5 minutes). It stays on the home network; nothing is saved or uploaded.
    "Mic boost" (-10 to +30 dB) changes the sound before everything else: detector, YAMNet,
    recordings and Listen live.

  Updates
    Once an hour (when not recording) it downloads barkpi.py from
    app.barkmeter.com/pi (or, if that fails, the bark-listener GitHub repo). If that copy has a higher VERSION and is valid
    Python, it replaces this file and restarts (the barkpi service brings it back).

  Run:  sudo python3 barkpi.py          (root is needed for the LED only)
  Settings (optional) in /etc/barkpi.conf, one per line:  sens=1  gain=0  mic=plughw:0,0
"""

import array, collections, json, math, os, queue, secrets, subprocess, sys, threading, time
import urllib.request, urllib.error, urllib.parse, html
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np

UPLOAD_HOST = "app.barkmeter.com"
VERSION = 18

SAMPLE_RATE = 8000
BLOCK_SAMPLES = 800                 # 100 ms
SEG_BLOCKS = 100                    # 10 s per file
MAX_PARTS = 30                      # 30 x 10 s = 5 min
STOP_QUIET_MS = 30000
MIN_TRIGGER_DB = -58.0
SENS_DB = [8.0, 11.0, 14.0]       # dB above the noise floor (HIGH, MED, LOW)
SPIKES_NEEDED = 4                    # this many sharp sounds ...
SPIKE_WINDOW_MS = 10000              # ... within this long start a recording (same rule as the Android listener)
PRE_BLOCKS = 100                     # the 10 s before the start are kept, so a recording includes the first barks
HELLO_EVERY = 300
GAIN_MIN, GAIN_MAX = -10, 30         # mic boost range, dB
LIVE_BLOCKS = 50                    # "Listen live": newest 5 s kept in memory
HIST_POINTS = 120
HIST_BLOCKS = [5, 50, 300]          # 100 ms blocks per graph point: 1 MIN, 10 MIN, 1 HR
AP_IP = "10.42.0.1"                 # NetworkManager's address for a shared (hotspot) connection
AP_CON = "BarkPiSetup"
TEST_DIR = "/var/lib/barkpi/tests"
PROFILE_FILE = "/var/lib/barkpi/dog_profile.npz"   # "Learn this dog" fingerprints (never uploaded)
MIC_RATE = 16000                    # the mic is read at 16 kHz for YAMNet; uploads stay 8 kHz
YAM_WIN = 15600                     # YAMNet window: 0.975 s at 16 kHz
YAM_MAX_CHECKS = 6                  # YAMNet windows per 10 s part at most (about 1.2 s each with OpenBLAS)
APP_DIR = os.path.dirname(os.path.abspath(__file__))
EXTRA_FILES = ["yamnet_np.py", "yamnet_pi.npz", "barkpi.service", "install.sh"]
# where updates come from, tried in this order (GitHub's file server failed for hours in Dec 2026)
UPDATE_BASES = ["https://app.barkmeter.com/pi", "https://raw.githubusercontent.com/jrehagen1-sudo/bark-listener/main/pi"]
UPDATE_EVERY = 3600                 # look for a newer barkpi.py once an hour

STATE_DIR = "/var/lib/barkpi"
CONF_FILE = "/etc/barkpi.conf"


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------- settings, code and key ----------------
def read_conf():
    conf = {"sens": "1", "gain": "0", "mic": "plughw:0,0"}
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
        self.up_ok = self.up_fail = 0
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
            if path.endswith("/clip") and body:
                if 200 <= code < 300:
                    self.up_ok += 1
                else:
                    self.up_fail += 1
            if not 200 <= code < 300:
                log(f"Upload failed: HTTP {code} {text[:120]}")
            if code == 403:
                self.hello()

    def send(self, path, query, body=b"", ctype="text/plain"):
        try:
            self.q.put_nowait((path, query, body, ctype))
        except queue.Full:
            log("Upload queue full, dropping a file")


def wav_bytes(pcm, rate=SAMPLE_RATE):
    n = len(pcm)
    h = b"RIFF" + (36 + n).to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little")
    h += (1).to_bytes(2, "little") + (1).to_bytes(2, "little")
    h += rate.to_bytes(4, "little") + (rate * 2).to_bytes(4, "little")
    h += (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    h += b"data" + n.to_bytes(4, "little")
    return h + pcm


# ---------------- listener ----------------
class SpikeDetector:
    """Counts sharp jumps in loudness, however long the sound rings on (same method as SpikeDetector
    in the Android listener's Engine.kt). Works on 50 ms steps; feed() takes one step's level in dB."""
    DROP_DB = 8.0       # fall that ends a spike, and rise needed for the next
    ECHO_DB = 12.0      # quieter than recent spikes by this much = an echo
    FADE_DB = 0.15      # per step (3 dB a second)
    REFRACTORY = 5      # at most one spike per 250 ms

    def __init__(self):
        self.floor = -60.0
        self.peak = self.valley = self.recent = -120.0
        self.in_spike = False
        self.since = 1000

    def shift(self, db):
        """The mic boost changed by db: move every remembered level with it."""
        self.floor += db; self.peak += db; self.valley += db; self.recent += db

    def feed(self, db, rise):
        self.since += 1
        # the noise floor falls quickly and rises slowly, so barking doesn't lift it
        f = self.floor
        self.floor = f + (db - f) * 0.3 if db < f else min(f + 0.0125, -25.0)
        self.recent -= self.FADE_DB
        if self.in_spike:
            self.peak = max(self.peak, db)
            self.recent = max(self.recent, db)
            if db < self.peak - self.DROP_DB:
                self.in_spike = False
                self.valley = db
            return False
        self.valley = min(self.valley, db)
        if (db > max(self.floor + rise, MIN_TRIGGER_DB) and db > self.valley + self.DROP_DB
                and db > self.recent - self.ECHO_DB and self.since >= self.REFRACTORY):
            self.in_spike = True
            self.peak = db
            self.recent = max(self.recent, db)
            self.since = 0
            return True
        return False


class Listener:
    def __init__(self, cloud, led, sens):
        self.cloud, self.led, self.sens = cloud, led, sens
        self.floor = -60.0
        self.det = SpikeDetector()
        self.spikes = collections.deque()              # times of the spikes in the last 10 s
        self.pre = collections.deque(maxlen=PRE_BLOCKS)    # newest 10 s: (8 kHz bytes, 16 kHz block, spike?, dB)
        self.bark_active = False
        self.last_loud = 0
        self.recording = False
        self.barks = 0
        self.clips = 0
        self.level = -100.0
        self.trig = -45.0
        self.part = 0
        # history: (max dB, flags) per point; flags 1 = loud, 2 = recording
        self.hist = [[] for _ in HIST_BLOCKS]
        self.acc = [[-100.0, 0, 0, ""] for _ in HIST_BLOCKS]
        self.test = None                    # bytearray while a test clip is being recorded
        self.test_spikes = []
        self.part16 = []                               # this part's 16 kHz blocks (for YAMNet)
        self.part_spikes = []                          # block index in the part where each bark spike started
        self.checker = None
        self.gain = self.gain_used = 0      # mic boost in dB: wanted, and in effect
        self.clipped = 0                    # time of the last distorted (too loud) block
        self.live = collections.deque(maxlen=LIVE_BLOCKS)      # (number, 100 ms of 16 kHz audio)
        self.live_n = 0
        self.set_sens(sens)

    def start_test(self, learn=False):
        if self.test is None:
            self.test, self.test_spikes, self.test_t0 = bytearray(), [], None
            self.test_learn = learn

    def set_sens(self, sens):
        self.sens = max(0, min(2, sens))

    def set_gain(self, db):
        self.gain = max(GAIN_MIN, min(GAIN_MAX, int(db)))

    def live_since(self, n):
        """Audio blocks after number n (newest 1 s for a new listener): (last number, bytes)."""
        blocks = list(self.live)
        if not blocks:
            return 0, b""
        newest = blocks[-1][0]
        if n <= 0 or n > newest:
            n = newest - 10
        return newest, b"".join(b.tobytes() for k, b in blocks if k > n)

    def start_clip(self, now):
        self.recording = True
        self.clip_id = time.strftime("%Y%m%d-%H%M%S") if time.time() > 1700000000 else f"boot-{int(now / 1000)}"
        self.part = 0
        self.seg = bytearray()
        self.seg_blocks = 0
        self.part_loud = 0                             # 10 x the seconds of this part with a spike in them
        self.clip_peak = -100.0
        self.part16 = []
        self.part_spikes = []
        log(f"Recording {self.clip_id}")

    def end_part(self, last):
        self.checker.submit(Part(self.clip_id, self.part, bytes(self.seg), min(255, self.part_loud),
                                 np.concatenate(self.part16), list(self.part_spikes), last, self.clip_peak))
        if last:
            log(f"Recording {self.clip_id} ended: {self.part + 1} parts")
            self.clips += 1
        self.part += 1
        self.seg = bytearray()
        self.seg_blocks = 0
        self.part_loud = 0
        self.part16 = []
        self.part_spikes = []

    def add_block(self, raw, now, spike, db, x16):
        if spike:
            self.part_spikes.append(self.seg_blocks)
            self.part_loud = 10 * len({k // 10 for k in self.part_spikes})
        self.part16.append(x16)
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

    def process(self, x16, now):
        """x16: one 100 ms block of 16 kHz audio (numpy int16)."""
        g = self.gain
        if g != self.gain_used:
            self.det.shift(g - self.gain_used)  # the noise floor moves with the boost, so a change isn't heard as barking
            self.gain_used = g
        if g:
            x16 = np.clip(x16.astype(np.float32) * 10 ** (g / 20), -32768, 32767).astype("<i2")
        if int(x16.max()) >= 32700 or int(x16.min()) <= -32700:
            self.clipped = time.time()
        self.live_n += 1
        self.live.append((self.live_n, x16))
        x8 = ((x16[0::2].astype(np.int32) + x16[1::2]) // 2).astype("<i2")   # 8 kHz for the detector and uploads
        raw = x8.tobytes()
        # Level of the sample-to-sample change ("first difference"). That works as a treble filter:
        # it drops hum, wind and traffic rumble (tuned Dec 2026 on a real test clip, where low rumble
        # hid barks that stood 15+ dB above the noise in this measure).
        d = np.diff(x8.astype(np.float32))
        level = lambda e: 10.0 * math.log10(float(np.dot(e, e)) / len(e) / 1073741824.0 + 1e-12)
        db = level(d)
        rise = SENS_DB[self.sens]
        half = len(d) // 2
        spike = self.det.feed(level(d[:half]), rise)
        spike = self.det.feed(level(d[half:]), rise) or spike
        self.floor = self.det.floor
        self.level, self.trig = db, max(self.floor + rise, MIN_TRIGGER_DB)
        loud = db > self.trig

        if spike:
            self.barks += 1
            self.spikes.append(now)
        while self.spikes and now - self.spikes[0] > SPIKE_WINDOW_MS:
            self.spikes.popleft()
        self.bark_active = len(self.spikes) >= SPIKES_NEEDED
        # Once recording, 2 in 10 s keep it going, so slower barking isn't cut off.
        if spike and (self.bark_active or (self.recording and len(self.spikes) >= 2)):
            self.last_loud = now

        self.pre.append((raw, x16, spike, db))
        if not self.recording and self.bark_active:
            self.start_clip(now)
            for b in list(self.pre):            # the 10 s that led here, this block included
                self.add_block(b[0], now, b[2], b[3], b[1])
        elif self.recording:
            self.add_block(raw, now, spike, db, x16)

        if self.test is not None:
            if self.test_t0 is None:
                self.test_t0 = now
            self.test += x16.astype("<i2").tobytes()
            if spike:
                self.test_spikes.append(round((now - self.test_t0) / 1000, 1))
            if len(self.test) >= 300 * BLOCK_SAMPLES * 4 and getattr(self, "test_learn", False):
                self.checker.learn(np.frombuffer(bytes(self.test), "<i2").copy())
                self.test = None
            elif len(self.test) >= 300 * BLOCK_SAMPLES * 4:          # 30 s at 16 kHz
                name = time.strftime("test-%Y%m%d-%H%M%S.wav")
                try:
                    os.makedirs(TEST_DIR, exist_ok=True)
                    open(os.path.join(TEST_DIR, name), "wb").write(wav_bytes(bytes(self.test), MIC_RATE))
                    json.dump({"spikes": self.test_spikes, "sens": self.sens},
                              open(os.path.join(TEST_DIR, name[:-4] + ".json"), "w"))
                    files = sorted(f for f in os.listdir(TEST_DIR) if f.endswith(".wav"))
                    for old in files[:-10]:                          # keep the newest 10
                        os.remove(os.path.join(TEST_DIR, old))
                    log(f"Saved test clip {name}: {len(self.test_spikes)} bark spikes")
                    self.checker.check_test(os.path.join(TEST_DIR, name))
                except OSError as e:
                    log("Test clip not saved: " + str(e))
                self.test = None

        for k, n in enumerate(HIST_BLOCKS):
            a = self.acc[k]
            a[0] = max(a[0], db)
            a[1] |= (1 if loud else 0) | (2 if self.recording else 0)
            if self.recording:
                a[3] = f"{self.clip_id}:{self.part}"   # which 10 s part, so YAMNet's verdict can label it later
            a[2] += 1
            if a[2] >= n:
                h = self.hist[k]
                h.append((round(max(-100.0, min(0.0, a[0]))), a[1], a[3]))
                if len(h) > HIST_POINTS:
                    del h[0]
                self.acc[k] = [-100.0, 0, 0, ""]

        if self.recording or self.bark_active:
            self.led.mode = "fast"
        elif self.cloud.linked and self.cloud.reachable:
            self.led.mode = "solid"
        else:
            self.led.mode = "slow"


# ---------------- YAMNet check before upload ----------------
VOICE_LABELS = {"Speech", "Child speech, kid speaking", "Conversation", "Narration, monologue", "Babbling",
                "Male speech, man speaking", "Female speech, woman speaking", "Whispering", "Shout", "Yell",
                "Children shouting", "Screaming", "Laughter", "Giggle", "Singing", "Television", "Radio"}

class Part:
    def __init__(self, clip, n, pcm, loud, x16, spikes, last, peak):
        self.clip, self.n, self.pcm, self.loud, self.x16, self.spikes, self.last, self.peak = \
            clip, n, pcm, loud, x16, spikes, last, peak

    def windows(self):
        """Start blocks of the YAMNet windows to try: spread evenly over the part (every 1.8 s).
        Tuned Dec 2026 on a test clip: YAMNet's score jumps a lot between nearby windows, and
        evenly spread checks caught the barking where checks placed on the loudest spikes missed it.
        Windows with bark spikes in them go first. A part with no bark spike at all is not checked."""
        if not self.spikes:
            return []
        last_start = (len(self.x16) - YAM_WIN) // 1600
        grid = [min(k, last_start) for k in (0, 18, 36, 54, 72, 90)][:YAM_MAX_CHECKS]
        n = lambda k: sum(1 for sp in self.spikes if k <= sp <= k + 9)
        return sorted(dict.fromkeys(grid), key=lambda k: -n(k))

class Checker(threading.Thread):
    """Runs YAMNet on each finished 10 s part. Only parts it calls barking are uploaded."""

    def __init__(self, cloud, threshold):
        super().__init__(daemon=True)
        self.cloud, self.threshold = cloud, threshold
        self.q = queue.Queue(maxsize=120)
        self.tests = queue.Queue()
        self.model = None
        self.error = ""
        self.confirmed = self.dropped = 0
        self.last = None                    # (time, score, other label, other score, kept)
        self.clips = {}                     # clip id -> {"loud": [...], "sent": n, "bark": blocks, "held": [...]}
        self.animal_thr = 0.30
        self.last_dog = 0.0                 # time of the last confirmed Bark (Dog) part
        self.dog = self.animal = 0
        self.voices = 0                     # parts where people were the main sound (deleted here)
        self.sound, self.sound_at = "", 0.0 # last confirmed kind of barking, for the live status
        self.profile = None
        self.learn_msg = ""
        self.results = collections.OrderedDict()    # "clip:part" -> dog / animal / deleted (for the graph)
        self.matched = 0
        try:
            from yamnet_np import YamNet
            t = time.time()
            self.model = YamNet(os.path.join(APP_DIR, "yamnet_pi.npz"))
            log(f"YAMNet loaded in {time.time() - t:.1f} s")
            if os.path.exists(PROFILE_FILE):
                from yamnet_np import DogProfile
                self.profile = DogProfile.load(PROFILE_FILE)
                self.learn_msg = f"Learned dog: {len(self.profile.embs)} barks"
        except Exception as e:
            self.error = "YAMNet not available: " + str(e)[:120]
            log(self.error + " - nothing will be uploaded until it is")

    def submit(self, part):
        try:
            self.q.put_nowait(part)
        except queue.Full:
            log("YAMNet is behind; dropping a part unchecked")

    def check_test(self, path):
        self.tests.put(path)

    def learn(self, x16):
        self.learn_msg = "Analyzing the sample (about 1 minute)..."
        self.tests.put(("learn", x16))

    def forget(self):
        self.profile = None
        self.learn_msg = ""
        self.results = collections.OrderedDict()    # "clip:part" -> dog / animal / deleted (for the graph)
        try:
            os.remove(PROFILE_FILE)
        except OSError:
            pass
        log("Learned dog forgotten")

    def score(self, window):
        x = window.astype(np.float32) / 32768.0
        return self.model.bark_score(x)

    def run(self):
        while True:
            try:
                part = self.q.get(timeout=1)
            except queue.Empty:
                self.run_tests()
                continue
            self.handle(part)

    def mark(self, part, verdict):
        self.results[f"{part.clip}:{part.n}"] = verdict
        while len(self.results) > 800:
            self.results.popitem(last=False)

    def upload(self, c, part, kind):
        self.mark(part, kind)
        c["loud"][part.n] = part.loud
        c["bark"] += part.loud
        c["sent"] += 1
        c["peak"] = max(c["peak"], part.peak)
        self.cloud.send("/api/stick/clip", f"clip={part.clip}&part={part.n}&kind={kind}&pre=1",
                        wav_bytes(part.pcm), "audio/wav")
        if kind == "dog":
            self.dog += 1
        else:
            self.animal += 1
        self.confirmed += 1

    def handle(self, part):
        c = self.clips.setdefault(part.clip, {"loud": [], "sent": 0, "bark": 0, "peak": -100.0, "held": [], "dog": False})
        while len(c["loud"]) <= part.n:
            c["loud"].append(0)
        kind, best, best_animal = None, (0.0, "", 0.0, 0.0), 0.0
        if self.model is not None:
            for i, k in enumerate(part.windows()):
                if (i >= 2 and self.q.qsize() > 0) or (i >= 1 and self.q.qsize() > 2):
                    break                       # falling behind: fewer checks per part
                r = self.score(part.x16[k * 1600:k * 1600 + YAM_WIN])
                if r[0] > best[0] or not best[1]:
                    best = r
                best_animal = max(best_animal, r[3])
                # 1) the learned dog first, 2) then the normal YAMNet rules
                if self.profile is not None and not (r[1] in VOICE_LABELS and r[2] >= 0.3) \
                        and self.profile.match(r[4]) >= self.profile.threshold:
                    kind = "dog"
                    self.matched += 1
                    log(f"  window matches the learned dog ({self.profile.match(r[4]):.2f})")
                    break
                if r[0] >= self.threshold:
                    kind = "dog"
                    break
            if kind is None and best_animal >= self.animal_thr:
                kind = "animal"
        part.x16 = None
        self.last = (time.strftime("%H:%M:%S"), round(best[0], 2), best[1], round(best[2], 2),
                     {"dog": "Bark (Dog)", "animal": "Bark (High-Pitched Animal)"}.get(kind, ""))
        if kind:
            self.sound = "Bark (Dog)" if kind == "dog" else "Bark (High-Pitched Animal)"
            self.sound_at = time.time()
        if kind == "dog":
            self.last_dog = time.time()
            c["dog"] = True
            self.upload(c, part, "dog")             # send it first: the website dates a recording by its first part
            for h in c["held"]:
                self.upload(c, h, "animal")
            c["held"] = []
            verdict = "UPLOAD Bark (Dog)"
        elif kind == "animal":
            if c["dog"] or time.time() - self.last_dog < 60:
                self.upload(c, part, "animal")
                verdict = "UPLOAD Bark (High-Pitched Animal)"
            else:
                c["held"].append(part)              # waits for a confirmed dog bark in this run
                verdict = "held (animal sound; waiting for a confirmed dog bark)"
        else:
            self.dropped += 1
            self.mark(part, "deleted")
            if best[1] in VOICE_LABELS:
                self.voices += 1
            verdict = "deleted"
        log(f"YAMNet {part.clip} part {part.n}: bark {best[0]:.2f}, animal {best_animal:.2f} "
            f"(top other: {best[1]} {best[2]:.2f}) -> {verdict}")
        if part.last:
            if c["held"]:
                self.dropped += len(c["held"])
                for h in c["held"]:
                    self.mark(h, "deleted")
                log(f"Recording {part.clip}: {len(c['held'])} animal-sound parts deleted (no dog bark confirmed)")
            if c["sent"]:
                q = (f"clip={part.clip}&end=1&parts={part.n + 1}&bark={c['bark'] // 10}"
                     f"&peak={round(c['peak'])}&loud={','.join(map(str, c['loud']))}")
                self.cloud.send("/api/stick/clip", q)
            else:
                log(f"Recording {part.clip}: YAMNet confirmed nothing; nothing was sent")
            del self.clips[part.clip]

    def run_tests(self):
        """YAMNet scores for a saved test clip, one window every 2 s (only when idle)."""
        try:
            path = self.tests.get_nowait()
        except queue.Empty:
            return
        if self.model is None:
            return
        if isinstance(path, tuple):                 # ("learn", 16 kHz audio)
            from yamnet_np import DogProfile
            try:
                prof, msg = DogProfile.learn(self.model, path[1].astype(np.float32) / 32768.0)
                if prof is not None:
                    prof.save(PROFILE_FILE)
                    self.profile = prof
                self.learn_msg = msg if prof is None else f"Learned dog: {msg[8:]}"
                log("Learn this dog: " + msg)
            except Exception as e:
                self.learn_msg = "Learning failed: " + str(e)[:80]
                log(self.learn_msg)
            return
        try:
            data = open(path, "rb").read()[44:]
            x = np.frombuffer(data, "<i2")
            res = []
            for start in range(0, len(x) - YAM_WIN + 1, MIC_RATE * 2):
                if not self.q.empty():
                    self.handle(self.q.get())
                r = self.score(x[start:start + YAM_WIN])
                res.append([start // MIC_RATE, round(r[0], 2), r[1], round(r[2], 2), round(r[3], 2)])
            jp = path[:-4] + ".json"
            j = json.load(open(jp))
            j["yamnet"] = res
            json.dump(j, open(jp, "w"))
            log(f"YAMNet test scores saved for {os.path.basename(path)}")
        except Exception as e:
            log("Test clip check failed: " + str(e))


# ---------------- Wi-Fi: hotspot setup when no network ----------------
def nm(*args, timeout=40):
    try:
        r = subprocess.run(["nmcli"] + list(args), capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as e:
        return -1, str(e)


class Wifi:
    def __init__(self, code):
        self.code = code
        self.ap_name = "BarkPi-" + code
        self.setup = False
        self.setup_since = 0
        self.down_since = time.time()
        self.networks = []
        self.msg = ""
        self.ssid, self.signal, self.ip = "", 0, ""
        threading.Thread(target=self.loop, daemon=True).start()

    def connected(self):
        rc, out = nm("-t", "-f", "DEVICE,STATE", "device")
        return any(l.startswith("wlan0:connected") for l in out.splitlines())

    def refresh_info(self):
        rc, out = nm("-t", "-f", "ACTIVE,SSID,SIGNAL", "device", "wifi", "list", "--rescan", "no")
        self.ssid, self.signal = "", 0
        for l in out.splitlines():
            parts = l.rsplit(":", 1)
            if l.startswith("yes:") and len(parts) == 2:
                self.ssid = parts[0][4:].replace("\\:", ":")
                self.signal = int(parts[1] or 0)
        try:
            self.ip = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()[0]
        except Exception:
            self.ip = ""

    def scan(self):
        nm("device", "wifi", "rescan", "ifname", "wlan0")
        time.sleep(4)
        rc, out = nm("-t", "-f", "SSID", "device", "wifi", "list", "ifname", "wlan0")
        seen = []
        for l in out.splitlines():
            n = l.replace("\\:", ":").strip()
            if n and n not in seen and n != self.ap_name:
                seen.append(n)
        self.networks = seen

    def start_setup(self):
        if self.setup:
            return
        log("Starting Wi-Fi setup hotspot " + self.ap_name)
        self.scan()                                 # the radio can't scan while it is a hotspot
        try:                                        # every web address leads to the setup page
            os.makedirs("/etc/NetworkManager/dnsmasq-shared.d", exist_ok=True)
            open("/etc/NetworkManager/dnsmasq-shared.d/barkpi.conf", "w").write(f"address=/#/{AP_IP}\n")
        except OSError:
            pass
        nm("connection", "delete", AP_CON)
        nm("connection", "add", "type", "wifi", "ifname", "wlan0", "con-name", AP_CON,
           "autoconnect", "no", "ssid", self.ap_name, "802-11-wireless.mode", "ap",
           "802-11-wireless.band", "bg", "ipv4.method", "shared", "ipv4.addresses", AP_IP + "/24")
        rc, out = nm("connection", "up", AP_CON)
        if rc != 0:
            log("Hotspot failed: " + out[:200])
        self.setup = True
        self.setup_since = time.time()

    def stop_setup(self):
        nm("connection", "down", AP_CON)
        self.setup = False
        self.down_since = time.time()

    def save(self, ssid, password):
        def work():
            time.sleep(3)                           # let the "Saved" page reach the phone first
            self.stop_setup()
            time.sleep(3)
            nm("device", "wifi", "rescan", "ifname", "wlan0")
            time.sleep(5)
            args = ["device", "wifi", "connect", ssid, "ifname", "wlan0"]
            if password:
                args += ["password", password]
            rc, out = nm(*args, timeout=60)
            if rc == 0:
                log("Joined Wi-Fi " + ssid)
                self.msg = ""
            else:
                log("Could not join " + ssid + ": " + out[:200])
                self.msg = f"Could not join {ssid}. Check the password and try again."
                self.start_setup()
        threading.Thread(target=work, daemon=True).start()

    def loop(self):
        n = 0
        while True:
            try:
                if self.setup:
                    if time.time() - self.setup_since > 600:   # 10 min: try saved networks again
                        log("Setup timed out; trying saved networks")
                        self.stop_setup()
                elif self.connected():
                    self.down_since = time.time()
                    if n % 3 == 0:
                        self.refresh_info()
                elif time.time() - self.down_since > 120:
                    self.start_setup()
            except Exception as e:
                log("Wi-Fi check: " + str(e))
            n += 1
            time.sleep(10)


# ---------------- local web page ----------------
STYLE = ("body{font-family:Arial,sans-serif;background:#111;color:#eee;padding:16px;max-width:560px;margin:auto}"
         "select,input,button{width:100%;font-size:17px;padding:10px;margin:6px 0 14px;box-sizing:border-box;"
         "border-radius:8px;border:1px solid #444;background:#222;color:#eee}button{background:#2a2;border:0;font-weight:bold}"
         ".row{display:flex;gap:8px}.row button{background:#333}.row button.on{background:#2a2}"
         "canvas{width:100%;height:110px;background:#000;border-radius:8px}.big{font-size:38px;font-weight:bold}"
         "td{padding:3px 10px 3px 0}.dim{color:#999;font-size:14px}")

STATUS_PAGE = """<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
<title>BarkPi</title><style>%STYLE%</style></head><body>
<h2>BarkPi <span id='code' style='color:#4cf'></span></h2>
<div class='big' id='lvl'>--</div><div class='dim' id='state'></div>
<div class='row' id='scales'></div><canvas id='g' width='480' height='110'></canvas>
<table id='info'></table>
<details id='cfg' style='margin-top:18px;border-top:1px solid #333;padding-top:6px'><summary style='font-size:17px;font-weight:bold;cursor:pointer;padding:8px 0'>Settings</summary>
<h3>Listen live</h3><button id='live' style='background:#36c'>Listen live</button>
<div class='dim' id='livemsg'>Plays what the mic hears on this phone, about 2 seconds behind. Nothing is saved or uploaded. Use it to tune for the dog, not to listen to people.</div>
<h3>Mic boost: <span id='gainv'></span></h3><input type='range' id='gain' min='%GMIN%' max='%GMAX%' step='1' style='padding:0'>
<div class='dim' id='gainmsg'></div>
<h3>Learn this dog</h3><button id='learn' style='background:#a3a'>Learn this dog (30 s)</button>
<div class='dim' id='learnmsg'>Press while the dog is barking. Only bark fingerprints stay on this device; no audio is kept or uploaded.</div>
<button id='forget' style='background:#333;display:none'>Forget the learned dog</button>
<h3>Test clip</h3><button id='rec' style='background:#36c'>Record 30 s test clip</button>
<div class='dim' id='recmsg'>Records what the mic hears for 30 s while listening goes on. Download it and send it to Claude for tuning.</div>
<div id='tests'></div>
<h3>Sensitivity</h3><div class='row' id='sens'></div>
<button id='upd'>Check for update</button><div class='dim' id='updmsg'></div>
<button id='wifi' style='background:#a62'>Change Wi-Fi</button>
<button id='reboot' style='background:#a33'>Reboot</button><div class='dim' id='rebootmsg'></div>
</details>
<script>
const $=id=>document.getElementById(id);let scale=0,last=null;
const SC=['1 MIN','10 MIN','1 HR'],SN=['HIGH','MED','LOW'];
function btns(el,names,cur,fn){el.innerHTML='';names.forEach((n,i)=>{const b=document.createElement('button');b.textContent=n;if(i==cur)b.className='on';b.onclick=()=>fn(i);el.appendChild(b);});}
function draw(j){const c=$('g'),x=c.getContext('2d'),W=c.width,H=c.height,h=j.hist[scale];x.fillStyle='#000';x.fillRect(0,0,W,H);
 const vals=h.map(p=>p[0]).sort((a,b)=>a-b),q=vals.length?vals[Math.floor(vals.length*0.1)]:-70;
 let lo=q-10,hi=Math.max(j.trig,vals.length?vals[vals.length-1]:-40)+3;if(hi-lo<25)hi=lo+25;
 const y=v=>H-(Math.max(lo,Math.min(hi,v))-lo)/(hi-lo)*(H-4), bw=W/120, V=j.verdicts||{};
 const ST={quiet:['#5e5e5e','Listening','#b3b3b3',''],loud:['#ef9f27','','',''],possible:['#d85a30','Possible barking','#f0997b','#d85a30'],
  dog:['#e24b4a','Bark (Dog)','#f7c1c1','#e24b4a'],animal:['#e24b4a','Bark (High-Pitched Animal)','#f7c1c1','#e24b4a'],deleted:['#378add','Not a bark','#b5d4f4','#378add']};
 const st=p=>(p[2]&&V[p[2]])||(p[1]&2?'possible':p[1]&1?'loud':'quiet');
 const S=h.map(st);
 h.forEach((p,i)=>{x.fillStyle=ST[S[i]][0];const top=y(p[0]);x.fillRect(i*bw,top,bw-1,H-top);});
 x.strokeStyle='#4cf';x.setLineDash([4,4]);x.beginPath();x.moveTo(0,y(j.trig));x.lineTo(W,y(j.trig));x.stroke();x.setLineDash([]);
 const L=S.map(s=>s==='loud'?'quiet':s);let i=0;x.font='12px sans-serif';x.textAlign='center';x.textBaseline='middle';
 while(i<L.length){let k=i;while(k+1<L.length&&L[k+1]===L[i])k++;const t=ST[L[i]],w=(k-i+1)*bw;
  if(t[1]&&x.measureText(t[1]).width+10<=w-2){const bx=i*bw+1,by=H-26,bh=20;x.fillStyle='rgba(0,0,0,0.6)';x.fillRect(bx,by,w-3,bh);
   if(t[3]){x.strokeStyle=t[3];x.lineWidth=1;x.strokeRect(bx+0.5,by+0.5,w-4,bh-1);}x.fillStyle=t[2];x.fillText(t[1],bx+(w-3)/2,by+bh/2);}
  i=k+1;}}
async function tick(){try{const j=await (await fetch('/status')).json();last=j;
 $('code').textContent=j.code;$('lvl').textContent=j.level.toFixed(0)+' dB';
 $('state').textContent=j.sound||'Listening';
 $('state').style.color=j.sound?'#e44':'#999';
 $('info').innerHTML=[['Website',j.linked?'Linked':'NOT linked (type code '+j.code+' on app.barkmeter.com)'],
  ['Sound spikes',j.barks],['Confirmed barking',(j.yam_dog+j.yam_animal)*10+' s'],['Recordings',j.clips],['Uploads',j.up_ok+' ok, '+j.up_fail+' failed'+(j.queue?' ('+j.queue+' waiting)':'')],
  ...(j.yam_ok?[]:[['YAMNet','<span style=color:#f66>'+j.yam_err+'</span>']]),
  ['Wi-Fi',j.ssid+' ('+j.signal+'%)'],['Address',j.ip],['Version',j.version]].map(r=>'<tr><td class=dim>'+r[0]+'</td><td>'+r[1]+'</td></tr>').join('');
 btns($('scales'),SC,scale,i=>{scale=i;tick();});
 $('learn').disabled=j.test_left>0;
 if(j.learning){$('learn').textContent='Listening to the dog... '+j.test_left+' s';}else{$('learn').textContent=j.learned?'Learn again (30 s)':'Learn this dog (30 s)';}
 if(j.learn_msg)$('learnmsg').textContent=j.learn_msg;
 $('forget').style.display=j.learned?'block':'none';
 $('rec').disabled=j.test_left>0;$('rec').textContent=(j.test_left>0&&!j.learning)?'Recording test clip... '+j.test_left+' s':'Record 30 s test clip';
 $('tests').innerHTML=j.tests.map(t=>'<div><a style="color:#4cf" href="/tests/'+t.name+'" download>'+t.name+'</a> <span class=dim>'+t.spikes+' bark spikes'+(t.yam!==''?', YAMNet best bark '+t.yam:', YAMNet checking...')+'</span></div>').join('');
 btns($('sens'),SN,j.sens,async i=>{await fetch('/set?sens='+i,{method:'POST'});tick();});gainUI(j);draw(j);}catch(e){$('state').textContent='No connection to the Pi';}}
const GOK='Slide right if the dog sounds faint, left if it sounds harsh. If you taught it your dog, tap Learn again after a change.';
const gl=v=>(v>0?'+':'')+v+' dB';let gHold=0;
function gainUI(j){if(Date.now()>gHold){$('gain').value=j.gain;$('gainv').textContent=gl(j.gain);}
 $('gainmsg').textContent=j.clip?'Too loud: the sound is distorting. Slide left.':GOK;$('gainmsg').style.color=j.clip?'#f66':'#999';}
$('gain').oninput=()=>{gHold=Date.now()+60000;$('gainv').textContent=gl(+$('gain').value);};
$('gain').onchange=async()=>{gHold=Date.now()+3000;try{await fetch('/set?gain='+$('gain').value,{method:'POST'});}catch(e){}};
/* Listen live: short pieces of raw 16 kHz sound, joined and played one after another. */
let L=null;const LTXT=$('livemsg').textContent;
function liveStop(m){if(!L)return;const o=L;L=null;clearTimeout(o.t);try{o.ctx.close();}catch(e){}
 $('live').textContent='Listen live';$('live').style.background='#36c';$('livemsg').textContent=m||LTXT;}
async function livePoll(o){if(L!==o)return;if(Date.now()>o.end)return liveStop('Stopped after 5 minutes. Tap to listen again.');
 try{const r=await fetch('/live?after='+o.n),b=await r.arrayBuffer();if(L!==o)return;if(!r.ok)throw 0;
  o.n=+r.headers.get('X-Block')||0;o.bad=0;const d=new DataView(b),n=b.byteLength>>1;
  if(n){const f=o.ctx.sampleRate/16000,buf=o.ctx.createBuffer(1,Math.round(n*f),o.ctx.sampleRate),c=buf.getChannelData(0);
   const v=i=>i<0?o.prev:d.getInt16(Math.min(i,n-1)*2,true)/32768;
   for(let i=0;i<c.length;i++){const p=(i+1)/f-1,k=Math.floor(p),a=v(k);c[i]=a+(v(k+1)-a)*(p-k);}
   o.prev=v(n-1);const now=o.ctx.currentTime;if(o.at<now+0.05)o.at=now+1;if(o.at>now+4)o.at=now+1;
   const s=o.ctx.createBufferSource();s.buffer=buf;s.connect(o.ctx.destination);s.start(o.at);o.at+=buf.duration;o.played=(o.played||0)+n;}
 }catch(e){if(L!==o)return;if(++o.bad>8)return liveStop('Lost the connection to the Pi. Tap to try again.');}
 o.t=setTimeout(()=>livePoll(o),500);}
$('live').onclick=()=>{if(L)return liveStop();try{if(navigator.audioSession)navigator.audioSession.type='playback';}catch(e){}
 const ctx=new (window.AudioContext||window.webkitAudioContext)();if(ctx.resume)ctx.resume();
 L={ctx,n:0,at:0,prev:0,bad:0,end:Date.now()+300000};$('live').textContent='Stop listening';$('live').style.background='#a33';
 $('livemsg').textContent='Playing. No sound? Turn the volume up and silent mode off. If it squeals, move the phone away from the mic.';livePoll(L);};
$('rec').onclick=async()=>{await fetch('/test',{method:'POST'});};
$('learn').onclick=async()=>{await fetch('/learn',{method:'POST'});};
$('forget').onclick=async()=>{if(confirm('Forget the learned dog?'))await fetch('/forget',{method:'POST'});};
$('upd').onclick=async()=>{$('updmsg').textContent='Checking...';try{$('updmsg').textContent=await (await fetch('/update',{method:'POST'})).text();}catch(e){$('updmsg').textContent='Restarting...';}};
$('reboot').onclick=async()=>{if(!confirm('Reboot the Pi? It stops listening for about 2 minutes, and a recording in progress may be lost.'))return;
 const m=$('rebootmsg'),b=$('reboot');b.disabled=true;try{const r=await fetch('/reboot',{method:'POST'});if(!r.ok)throw 0;}catch(e){m.textContent='Could not reboot. Try again.';b.disabled=false;return;}
 m.textContent='Rebooting... this page comes back by itself in about 2 minutes.';
 setTimeout(()=>{const t=setInterval(async()=>{try{if((await fetch('/status')).ok){clearInterval(t);location.reload();}}catch(e){}},4000);},20000);};
$('wifi').onclick=async()=>{if(!confirm('Start Wi-Fi setup? The Pi leaves this network and opens the hotspot %AP%.'))return;
 await fetch('/wifisetup',{method:'POST'});document.body.innerHTML='<h2>Wi-Fi setup started</h2><p>On your phone, join <b>%AP%</b>. A setup page opens (or go to %APIP%).</p>';};
tick();setInterval(tick,1000);
</script></body></html>"""


def setup_page(wifi):
    opts = "".join(f"<option>{html.escape(n)}</option>" for n in wifi.networks)
    msg = f"<p style='color:#f66'>{html.escape(wifi.msg)}</p>" if wifi.msg else ""
    return (f"<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>BarkPi Wi-Fi</title><style>{STYLE}</style></head><body><h2>BarkPi Wi-Fi</h2>{msg}"
            f"<form method='POST' action='/save'><label>Your Wi-Fi network</label><select name='ssid'>{opts}"
            f"<option value=''>Other (type below)</option></select>"
            f"<label>Other network name (only if not in the list)</label><input name='ssid2' autocomplete='off'>"
            f"<label>Wi-Fi password</label><input name='pass' type='password'>"
            f"<button type='submit'>Save and connect</button></form>"
            f"<p class='dim'>2.4 GHz networks only. Device code {wifi.code}.</p></body></html>")


def run_web(lis, cloud, wifi, checker):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
            b = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def form(self):
            n = int(self.headers.get("Content-Length") or 0)
            return urllib.parse.parse_qs(self.rfile.read(min(n, 4096)).decode("utf-8", "replace"))

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if wifi.setup:
                if path == "/":
                    return self.send(200, setup_page(wifi))
                return self.send(302, "", extra={"Location": f"http://{AP_IP}/"})   # phones' captive-portal check
            if path == "/":
                page = (STATUS_PAGE.replace("%STYLE%", STYLE).replace("%AP%", wifi.ap_name).replace("%APIP%", AP_IP)
                        .replace("%GMIN%", str(GAIN_MIN)).replace("%GMAX%", str(GAIN_MAX)))
                return self.send(200, page)
            if path == "/status":
                j = {"code": cloud.code, "version": VERSION, "level": lis.level, "trig": lis.trig,
                     "barking": lis.bark_active, "recording": lis.recording, "barks": lis.barks, "clips": lis.clips,
                     "up_ok": cloud.up_ok, "up_fail": cloud.up_fail, "queue": cloud.q.qsize(),
                     "linked": cloud.linked, "sens": lis.sens, "gain": lis.gain, "clip": time.time() - lis.clipped < 2, "ssid": wifi.ssid, "signal": wifi.signal,
                     "ip": wifi.ip, "hist": lis.hist, "tests": list_tests(),
                     "verdicts": {t: v for t, v in checker.results.items()},
                     "yam_ok": checker.model is not None, "yam_err": checker.error,
                     "yam_conf": checker.confirmed, "yam_drop": checker.dropped,
                     "learning": lis.test is not None and getattr(lis, "test_learn", False),
                     "learned": checker.profile is not None, "learn_msg": checker.learn_msg,
                     "sound": checker.sound if time.time() - checker.sound_at < 120 else "",
                     "yam_dog": checker.dog, "yam_animal": checker.animal, "yam_voices": checker.voices,
                     "yam_last": checker.last, "yam_wait": checker.q.qsize(), "yam_thr": checker.threshold,
                     "test_left": 0 if lis.test is None else 30 - len(lis.test) // (MIC_RATE * 2)}
                return self.send(200, json.dumps(j), "application/json")
            if path == "/live":
                try:
                    after = int(urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("after", ["0"])[0])
                except ValueError:
                    after = 0
                n, pcm = lis.live_since(after)
                return self.send(200, pcm, "application/octet-stream", {"X-Block": str(n)})
            if path.startswith("/tests/"):
                name = os.path.basename(path)
                fp = os.path.join(TEST_DIR, name)
                if name.endswith(".wav") and os.path.isfile(fp):
                    return self.send(200, open(fp, "rb").read(), "audio/wav",
                                     {"Content-Disposition": f'attachment; filename="{name}"'})
            self.send(404, "Not found", "text/plain")

        def do_POST(self):
            path = urllib.parse.urlparse(self.path)
            if path.path == "/save" and wifi.setup:
                f = self.form()
                ssid = (f.get("ssid2", [""])[0].strip() or f.get("ssid", [""])[0]).strip()
                if not ssid:
                    return self.send(200, "<p>Pick or type a network name. <a href='/'>Back</a></p>")
                wifi.save(ssid, f.get("pass", [""])[0])
                return self.send(200, f"<!DOCTYPE html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"
                                 f"<style>{STYLE}</style></head><body><h2>Saved</h2><p>The Pi is joining <b>{html.escape(ssid)}</b>.<br>"
                                 f"Reconnect your phone to your normal Wi-Fi. If the password was wrong, the hotspot "
                                 f"{wifi.ap_name} comes back in about a minute.</p></body></html>")
            if path.path == "/set":
                q = urllib.parse.parse_qs(path.query)
                if "sens" in q:
                    lis.set_sens(int(q["sens"][0]))
                    save_conf("sens", str(lis.sens))
                if "gain" in q:
                    try:
                        lis.set_gain(q["gain"][0])
                    except ValueError:
                        return self.send(400, "bad gain", "text/plain")
                    save_conf("gain", str(lis.gain))
                return self.send(200, "ok", "text/plain")
            if path.path == "/test":
                lis.start_test()
                return self.send(200, "ok", "text/plain")
            if path.path == "/learn":
                lis.start_test(learn=True)
                checker.learn_msg = "Listening to the dog for 30 s..."
                return self.send(200, "ok", "text/plain")
            if path.path == "/forget":
                checker.forget()
                return self.send(200, "ok", "text/plain")
            if path.path == "/update":
                return self.send(200, try_update(lis), "text/plain")
            if path.path == "/reboot":
                log("Reboot asked for on the local page")
                self.send(200, "ok", "text/plain")
                threading.Timer(1.5, lambda: subprocess.run(["systemctl", "reboot"])).start()
                return
            if path.path == "/wifisetup":
                self.send(200, "ok", "text/plain")
                threading.Thread(target=lambda: (time.sleep(2), wifi.start_setup()), daemon=True).start()
                return
            self.send(404, "Not found", "text/plain")

    try:
        srv = ThreadingHTTPServer(("", 80), H)
    except OSError as e:
        log("Local page not started: " + str(e))
        return
    log("Local page on port 80")
    srv.serve_forever()


def list_tests():
    out = []
    try:
        for f in sorted(os.listdir(TEST_DIR), reverse=True):
            if f.endswith(".wav"):
                try:
                    n = len(json.load(open(os.path.join(TEST_DIR, f[:-4] + ".json")))["spikes"])
                except Exception:
                    n = "?"
                ym = ""
                try:
                    y = json.load(open(os.path.join(TEST_DIR, f[:-4] + ".json"))).get("yamnet")
                    if y:
                        ym = max(r[1] for r in y)
                    elif time.time() - os.path.getmtime(os.path.join(TEST_DIR, f)) > 900:
                        ym = "not checked"
                except Exception:
                    pass
                out.append({"name": f, "spikes": n, "yam": ym})
    except OSError:
        pass
    return out


def save_conf(key, value):
    lines, found = [], False
    try:
        lines = open(CONF_FILE).read().splitlines()
    except OSError:
        pass
    for i, l in enumerate(lines):
        if l.split("=", 1)[0].strip() == key:
            lines[i] = f"{key}={value}"
            found = True
    if not found:
        lines.append(f"{key}={value}")
    try:
        open(CONF_FILE, "w").write("\n".join(lines) + "\n")
    except OSError:
        pass


def fetch(base, name, timeout=120):
    req = urllib.request.Request(f"{base}/{name}", headers={"User-Agent": f"BarkPi/{VERSION}", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        blob = r.read(20000000)
    # The website answers an unknown address with a web page; never take one for a program file.
    if not blob or blob[:200].lstrip().lower().startswith((b"<!doctype", b"<html")):
        raise ValueError(f"{name}: not the right file")
    return blob


def put_file(name, blob):
    fp = os.path.join(APP_DIR, name)
    with open(fp + ".new", "wb") as f:
        f.write(blob)
    os.replace(fp + ".new", fp)


def ensure_files():
    """Download companion files that are missing (an update from an older version brings only barkpi.py)."""
    for name in EXTRA_FILES:
        if os.path.exists(os.path.join(APP_DIR, name)):
            continue
        for attempt in range(6):
            base = UPDATE_BASES[attempt % len(UPDATE_BASES)]
            try:
                put_file(name, fetch(base, name))
                log("Downloaded " + name)
                break
            except Exception as e:
                log(f"Could not download {name}: {e}")
                time.sleep(15)


def try_update(lis):
    """Replace this file with a newer one from the website (or GitHub), then exit so systemd restarts it."""
    if lis.recording or lis.bark_active:
        return "Busy recording; try again later"
    problems = []
    for base in UPDATE_BASES:
        where = base.split("/")[2]
        try:
            text = fetch(base, "barkpi.py", 60).decode("utf-8")
            ver = 0
            for line in text.splitlines():
                if line.startswith("VERSION = "):
                    ver = int(line.split("=", 1)[1].strip())
                    break
            if not ver:
                raise ValueError("no version found")
            if ver <= VERSION:
                return f"Up to date (version {VERSION})"
            compile(text, "barkpi.py", "exec")          # refuse a broken file
            files = {name: fetch(base, name) for name in EXTRA_FILES}     # everything first, then install
            for name, blob in files.items():
                put_file(name, blob)
            put_file("barkpi.py", text.encode("utf-8"))
            log(f"Updated to version {ver} from {where}; restarting")
            threading.Timer(2.0, lambda: os._exit(0)).start()
            return f"Installing version {ver}; restarting in a few seconds"
        except Exception as e:
            log(f"Update check at {where} failed: {e}")
            problems.append(f"{where}: {str(e)[:60]}")
    return "Could not check: " + "; ".join(problems)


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
    try:
        lis.set_gain(conf.get("gain", "0") or 0)
        lis.det.shift(lis.gain)
        lis.gain_used = lis.gain
    except ValueError:
        pass
    ensure_files()
    checker = Checker(cloud, float(conf.get("yam", "0.20") or 0.20))
    checker.start()
    lis.checker = checker

    def update_loop():
        time.sleep(120)
        while True:
            try_update(lis)
            time.sleep(UPDATE_EVERY)
    threading.Thread(target=update_loop, daemon=True).start()
    wifi = Wifi(code)
    threading.Thread(target=run_web, args=(lis, cloud, wifi, checker), daemon=True).start()

    cmd = ["arecord", "-q", "-D", conf.get("mic", "plughw:0,0"), "-f", "S16_LE",
           "-r", str(MIC_RATE), "-c", "1", "-t", "raw"]
    block_bytes = MIC_RATE // 10 * 2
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
                lis.process(np.frombuffer(raw, "<i2"), int(t0 * 1000) + count * 100)
        finally:
            p.kill()
        log("Microphone stopped; restarting in 5 s")
        led.mode = "slow"
        time.sleep(5)


if __name__ == "__main__":
    main()
