#!/usr/bin/env bash
# Camera -> multicast (video wall) AND -> localhost (gesture app).
# Tuned for LOW LATENCY: lower frame rate/bitrate so slow receivers keep up,
# --inline repeats SPS/PPS so receivers can (re)join mid-stream, --flush
# pushes every frame out immediately.
MCAST="${MCAST:-239.0.1.23:1234}"
LOCAL="${LOCAL:-127.0.0.1:1235}"
FPS="${FPS:-15}"
BITRATE="${BITRATE:-2000000}"
IFACE_OPT=""
[ -n "${MCAST_IF:-}" ] && IFACE_OPT="&localaddr=${MCAST_IF}"

exec rpicam-vid -t 0 -n --width 1280 --height 720 --framerate "$FPS" \
      --intra "$FPS" --bitrate "$BITRATE" --inline --flush -o - \
 | ffmpeg -loglevel warning -nostats \
      -fflags nobuffer -flags low_delay -probesize 32768 -analyzeduration 0 \
      -i - -map 0:v -c:v copy -flush_packets 1 -f tee \
   "[f=mpegts:onfail=ignore]udp://${MCAST}?pkt_size=1316&ttl=1${IFACE_OPT}|[f=mpegts:onfail=ignore]udp://${LOCAL}?pkt_size=1316"
