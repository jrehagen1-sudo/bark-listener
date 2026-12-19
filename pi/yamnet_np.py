"""
YAMNet in plain numpy, for the Raspberry Pi Zero W (no TensorFlow Lite build exists for it).
Weights: yamnet_pi.npz, converted from Google's int8 yamnet.tflite (Apache 2.0) - the same
model the Android listener uses. Input: 15600 samples (0.975 s) of 16 kHz audio, -1..1.
Output: 521 AudioSet class scores (labels in the npz file).
bark_score() uses the same rule as the Android listener (Engine.kt BarkScore): a bark label must be
the strongest non-dog sound in the window, otherwise the window is not a bark.
"""
import numpy as np

BARK_LABELS = {"Bark": 1.0, "Bow-wow": 1.0, "Yip": 0.9, "Howl": 0.8}
# High-pitched animal sounds YAMNet often gives small dogs' yaps (tested Dec 2026: small dogs scored as
# Turkey, Cat, Fowl). They count only next to a confirmed dog bark (see BarkPi).
ANIMAL_LABELS = {"Dog", "Animal", "Domestic animals, pets", "Canidae, dogs, wolves", "Growling", "Whimper (dog)",
                 "Cat", "Meow", "Caterwaul", "Hiss", "Turkey", "Gobble", "Fowl", "Chicken, rooster", "Cluck",
                 "Duck", "Quack", "Goose", "Honk", "Wild animals", "Livestock, farm animals, working animals",
                 "Bird", "Bird vocalization, bird call, bird song", "Squawk", "Crow", "Caw", "Coyote",
                 "Roaring cats (lions, tigers)", "Pig", "Oink", "Goat", "Bleat", "Sheep", "Squeak"}
DOG_FAMILY = {"Bark", "Bow-wow", "Yip", "Howl", "Dog", "Growling", "Whimper (dog)", "Animal",
              "Domestic animals, pets", "Canidae, dogs, wolves"}


