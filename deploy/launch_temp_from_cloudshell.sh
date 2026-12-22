#!/usr/bin/env bash
# Cloud Shell: launch the temporary x86 server on trial credit, grant it permission to create the free
# ARM server and delete itself, copy Afia to it and start everything.
set -uo pipefail
# Set REPORT_EMAIL before running to receive reports by email.
T="$OCI_TENANCY"
EX=$(oci compute instance list -c "$T" --query 'data[?"display-name"==`afia-temp` && "lifecycle-state"!=`TERMINATED` && "lifecycle-state"!=`TERMINATING`] | [0].id' --raw-output 2>/dev/null | grep ocid1)
VCN=$(oci network vcn list -c "$T" --display-name afia-vcn --query 'data[0].id' --raw-output)
SUB=$(oci network subnet list -c "$T" --vcn-id "$VCN" --query 'data[0].id' --raw-output)
ADS=$(oci iam availability-domain list -c "$T" --query 'data[].name' --raw-output | tr -d '[]",')
ID=$EX
for SHAPE in VM.Standard.E5.Flex VM.Standard.E4.Flex VM.Standard.E3.Flex; do
  [ -n "$ID" ] && break
  IMG=$(oci compute image list -c "$T" --operating-system "Canonical Ubuntu" --operating-system-version "24.04" --shape $SHAPE --sort-by TIMECREATED --sort-order DESC --query 'data[0].id' --raw-output)
  for AD in $ADS; do
    OUT=$(oci --no-retry compute instance launch -c "$T" --availability-domain "$AD" --shape $SHAPE \
      --shape-config '{"ocpus":2,"memoryInGBs":16}' --image-id "$IMG" --subnet-id "$SUB" --assign-public-ip true \
      --display-name afia-temp --boot-volume-size-in-gbs 100 --ssh-authorized-keys-file ~/.ssh/afia.pub 2>&1)
    ID=$(echo "$OUT" | grep -o '"id": "ocid1.instance[^"]*"' | head -1 | cut -d'"' -f4)
    [ -n "$ID" ] && { echo "== launched $SHAPE in $AD"; break; }
    echo "$SHAPE $AD: $(echo "$OUT" | grep -o '"message": "[^"]*"' | head -1)"
  done
done
[ -z "$ID" ] && { echo "== FAILED to launch temporary server"; exit 1; }
echo "$ID" > ~/afia_temp_id
for i in $(seq 1 90); do [ "$(oci compute instance get --instance-id "$ID" --query 'data."lifecycle-state"' --raw-output)" = RUNNING ] && break; sleep 10; done
IP=$(oci compute instance list-vnics --instance-id "$ID" --query 'data[0]."public-ip"' --raw-output); echo "$IP" > ~/afia_temp_ip
echo "== RUNNING ip=$IP"

echo "== permission for the server to create the free server and delete itself"
oci iam dynamic-group create --name afia-migrator --description "Afia temporary server" \
  --matching-rule "instance.id = '$ID'" >/dev/null 2>&1 \
  || oci iam dynamic-group update --dynamic-group-id "$(oci iam dynamic-group list --query 'data[?name==`afia-migrator`] | [0].id' --raw-output)" \
       --matching-rule "instance.id = '$ID'" --force >/dev/null
oci iam policy create -c "$T" --name afia-migrator --description "Afia temporary server can create the free server and delete itself" \
  --statements '["Allow dynamic-group afia-migrator to manage instance-family in tenancy","Allow dynamic-group afia-migrator to use virtual-network-family in tenancy","Allow dynamic-group afia-migrator to read all-resources in tenancy"]' >/dev/null 2>&1 || true
oci iam dynamic-group list --query 'data[?name==`afia-migrator`].name' --raw-output

echo "== copying Afia"
S=(-i ~/.ssh/afia -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15)
for i in $(seq 1 40); do ssh "${S[@]}" ubuntu@"$IP" true 2>/dev/null && break; sleep 10; done
scp "${S[@]}" ~/.ssh/afia_deploy ubuntu@"$IP":/tmp/afia_deploy &&
ssh "${S[@]}" ubuntu@"$IP" "sudo install -m600 -D /tmp/afia_deploy /root/.ssh/afia_deploy && rm /tmp/afia_deploy &&
  sudo apt-get install -y -qq git >/dev/null; export GIT_SSH_COMMAND='ssh -i /root/.ssh/afia_deploy -o StrictHostKeyChecking=accept-new';
  if [ -d /opt/afia-ingest/.git ]; then sudo -E git -C /opt/afia-ingest pull -q; else sudo -E git clone -q git@github.com:aksherman14/afia-ingest.git /opt/afia-ingest; fi &&
  cd /opt/afia-ingest && sudo REPORT_EMAIL='${REPORT_EMAIL:-}' bash deploy/setup_temp_server.sh 2>&1 | tail -40"
echo "== DONE"
