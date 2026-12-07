#!/usr/bin/env bash
# On the temporary (trial-credit) server: install Afia, then the background mover that switches to
# the Always Free ARM server when Oracle has capacity. Run as root from /opt/afia-ingest.
set -euo pipefail
cd /opt/afia-ingest
bash deploy/install.sh
apt-get update -qq && apt-get install -y -qq python3-venv jq >/dev/null
[ -x /opt/oci-cli/bin/oci ] || { python3 -m venv /opt/oci-cli && /opt/oci-cli/bin/pip -q install oci-cli; }
ln -sf /opt/oci-cli/bin/oci /usr/local/bin/oci
cat > /etc/systemd/system/afia-migrate.service <<UNIT
[Unit]
Description=Afia: move to Always Free ARM server when capacity appears
After=network-online.target docker.service
Wants=network-online.target
[Service]
ExecStart=/bin/bash /opt/afia-ingest/deploy/migrate_to_free.sh
Restart=always
RestartSec=600
StandardOutput=append:/var/log/afia-migrate.log
StandardError=append:/var/log/afia-migrate.log
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now afia-migrate
sleep 30; tail -n 5 /var/log/afia-migrate.log || true
