#!/usr/bin/env bash
# Move Agora runtime VM disks (/var/lib/agora-runtime/canvases) and upgrade rollback disks
# (/var/lib/agora-runtime/backups) to a larger data mount and bind-mount
# them back at the same path. The runtime manager, its systemd sandbox (ReadWritePaths) and the per-canvas
# units keep using /var/lib/agora-runtime/canvases unchanged; only the backing filesystem moves.
#
#   sudo scripts/relocate-runtime-storage.sh                    # default target: /mnt/nvme-data
#   sudo scripts/relocate-runtime-storage.sh /mnt/sata-data
#   sudo scripts/relocate-runtime-storage.sh --purge-old        # after verifying, delete the old copy
#
# Running VMs are stopped during the copy and restarted afterwards. The old directory is kept as
# canvases.pre-relocate until you re-run with --purge-old (it still occupies the root disk until then).
set -euo pipefail

SRC=/var/lib/agora-runtime/canvases
OLD=/var/lib/agora-runtime/canvases.pre-relocate
UNIT_NAME='var-lib-agora\x2druntime-canvases.mount'
UNIT_FILE="/etc/systemd/system/${UNIT_NAME}"

[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }

if [[ "${1:-}" == "--purge-old" ]]; then
  mountpoint -q "$SRC" || { echo "$SRC is not a bind mount yet; refusing to purge" >&2; exit 1; }
  [[ -d "$OLD" ]] || { echo "nothing to purge"; exit 0; }
  du -sh "$OLD"; rm -rf --one-file-system "$OLD"; echo "removed $OLD"; df -h /; exit 0
fi

DATA="${1:-/mnt/nvme-data}"
DST="$DATA/agora-runtime/canvases"
mountpoint -q "$DATA" || { echo "$DATA is not a mounted filesystem" >&2; exit 1; }
# Upgrade rollback disks (runtime/upgrade-guest writes STATE/backups) go to the same data
# filesystem, so an image upgrade never fills the root disk with a copy of every VM disk.
BSRC=/var/lib/agora-runtime/backups
BDST="$DATA/agora-runtime/backups"
BUNIT_NAME=$(systemd-escape --path --suffix=mount "$BSRC")
relocate_backups() {
  if mountpoint -q "$BSRC"; then echo "$BSRC is already a mount:"; findmnt "$BSRC"; return 0; fi
  install -d -m 0700 -o root -g root "$DATA/agora-runtime" "$BDST" "$BSRC"
  # Move any existing rollback folders before mounting over the directory.
  if [[ -n "$(ls -A "$BSRC")" ]]; then mv -- "$BSRC"/* "$BDST"/; fi
  local data_unit; data_unit=$(systemd-escape --path --suffix=mount "$DATA")
  printf '%s\n' '[Unit]' \
    "Description=Agora runtime upgrade rollback disks on $DATA" \
    "Requires=$data_unit" "After=$data_unit" 'Before=agora-runtime-manager.service' '' \
    '[Mount]' "What=$BDST" "Where=$BSRC" 'Type=none' 'Options=bind' '' \
    '[Install]' 'WantedBy=local-fs.target' > "/etc/systemd/system/$BUNIT_NAME"
  install -d /etc/systemd/system/agora-runtime-manager.service.d
  printf '[Unit]\nRequiresMountsFor=%s\n' "$BSRC" > /etc/systemd/system/agora-runtime-manager.service.d/11-relocated-backups.conf
  systemctl daemon-reload
  systemctl enable --now "$BUNIT_NAME"
  mountpoint -q "$BSRC" || { echo "backups bind mount failed" >&2; return 1; }
  findmnt "$BSRC"
}
if mountpoint -q "$SRC"; then echo "$SRC is already a mount:"; findmnt "$SRC"; relocate_backups; exit 0; fi
[[ -d "$SRC" ]] || { echo "$SRC does not exist" >&2; exit 1; }

need=$(du -sx --block-size=1 "$SRC" | cut -f1)
free=$(df --output=avail -B1 "$DATA" | tail -1)
echo "VM disks: $(numfmt --to=iec "$need") used -> $DST ($(numfmt --to=iec "$free") free)"
(( free > need + 16*1024**3 )) || { echo "not enough space on $DATA" >&2; exit 1; }

mapfile -t running < <(systemctl list-units --state=active --no-legend --plain 'agora-runtime@*.service' | awk '{print $1}')
echo "stopping: agora-runtime-manager ${running[*]:-}"
systemctl stop agora-runtime-manager.service
for u in "${running[@]}"; do systemctl stop "$u"; done
# Any failure before the switch puts the services back on the untouched original directory.
restore() { echo "aborted: restarting services on the original disks" >&2
  systemctl start agora-runtime-manager.service || true
  for u in "${running[@]}"; do systemctl start "$u" || true; done; }
trap restore ERR

install -d -m 0700 -o root -g root "$DATA/agora-runtime" "$DST"
# -S keeps sparse disk images sparse; -aHAX preserves ownership, hard links, ACLs and xattrs.
# Unix sockets (vsock, api.sock) are runtime endpoints recreated when a VM starts, not data: skip them.
RSYNC=(rsync -aHAXS --numeric-ids --no-specials --no-devices)
"${RSYNC[@]}" --delete "$SRC/" "$DST/"
# Verify: a checksum dry run must report no differences for any regular file, link or directory.
diffs=$("${RSYNC[@]}" --dry-run --checksum --delete --itemize-changes "$SRC/" "$DST/" 2>&1 \
        | grep -v '^skipping non-regular file' || true)
if [[ -n "$diffs" ]]; then
  echo "copy verification failed; nothing switched. Differences:" >&2; echo "$diffs" | head -20 >&2; restore; exit 1
fi

trap - ERR
mv "$SRC" "$OLD"
install -d -m 0700 -o root -g root "$SRC"

DATA_UNIT=$(systemd-escape --path --suffix=mount "$DATA")
cat > "$UNIT_FILE" <<EOF
[Unit]
Description=Agora runtime VM disks on $DATA
Requires=$DATA_UNIT
After=$DATA_UNIT
Before=agora-runtime-manager.service

[Mount]
What=$DST
Where=$SRC
Type=none
Options=bind

[Install]
WantedBy=local-fs.target
EOF
# The manager and every canvas VM must never start against an empty (unmounted) directory.
for svc in agora-runtime-manager.service agora-runtime@.service; do
  install -d "/etc/systemd/system/${svc}.d"
  printf '[Unit]\nRequiresMountsFor=%s\n' "$SRC" > "/etc/systemd/system/${svc}.d/10-relocated-storage.conf"
done
systemctl daemon-reload
systemctl enable --now "$UNIT_NAME"
mountpoint -q "$SRC" || { echo "bind mount failed; restore with: rmdir $SRC && mv $OLD $SRC" >&2; exit 1; }

systemctl start agora-runtime-manager.service
for u in "${running[@]}"; do systemctl start "$u"; done
findmnt "$SRC"
relocate_backups
python3 -c "import shutil;print('free for VM disks:', shutil.disk_usage('$SRC').free // 1024**3, 'GiB')"
echo "done. Old copy kept at $OLD — after checking the VMs, run: sudo $0 --purge-old"
