#!/usr/bin/env python3
"""Render a waterfall PNG from a SigMF cu8 recording.

The image is computed from the IQ samples themselves, so it is a view of the
recording, not a separate capture. Usage:

    python3 waterfall.py SESSION.sigmf-meta [OUT.png] [--span LO_MHZ HI_MHZ]
"""
import argparse
import json
import os
import sys

import numpy as np
from PIL import Image, ImageDraw

NFFT = 4096          # 250 Hz bins at 1.024 MS/s
ROW_SECONDS = 0.5    # one image row per half second


def colormap(v):
    """v in [0,1] -> RGB uint8, a simple dark-blue/cyan/yellow/white ramp."""
    stops = np.array([[0, 0, 0], [0, 0, 120], [0, 160, 220], [250, 230, 0], [255, 255, 255]], float)
    pos = np.linspace(0, 1, len(stops))
    out = np.empty(v.shape + (3,), np.uint8)
    for c in range(3):
        out[..., c] = np.interp(v, pos, stops[:, c]).astype(np.uint8)
    return out


def render(meta_path, png_path, channels=None, span=(162.375, 162.575)):
    meta = json.load(open(meta_path))
    g, cap = meta["global"], meta["captures"][0]
    assert g["core:datatype"] == "cu8", g["core:datatype"]
    fs = g["core:sample_rate"]
    fc = cap["core:frequency"]
    data_path = meta_path[: -len(".sigmf-meta")] + ".sigmf-data"
    raw = np.memmap(data_path, dtype=np.uint8, mode="r")
    nsamp = len(raw) // 2
    per_row = int(fs * ROW_SECONDS) // NFFT * NFFT
    rows = nsamp // per_row
    if rows == 0:
        raise ValueError("recording shorter than one row")

    freqs = fc + (np.arange(NFFT) - NFFT // 2) * fs / NFFT
    lo, hi = span[0] * 1e6, span[1] * 1e6
    sel = (freqs >= lo) & (freqs <= hi)
    win = np.hanning(NFFT).astype(np.float32)
    img = np.empty((rows, int(sel.sum())), np.float32)
    for r in range(rows):
        b = np.asarray(raw[2 * r * per_row: 2 * (r + 1) * per_row], np.float32)
        z = ((b[0::2] - 127.5) + 1j * (b[1::2] - 127.5)) / 127.5
        segs = z.reshape(-1, NFFT) * win
        p = np.mean(np.abs(np.fft.fft(segs, axis=1)) ** 2, axis=0)
        img[r] = 10 * np.log10(np.fft.fftshift(p)[sel] + 1e-12)

    floor, top = np.percentile(img, 5), np.percentile(img, 99.9)
    v = np.clip((img - floor) / max(top - floor, 1e-6), 0, 1)
    wf = Image.fromarray(colormap(v), "RGB")

    # header strip with channel ticks, left strip with minute marks
    head, left = 40, 60
    canvas = Image.new("RGB", (wf.width + left, wf.height + head), (20, 20, 20))
    canvas.paste(wf, (left, head))
    d = ImageDraw.Draw(canvas)
    f_sel = freqs[sel]
    for name, f in channels or [(c["name"], c["frequency_hz"]) for c in g.get("noaa_wx:channels", [])]:
        x = left + int(np.argmin(np.abs(f_sel - f)))
        d.line([(x, head - 8), (x, head)], fill=(255, 80, 80))
        d.text((x - 20, 2), "%.3f" % (f / 1e6), fill=(230, 230, 230))
        parts = name.split("-")
        d.text((x - 20, 14), parts[1] if len(parts) > 1 else name, fill=(160, 160, 160))
    t0 = cap.get("core:datetime", "")
    d.text((2, 2), "UTC", fill=(160, 160, 160))
    d.text((2, 14), t0[11:19], fill=(160, 160, 160))
    for r in range(0, rows, int(60 / ROW_SECONDS)):
        d.text((2, head + r), "+%dm" % (r * ROW_SECONDS / 60), fill=(200, 200, 200))
    canvas.save(png_path)
    return png_path


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("meta")
    ap.add_argument("out", nargs="?")
    ap.add_argument("--span", nargs=2, type=float, default=(162.375, 162.575))
    a = ap.parse_args()
    out = a.out or a.meta[: -len(".sigmf-meta")] + "_waterfall.png"
    print(render(a.meta, out, span=tuple(a.span)))
    sys.exit(0)
