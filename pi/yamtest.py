#!/usr/bin/env python3
"""Speed test: how long YAMNet takes on this Pi for one 0.975 s window of sound."""
import os, sys, time
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from yamnet_np import YamNet

t = time.time()
y = YamNet(os.path.join(os.path.dirname(os.path.abspath(__file__)), "yamnet_pi.npz"))
print(f"Model loaded in {time.time() - t:.1f} s")
wav = (np.random.RandomState(1).randn(15600) * 0.05).astype(np.float32)
y.scores(wav)                                   # warm-up
times = []
for i in range(5):
    t = time.time()
    y.scores(wav)
    times.append(time.time() - t)
    print(f"  run {i + 1}: {times[-1]:.2f} s")
avg = sum(times) / len(times)
print()
print(f"RESULT: {avg:.2f} seconds per check")
print(f"Checking one second per 10-second clip would use about {min(100, avg * 10):.0f}% of the processor.")
