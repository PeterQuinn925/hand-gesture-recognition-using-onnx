#!/bin/bash
# Tile receiver. Uncomment ONE quadrant (CROP). The tile is scaled to fill
# the whole framebuffer, so there is no black band on the right/bottom.

sudo sysctl -q -w net.core.rmem_max=26214400

IN='udp://239.0.1.23:1234?fifo_size=2000&overrun_nonfatal=1&buffer_size=524288'
OPTS='-loglevel warning -nostats -fflags nobuffer -flags low_delay -probesize 32768 -analyzeduration 0 -c:v h264_v4l2m2m'

# Framebuffer size, read from the system (override with: FBW=720 FBH=480 ./vid_ffmpeg.sh)
if [ -z "$FBW" ] || [ -z "$FBH" ]; then
  IFS=, read FBW FBH < /sys/class/graphics/fb0/virtual_size
fi

# --- Layout A (default): whole 16:9 picture across the wall; each tile is a
#     640x360 quadrant stretched to fill its screen (picture looks slightly squeezed).
# CRT1
#CROP="crop=640:360:0:0"
# CRT2
#CROP="crop=640:360:640:0"
# CRT3
CROP="crop=640:360:0:360"
# CRT4
#CROP="crop=640:360:640:360"

# --- Layout B: correct proportions on 4:3 screens. Uses the centre 960x720 of the
#     picture (loses 160 px at each side), each tile 480x360. Replace the CROP above with:
# CRT1: CROP="crop=480:360:160:0"      CRT2: CROP="crop=480:360:640:0"
# CRT3: CROP="crop=480:360:160:360"    CRT4: CROP="crop=480:360:640:360"

exec ffmpeg $OPTS -i "$IN" \
  -vf "${CROP},scale=${FBW}:${FBH}:flags=fast_bilinear,format=rgb565le" \
  -f fbdev /dev/fb0
