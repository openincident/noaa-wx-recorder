# noaa-wx-recorder

Weekly recording of the NOAA Weather Radio channels for Phoenix, Tucson and
Yuma, taken through OpenWebRX+ on a Linux SDR host, every Wednesday
10:55–11:10 Phoenix time.

Each session stores:

| File | What it is |
|---|---|
| `noaa-wx_<date>_<time>.sigmf-data` | Raw IQ, `cu8`, 1.024 MS/s centred on 162.300 MHz (covers 161.79–162.81 MHz). Lossless copy of the dongle's 8-bit samples, about 1.8 GB per 15 min. |
| `noaa-wx_<date>_<time>.sigmf-meta` | SigMF metadata: rate, centre, start time (UTC), gain, channel list, and any events (profile taken back, stream gaps). |
| `..._<channel>.wav` | OpenWebRX's NFM demodulation of each channel, 12 kHz mono. |
| `..._waterfall.png` | Waterfall of 162.375–162.575 MHz computed **from the IQ file**, 0.5 s per row. |

Any SigMF-aware tool (inspectrum, GNU Radio, SDR++ / SDRangel file source,
`sigmf` Python package) can replay the IQ and re-demodulate any channel.

## Channels

| Name | MHz | Notes |
|---|---|---|
| `phoenix-KEC94-yuma-WXL87` | 162.550 | Phoenix and Yuma share this frequency; from Phoenix you hear KEC94. |
| `tucson-WXL30` | 162.400 | |
| `tucson-KXI24` | 162.475 | |

Sources: weather.gov/psr/nwr, weather.gov/twc/wxradio (checked 2026-12-09).

## How it works

1. A systemd timer starts the recorder at 10:54:30 on Wednesdays.
2. The recorder opens one OpenWebRX websocket per channel and selects the
   `rtlsdr|noaa-wx` profile. While it runs, it owns the RTL: background
   services pause and any web user on that SDR sees the NOAA profile. If
   anyone moves the SDR off the profile, the recorder takes it back and logs
   an event.
3. It reads IQ from `rtl_connector`'s local data port (the same stream
   OpenWebRX reads) and writes `cu8`, checking every sample round-trips.
4. At 11:10 it writes the metadata and waterfall, then moves the session from
   `/var/lib/noaa-wx/spool` to `/mnt/sdr-recordings/noaa-wx` (NFS). If NFS is
   down, the session stays in the spool and goes on the next run.
5. Sessions older than `NOAA_WX_KEEP_WEEKS` (default 26, about 48 GB) are
   deleted from the archive.

## Host setup

- An RTL-SDR the OpenWebRX `rtlsdr` device opens by serial (`--device`, default `UHF`).
  On a VM, pass the dongle through by its physical USB port.
- OpenWebRX: `noaa-wx` profile on the `rtlsdr` device (162.300 MHz,
  1.024 MS/s, rf_gain 33.8 dB). The centre is offset so the dongle's DC spike
  stays off the weather channels. User `openwebrx` added to group `kismet`
  (DragonOS's udev rule gives RTL dongles to that group; elsewhere it may be
  `plugdev`).
- Archive storage mounted at `/mnt/sdr-recordings`. For NFS, an fstab line like
  `<nfs-server>:/export/sdr-recordings /mnt/sdr-recordings nfs defaults,_netdev,soft,nofail,x-systemd.automount 0 0`
  keeps boot working when the server is down.
- The recorder's user must be able to write the archive (on NFSv3 `sec=sys`,
  match the UID that owns the export directory).
- Packages: `python3-websocket` (numpy and Pillow were already present).

Install or update:

```sh
sudo RECORDER_USER=<user> deploy/install.sh   # from a checkout on the SDR host
```

Settings live in `/etc/default/noaa-wx-recorder`. Manual test run:

```sh
sudo -u <user> python3 /opt/noaa-wx-recorder/noaa_wx_record.py --duration 60 \
    --archive /mnt/sdr-recordings/noaa-wx-test --keep-weeks 0
```

Re-render a waterfall, or a different span:

```sh
python3 waterfall.py SESSION.sigmf-meta out.png --span 162.3 162.6
```

## Known limits

- Gain is fixed at 33.8 dB until an antenna is confirmed; revisit then.
- `core:datetime` is when the IQ socket opened, accurate to about ±0.2 s.
- The audio is OpenWebRX's demodulation; the IQ is the ground truth.
