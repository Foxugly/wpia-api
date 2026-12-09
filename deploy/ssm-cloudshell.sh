#!/usr/bin/env bash
# WPIA SSM parameters (/wpia/prod/* and /wpia-frontend/prod/*), to
# paste into AWS CloudShell (eu-west-1). Copied from Fleet_server (deploy/ssm-cloudshell.sh).
#
# CALLING CONVENTION:
#   bash ssm-cloudshell.sh <db-password-file>   # the file copied from the box
#   bash ssm-cloudshell.sh [-]                  # DB password asked with no echo
# then answers the prompts (no echo for the secrets; Enter = keep / skip).
#
# - DB_PASSWORD: the one of the database created on the box
#   (`sudo cat /root/wpia-db-password`). A file or a no-echo prompt keeps it
#   out of the shell history. Delete the file afterwards (box and CloudShell).
#   At the prompt, Enter keeps /wpia/prod/DB_PASSWORD when it exists (a re-run
#   to add the DSNs needs no password); on a first run it is required.
# - SECRET_KEY and WPIA_MFA_ENCRYPTION_KEY are generated HERE (inside AWS) and
#   are NEVER replaced when they exist: a new MFA key makes every enrolled TOTP
#   secret unreadable (`manage.py reset_mfa` for everyone).
# - GRAPH_CLIENT_SECRET (Entra app « WPIA ») and TURNSTILE_SECRET_KEY
#   (Cloudflare), ANTHROPIC_API_KEY (Claude, answers), VOYAGE_API_KEY (search by
#   meaning): no-echo prompts,
#   SecureString; an empty answer keeps the current value (or leaves it unset on a
#   first run).
# - GRAPH_TENANT_ID, GRAPH_CLIENT_ID, the frontend's TURNSTILE_SITE_KEY and both
#   SENTRY_DSN (wpia-backend, wpia-frontend): String (not secret);
#   empty = unchanged (unset on a first run).
# - Do NOT set SENTRY_RELEASE: the version comes from the RELEASE file written by
#   CI, and the deploy's /health/ check compares it to the SHA.
# - No secret value is printed; the end lists names and types only.
#
# Re-runnable: a re-run only writes what is missing or different (the String
# values are compared first), e.g. the DSNs once the Sentry projects exist.
set -euo pipefail
umask 027

REGION=eu-west-1
P=/wpia/prod
F=/wpia-frontend/prod
SPA=https://wpia.foxugly.com
SENDER=hello@foxugly.com

exists() {
  aws ssm get-parameter --region "$REGION" --name "$1" >/dev/null 2>&1
}

PASSWORD_SOURCE="${1:--}"
if [ "$PASSWORD_SOURCE" = "-" ]; then
  read -r -s -p "DB_PASSWORD (sudo cat /root/wpia-db-password; Enter = keep current): " DB_PASSWORD; echo
else
  DB_PASSWORD=$(tr -d '\r\n' < "$PASSWORD_SOURCE")
fi
if [ -z "$DB_PASSWORD" ]; then
  exists "$P/DB_PASSWORD" \
    || { echo "$P/DB_PASSWORD does not exist yet: the password is required." >&2; exit 1; }
elif [ "${#DB_PASSWORD}" -lt 20 ]; then
  echo "Password too short: wrong copy-paste?" >&2; exit 1
fi

read -r -p "GRAPH_TENANT_ID (Enter = keep / skip): " GRAPH_TENANT
read -r -p "GRAPH_CLIENT_ID of the Entra app WPIA (Enter = keep / skip): " GRAPH_CLIENT
read -r -s -p "GRAPH_CLIENT_SECRET (Enter = keep current): " GRAPH_SECRET; echo
read -r -s -p "TURNSTILE_SECRET_KEY (Enter = keep current): " TURNSTILE_SECRET; echo
read -r -s -p "ANTHROPIC_API_KEY (Enter = keep current): " ANTHROPIC_SECRET; echo
read -r -s -p "VOYAGE_API_KEY (Enter = keep current): " VOYAGE_SECRET; echo
read -r -p "TURNSTILE_SITE_KEY, for the SPA (Enter = keep / skip): " TURNSTILE_SITE
read -r -p "SENTRY_DSN of wpia-backend (Enter = keep / skip): " BACKEND_DSN
read -r -p "SENTRY_DSN of wpia-frontend (Enter = keep / skip): " FRONTEND_DSN

