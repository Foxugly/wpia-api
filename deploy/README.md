# wpia-api on the box (wpia-api.foxugly.com)

Backend of WPIA: gunicorn on `127.0.0.1:8016` (no Celery: mails and embeddings run on
background threads of the worker), running as the dedicated Unix user **`wpia`** (not `django`, not
in `www-data`). The code lives in **`/srv/wpia/wpia-api`**
(`wpia:wpia 750`), outside `/var/www/django_websites`, so no `django` site can read
or replace it. Ported from `Flashcards_server/deploy/`.

**Not deployed yet.** Merging the pull request that brings this folder to `main` starts the
first deploy: do steps 0 to 6 below before.

| What | Where on the box | Source in this repo |
|---|---|---|
| App tree (bundle, `.venv`, `.venv.prev`) | `/srv/wpia/wpia-api` | CI bundle: `git archive` + `RELEASE` |
| Imported rulebooks (copyright) | `/srv/wpia/media` (`wpia:wpia 750`, files 640; never served) | created by the privileged step |
| Units | `/etc/systemd/system/wpia-{env-fetch,gunicorn,purge}.service`, `wpia-purge.timer` | `deploy/systemd/` |
| Config script (root) | `/usr/local/sbin/wpia-env-fetch.sh` | `deploy/fetch-env-from-ssm.sh` |
| Privileged deploy step (root) | `/usr/local/sbin/wpia-deploy-privileged.sh` | `deploy/wpia-deploy-privileged.sh` |
| App deploy step (wpia) | root-owned temp copy, per deploy | `deploy/ssm-deploy.sh` |
| vhost (+ rate-limit zone `wpia_auth`, streaming on `ask/`) | `/etc/nginx/sites-available/wpia-api.foxugly.com` | `deploy/nginx/wpia-api.foxugly.com` |
| Configuration | SSM `/wpia/prod/*` → `/run/wpia/.env` (`640 wpia:wpia`, dir `750 root:wpia`) | `deploy/ssm-cloudshell.sh` |
| Root's mirror | `/var/lib/fleet-deploy/wpia-api.git` (`root:root 700`) | fetched by the pipeline |

`/var/lib/fleet-deploy` is the box-wide mirror directory (the `fleet-` prefix belongs to
box-wide units and paths). Everything else is `wpia`: user, PostgreSQL role and database,
SSM `/wpia/prod`, Redis db 14, IAM `wpia-deploy`.

## How a deploy runs

A push to `main` runs CI, then `.github/workflows/deploy.yml` (OIDC role `wpia-deploy`):

1. CI builds the bundle (`git archive` + `RELEASE` = SHA) and uploads it to
   `s3://foxugly-deploy/builds/wpia-api/<sha>.tar.gz`.
2. SSM, as root (`set -eu` first): fetch the mirror at the SHA, install
   `wpia-deploy-privileged.sh` from it and run it with `<mirror> <sha>`. It creates
   `/srv/wpia/wpia-api` and `/srv/wpia/media`, installs the config script,
   the units (daemon-reload only on a change) and the vhost (`nginx -t`, rollback to
   `.deploybak` on failure), starts `wpia-env-fetch` and checks `/run/wpia/.env`.
3. Root downloads the bundle into a `mktemp -d`; `wpia` extracts it into
   `/srv/wpia/wpia-api/.bundle-new`.
4. Root copies `ssm-deploy.sh` from the mirror into a root-owned temp file and runs
   `sudo -u wpia bash <tmp> /srv/wpia/wpia-api/.bundle-new <sha>`: a fresh
   `.venv.new` (`/usr/bin/python3.14 -m venv`, hashed lock, `pip check`), then with that venv
   and the new code `check --deploy` and only then `migrate`, then the swap of code and venv
   together (`.venv` → `.venv.prev`, `.venv.new` → `.venv`). A failure stops before the swap:
   the old code and the old `.venv` keep serving, `.venv.new` is removed, the workflow goes red.
   `.venv.prev` is **not a rollback** (rollback = revert on `main`, below). The unit runs
   `.venv/bin/python -m gunicorn`: a renamed venv keeps stale console-script shebangs.
   No `collectstatic`: no admin, no static files to serve.
5. Root restarts `wpia-gunicorn`, checks `/health/` locally, then re-applies the
   permissions of the code tree (`chown -R -h`, `chmod -R g-w,o-rwx`), then CI checks
   `https://wpia-api.foxugly.com/health/` returns the SHA.

