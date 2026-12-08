#!/bin/bash

# CRT1
#ffmpeg -i udp://239.0.1.23:1234 -vf "crop=640:360:0:0,format=rgb565le" -f fbdev /dev/fb0

# CRT2
#ffmpeg -i udp://239.0.1.23:1234 -vf "crop=640:360:640:0,format=rgb565le" -f fbdev /dev/fb0

# CRT3
ffmpeg -i udp://239.0.1.23:1234 -vf "crop=640:360:0:360,format=rgb565le" -f fbdev /dev/fb0

# CRT4
#ffmpeg -i udp://239.0.1.23:1234 -vf "crop=640:360:640:360,format=rgb565le" -f fbdev /dev/fb0