class YamNet:
    def __init__(self, path):
        z = np.load(path)
        self.labels = [str(l) for l in z["labels"]]
        self.bark_idx = np.array([self.labels.index(n) for n in BARK_LABELS])
        self.bark_w = np.array(list(BARK_LABELS.values()), np.float32)
        self.other_mask = np.array([l not in DOG_FAMILY for l in self.labels])
        self.animal_idx = np.array([i for i, l in enumerate(self.labels) if l in ANIMAL_LABELS])
        self.frame_idx = z["frame_idx"]
        self.hann = z["hann"].astype(np.float32)
        self.mel = z["mel"].astype(np.float32).T.copy()          # (257, 64)
        self.mel_add = z["mel_add"].astype(np.float32)
        self.layers = []
        for i, (kind, stride, _pad, _act) in enumerate(z["layers"]):
            w = z[f"w{i}"].astype(np.float32) * z[f"ws{i}"].reshape((-1, 1, 1, 1) if kind == 1 else (1, 1, 1, -1))
            if kind == 1:                       # conv: (Cout, kh, kw, Cin)
                if w.shape[1] == 1:
                    w = w[:, 0, 0, :].T.copy()  # 1x1 -> (Cin, Cout)
                else:
                    w = w[:, :, :, 0].transpose(1, 2, 0).copy()   # first 3x3 conv, Cin=1 -> (3, 3, Cout)
            else:                               # depthwise: (1, kh, kw, C) -> (3, 3, C)
                w = w[0].copy()
            self.layers.append((int(kind), int(stride), w, z[f"b{i}"].astype(np.float32)))
        self.fc_w = (z["fc_w"].astype(np.float32) * z["fc_ws"]).T.copy()   # (1024, 521)
        self.fc_b = z["fc_b"].astype(np.float32)

    def features(self, wav):
        x = np.asarray(wav, np.float32)[:15600]
        frames = x.reshape(195, 80)[self.frame_idx].reshape(96, 400) * self.hann
        mag = np.abs(np.fft.rfft(frames, n=512, axis=1)).astype(np.float32)
        return np.log(mag @ self.mel + self.mel_add)          # (96, 64)

    @staticmethod
    def _shift3(x, stride):
        """The 9 shifted views of x (H, W, C) for a 3x3 'SAME' window with this stride."""
        H, W = x.shape[:2]
        oh, ow = -(-H // stride), -(-W // stride)
        ph = max((oh - 1) * stride + 3 - H, 0)
        pw = max((ow - 1) * stride + 3 - W, 0)
        p = np.pad(x, ((ph // 2, ph - ph // 2), (pw // 2, pw - pw // 2), (0, 0)))
        for dy in range(3):
            for dx in range(3):
                yield dy, dx, p[dy:dy + stride * (oh - 1) + 1:stride, dx:dx + stride * (ow - 1) + 1:stride]

    def scores(self, wav):
        return self.analyze(wav)[0]

    def analyze(self, wav):
        """(521 class scores, 1024-number embedding = the sound's "fingerprint") for one window."""
        x = self.features(wav)[:, :, None]                    # (96, 64, 1)
        for kind, stride, w, b in self.layers:
            if kind == 1 and w.ndim == 2:                     # 1x1 conv
                H, W, C = x.shape
                x = (x.reshape(-1, C) @ w).reshape(H, W, -1)
            else:                                             # 3x3 (first conv, or depthwise)
                acc = None
                for dy, dx, v in self._shift3(x, stride):
                    t = v * w[dy, dx]
                    acc = t if acc is None else acc + t
                x = acc
            x += b
            np.clip(x, 0.0, 6.0, out=x)                       # ReLU6
        emb = x.mean(axis=(0, 1))
        v = np.clip(emb @ self.fc_w + self.fc_b, -30.0, 30.0)
        return 1.0 / (1.0 + np.exp(-v)), emb

    def bark_score(self, wav):
        """(bark score 0..1, name of the strongest other sound, its score, animal score, embedding,
        raw bark score) for one 0.975 s window. animal score = strongest high-pitched-animal label,
        only when that is the loudest sound class that isn't a bark (otherwise 0)."""
        s, emb = self.analyze(wav)
        bark = float((s[self.bark_idx] * self.bark_w).max())
        o = np.where(self.other_mask, s, 0.0)
        k = int(o.argmax())
        other = float(o[k])
        a = int(self.animal_idx[s[self.animal_idx].argmax()])
        top_non_bark = int(np.where(np.isin(np.arange(len(s)), self.bark_idx), 0.0, s).argmax())
        animal = float(s[a]) if top_non_bark == a else 0.0
        return (0.0 if other > bark else bark), self.labels[k], other, animal, emb, bark


class DogProfile:
    """Fingerprints (YAMNet embeddings) of one dog's barks, learned from a short sample on the device.
    match() = how close a new window is to those barks (0..1). The threshold is set from the same
    sample: well above how close the sample's non-bark background came."""

    def __init__(self, embs, threshold):
        e = np.asarray(embs, np.float32)
        self.embs = e / (np.linalg.norm(e, axis=1, keepdims=True) + 1e-9)
        self.threshold = float(threshold)

    def match(self, emb):
        v = emb / (np.linalg.norm(emb) + 1e-9)
        sims = np.sort(self.embs @ v)
        return float(sims[-3:].mean())

    def save(self, path):
        np.savez(path, embs=self.embs, threshold=np.float32(self.threshold))

    @classmethod
    def load(cls, path):
        z = np.load(path)
        return cls(z["embs"], float(z["threshold"]))

    @classmethod
    def learn(cls, model, x16, rate=16000):
        """x16: about 30 s of 16 kHz audio, -1..1, with the dog barking. Returns (profile or None, message)."""
        bark, background = [], []
        for start in range(0, len(x16) - 15600 + 1, rate // 2):
            r = model.bark_score(x16[start:start + 15600])
            if r[5] >= 0.15 or r[3] >= 0.3:
                bark.append((max(r[5], r[3]), r[4]))
            elif r[5] < 0.05 and r[3] < 0.1:
                background.append(r[4])
        if len(bark) < 4:
            return None, f"Only {len(bark)} barks heard in the sample. Try again while the dog is barking."
        bark.sort(key=lambda b: -b[0])
        prof = cls([e for _, e in bark[:20]], 0.88)
        if background:
            bg = sorted(prof.match(e) for e in background)
            p90 = bg[int(len(bg) * 0.9) - 1 if len(bg) >= 10 else -1]
            prof.threshold = max(0.88, min(0.95, p90 + 0.08))
        return prof, f"Learned {min(len(bark), 20)} barks"
