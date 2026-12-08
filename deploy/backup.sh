#!/usr/bin/env bash
# Backups. Only reads the database (pg_dump); collectors keep running.
#   daily  (cron 02:30): irreplaceable tables (reviewer decisions, certificates, rules...) -> local, kept 30 days
#   weekly (Sunday) or `backup.sh full`: whole database -> local, last 2 kept
# Off-server copy: if BACKUP_PAR_URL (Oracle Object Storage write-only pre-authenticated URL) is set, each
# dump is uploaded under a rotating name, so the bucket never grows past 7 daily + 2 full dumps and
# stays inside the 20 GB Always Free storage.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
D=/var/backups/afia; mkdir -p "$D"
DAY=$(date +%F)
upload() {   # $1 local file, $2 remote name
  [ -n "${BACKUP_PAR_URL:-}" ] || return 0
  if curl -fsS --retry 3 -T "$1" "${BACKUP_PAR_URL%/}/$2"; then echo "$(date -u +%FT%TZ) uploaded $2 ($(du -h "$1" | cut -f1))"
  else echo "$(date -u +%FT%TZ) off-server upload FAILED for $2" >&2; fi
}

TABLES="reviewer_decisions certifications certification_links certifier_status_notices brand_statements label_submissions review_queue madhab_rulesets madhab_rules restaurant_chains sources"
ARGS=""; for t in $TABLES; do ARGS="$ARGS -t $t"; done
docker compose exec -T db pg_dump -U afia -Fc $ARGS afia > "$D/afia-core-$DAY.dump"
find "$D" -name 'afia-core-*.dump' -mtime +30 -delete
upload "$D/afia-core-$DAY.dump" "afia-core-day$(date +%u).dump"

if [ "$(date +%u)" = "7" ] || [ "${1:-}" = "full" ]; then
  docker compose exec -T db pg_dump -U afia -Fc afia > "$D/afia-full-$DAY.dump.tmp"
  mv "$D/afia-full-$DAY.dump.tmp" "$D/afia-full-$DAY.dump"
  ls -1t "$D"/afia-full-*.dump | tail -n +3 | xargs -r rm -f
  # alternate between two remote names so a failed upload never destroys the last good full copy
  upload "$D/afia-full-$DAY.dump" "afia-full-$(( $(date +%V) % 2 == 0 ? 0 : 1 )).dump"
  echo "$(date -u +%FT%TZ) full backup $(du -h "$D/afia-full-$DAY.dump" | cut -f1)"
fi
