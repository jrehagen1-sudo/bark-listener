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
        v = x.mean(axis=(0, 1)) @ self.fc_w + self.fc_b
        return 1.0 / (1.0 + np.exp(-v))

    def bark_score(self, wav):
        """(bark score 0..1, name of the strongest other sound, its score, animal score) for one 0.975 s window.
        animal score = strongest high-pitched-animal label, only when that is the loudest sound class
        that isn't a bark (otherwise 0)."""
        s = self.scores(wav)
        bark = float((s[self.bark_idx] * self.bark_w).max())
        o = np.where(self.other_mask, s, 0.0)
        k = int(o.argmax())
        other = float(o[k])
        a = int(self.animal_idx[s[self.animal_idx].argmax()])
        top_non_bark = int(np.where(np.isin(np.arange(len(s)), self.bark_idx), 0.0, s).argmax())
        animal = float(s[a]) if top_non_bark == a else 0.0
        return (0.0 if other > bark else bark), self.labels[k], other, animal
