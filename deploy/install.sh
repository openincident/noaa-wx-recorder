#!/bin/sh
# Install or update the recorder. Idempotent. Run as root from the repo root:
#   sudo RECORDER_USER=<user> deploy/install.sh
set -eu
: "${RECORDER_USER:?set RECORDER_USER to the account the recorder runs as}"
id "$RECORDER_USER" >/dev/null
install -d /opt/noaa-wx-recorder
install -m 0755 noaa_wx_record.py waterfall.py /opt/noaa-wx-recorder/
sed "s/@RECORDER_USER@/$RECORDER_USER/g" deploy/noaa-wx-record.service > /etc/systemd/system/noaa-wx-record.service
chmod 0644 /etc/systemd/system/noaa-wx-record.service
install -m 0644 deploy/noaa-wx-record.timer /etc/systemd/system/
[ -f /etc/default/noaa-wx-recorder ] || install -m 0644 deploy/noaa-wx-recorder.default /etc/default/noaa-wx-recorder
systemctl daemon-reload
systemctl enable --now noaa-wx-record.timer
systemctl list-timers noaa-wx-record.timer --no-pager
