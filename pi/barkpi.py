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

  Wi-Fi setup (no card editing)
    If the Pi can't join a Wi-Fi network for 2 minutes, it opens its own open
    hotspot "BarkPi-XXXXXX". Join it with a phone; a setup page opens (or browse
    to 10.42.0.1). Pick your Wi-Fi, type the password, Save. The hotspot stays up
    10 minutes, then the Pi tries its saved networks again, and repeats.

  Local page
    On the same Wi-Fi, open http://<hostname>.local (or the Pi's IP): live level,
    history graph, counters, sensitivity, "Check for update", "Change Wi-Fi".

  Updates
    Once an hour (when not recording) it downloads pi/barkpi.py from the
    bark-listener GitHub repo. If that copy has a higher VERSION and is valid
    Python, it replaces this file and restarts (the barkpi service brings it back).

  Run:  sudo python3 barkpi.py          (root is needed for the LED only)
  Settings (optional) in /etc/barkpi.conf, one per line:  sens=1  mic=plughw:0,0
"""

import array, json, math, os, queue, secrets, subprocess, sys, threading, time
import urllib.request, urllib.error, urllib.parse, html
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

UPLOAD_HOST = "app.barkmeter.com"
VERSION = 4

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
HIST_POINTS = 120
HIST_BLOCKS = [5, 50, 300]          # 100 ms blocks per graph point: 1 MIN, 10 MIN, 1 HR
AP_IP = "10.42.0.1"                 # NetworkManager's address for a shared (hotspot) connection
AP_CON = "BarkPiSetup"
TEST_DIR = "/var/lib/barkpi/tests"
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
        self.clips = 0
        self.level = -100.0
        self.trig = -45.0
        self.part = 0
        # history: (max dB, flags) per point; flags 1 = loud, 2 = recording
        self.hist = [[] for _ in HIST_BLOCKS]
        self.acc = [[-100.0, 0, 0] for _ in HIST_BLOCKS]
        self.test = None                    # bytearray while a test clip is being recorded
        self.test_spikes = []
        self.set_sens(sens)

    def start_test(self):
        if self.test is None:
            self.test, self.test_spikes, self.test_t0 = bytearray(), [], None

    def set_sens(self, sens):
        self.sens = max(0, min(2, sens))
        w = 2.0 * math.pi * SENS_HZ[self.sens] / SAMPLE_RATE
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
            self.clips += 1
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
        self.level, self.trig = db, trig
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

        if self.test is not None:
            if self.test_t0 is None:
                self.test_t0 = now
            self.test += raw
            if spike_blocks:
                self.test_spikes.append(round((now - self.test_t0) / 1000, 1))
            if len(self.test) >= 300 * BLOCK_SAMPLES * 2:          # 30 s
                name = time.strftime("test-%Y%m%d-%H%M%S.wav")
                try:
                    os.makedirs(TEST_DIR, exist_ok=True)
                    open(os.path.join(TEST_DIR, name), "wb").write(wav_bytes(bytes(self.test)))
                    json.dump({"spikes": self.test_spikes, "sens": self.sens},
                              open(os.path.join(TEST_DIR, name[:-4] + ".json"), "w"))
                    files = sorted(f for f in os.listdir(TEST_DIR) if f.endswith(".wav"))
                    for old in files[:-10]:                          # keep the newest 10
                        os.remove(os.path.join(TEST_DIR, old))
                    log(f"Saved test clip {name}: {len(self.test_spikes)} bark spikes")
                except OSError as e:
                    log("Test clip not saved: " + str(e))
                self.test = None

        for k, n in enumerate(HIST_BLOCKS):
            a = self.acc[k]
            a[0] = max(a[0], db)
            a[1] |= (1 if loud else 0) | (2 if self.recording else 0)
            a[2] += 1
            if a[2] >= n:
                h = self.hist[k]
                h.append((round(max(-100.0, min(0.0, a[0]))), a[1]))
                if len(h) > HIST_POINTS:
                    del h[0]
                self.acc[k] = [-100.0, 0, 0]

        if self.recording or self.bark_active:
            self.led.mode = "fast"
        elif self.cloud.linked and self.cloud.reachable:
            self.led.mode = "solid"
        else:
            self.led.mode = "slow"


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
         "canvas{width:100%;height:160px;background:#000;border-radius:8px}.big{font-size:38px;font-weight:bold}"
         "td{padding:3px 10px 3px 0}.dim{color:#999;font-size:14px}")

STATUS_PAGE = """<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
<title>BarkPi</title><style>%STYLE%</style></head><body>
<h2>BarkPi <span id='code' style='color:#4cf'></span></h2>
<div class='big' id='lvl'>--</div><div class='dim' id='state'></div>
<div class='row' id='scales'></div><canvas id='g' width='480' height='160'></canvas>
<table id='info'></table>
<h3>Test clip</h3><button id='rec' style='background:#36c'>Record 30 s test clip</button>
<div class='dim' id='recmsg'>Records what the mic hears for 30 s while listening goes on. Download it and send it to Claude for tuning.</div>
<div id='tests'></div>
<h3>Sensitivity</h3><div class='row' id='sens'></div>
<button id='upd'>Check for update</button><div class='dim' id='updmsg'></div>
<button id='wifi' style='background:#a62'>Change Wi-Fi</button>
<script>
const $=id=>document.getElementById(id);let scale=0,last=null;
const SC=['1 MIN','10 MIN','1 HR'],SN=['HIGH','MED','LOW'];
function btns(el,names,cur,fn){el.innerHTML='';names.forEach((n,i)=>{const b=document.createElement('button');b.textContent=n;if(i==cur)b.className='on';b.onclick=()=>fn(i);el.appendChild(b);});}
function draw(j){const c=$('g'),x=c.getContext('2d'),W=c.width,H=c.height,h=j.hist[scale];x.fillStyle='#000';x.fillRect(0,0,W,H);
 const y=v=>H-(v+80)/80*H, bw=W/120;
 h.forEach((p,i)=>{x.fillStyle=p[1]&2?'#e44':p[1]&1?'#fc3':'#3a3';const top=y(Math.max(-80,p[0]));x.fillRect(i*bw,top,bw-1,H-top);});
 x.strokeStyle='#4cf';x.setLineDash([4,4]);x.beginPath();x.moveTo(0,y(j.trig));x.lineTo(W,y(j.trig));x.stroke();x.setLineDash([]);}