put() {  # put <full name> <type> <value>
  aws ssm put-parameter --region "$REGION" --name "$1" --type "$2" --value "$3" \
    --overwrite --no-cli-pager >/dev/null
  echo "  $1 ($2)"
}

# put_string <full name> <value>: a String, written only when missing or different.
put_string() {
  local current
  current=$(aws ssm get-parameter --region "$REGION" --name "$1" \
    --query Parameter.Value --output text 2>/dev/null) || current=""
  if [ -n "$current" ] && [ "$current" = "$2" ]; then
    echo "  $1 unchanged"
  else
    put "$1" String "$2"
  fi
}

# put_optional <full name> <value>: a String from a prompt; empty keeps the current one.
put_optional() {
  if [ -n "$2" ]; then
    put_string "$1" "$2"
  elif exists "$1"; then
    echo "  $1 already exists: kept"
  else
    echo "  $1: not given, still unset (re-run later)"
  fi
}

# put_secret <name> <value>: a SecureString; an empty value keeps the current one.
put_secret() {
  if [ -n "$2" ]; then
    put "$P/$1" SecureString "$2"
  elif exists "$P/$1"; then
    echo "  $P/$1 already exists: kept"
  else
    echo "  $P/$1: not given, still unset"
  fi
}

# generate_once <name>: a random SecureString, never replaced when present.
generate_once() {
  local value
  if exists "$P/$1"; then
    echo "  $P/$1 already exists: kept"
  else
    value=$(python3 -c "import secrets; print(secrets.token_urlsafe(64))")
    aws ssm put-parameter --region "$REGION" --name "$P/$1" --type SecureString \
      --value "$value" --no-cli-pager >/dev/null
    echo "  $P/$1 (SecureString, generated)"
  fi
}

echo "Writing $P:"
generate_once SECRET_KEY
generate_once WPIA_MFA_ENCRYPTION_KEY
put_secret DB_PASSWORD "$DB_PASSWORD"; unset DB_PASSWORD
put_secret GRAPH_CLIENT_SECRET "$GRAPH_SECRET"; unset GRAPH_SECRET
put_secret TURNSTILE_SECRET_KEY "$TURNSTILE_SECRET"; unset TURNSTILE_SECRET
put_secret ANTHROPIC_API_KEY "$ANTHROPIC_SECRET"; unset ANTHROPIC_SECRET
put_secret VOYAGE_API_KEY "$VOYAGE_SECRET"; unset VOYAGE_SECRET
put_string "$P/STATE"                "PROD"
put_string "$P/ALLOWED_HOSTS"        "wpia-api.foxugly.com"
put_string "$P/CSRF_TRUSTED_ORIGINS" "$SPA"
put_string "$P/CORS_ALLOWED_ORIGINS" "$SPA"
put_string "$P/FRONTEND_URL"         "$SPA"
put_string "$P/DB_HOST"              "127.0.0.1"
put_string "$P/DB_PORT"              "5432"
put_string "$P/DB_NAME"              "wpia"
put_string "$P/DB_USER"              "wpia"
put_string "$P/REDIS_URL"            "redis://127.0.0.1:6379/14"
put_string "$P/MEDIA_ROOT"           "/srv/wpia/media"
put_string "$P/EMAIL_BACKEND"        "apps.accounts.mail.GraphEmailBackend"
put_string "$P/GRAPH_SENDER"         "$SENDER"
put_string "$P/DEFAULT_FROM_EMAIL"   "$SENDER"
put_string "$P/SENTRY_ENVIRONMENT"   "production"
put_optional "$P/GRAPH_TENANT_ID" "$GRAPH_TENANT"
put_optional "$P/GRAPH_CLIENT_ID" "$GRAPH_CLIENT"
put_optional "$P/SENTRY_DSN"      "$BACKEND_DSN"

# The SPA's runtime configuration: all String (public, served in index.html).
echo "Writing $F:"
put_string "$F/API_BASE_URL" "https://wpia-api.foxugly.com"
put_string "$F/SENTRY_ENV"   "production"
put_optional "$F/TURNSTILE_SITE_KEY" "$TURNSTILE_SITE"
put_optional "$F/SENTRY_DSN"         "$FRONTEND_DSN"

for prefix in "$P" "$F"; do
  echo
  echo "Content of $prefix (names and types only):"
  aws ssm get-parameters-by-path --region "$REGION" --path "$prefix" --recursive \
    --query 'Parameters[].[Name,Type]' --output table --no-cli-pager
done