**The rulebooks survive every deploy**: `/srv/wpia/media` is outside the code tree, so the
bundle swap and the pipeline's `chown`/`chmod` never reach it.

Root never runs anything from `/srv/wpia/wpia-api` and installs nothing from it
(OPERATIONS.md §3.10/§3.11). `wpia` has no sudo grant: root does every restart.

## One-time bootstrap

Every step touches production: do it with Renaud's go, in this order.

### 0. Preflight (read-only, on the box)

```bash
ss -lntp | grep -c ':8016 '                        # 0
sudo nginx -T 2>/dev/null | grep -c wpia-api # 0
/usr/bin/python3.14 --version                     # 3.14.x
redis-cli -n 14 dbsize                             # 0
id wpia                                      # "no such user" before step 3
free -m                                            # room for MemoryMax=768M
```

### 1. DNS (admin, CloudShell)

```bash
ZONE=$(aws route53 list-hosted-zones-by-name --dns-name foxugly.com --query 'HostedZones[?Name==`foxugly.com.`].Id' --output text)
for h in wpia-api wpia; do
  aws route53 change-resource-record-sets --hosted-zone-id "$ZONE" --change-batch \
    '{"Comment":"WPIA","Changes":[{"Action":"CREATE","ResourceRecordSet":{"Name":"'"$h"'.foxugly.com","Type":"A","TTL":300,"ResourceRecords":[{"Value":"54.229.220.110"}]}}]}'
done
```

TLS: the wildcard `foxugly.com` lineage already covers both names.

### 2. IAM (admin, CloudShell, never from the box)

```bash
bash deploy/iam-cloudshell.sh
```

Creates or updates `wpia-deploy` (repo id 1488274648) and `wpia-frontend-deploy`
(repo id 1488274788), both `sub` forms, environment `production`, and extends
`SsmReadFleetAppConfig` in `foxugly-fleet-app-config` (role `foxugly-fleet-ec2`) with
`/wpia/prod`, `/wpia/prod/*`, `/wpia-frontend/prod`, `/wpia-frontend/prod/*`.
The previous policy is saved to `~/foxugly-fleet-app-config.<timestamp>.json`. Copy the two
printed ARNs for step 6.

### 3. Unix user and PostgreSQL (root, on the box)

```bash
# System user, its own group `wpia` (NOT www-data, which reads every other site's
# .env), no login shell and no home.
adduser --system --group --home /nonexistent --no-create-home --shell /usr/sbin/nologin wpia
install -d -o root -g root -m 755 /srv/wpia
install -d -o wpia -g wpia -m 750 /srv/wpia/wpia-api   # the deploy does it too
install -d -o wpia -g wpia -m 750 /srv/wpia/media        # the deploy does it too

# pgvector: only a PostgreSQL superuser may create the extension; the migration then
# finds it in place.
apt-get install -y postgresql-16-pgvector

openssl rand -base64 33 | tr -d '\n' > /root/wpia-db-password && chmod 600 /root/wpia-db-password
sudo -u postgres psql <<SQL
CREATE ROLE wpia LOGIN PASSWORD '$(cat /root/wpia-db-password)';
CREATE DATABASE wpia OWNER wpia;
\c wpia
ALTER SCHEMA public OWNER TO wpia;
CREATE EXTENSION IF NOT EXISTS vector;
SQL
```

The weekly `fleet-db-backup.timer` (§3.23) picks the new database up by itself. Redis db 14
needs nothing. The rulebooks are on the prod volume, covered by the weekly DLM snapshot.

### 4. SSM `/wpia/prod/*` and `/wpia-frontend/prod/*` (admin, CloudShell)

Needs the Anthropic and Voyage API keys, the Turnstile keys (Cloudflare), the Entra app « WPIA » (tenant id, client id,
client secret) and, when they exist, the two Sentry DSNs. Copy `/root/wpia-db-password`
into a CloudShell file, then:

```bash
bash deploy/ssm-cloudshell.sh ~/wpia-db-password && rm ~/wpia-db-password
sudo rm /root/wpia-db-password    # on the box, once the deploy works
```

