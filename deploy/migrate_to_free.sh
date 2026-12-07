#!/usr/bin/env bash
# Runs on the TEMPORARY server (paid from Oracle trial credit). Every 5 minutes it tries to get an
# Always Free ARM server (VM.Standard.A1.Flex). When one launches it moves Afia there
# (database copied with pg_dump, verified), starts the collectors on it, notifies by ntfy, and
# then terminates this temporary server so no credit is used after that.
# Auth: OCI instance principal (dynamic group "afia-migrator"); no API key is stored here.
# Safe to restart at any time: progress is kept in /var/lib/afia-mig/state.
set -uo pipefail
APP=/opt/afia-ingest
STATE_DIR=/var/lib/afia-mig; mkdir -p "$STATE_DIR"
cd "$APP"; set -a; . ./.env; set +a
export OCI_CLI_AUTH=instance_principal
OCI="oci --no-retry"
KEY=/root/.ssh/afia_mig
[ -f "$KEY" ] || ssh-keygen -q -t rsa -b 4096 -N '' -f "$KEY"
SSHO=(-i "$KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 -o ServerAliveInterval=30)

log(){ echo "$(date -u +%FT%TZ) $*"; }
note(){ log "NOTIFY: $1"; curl -s -m 20 -H "Title: Afia server" -d "$1" "https://ntfy.sh/$NTFY_TOPIC" >/dev/null || true; }
state(){ cat "$STATE_DIR/state" 2>/dev/null || echo searching; }
setstate(){ echo "$1" > "$STATE_DIR/state"; }

MD=http://169.254.169.254/opc/v2; H="Authorization: Bearer Oracle"
SELF=$(curl -s -H "$H" $MD/instance/id)
T=$(curl -s -H "$H" $MD/instance/compartmentId)
SUB=$($OCI compute instance list-vnics --instance-id "$SELF" --query 'data[0]."subnet-id"' --raw-output)
IMG=$($OCI compute image list -c "$T" --operating-system "Canonical Ubuntu" --operating-system-version "24.04" \
      --shape VM.Standard.A1.Flex --sort-by TIMECREATED --sort-order DESC --query 'data[0].id' --raw-output)
ADS=$($OCI iam availability-domain list -c "$T" --query 'data[].name' --raw-output | tr -d '[]",')

find_a1(){ $OCI compute instance list -c "$T" \
  --query 'data[?shape==`VM.Standard.A1.Flex` && "lifecycle-state"!=`TERMINATED` && "lifecycle-state"!=`TERMINATING`] | [0].id' \
  --raw-output 2>/dev/null | grep ocid1 || true; }

# ---------- 1. get a free ARM server ----------
NEW=$(cat "$STATE_DIR/new_id" 2>/dev/null || find_a1)
n=0
while [ -z "$NEW" ]; do
  n=$((n+1))
  for SIZE in '{"ocpus":2,"memoryInGBs":12}' '{"ocpus":1,"memoryInGBs":6}'; do
    for AD in $ADS; do
      OUT=$($OCI compute instance launch -c "$T" --availability-domain "$AD" --shape VM.Standard.A1.Flex \
        --shape-config "$SIZE" --image-id "$IMG" --subnet-id "$SUB" --assign-public-ip true \
        --display-name afia-ingest --boot-volume-size-in-gbs 200 \
        --ssh-authorized-keys-file "$KEY.pub" 2>&1)
      ID=$(echo "$OUT" | grep -o '"id": "ocid1.instance[^"]*"' | head -1 | cut -d'"' -f4)
      if [ -n "$ID" ]; then NEW=$ID; log "LAUNCHED $ID in $AD $SIZE"; break 2; fi
      log "try $n $AD $SIZE: $(echo "$OUT" | grep -o '"message": "[^"]*"' | head -1)"
      sleep 20
    done
  done
  [ -z "$NEW" ] && sleep 300
done
echo "$NEW" > "$STATE_DIR/new_id"
[ "$(state)" = searching ] && note "Free ARM server obtained. Moving Afia to it now." && setstate moving

$OCI compute instance get --instance-id "$NEW" --wait-for-state RUNNING --max-wait-seconds 1800 >/dev/null 2>&1
IP=$($OCI compute instance list-vnics --instance-id "$NEW" --query 'data[0]."public-ip"' --raw-output)
MEM=$($OCI compute instance get --instance-id "$NEW" --query 'data."shape-config"."memory-in-gbs"' --raw-output)
log "new server $IP (${MEM} GB)"
for i in $(seq 1 60); do ssh "${SSHO[@]}" ubuntu@"$IP" true 2>/dev/null && break; sleep 10; done
R(){ ssh "${SSHO[@]}" ubuntu@"$IP" "$@"; }

# ---------- 2. install on the new server (database only) ----------
if [ "$(state)" = moving ]; then
  if [ "${MEM%.*}" -lt 10 ]; then   # 1 OCPU / 6 GB fallback size
    cp .env .env.new
    for kv in PG_SHARED_BUFFERS=1GB PG_CACHE_SIZE=3GB PG_SHM=1200mb PG_MEM_LIMIT=3500m; do
      grep -v "^${kv%%=*}=" .env.new > .env.tmp; mv .env.tmp .env.new; echo "$kv" >> .env.new
    done
    sed -i 's/^WORKER_CONCURRENCY=.*/WORKER_CONCURRENCY=3/' .env.new
  else
    cp .env .env.new
  fi
  tar czf /tmp/afia-app.tgz --exclude=.env --exclude=.env.new -C /opt afia-ingest
  scp "${SSHO[@]}" /tmp/afia-app.tgz ubuntu@"$IP":/tmp/ && scp "${SSHO[@]}" .env.new ubuntu@"$IP":/tmp/afia.env || exit 1
  R "set -e; sudo mkdir -p /opt; sudo tar xzf /tmp/afia-app.tgz -C /opt; sudo mv /tmp/afia.env /opt/afia-ingest/.env;
     sudo chmod 600 /opt/afia-ingest/.env;
     command -v docker >/dev/null || (curl -fsSL https://get.docker.com | sudo sh); sudo systemctl enable --now docker;
     cd /opt/afia-ingest && sudo docker compose up -d --build db &&
     for i in \$(seq 1 60); do sudo docker compose exec -T db pg_isready -U afia && break; sleep 3; done" || exit 1
  setstate copying
fi

# ---------- 3. copy the database (collectors paused for the copy) ----------
if [ "$(state)" = copying ]; then
  docker compose stop worker
  R "cd /opt/afia-ingest && sudo docker compose exec -T db psql -U afia -d afia -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;'" >/dev/null
  if docker compose exec -T db pg_dump -U afia -Fc --no-acl --no-owner afia \
     | R "cd /opt/afia-ingest && sudo docker compose exec -T db pg_restore -U afia -d afia --no-acl --no-owner --exit-on-error"; then
    Q="SELECT (SELECT count(*) FROM products)::text||'/'||(SELECT count(*) FROM source_observations)::text"
    A=$(docker compose exec -T db psql -U afia -d afia -tAc "$Q")
    B=$(R "cd /opt/afia-ingest && sudo docker compose exec -T db psql -U afia -d afia -tAc \"$Q\"")
    log "verify old=$A new=$B"
    if [ -n "$A" ] && [ "$A" = "$B" ]; then setstate starting
    else docker compose start worker; note "Move to free server FAILED at verify ($A vs $B). Old server still running."; exit 1; fi
  else
    docker compose start worker; note "Move to free server FAILED during copy. Old server still running; will retry."; exit 1
  fi
fi

# ---------- 4. start collectors on the new server ----------
if [ "$(state)" = starting ]; then
  R "set -e; cd /opt/afia-ingest; set -a; . ./.env; set +a;
     sudo docker compose up -d --build;
     sudo docker compose exec -T db psql -U afia -d afia -v ro=\"\$SCANNER_RO_PASSWORD\" -f - < deploy/readonly.sql >/dev/null;
     sudo mkdir -p /var/backups/afia;
     echo '30 2 * * * root /opt/afia-ingest/deploy/backup.sh >> /var/log/afia-backup.log 2>&1' | sudo tee /etc/cron.d/afia-backup >/dev/null;
     sleep 60; sudo docker compose ps --status running --services" | grep -q worker || { note "New server installed but worker not running yet; old server kept."; exit 1; }
  setstate done
  note "Afia moved to the FREE server ($IP). Collection running there. Deleting the temporary server now."
fi

# ---------- 5. remove this temporary server (stops all credit use) ----------
if [ "$(state)" = done ]; then
  systemctl disable afia-migrate >/dev/null 2>&1 || true
  $OCI compute instance terminate --instance-id "$SELF" --preserve-boot-volume false --force
fi
