#!/usr/bin/env python3
"""Weekly NOAA Weather Radio recorder, driven through OpenWebRX+.

What it does, in order:

1. Opens one OpenWebRX websocket connection per audio channel. Each one
   selects the recorder profile (default ``rtlsdr|noaa-wx``), which tunes the
   RTL-SDR to the NOAA block and holds it there for the whole session. While
   these connections are open, OpenWebRX's background services on that SDR
   pause and any other web user on that SDR sees this profile. That is
   intended: the recorder owns the dongle for the session.
2. Connects to the RTL's ``rtl_connector`` IQ data port (the same local TCP
   stream OpenWebRX itself reads) and stores the raw IQ for the whole profile
   bandwidth. The connector delivers float32 pairs scaled from the dongle's
   8-bit samples as (u8 - 127.5) / 127.5, so writing them back as ``cu8`` is
   lossless. The script checks that on every block and counts any sample that
   does not round-trip.
3. Writes a demodulated NFM audio track per channel (OpenWebRX's own
   demodulator, IMA-ADPCM decoded here) as 12 kHz mono WAV.
4. Writes a SigMF ``.sigmf-meta`` next to the IQ so any SDR tool can replay
   it, then renders a waterfall PNG computed FROM the recorded IQ.
5. Moves the session from the local spool to the archive directory (NFS),
   and prunes archive sessions older than ``--keep-weeks``.

Receive-only: it never sends transmit or chat commands to OpenWebRX.
"""
import argparse
import datetime as dt
import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import wave

import numpy as np
import websocket

log = logging.getLogger("noaa-wx")

# ---------------------------------------------------------------------------
# IMA ADPCM, matching htdocs/lib/AudioEngine.js (ImaAdpcmCodec.decodeWithSync)
# ---------------------------------------------------------------------------
IMA_INDEX = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]
IMA_STEP = [
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442,
    11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794,
    32767,
]


class AdpcmSyncDecoder:
    """Stateful decoder for OpenWebRX's audio stream: 'SYNC' + int16 stepIndex
    + int16 predictor, then 1001 data bytes, repeating. State carries across
    websocket messages exactly as the browser's single codec instance does."""

    def __init__(self):
        self.step_index = 0
        self.predictor = 0
        self.step = 0
        self.phase = 0
        self.synchronized = 0
        self.sync_buf = bytearray()
        self.sync_counter = 0

    def _nibble(self, n):
        self.step_index = min(max(self.step_index + IMA_INDEX[n], 0), 88)
        diff = self.step >> 3
        if n & 1:
            diff += self.step >> 2
        if n & 2:
            diff += self.step >> 1
        if n & 4:
            diff += self.step
        if n & 8:
            diff = -diff
        self.predictor = min(max(self.predictor + diff, -32768), 32767)
        self.step = IMA_STEP[self.step_index]
        return self.predictor

    def decode(self, data: bytes) -> bytes:
        out = []
        for b in data:
            if self.phase == 0:
                if b != b"SYNC"[self.synchronized]:
                    self.synchronized = 0
                else:
                    self.synchronized += 1
                if self.synchronized == 4:
                    self.sync_buf = bytearray()
                    self.phase = 1
            elif self.phase == 1:
                self.sync_buf.append(b)
                if len(self.sync_buf) == 4:
                    self.step_index, self.predictor = struct.unpack("<hh", self.sync_buf)
                    self.sync_counter = 1000
                    self.phase = 2
            else:
                out.append(self._nibble(b & 0x0F))
                out.append(self._nibble(b >> 4))
                if self.sync_counter == 0:
                    self.synchronized = 0
                    self.phase = 0
                self.sync_counter -= 1
        return np.asarray(out, dtype="<i2").tobytes()