async function tick(){try{const j=await (await fetch('/status')).json();last=j;
 $('code').textContent=j.code;$('lvl').textContent=j.level.toFixed(0)+' dB';
 $('state').textContent=j.recording?'RECORDING':j.barking?'Barking heard':'Listening';
 $('state').style.color=j.recording?'#e44':j.barking?'#fc3':'#999';
 $('info').innerHTML=[['Website',j.linked?'Linked':'NOT linked (type code '+j.code+' on app.barkmeter.com)'],
  ['Barks heard',j.barks],['Recordings',j.clips],['Uploads',j.up_ok+' ok, '+j.up_fail+' failed'+(j.queue?' ('+j.queue+' waiting)':'')],
  ['Wi-Fi',j.ssid+' ('+j.signal+'%)'],['Address',j.ip],['Version',j.version]].map(r=>'<tr><td class=dim>'+r[0]+'</td><td>'+r[1]+'</td></tr>').join('');
 btns($('scales'),SC,scale,i=>{scale=i;tick();});
 $('rec').disabled=j.test_left>0;$('rec').textContent=j.test_left>0?'Recording test clip... '+j.test_left+' s':'Record 30 s test clip';
 $('tests').innerHTML=j.tests.map(t=>'<div><a style="color:#4cf" href="/tests/'+t.name+'" download>'+t.name+'</a> <span class=dim>'+t.spikes+' bark spikes</span></div>').join('');
 btns($('sens'),SN,j.sens,async i=>{await fetch('/set?sens='+i,{method:'POST'});tick();});draw(j);}catch(e){$('state').textContent='No connection to the Pi';}}
$('rec').onclick=async()=>{await fetch('/test',{method:'POST'});};
$('upd').onclick=async()=>{$('updmsg').textContent='Checking...';try{$('updmsg').textContent=await (await fetch('/update',{method:'POST'})).text();}catch(e){$('updmsg').textContent='Restarting...';}};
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


def run_web(lis, cloud, wifi):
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
                page = (STATUS_PAGE.replace("%STYLE%", STYLE).replace("%AP%", wifi.ap_name).replace("%APIP%", AP_IP))
                return self.send(200, page)
            if path == "/status":
                j = {"code": cloud.code, "version": VERSION, "level": lis.level, "trig": lis.trig,
                     "barking": lis.bark_active, "recording": lis.recording, "barks": lis.barks, "clips": lis.clips,
                     "up_ok": cloud.up_ok, "up_fail": cloud.up_fail, "queue": cloud.q.qsize(),
                     "linked": cloud.linked, "sens": lis.sens, "ssid": wifi.ssid, "signal": wifi.signal,
                     "ip": wifi.ip, "hist": lis.hist, "tests": list_tests(),
                     "test_left": 0 if lis.test is None else 30 - len(lis.test) // (SAMPLE_RATE * 2)}
                return self.send(200, json.dumps(j), "application/json")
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
                return self.send(200, "ok", "text/plain")
            if path.path == "/test":
                lis.start_test()
                return self.send(200, "ok", "text/plain")
            if path.path == "/update":
                return self.send(200, try_update(lis), "text/plain")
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
                out.append({"name": f, "spikes": n})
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


def try_update(lis):
    """Replace this file with a newer one from GitHub, then exit so systemd restarts it."""
    if lis.recording or lis.bark_active:
        return "Busy recording; try again later"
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
            return f"Up to date (version {VERSION})"
        compile(text, "barkpi.py", "exec")          # refuse a broken file
        me = os.path.realpath(__file__)
        tmp = me + ".new"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, me)
        log(f"Updated to version {ver}; restarting")
        threading.Timer(2.0, lambda: os._exit(0)).start()
        return f"Installing version {ver}; restarting in a few seconds"
    except Exception as e:
        log(f"Update check failed: {e}")
        return "Could not check: " + str(e)[:80]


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
    wifi = Wifi(code)
    threading.Thread(target=run_web, args=(lis, cloud, wifi), daemon=True).start()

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
