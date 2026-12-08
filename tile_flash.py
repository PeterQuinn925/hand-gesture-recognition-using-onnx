#!/usr/bin/env python3
"""Runs on each TILE Pi (stdlib only). When the sender announces a snapshot
("SNAP" on multicast 239.0.1.24:1236) it briefly freezes the video, flashes the
screen white/black like a camera shutter, then restores the picture and resumes."""
import argparse, os, signal, socket, struct, subprocess, time

p = argparse.ArgumentParser()
p.add_argument("--group", default="239.0.1.24", help="multicast group, or 'none' for plain unicast (testing)")
p.add_argument("--port", type=int, default=1236)
p.add_argument("--fb", default="/dev/fb0")
p.add_argument("--fb_bytes", type=int, default=0, help="override framebuffer size in bytes")
p.add_argument("--proc", default="ffmpeg", help="process to pause while flashing")
p.add_argument("--flash", default="W0.18,B0.12,W0.18",
               help="sequence: W=white B=black, followed by seconds")
args = p.parse_args()


def fb_size():
    if args.fb_bytes:
        return args.fb_bytes
    base = "/sys/class/graphics/" + os.path.basename(args.fb)
    stride = int(open(base + "/stride").read())
    height = int(open(base + "/virtual_size").read().split(",")[1])
    return stride * height


def pause(sig):
    subprocess.run(["pkill", "-" + sig, "-x", args.proc], check=False)


def flash():
    size = fb_size()
    steps = [(s[0].upper(), float(s[1:])) for s in args.flash.split(",")]
    pause("STOP")
    try:
        with open(args.fb, "r+b", buffering=0) as fb:
            saved = fb.read(size)
            for colour, secs in steps:
                fb.seek(0)
                fb.write((b"\xff" if colour == "W" else b"\x00") * size)
                time.sleep(secs)
            fb.seek(0)
            fb.write(saved)
    finally:
        pause("CONT")


sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("", args.port))
if args.group.lower() != "none":
    mreq = struct.pack("4sl", socket.inet_aton(args.group), socket.INADDR_ANY)
    # Retry: at boot the network may not be up yet.
    while True:
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            break
        except OSError as e:
            print("waiting for network:", e, flush=True)
            time.sleep(3)
print("tile_flash listening", flush=True)

last = 0.0
while True:
    data, _ = sock.recvfrom(64)
    if data.strip() == b"SNAP" and time.time() - last > 1.0:
        try:
            flash()
        except Exception as e:        # never die because of a cosmetic effect
            print("flash failed:", e, flush=True)
            pause("CONT")
        last = time.time()