# ---------------------------------------------------------------------------
# OpenWebRX websocket client (one per audio channel)
# ---------------------------------------------------------------------------
class OwrxChannel(threading.Thread):
    def __init__(self, url, profile, center_hz, name, freq_hz, wav_path, events):
        super().__init__(daemon=True, name="owrx-" + name)
        self.url, self.profile, self.center_hz = url, profile, center_hz
        self.name, self.freq_hz, self.wav_path = name, freq_hz, wav_path
        self.events = events  # shared list of (utc iso, channel, text)
        self.recording = threading.Event()
        self.stop_flag = threading.Event()
        self.tuned = threading.Event()
        self.compression = "adpcm"
        self.codec = AdpcmSyncDecoder()
        self.audio_rate = 12000
        self.samples = 0
        self.ws = None

    def _event(self, text):
        self.events.append((dt.datetime.now(dt.timezone.utc).isoformat(), self.name, text))
        log.info("[%s] %s", self.name, text)

    def _send(self, obj):
        self.ws.send(json.dumps(obj))

    def _select_and_tune(self):
        self._send({"type": "selectprofile", "params": {"profile": self.profile}})

    def _start_demod(self):
        self._send({"type": "dspcontrol", "params": {
            "offset_freq": int(self.freq_hz - self.center_hz), "mod": "nfm",
            "low_cut": -5000, "high_cut": 5000, "squelch_level": -150}})
        self._send({"type": "dspcontrol", "action": "start"})

    def run(self):
        try:
            self.ws = websocket.create_connection(self.url, timeout=2)
        except Exception as e:  # noqa: BLE001
            self._event("connect failed: %s" % e)
            return
        self.ws.send("SERVER DE CLIENT client=openwebrx.js type=receiver")
        self._send({"type": "connectionproperties",
                    "params": {"output_rate": self.audio_rate, "hd_output_rate": 48000}})
        self._select_and_tune()
        wav = None
        try:
            while not self.stop_flag.is_set():
                try:
                    m = self.ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                except Exception as e:  # noqa: BLE001
                    self._event("websocket closed: %s" % e)
                    break
                if isinstance(m, bytes):
                    if m[:1] == b"\x02" and self.recording.is_set():
                        if wav is None:
                            wav = wave.open(self.wav_path, "wb")
                            wav.setnchannels(1)
                            wav.setsampwidth(2)
                            wav.setframerate(self.audio_rate)
                        pcm = self.codec.decode(m[1:]) if self.compression == "adpcm" else m[1:]
                        wav.writeframes(pcm)
                        self.samples += len(pcm) // 2
                    continue
                if not m.startswith("{"):
                    continue
                try:
                    j = json.loads(m)
                except ValueError:
                    continue
                t = j.get("type")
                if t == "config":
                    v = j.get("value", {})
                    if "audio_compression" in v:
                        self.compression = v["audio_compression"]
                    cf = v.get("center_freq")
                    if cf is not None:
                        if int(cf) == int(self.center_hz):
                            if not self.tuned.is_set():
                                self._start_demod()
                                self.tuned.set()
                                self._event("tuned (center %d Hz)" % cf)
                        elif self.tuned.is_set():
                            # Someone moved the SDR off our profile: take it back.
                            # (Before we are first tuned, a foreign center_freq is
                            # just the default SDR the connection opened on.)
                            self.tuned.clear()
                            self._event("SDR moved to %s Hz; re-selecting profile" % cf)
                            self._select_and_tune()
                elif t in ("sdr_error", "demodulator_error", "backoff"):
                    self._event("%s: %s" % (t, j.get("value")))
        finally:
            if wav is not None:
                wav.close()
            try:
                self.ws.close()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# IQ capture from rtl_connector's data port
