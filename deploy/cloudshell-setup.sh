#!/usr/bin/env bash
# Everything WPIA needs on AWS and on the box before the first deploy, from AWS CloudShell
# (eu-west-1, admin identity). Procedure: deploy/MISE-EN-LIGNE.md, phase C.
#
#   git clone -b feat/deploy https://github.com/Foxugly/wpia-api.git && cd wpia-api
#   bash deploy/cloudshell-setup.sh            # every step, in order, asking before each change
#   bash deploy/cloudshell-setup.sh <step>     # one step: preflight dns iam ssm box verify
#   bash deploy/cloudshell-setup.sh admin <email>   # after the first deploy
#
# Every step is re-runnable: it checks before it changes, and keeps what is already right.
set -euo pipefail
umask 027

HERE=$(cd "$(dirname "$0")" && pwd)
ACCOUNT=362629935151
INSTANCE_ID=i-0fe664678563bae5f
EIP=54.229.220.110
HOSTS=(wpia wpia-api)

on_box() { bash "$HERE/run-on-box.sh" "$HERE/box-setup.sh" "$@"; }

confirm() {
  local answer
  read -r -p "$1 [o/N] " answer
  [[ "$answer" =~ ^[oOyY]$ ]] || { echo "Stopped: nothing more is changed."; exit 1; }
}

step_preflight() {
  echo "### Preflight: AWS account, Elastic IP, box (read-only)"
  [ "$(aws sts get-caller-identity --query Account --output text)" = "$ACCOUNT" ] \
    || { echo "Wrong AWS account." >&2; exit 1; }
  local owner
  owner=$(aws ec2 describe-addresses --public-ips "$EIP" --query 'Addresses[0].InstanceId' --output text)
  [ "$owner" = "$INSTANCE_ID" ] || { echo "$EIP is not attached to $INSTANCE_ID ($owner)." >&2; exit 1; }
  echo "  ok    account $ACCOUNT, $EIP on $INSTANCE_ID"
  on_box preflight
}

step_dns() {
  echo "### DNS: ${HOSTS[*]} .foxugly.com -> $EIP"
  local zone name current
  zone=$(aws route53 list-hosted-zones-by-name --dns-name foxugly.com \
    --query 'HostedZones[?Name==`foxugly.com.`].Id' --output text)
  for h in "${HOSTS[@]}"; do
    name="$h.foxugly.com."
    current=$(aws route53 list-resource-record-sets --hosted-zone-id "$zone" \
      --query "ResourceRecordSets[?Name=='$name'].[Type, join(',', ResourceRecords[].Value)]" --output text)
    if [ "$current" = "A	$EIP" ]; then
      echo "  ok    $name already points to $EIP"
    elif [ -n "$current" ]; then
      echo "  $name already exists: $current. Nothing changed: check it by hand." >&2; exit 1
    else
      confirm "Create $name A $EIP?"
      aws route53 change-resource-record-sets --hosted-zone-id "$zone" --change-batch \
        "{\"Comment\":\"WPIA\",\"Changes\":[{\"Action\":\"CREATE\",\"ResourceRecordSet\":{\"Name\":\"$name\",\"Type\":\"A\",\"TTL\":300,\"ResourceRecords\":[{\"Value\":\"$EIP\"}]}}]}" \
        --query ChangeInfo.Status --output text
    fi
  done
}

step_iam() {
  echo "### IAM: deploy roles wpia-deploy and wpia-frontend-deploy, instance role reads /wpia*"
  confirm "Create or update the IAM roles and extend the instance policy?"
  bash "$HERE/iam-cloudshell.sh"
}

step_ssm() {
  echo "### SSM: /wpia/prod and /wpia-frontend/prod"
  echo "Have ready: Anthropic and Voyage keys, Turnstile site key + secret, the two Sentry DSNs."
  echo "The Graph lines were written by m365-setup.ps1: press Enter on them."
  bash "$HERE/ssm-cloudshell.sh"
}

step_box() {
  echo "### Box: user wpia, /srv/wpia, pgvector, PostgreSQL role and database"
  confirm "Change the box (user, directories, apt package, database)?"
  on_box bootstrap
}

step_verify() {
  echo "### Verify: every value, every key, the database, DNS (read-only, nothing secret shown)"
  on_box verify
}

STEPS=(preflight dns iam ssm box verify)
case "${1:-all}" in
  all) for s in "${STEPS[@]}"; do "step_$s"; echo; done
       echo "AWS and the box are ready. Next: phase D (GitHub) of deploy/MISE-EN-LIGNE.md." ;;
  admin) on_box admin "${2:?usage: cloudshell-setup.sh admin <email>}" ;;
  preflight|dns|iam|ssm|box|verify) "step_$1" ;;
  *) echo "usage: cloudshell-setup.sh [${STEPS[*]}|admin <email>]" >&2; exit 2 ;;
esac
