#!/bin/sh
set -eu

if ! command -v hailortcli >/dev/null; then
    echo "Install hailo-all on the Pi to provide hailortcli." >&2
    exit 1
fi
# Print only architecture and firmware information when sharing diagnostics.
identity=$(hailortcli fw-control identify)
printf '%s\n' "$identity" | grep -E 'Firmware Version:|Device Architecture:'
if ! printf '%s\n' "$identity" | grep -Eq 'Device Architecture:[[:space:]]*HAILO8[[:space:]]*$'; then
    echo "This project needs the Hailo-8 version of the model." >&2
    exit 1
fi
model=/usr/share/hailo-models/yolov8s_h8.hef
if ! test -r "$model"; then
    echo "Missing $model. Install hailo-models." >&2
    exit 1
fi
/usr/bin/python3 -c 'from hailo_platform import HEF; from picamera2.devices import Hailo; import sys; print("Model input:", HEF(sys.argv[1]).get_input_vstream_infos()[0].shape)' "$model"
