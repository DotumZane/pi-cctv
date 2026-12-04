#!/bin/sh
# Make a small copy of one camera's stream for monitor 2x2 tiles.
# Started by the camera relay (pi-cctv-relay.yml) only while a monitor is
# watching <camera>/tile; G1 is the camera path and MTX_PATH the tile path.
set -u
port="${RTSP_PORT:-8554}"
# 848x480 rather than 960x540: the Pi 4's video encoder is already near its
# limit with the camera's own 1080p30 stream, and a 960x540 copy pushed it
# just past, so the copy fell behind (its delay climbed until the relay
# dropped it). 848x480 is about 20% less work and still 30 fps.
width="${CCTV_TILE_WIDTH:-848}"
height="${CCTV_TILE_HEIGHT:-480}"
bitrate="${CCTV_TILE_BITRATE:-1800000}"
has() { gst-inspect-1.0 "$1" >/dev/null 2>&1; }

source="rtspsrc location=rtsp://127.0.0.1:${port}/${G1} protocols=tcp latency=0 ! rtph264depay ! h264parse"
sink="h264parse config-interval=1 ! rtspclientsink location=rtsp://127.0.0.1:${port}/${MTX_PATH} protocols=tcp"
size="video/x-raw,width=${width},height=${height}"
hw_controls="extra-controls=controls,video_bitrate=${bitrate},repeat_sequence_header=1,h264_i_frame_period=30"

# Prefer the Pi's hardware decoder, scaler and encoder; fall back to software.
if has v4l2h264dec; then decode="v4l2h264dec"; else decode="avdec_h264"; fi
if has v4l2convert; then scale="v4l2convert"; else scale="videoconvert ! videoscale"; fi
if has v4l2h264enc; then
  encode="v4l2h264enc ${hw_controls} ! video/x-h264,level=(string)4"
else
  encode="x264enc tune=zerolatency speed-preset=ultrafast bitrate=$((bitrate / 1000)) key-int-max=30"
fi

if [ "$decode" = v4l2h264dec ] && [ "$scale" = v4l2convert ] && [ "${encode%% *}" = v4l2h264enc ]; then
  # Zero-copy: the hardware blocks hand each frame to the next as a dmabuf,
  # so the CPU never copies a 1080p frame (copying cost most of a core).
  # Some GStreamer builds refuse this negotiation; if this pipeline fails
  # quickly, run the copying pipeline below instead.
  started=$(date +%s)
  stopping=0
  # The relay stops this command by signalling its whole process group, so
  # the pipeline (in the foreground) gets the signal itself; the trap only
  # records it so a deliberate stop is not mistaken for a failure.
  trap 'stopping=1' INT TERM
  # shellcheck disable=SC2086 # the element strings are deliberately split into words
  gst-launch-1.0 -e $source ! v4l2h264dec capture-io-mode=dmabuf ! \
    v4l2convert output-io-mode=dmabuf-import capture-io-mode=dmabuf ! "$size" ! \
    v4l2h264enc output-io-mode=dmabuf-import ${hw_controls} ! "video/x-h264,level=(string)4" ! $sink
  status=$?
  trap - INT TERM
  if [ "$stopping" = 1 ] || [ "$status" = 0 ] || [ $(( $(date +%s) - started )) -ge 15 ]; then
    exit "$status"
  fi
  echo "Zero-copy tile pipeline failed (exit $status); using the copying pipeline" >&2
fi

# shellcheck disable=SC2086 # the element strings are deliberately split into words
exec gst-launch-1.0 -e $source ! $decode ! $scale ! "$size" ! $encode ! $sink
