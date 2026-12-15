#!/bin/bash
# Admin helper to sync Front Range places into production PocketBase on lockdev-apps.
# Uses strict host-key verification, a read-only container on colorado-bike-map_private, and
# a temporary PocketBase superuser that is unconditionally deleted on exit.

set -euo pipefail

cd "$(dirname "$0")/.."

REGION="${1:-front_range}"
EXTRA_ARGS=("${@:2}")
APPS_HOST="${LOCKDEV_APPS_HOST:-192.168.1.46}"
APPS_USER="${LOCKDEV_APPS_USER:-appsadmin}"
APPS_HOST_ALIAS="${LOCKDEV_APPS_HOST_ALIAS:-lockdev-apps}"

echo "=== Production PocketBase Place Sync ($APPS_HOST_ALIAS) ==="
echo "Target Region: $REGION"
echo "Host: ${APPS_USER}@${APPS_HOST} (HostKeyAlias=${APPS_HOST_ALIAS})"

read -r -d '' REMOTE_CMD <<'REMOTE' || true
set -euo pipefail
REGION="$1"
shift
TMPDIR=$(mktemp -d)
chmod 755 "$TMPDIR"
PB_SYNC_EMAIL="tmp-places-sync@bike.lockdev.com"
PB_SYNC_CREATED=0

cleanup() {
    if [ "$PB_SYNC_CREATED" = "1" ]; then
        sudo -n docker exec colorado-bike-map-pocketbase-1 \
            /usr/local/bin/pocketbase superuser delete "$PB_SYNC_EMAIL" --dir /pb_data >/dev/null 2>&1 || true
        echo "Cleaned up temporary superuser."
    fi
    rm -rf "$TMPDIR"
}
trap cleanup EXIT

cat > "$TMPDIR/sync_places.py"
chmod 644 "$TMPDIR/sync_places.py"

TEMP_PASS=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
sudo -n docker exec colorado-bike-map-pocketbase-1 \
    /usr/local/bin/pocketbase superuser upsert "$PB_SYNC_EMAIL" "$TEMP_PASS" --dir /pb_data >/dev/null
PB_SYNC_CREATED=1
echo "Created temporary superuser, starting place sync..."

BACKEND_IMG=$(sudo -n docker inspect -f "{{.Config.Image}}" colorado-bike-map-colorado-bike-map-backend-1)
sudo -n docker run --rm --network colorado-bike-map_private \
    -v "$TMPDIR/sync_places.py:/app/tools/sync_places.py:ro" \
    -e POCKETBASE_URL="http://pocketbase:8090" \
    -e POCKETBASE_ADMIN_EMAIL="$PB_SYNC_EMAIL" \
    -e POCKETBASE_ADMIN_PASSWORD="$TEMP_PASS" \
    "$BACKEND_IMG" \
    python3 /app/tools/sync_places.py --region "$REGION" --pb-url http://pocketbase:8090 "$@"
REMOTE

REMOTE_ARGS="$(printf '%q' "$REGION")"
for arg in "${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}"; do
    REMOTE_ARGS+=" $(printf '%q' "$arg")"
done

ssh -o BatchMode=yes \
    -o StrictHostKeyChecking=yes \
    -o HostKeyAlias="$APPS_HOST_ALIAS" \
    "${APPS_USER}@${APPS_HOST}" \
    "bash -euo pipefail -c $(printf '%q' "$REMOTE_CMD") -- $REMOTE_ARGS" \
    < tools/sync_places.py
