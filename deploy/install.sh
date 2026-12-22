#!/usr/bin/env bash
# One-command install on a fresh Ubuntu 22.04/24.04 server (2 vCPU / 4 GB RAM / 80 GB disk recommended).
#   scp afia-ingest.zip root@SERVER:~ && ssh root@SERVER
#   apt-get install -y unzip && unzip afia-ingest.zip && cd afia-ingest && sudo bash deploy/install.sh
# Optional keys can be passed as env vars or typed when prompted (Enter to skip):
#   FDC_API_KEY, OPENFDA_API_KEY, GOOGLE_BOOKS_API_KEY, ANTHROPIC_API_KEY
set -euo pipefail
cd "$(dirname "$0")/.."

if ! command -v docker >/dev/null; then
  echo "== installing Docker"
  curl -fsSL https://get.docker.com | sh
fi
systemctl enable --now docker   # start on every reboot

if [ ! -f .env ]; then
  echo "== creating .env"
  ask() { local v="${!1:-}"; if [ -z "$v" ] && [ -t 0 ]; then read -r -p "$1 (Enter to skip): " v; fi; echo "$v"; }
  PG=$(openssl rand -hex 24)
  RO=$(openssl rand -hex 24)
  cat > .env <<ENV
POSTGRES_PASSWORD=$PG
SCANNER_RO_PASSWORD=$RO
AFIA_ENV=production
AFIA_CONTACT="Afia Marketplace ingestion (https://afiaon.com)"
WORKER_CONCURRENCY=6
OPENFDA_API_KEY=$(ask OPENFDA_API_KEY)
FDC_API_KEY=$(ask FDC_API_KEY)
GOOGLE_BOOKS_API_KEY=$(ask GOOGLE_BOOKS_API_KEY)
ANTHROPIC_API_KEY=$(ask ANTHROPIC_API_KEY)
AI_DAILY_BUDGET_USD=5
NTFY_TOPIC=afia-report-$(openssl rand -hex 12)
NTFY_EMAIL=$(ask REPORT_EMAIL)
TELEGRAM_BOT_TOKEN=$(ask TELEGRAM_BOT_TOKEN)
TELEGRAM_CHAT_ID=$(ask TELEGRAM_CHAT_ID)
REPORT_EMAIL_TO=$(ask REPORT_EMAIL_TO)
SMTP_HOST=$(ask SMTP_HOST)
SMTP_PORT=587
SMTP_USER=$(ask SMTP_USER)
SMTP_PASSWORD=$(ask SMTP_PASSWORD)
REPORT_TZ=America/New_York
REPORT_HOUR=7
BACKUP_PAR_URL=$(ask BACKUP_PAR_URL)
DB_BUDGET_GB=150
ENV
  chmod 600 .env
fi
sed -i 's/^AFIA_CONTACT=\([^"].*\)$/AFIA_CONTACT="\1"/' .env   # older .env files had it unquoted
set -a; . ./.env; set +a

echo "== starting database and workers"
docker compose up -d --build
for i in $(seq 1 30); do docker compose exec -T db pg_isready -U afia >/dev/null 2>&1 && break; sleep 2; done
docker compose exec -T worker python -m afia_ingest migrate

echo "== read-only login for the scanner"
docker compose exec -T db psql -U afia -d afia -v ro="$SCANNER_RO_PASSWORD" -f - < deploy/readonly.sql

echo "== backups: daily core tables (+ off-server if BACKUP_PAR_URL set), weekly full (keeps 2)"
mkdir -p /var/backups/afia
cat > /etc/cron.d/afia-backup <<CRON
30 2 * * * root $(pwd)/deploy/backup.sh >> /var/log/afia-backup.log 2>&1
CRON

echo "== first scheduling pass"
docker compose exec -T worker python -m afia_ingest schedule
sleep 20
docker compose exec -T worker python -m afia_ingest status | head -60
cat <<MSG

Done. Workers run continuously and restart with the server.
  Daily report:  install the free "ntfy" app (iOS/Android) and subscribe to topic: $NTFY_TOPIC
                 (email copy goes to: ${NTFY_EMAIL:-not set})
  Status:        docker compose exec worker python -m afia_ingest status
  Logs:          docker compose logs -f worker
  More workers:  docker compose up -d --scale worker=3
  Scanner login: user scanner_ro, password in .env (SCANNER_RO_PASSWORD), database afia.
                 The database is not exposed to the internet; connect the scanner over a private
                 network or an SSH tunnel:  ssh -L 5432:localhost:5432 root@SERVER  (after publishing
                 the port to localhost only, see deploy/README.md).
MSG
