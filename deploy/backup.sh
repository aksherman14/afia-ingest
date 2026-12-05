#!/usr/bin/env bash
# Daily: irreplaceable tables only (small) -> local + off-server (Oracle Object Storage pre-authenticated URL).
# Weekly (Sunday): full dump kept locally, last 2.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
D=/var/backups/afia; mkdir -p "$D"
DAY=$(date +%F)
TABLES="reviewer_decisions certifications certification_links certifier_status_notices brand_statements label_submissions review_queue madhab_rulesets madhab_rules restaurant_chains sources"
ARGS=""; for t in $TABLES; do ARGS="$ARGS -t $t"; done
docker compose exec -T db pg_dump -U afia -Fc $ARGS afia > "$D/afia-core-$DAY.dump"
find "$D" -name 'afia-core-*.dump' -mtime +30 -delete
if [ -n "${BACKUP_PAR_URL:-}" ]; then
  curl -fsS -T "$D/afia-core-$DAY.dump" "${BACKUP_PAR_URL%/}/afia-core-$DAY.dump" || echo "off-server upload failed" >&2
fi
if [ "$(date +%u)" = "7" ]; then
  docker compose exec -T db pg_dump -U afia -Fc afia > "$D/afia-full-$DAY.dump"
  ls -1t "$D"/afia-full-*.dump | tail -n +3 | xargs -r rm -f
fi
