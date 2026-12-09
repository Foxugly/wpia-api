#!/usr/bin/env bash
# GitHub settings of both WPIA repos, from the PC (Git Bash, `gh` signed in as an owner).
# Procedure: deploy/MISE-EN-LIGNE.md, phase D. Nothing here deploys: the deploy starts
# when deploy.yml reaches `main`.
#
#   bash deploy/github-setup.sh
#
# Per repo, like Flashcards: Dependabot alerts + security updates, CodeQL default setup,
# `main` protected (CI jobs required, admins exempt), environment `production` limited to
# protected branches with AWS_DEPLOY_ROLE_ARN and EC2_INSTANCE_ID. Re-runnable.
# DEPENDABOT_AUTOMERGE_TOKEN is only checked: its value is a PAT the owner types.
set -euo pipefail

ACCOUNT=362629935151
INSTANCE_ID=i-0fe664678563bae5f

# setup <repo> <IAM role> <required check>...
setup() {
  local repo="Foxugly/$1" role="$2"
  shift 2
  echo "### $repo"
  gh api -X PUT "repos/$repo/vulnerability-alerts" --silent
  gh api -X PUT "repos/$repo/automated-security-fixes" --silent
  # Without it, dependabot-automerge.yml cannot turn auto-merge on (forgotten until 2026-12-09).
  gh api -X PATCH "repos/$repo" -F allow_auto_merge=true --silent
  echo "  ok    Dependabot alerts and security updates"
  gh api -X PATCH "repos/$repo/code-scanning/default-setup" -f state=configured --silent \
    && echo "  ok    CodeQL default setup" || echo "  FAIL  CodeQL default setup"
  python3 -c '
import json, sys
print(json.dumps({
    "required_status_checks": {"strict": False, "contexts": sys.argv[1:]},
    "enforce_admins": False,
    "required_pull_request_reviews": None,
    "restrictions": None,
}))' "$@" | gh api -X PUT "repos/$repo/branches/main/protection" --input - --silent
  echo "  ok    main protected, required: $*"
  # Only protected branches may deploy: protection comes first.
  echo '{"deployment_branch_policy": {"protected_branches": true, "custom_branch_policies": false}}' \
    | gh api -X PUT "repos/$repo/environments/production" --input - --silent
  gh secret set AWS_DEPLOY_ROLE_ARN -R "$repo" --env production --body "arn:aws:iam::$ACCOUNT:role/$role"
  gh secret set EC2_INSTANCE_ID -R "$repo" --env production --body "$INSTANCE_ID"
  echo "  ok    environment production: AWS_DEPLOY_ROLE_ARN ($role), EC2_INSTANCE_ID"
  if gh secret list -R "$repo" --app dependabot | grep -q '^DEPENDABOT_AUTOMERGE_TOKEN'; then
    echo "  ok    DEPENDABOT_AUTOMERGE_TOKEN"
  else
    echo "  TODO  type it yourself: gh secret set DEPENDABOT_AUTOMERGE_TOKEN --app dependabot -R $repo"
  fi
}

setup wpia-api wpia-deploy test pip-audit
setup wpia-frontend wpia-frontend-deploy test drift