The script generates `SECRET_KEY` and `WPIA_MFA_ENCRYPTION_KEY` inside AWS (never
replaced), writes `DB_PASSWORD`, asks (no echo) for `GRAPH_CLIENT_SECRET`,
`TURNSTILE_SECRET_KEY`, `ANTHROPIC_API_KEY` and `VOYAGE_API_KEY`, and for the Graph ids, the Turnstile site key and the DSNs (skipped
when empty). It prints names and types only. A re-run (`bash deploy/ssm-cloudshell.sh`, no file)
only writes what is missing or different: Enter keeps every existing value.

**Graph (mail) is scripted, run it first, from the PC:** `pwsh -ExecutionPolicy Bypass -File
.\deploy\m365-setup.ps1 -Expediteur hello@foxugly.com` creates the Entra app « WPIA » and
its client secret (24 months; note the printed expiry in OPERATIONS.md), registers it in Exchange
with `Application Mail.Send` limited to that mailbox, and writes `GRAPH_*`, `DEFAULT_FROM_EMAIL`
and `EMAIL_BACKEND` to SSM. In `ssm-cloudshell.sh`, press Enter on those lines.

**Turnstile: set both keys or neither.** Secret without site key → « mot de passe oublié »
always fails the check; site key without secret → the widget shows but nothing is verified.

| `/wpia/prod/` | Type | Value |
|---|---|---|
| `STATE` | String | `PROD` |
| `SECRET_KEY`, `WPIA_MFA_ENCRYPTION_KEY` | SecureString | generated, never replaced |
| `DB_PASSWORD` | SecureString | step 3 |
| `GRAPH_CLIENT_SECRET`, `TURNSTILE_SECRET_KEY`, `ANTHROPIC_API_KEY`, `VOYAGE_API_KEY` | SecureString | prompts |
| `ALLOWED_HOSTS` | String | `wpia-api.foxugly.com` |
| `CSRF_TRUSTED_ORIGINS`, `CORS_ALLOWED_ORIGINS`, `FRONTEND_URL` | String | `https://wpia.foxugly.com` |
| `DB_HOST` / `DB_PORT` / `DB_NAME` / `DB_USER` | String | `127.0.0.1` / `5432` / `wpia` / `wpia` |
| `REDIS_URL` | String | `redis://127.0.0.1:6379/14` |
| `MEDIA_ROOT` | String | `/srv/wpia/media` |
| `EMAIL_BACKEND` | String | `apps.accounts.mail.GraphEmailBackend` |
| `GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID` | String | prompts |
| `GRAPH_SENDER`, `DEFAULT_FROM_EMAIL` | String | `hello@foxugly.com` |
| `SENTRY_ENVIRONMENT` | String | `production` |
| `SENTRY_DSN` | String | optional, project `wpia-backend` |

`/wpia-frontend/prod/`: `API_BASE_URL=https://wpia-api.foxugly.com`,
`TURNSTILE_SITE_KEY`, `SENTRY_ENV=production`, `SENTRY_DSN` (optional, project
`wpia-frontend`), all String (public, served in `index.html`).
**Do not set** `SENTRY_RELEASE` (the `RELEASE` file carries it) nor `DB_CONN_MAX_AGE` (60 is in
the gunicorn unit only).

### 5. Sentry (Renaud, org owner)

Create `wpia-backend` and `wpia-frontend` in `foxugly-srl`, then re-run step 4
(Enter at every prompt but the DSNs) if they were skipped.

### 6. GitHub (`gh`)

Environment `production` (protected branches only) on `Foxugly/wpia-api`, with secrets
`AWS_DEPLOY_ROLE_ARN` (the `wpia-deploy` ARN of step 2) and
`EC2_INSTANCE_ID=i-0fe664678563bae5f`. Required checks on `main` (`test`, `pip-audit`),
Dependabot alerts and security updates, `DEPENDABOT_AUTOMERGE_TOKEN`.

### 7. First deploy

Merge to `main`. The pipeline creates the mirror, `/usr/local/sbin` scripts, units, vhost,
media directory and `.venv`; there is no separate bootstrap. If it fails on a missing
prerequisite, fix it and re-run the failed jobs. Deploy the API before the SPA (CORS, cookies).

### 8. After going live

