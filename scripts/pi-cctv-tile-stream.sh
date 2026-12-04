#!/bin/sh
# Make a small copy of one camera's stream for monitor 2x2 tiles.
# Started by the camera relay (pi-cctv-relay.yml) only while a monitor is
# watching <camera>/tile; G1 is the camera path and MTX_PATH the tile path.
set -eu
port="${RTSP_PORT:-8554}"
width="${CCTV_TILE_WIDTH:-960}"
height="${CCTV_TILE_HEIGHT:-540}"
bitrate="${CCTV_TILE_BITRATE:-1800000}"
has() { gst-inspect-1.0 "$1" >/dev/null 2>&1; }

# Prefer the Pi's hardware decoder, scaler and encoder; fall back to software.
if has v4l2h264dec; then decode="v4l2h264dec"; else decode="avdec_h264"; fi
if has v4l2convert; then scale="v4l2convert"; else scale="videoconvert ! videoscale"; fi
if has v4l2h264enc; then
  encode="v4l2h264enc extra-controls=controls,video_bitrate=${bitrate},repeat_sequence_header=1,h264_i_frame_period=30 ! video/x-h264,level=(string)4"
else
  encode="x264enc tune=zerolatency speed-preset=ultrafast bitrate=$((bitrate / 1000)) key-int-max=30"
fi

# shellcheck disable=SC2086 # the element strings are deliberately split into words
exec gst-launch-1.0 -e \
  rtspsrc location="rtsp://127.0.0.1:${port}/${G1}" protocols=tcp latency=0 ! \
  rtph264depay ! h264parse ! $decode ! $scale ! "video/x-raw,width=${width},height=${height}" ! \
  $encode ! h264parse config-interval=1 ! \
  rtspclientsink location="rtsp://127.0.0.1:${port}/${MTX_PATH}" protocols=tcp
