# wpia-api on the box (wpia-api.foxugly.com)

Backend of WPIA: gunicorn on `127.0.0.1:8016` (no Celery: mails and embeddings run on
background threads of the worker), running as the dedicated Unix user **`wpia`** (not `django`, not
in `www-data`). The code lives in **`/srv/wpia/wpia-api`**
(`wpia:wpia 750`), outside `/var/www/django_websites`, so no `django` site can read
or replace it. Ported from `Flashcards_server/deploy/`.

**Not deployed yet.** Merging the pull request that brings this folder to `main` starts the
first deploy: follow **`MISE-EN-LIGNE.md`** (the whole procedure, in order) before.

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

**`MISE-EN-LIGNE.md`** is the procedure, in order: external keys, mail (`m365-setup.ps1`), AWS
and the box in one CloudShell script (`cloudshell-setup.sh`: DNS, IAM, SSM, user, database,
checks), GitHub (`github-setup.sh`), then the merges, the first account and the monitoring.

| Script | Run from | Does |
|---|---|---|
| `cloudshell-setup.sh [step]` | CloudShell (admin) | `preflight`, `dns`, `iam` (`iam-cloudshell.sh`), `ssm` (`ssm-cloudshell.sh`), `box`, `verify`; `admin <email>` after the deploy |
| `run-on-box.sh <script> [args]` | CloudShell or PC | runs a local script as root on the box through SSM, prints its output |
| `box-setup.sh` | the box, via `run-on-box.sh` | `preflight`, `bootstrap` (user `wpia`, `/srv/wpia`, pgvector, role + database, password read from SSM as a SCRAM verifier), `verify` (every value and key tried, nothing printed), `admin` |
| `github-setup.sh` | PC (`gh`) | alerts, CodeQL, `main` protection, environment `production` and its secrets |
| `m365-setup.ps1` | PC (PowerShell 7) | Entra app « WPIA », Exchange send right on the sender only, `GRAPH_*` in SSM |

SSM values (`ssm-cloudshell.sh` writes them; `SECRET_KEY`, `WPIA_MFA_ENCRYPTION_KEY` and
`DB_PASSWORD` are generated inside AWS and never replaced):

| `/wpia/prod/` | Type | Value |
|---|---|---|
| `STATE` | String | `PROD` |
| `SECRET_KEY`, `WPIA_MFA_ENCRYPTION_KEY` | SecureString | generated, never replaced |
| `DB_PASSWORD` | SecureString | generated, never replaced |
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
| `AI_DAILY_ALERT_USD` | String | optional, default `5`; `0` = off |

**Daily spend alert** (`apps/ai/alerts.py`). When today's AI cost (UTC day, the prices of the
Costs page) crosses `AI_DAILY_ALERT_USD`, every superadmin gets **one** mail that day (their
language, on the mail thread) with the total, the 3 accounts that cost the most and a link to
`/admin/costs`; a warning is logged and sent to Sentry (`capture_message`, when `SENTRY_DSN`
is set). Checked at each billed call; once per day is kept by the `SpendAlert` row of the day.
Change the threshold in SSM, then restart as for a secret rotation (below).

`/wpia-frontend/prod/`: `API_BASE_URL=https://wpia-api.foxugly.com`,
`TURNSTILE_SITE_KEY`, `SENTRY_ENV=production`, `SENTRY_DSN` (optional, project
`wpia-frontend`), all String (public, served in `index.html`).
**Do not set** `SENTRY_RELEASE` (the `RELEASE` file carries it) nor `DB_CONN_MAX_AGE` (0 is in
the gunicorn unit only).

### After going live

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

Embeddings are computed on a thread of gunicorn: a deploy or restart kills a running job.
The versions page shows each job (running, done, failed, with its progress); a job with no
progress for 20 minutes is shown failed (`embedding_interrupted`) and « Relancer » starts it
again, computing only the missing embeddings.

**Superadmin TOTP.** `SUPERADMIN_TOTP` (default `true`) asks the superadmin for the TOTP
second factor. Turned off in production on 2026-12-09 (`/wpia/prod/SUPERADMIN_TOTP=false`,
owner's decision until the paid launch); to ask for it again, delete the parameter (or set
`true`) and restart as below. The device already enrolled is kept.

**Visual-check account.** `visual-check@wpia.invalid` is a superadmin used to look at the
production screens (2026-12-09, owner's request). Its password lives in SSM
`/wpia/visual-check/PASSWORD` (SecureString, outside `/wpia/prod/`: never in `.env`). Keep it
`off` when not in use:

```bash
# on: pipe the SSM password on stdin (never on the command line)
aws ssm get-parameter --with-decryption --name /wpia/visual-check/PASSWORD --query Parameter.Value --output text \
  | sudo systemd-run --quiet --pipe --wait --collect --uid=wpia --gid=wpia -p EnvironmentFile=/run/wpia/.env \
      -p WorkingDirectory=/srv/wpia/wpia-api -p UMask=0027 \
      /srv/wpia/wpia-api/.venv/bin/python manage.py test_admin on --password-stdin
# off (also cuts its open sessions) / status: same prefix, `test_admin off` / `test_admin status`
```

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
