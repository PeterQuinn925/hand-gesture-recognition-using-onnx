#!/usr/bin/env bash
# Prints each new snapshot, then deletes it ONLY if printing succeeded.
# Run from anywhere; works relative to the repo root.
cd "$(dirname "$0")/.."
PRINTER="${PRINTER:-usb:0x1d81:0x5721}"
DIR="snapshots"
FAILED="snapshots_failed"
MIN_AGE=4        # seconds since last modification (avoid half-written files)
MAX_TRIES=3
declare -A tries
mkdir -p "$DIR" "$FAILED"

while true; do
  # oldest first
  mapfile -t files < <(find "$DIR" -maxdepth 1 -name 'snapshot_*.png' -type f -printf '%T@ %p\n' | sort -n | cut -d' ' -f2-)
  for f in "${files[@]}"; do
    age=$(( $(date +%s) - $(stat -c %Y "$f") ))
    [ "$age" -ge "$MIN_AGE" ] || continue
    echo "printing $f"
    if .venv/bin/python print_jpg.py "$f" --printer "$PRINTER"; then
      rm -f -- "$f"
      unset 'tries[$f]'
      echo "printed + removed $f"
    else
      tries[$f]=$(( ${tries[$f]:-0} + 1 ))
      echo "print FAILED ($f), attempt ${tries[$f]}/$MAX_TRIES"
      if [ "${tries[$f]}" -ge "$MAX_TRIES" ]; then
        mv -- "$f" "$FAILED"/ && echo "moved $f to $FAILED/"
        unset 'tries[$f]'
      fi
      sleep 20      # printer may be off / out of paper; don't hammer it
    fi
  done
  sleep 2
done