# ---------------------------------------------------------------------------
def find_connector(device):
    out = subprocess.run(["pgrep", "-a", "rtl_connector"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if device and not re.search(r"-d %s(\s|$)" % re.escape(device), line):
            continue
        m = re.search(r"-p (\d+)", line)
        if m:
            return int(m.group(1)), line
    return None, out.strip()


def capture_iq(port, path, end_ts, events, stats):
    """Read float32 IQ from the connector until end_ts, write cu8. Reconnects
    on a dropped socket and records the gap as an event."""
    with open(path, "wb") as f:
        while time.time() < end_ts:
            try:
                s = socket.create_connection(("127.0.0.1", port), timeout=2)
            except OSError as e:
                events.append((dt.datetime.now(dt.timezone.utc).isoformat(), "iq", "connect failed: %s" % e))
                time.sleep(1)
                continue
            if stats["first_sample_utc"] is None:
                stats["first_sample_utc"] = dt.datetime.now(dt.timezone.utc)
            rest = b""
            try:
                while time.time() < end_ts:
                    chunk = s.recv(1 << 20)
                    if not chunk:
                        raise OSError("connector closed the stream")
                    buf = rest + chunk
                    n = len(buf) // 8 * 8  # whole I/Q float32 pairs only
                    rest = buf[n:]
                    if not n:
                        continue
                    x = np.frombuffer(buf[:n], dtype="<f4")
                    q = x * 127.5 + 127.5
                    u = np.clip(np.rint(q), 0, 255)
                    stats["inexact"] += int(np.count_nonzero(np.abs(q - u) > 0.01))
                    f.write(u.astype(np.uint8).tobytes())
                    stats["samples"] += n // 8
            except OSError as e:
                events.append((dt.datetime.now(dt.timezone.utc).isoformat(), "iq",
                               "stream interrupted after %d samples: %s" % (stats["samples"], e)))
                stats["gaps"] += 1
            finally:
                s.close()


# ---------------------------------------------------------------------------
def parse_channels(spec):
    chans = []
    for item in spec.split(","):
        name, mhz = item.split("=")
        chans.append((name.strip(), int(round(float(mhz) * 1e6))))
    return chans


def at_today(hhmm, now):
    h, m = map(int, hhmm.split(":"))
    return now.replace(hour=h, minute=m, second=0, microsecond=0)


def prune(archive, keep_weeks):
    if keep_weeks <= 0 or not os.path.isdir(archive):
        return
    cutoff = dt.date.today() - dt.timedelta(weeks=keep_weeks)
    for d in sorted(os.listdir(archive)):
        m = re.match(r"(\d{4}-\d{2}-\d{2})_", d)
        if m and dt.date.fromisoformat(m.group(1)) < cutoff:
            log.info("pruning %s", d)
            shutil.rmtree(os.path.join(archive, d), ignore_errors=True)


def flush_spool(spool, archive):
    """Move every finished session in the spool to the archive. A session the
    archive could not take last time (NFS down) goes now."""
    if not os.path.isdir(spool):
        return
    for d in sorted(os.listdir(spool)):
        src = os.path.join(spool, d)
        if not os.path.exists(os.path.join(src, "DONE")):
            continue
        try:
            os.makedirs(archive, exist_ok=True)
            dst = os.path.join(archive, d)
            tmp = dst + ".partial"
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(src, tmp)
            os.rename(tmp, dst)
            shutil.rmtree(src)
            log.info("archived %s -> %s", d, dst)
        except OSError as e:
            log.error("archive copy of %s failed, kept in spool: %s", d, e)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--url", default="ws://127.0.0.1:8073/ws/")
    ap.add_argument("--profile", default="rtlsdr|noaa-wx")
    ap.add_argument("--device", default="UHF", help="rtl_connector -d value of the RTL")
    ap.add_argument("--center", type=float, default=162.300, help="profile center, MHz")
    ap.add_argument("--rate", type=int, default=1024000, help="profile sample rate")
    ap.add_argument("--gain", default="33.8", help="profile rf_gain, recorded in metadata")
    ap.add_argument("--channels", default="phoenix-KEC94-yuma-WXL87=162.550,"
                                          "tucson-WXL30=162.400,tucson-KXI24=162.475")
    ap.add_argument("--start", help="local HH:MM to start recording (default: now)")
    ap.add_argument("--until", help="local HH:MM to stop recording")
    ap.add_argument("--duration", type=int, help="seconds to record (instead of --until)")
    ap.add_argument("--spool", default="/var/lib/noaa-wx/spool")
    ap.add_argument("--archive", default="/mnt/sdr-recordings/noaa-wx")
    ap.add_argument("--keep-weeks", type=int, default=26)
    ap.add_argument("--no-waterfall", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    # Ship anything an earlier run could not archive before taking new data.
    flush_spool(a.spool, a.archive)

    now = dt.datetime.now().astimezone()
    start = at_today(a.start, now) if a.start else now
    if a.until:
        end = at_today(a.until, now)
    elif a.duration:
        end = start + dt.timedelta(seconds=a.duration)
    else:
        ap.error("give --until or --duration")
    if end <= now:
        log.error("end time %s already passed", end)
        return 2

    center_hz = int(round(a.center * 1e6))
    chans = parse_channels(a.channels)
    session = start.strftime("%Y-%m-%d_%H%M")
    out = os.path.join(a.spool, session)
    os.makedirs(out, exist_ok=True)
    base = os.path.join(out, "noaa-wx_%s" % session)
    events = []

    # 1. take the SDR and start a demodulator per channel
    workers = []
    for name, f in chans:
        w = OwrxChannel(a.url, a.profile, center_hz, name, f, "%s_%s.wav" % (base, name), events)
        w.start()
        workers.append(w)
    deadline = time.time() + 20
    for w in workers:
        w.tuned.wait(max(0.0, deadline - time.time()))
    if not all(w.tuned.is_set() for w in workers):
        log.error("not every channel reached the profile; continuing with what tuned")

    port, info = find_connector(a.device)
    if port is None:
        log.error("no rtl_connector for device %r: %s", a.device, info)
        for w in workers:
            w.stop_flag.set()
        return 3
    log.info("connector: %s", info)

    # 2. wait for the start minute, then record
    delay = (start - dt.datetime.now().astimezone()).total_seconds()
    if delay > 0:
        log.info("waiting %.0f s for %s", delay, start.isoformat())
        time.sleep(delay)
    for w in workers:
        w.recording.set()
    stats = {"samples": 0, "inexact": 0, "gaps": 0, "first_sample_utc": None}
    iq_path = base + ".sigmf-data"
    log.info("recording IQ to %s until %s", iq_path, end.isoformat())
    capture_iq(port, iq_path, end.timestamp(), events, stats)
    for w in workers:
        w.recording.clear()
        w.stop_flag.set()
    for w in workers:
        w.join(5)

    # 3. metadata
    t0 = stats["first_sample_utc"] or dt.datetime.now(dt.timezone.utc)
    meta = {
        "global": {
            "core:datatype": "cu8",
            "core:sample_rate": a.rate,
            "core:version": "1.0.0",
            "core:hw": "RTL2832U + R820T (serial %s) via OpenWebRX+ rtl_connector on %s" % (a.device, socket.gethostname()),
            "core:recorder": "noaa-wx-recorder",
            "core:description": "NOAA Weather Radio block, weekly Wednesday session",
            "noaa_wx:rf_gain_db": a.gain,
            "noaa_wx:openwebrx_profile": a.profile,
            "noaa_wx:samples_not_exact_u8": stats["inexact"],
            "noaa_wx:stream_gaps": stats["gaps"],
            "noaa_wx:start_time_note": "core:datetime is when the IQ socket was opened, +/- ~0.2 s",
            "noaa_wx:channels": [{"name": n, "frequency_hz": f, "audio": os.path.basename(
                "%s_%s.wav" % (base, n)), "audio_samples_12k": w.samples}
                for (n, f), w in zip(chans, workers)],
            "noaa_wx:events": [{"utc": u, "source": s, "text": t} for (u, s, t) in events],
        },
        "captures": [{"core:sample_start": 0, "core:frequency": center_hz,
                      "core:datetime": t0.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}],
        "annotations": [],
    }
    with open(base + ".sigmf-meta", "w") as f:
        json.dump(meta, f, indent=2)
    log.info("IQ samples %d (%.1f s), not-exact %d, gaps %d",
             stats["samples"], stats["samples"] / a.rate, stats["inexact"], stats["gaps"])

    # 4. waterfall from the recorded IQ
    if not a.no_waterfall and stats["samples"]:
        from waterfall import render  # local module
        try:
            render(base + ".sigmf-meta", base + "_waterfall.png", chans)
        except Exception as e:  # noqa: BLE001
            log.error("waterfall render failed: %s", e)

    open(os.path.join(out, "DONE"), "w").close()

    # 5. archive + prune
    flush_spool(a.spool, a.archive)
    prune(a.archive, a.keep_weeks)
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main())