```bash
curl -sS https://wpia-api.foxugly.com/health/   # 200, "version" = deployed SHA
systemctl list-timers wpia-purge.timer
systemctl show wpia-gunicorn -p NoNewPrivileges -p ProtectSystem -p PrivateTmp   # yes / full / yes
sudo stat -c '%a %U:%G %n' /run/wpia /run/wpia/.env /srv/wpia/media
#   750 root:wpia, 640 wpia:wpia, 750 wpia:wpia
sudo -u www-data cat /run/wpia/.env             # must fail: Permission denied
sudo find /srv/wpia/wpia-api ! -type l \( -perm /020 -o -perm /004 \)   # empty
sudo -l -U wpia                                 # no grant
```

Then UptimeRobot on `https://wpia-api.foxugly.com/health/` (keyword `"status": "ok"`), the
two repos in Fleet's « Inventaire » and the `fleet-read` token, and the docs (OPERATIONS.md §2,
§3.4 port 8016 / Redis 14 taken, §3.11 repo table, §3.14).

## Operations

Commands that need the production configuration run as `wpia` through `systemd-run`,
which reads `/run/wpia/.env` the way the unit does (never `source` it in a shell).
Interactive ones need a terminal: `ssh -t …`.

```bash
wpia_manage() {
  sudo systemd-run --quiet --pty --wait --collect --uid=wpia --gid=wpia \
    -p EnvironmentFile=/run/wpia/.env -p WorkingDirectory=/srv/wpia/wpia-api \
    -p UMask=0027 \
    /srv/wpia/wpia-api/.venv/bin/python manage.py "$@"
}
wpia_manage createsuperuser --email <renaud-email>   # once; prompts for the password (ssh -t)
wpia_manage reset_mfa <email>                        # lost phone or lockout: re-enrol at next sign-in
```

The superadmin enrols TOTP at the first sign-in, then in the SPA (« Administration »): adds the
sources, imports the rulebooks (**Markdown, not PDF**: struck text is lost in a PDF), checks the
preview, waits for the embeddings, activates them, and invites the users.

**Secret rotation.** Change the value in SSM (`/wpia/prod/<NAME>`), then:

```bash
sudo systemctl restart wpia-env-fetch
sudo stat -c '%a %U:%G %s %y %n' /run/wpia /run/wpia/.env  # 750 root:wpia, 640 wpia:wpia, fresh mtime
sudo test -s /run/wpia/.env && echo ok                           # stop here if this fails
sudo systemctl restart wpia-gunicorn
```

The app unit only `Want`s the oneshot (no `Requires=`): restarting it does not touch gunicorn,
and a failed fetch keeps the current `.env` and leaves gunicorn running on the old values (check
`journalctl -u wpia-env-fetch -n 50`). At boot the oneshot retries (`Restart=on-failure`,
5 tries in 5 min), and gunicorn refuses to start without `/run/wpia/.env`.
A deploy does not re-read SSM (`enable --now` starts the oneshot only once).
`wpia-env-fetch` refuses (and keeps the current `.env`) a parameter whose name is not
`^[A-Z][A-Z0-9_]*$` or is `PATH`, `LD_*`, `PYTHON*`, `BASH_ENV`, `ENV`, `IFS`, `HOME`, `SHELL`,
and a value holding a line break, a quote or a backslash.
`SECRET_KEY` rotation signs everyone out. **Never rotate `WPIA_MFA_ENCRYPTION_KEY`**
without running `reset_mfa` for every enrolled user afterwards: their TOTP secrets become
unreadable. The Entra client secret expires: note the date in OPERATIONS.md.

**Logs.**

```bash
journalctl -u wpia-gunicorn --since -1h
journalctl -u wpia-env-fetch -b
sudo tail -f /var/log/nginx/wpia-api-access.log /var/log/nginx/wpia-api-error.log
```

**Rollback.** Revert the commit on `main` and let the pipeline deploy it; that is the only
rollback (`.venv.prev` is not one). Migrations are not reversed automatically, so **every
migration must stay backward-compatible with the previous release**: the deploy migrates
before the swap (old code keeps serving the new schema) and a revert runs the old code on it.
Add columns nullable or with a default, drop or rename in a later release.

A broken vhost never stays installed: the privileged step restores
`/etc/nginx/sites-available/wpia-api.foxugly.com.deploybak` when `nginx -t` fails. But a
deploy that fails **after** the privileged step (bundle, venv, `check --deploy`, migrate,
health) leaves the new units, `/usr/local/sbin` scripts and vhost installed while the old code
and `.venv` keep running. Fix forward or revert on `main`; the next green deploy reinstalls all
of them from the mirror.
