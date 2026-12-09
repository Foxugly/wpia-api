#!/usr/bin/env bash
# bash deploy/run-on-box.sh <local script> [arguments...]
#
# Runs a local script as root on the box through SSM (AWS-RunShellScript), waits for it,
# prints its output, and fails when it fails. The script travels base64-encoded in the
# command, which SSM keeps in its history: never put a secret in it or in its arguments
# (box-setup.sh reads its secrets from SSM on the box).
set -euo pipefail

INSTANCE_ID=i-0fe664678563bae5f
REGION=eu-west-1

script="${1:?usage: run-on-box.sh <script> [args...]}"
shift
encoded=$(base64 -w0 "$script")
args=""
for a in "$@"; do args="$args $(printf '%q' "$a")"; done

# The box's sh runs this line: the script goes to a private temp file, bash runs it.
line="set -eu; f=\$(mktemp); trap 'rm -f \"\$f\"' EXIT; echo $encoded | base64 -d > \"\$f\"; bash \"\$f\"$args"
params=$(python3 -c 'import json, sys; print(json.dumps({"commands": [sys.argv[1]], "executionTimeout": ["900"]}))' "$line")

id=$(aws ssm send-command --region "$REGION" --instance-ids "$INSTANCE_ID" \
  --document-name AWS-RunShellScript --comment "WPIA $(basename "$script") ${1:-}" \
  --parameters "$params" --query Command.CommandId --output text)

status=Pending
for _ in $(seq 1 200); do
  sleep 5
  status=$(aws ssm get-command-invocation --region "$REGION" --command-id "$id" \
    --instance-id "$INSTANCE_ID" --query Status --output text 2>/dev/null) || status=Pending
  case "$status" in Pending|InProgress|Delayed) ;; *) break ;; esac
done
aws ssm get-command-invocation --region "$REGION" --command-id "$id" --instance-id "$INSTANCE_ID" \
  --query '[StandardOutputContent, StandardErrorContent]' --output text
[ "$status" = Success ] || { echo "SSM command $id: $status" >&2; exit 1; }
