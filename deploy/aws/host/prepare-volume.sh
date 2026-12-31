#!/usr/bin/env bash
# Mount the data volume. Run as root. Safe to run twice.
#
#   prepare-volume.sh <data-volume-id> [initialize]
#
# It formats only with `initialize`, which the operator script passes for a
# volume it made from nothing, and only when the device holds no signature.
set -euo pipefail

VOLUME_ID=${1:?usage: prepare-volume.sh <data-volume-id> [initialize]}
INITIALIZE=${2:-}
DATA_DIR=${DATA_DIR:-/data}
FSTAB=${FSTAB:-/etc/fstab}
device=${DEVICE:-/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_${VOLUME_ID/-/}}

die() {
    echo "$*" >&2
    exit 1
}

for _ in $(seq 60); do
    [ -e "$device" ] && break
    sleep 2
done
[ -e "$device" ] || die "data volume $VOLUME_ID is not attached"

# blkid: 0 found a signature, 2 found none. Anything else proves nothing.
status=0
probe=$(blkid -p -o export "$device") || status=$?
case $status in
0)
    # shellcheck disable=SC2015 # die runs when either is missing
    grep -qx 'TYPE=ext4' <<<"$probe" && grep -qx 'LABEL=deerflow-data' <<<"$probe" ||
        die "$VOLUME_ID holds something other than a DeerFlow filesystem; not touching it"
    ;;
2)
    [ "$INITIALIZE" = initialize ] || die "$VOLUME_ID has no filesystem and is not a new blank volume; not formatting it"
    mkfs.ext4 -L deerflow-data "$device"
    ;;
*) die "cannot tell what $VOLUME_ID holds (blkid status $status); not touching it" ;;
esac

uuid=$(blkid -s UUID -o value "$device")
if ! grep -q " $DATA_DIR " "$FSTAB"; then
    echo "UUID=$uuid $DATA_DIR ext4 defaults,nofail 0 2" >>"$FSTAB"
fi
mkdir -p "$DATA_DIR"
mountpoint -q "$DATA_DIR" || mount "$DATA_DIR"
[ "$(findmnt -n -o UUID "$DATA_DIR")" = "$uuid" ] || die "$DATA_DIR is not volume $VOLUME_ID"
