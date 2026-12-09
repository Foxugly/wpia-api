"""Guards on deploy/: units, root scripts, vhost (parsing only, no AWS or systemd)."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"
SYSTEMD = DEPLOY / "systemd"
APP_UNITS = ("wpia-gunicorn",)
HARDENING = (
    "NoNewPrivileges=yes",
    "PrivateTmp=yes",
    "ProtectSystem=full",
    "ProtectKernelTunables=yes",
    "ProtectControlGroups=yes",
    "RestrictSUIDSGID=yes",
    "Restart=always",
    "RestartSec=5",
    "UMask=0027",
    "User=wpia",
    "Group=wpia",
    "WorkingDirectory=/srv/wpia/wpia-api",
    "EnvironmentFile=/run/wpia/.env",
    "Wants=wpia-env-fetch.service",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _directives(text: str) -> list[str]:
    """Non-comment lines of a unit, stripped."""
    return [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]


@pytest.mark.parametrize("unit", APP_UNITS)
def test_app_units_are_hardened_and_run_as_wpia(unit):
    text = _read(SYSTEMD / f"{unit}.service")
    lines = _directives(text)
    for directive in HARDENING:
        assert directive in lines, f"{unit}: missing {directive}"
    assert "ProtectSystem=strict" not in lines
    directives = "\n".join(lines)
    assert "www-data" not in directives
    assert "django" not in directives
    after = next(ln for ln in lines if ln.startswith("After="))
    assert "postgresql.service" in after and "redis-server.service" in after
    assert "wpia-env-fetch.service" in after


@pytest.mark.parametrize("unit", APP_UNITS)
def test_app_units_do_not_require_env_fetch(unit):
    """Requires= would stop the app when env-fetch restarts and fails (rotation);
    Wants= + After= orders the boot, and EnvironmentFile= (no `-`) still blocks a
    start without /run/wpia/.env."""
    lines = _directives(_read(SYSTEMD / f"{unit}.service"))
    for ln in lines:
        if ln.startswith(("Requires=", "BindsTo=", "Requisite=", "PartOf=")):
            assert "wpia-env-fetch" not in ln, f"{unit}: {ln}"
    assert "EnvironmentFile=/run/wpia/.env" in lines


def test_gunicorn_spares_the_shared_db_connections():
    text = _read(SYSTEMD / "wpia-gunicorn.service")
    assert 'Environment="DB_CONN_MAX_AGE=0"' in _directives(text)


def test_no_celery_unit():
    """No Celery: mails leave on a background thread of the gunicorn worker."""
    names = {p.name for p in SYSTEMD.glob("*.service")}
    assert names == {
        "wpia-env-fetch.service",
        "wpia-gunicorn.service",
        "wpia-purge.service",
    }
    for path in [*DEPLOY.glob("*.sh"), *SYSTEMD.glob("*.service")]:
        code = "\n".join(_directives(_read(path)))
        assert "celery" not in code.lower(), path.name


def test_gunicorn_binds_8016_on_localhost():
    lines = _directives(_read(SYSTEMD / "wpia-gunicorn.service"))
    assert "MemoryMax=768M" in lines
    exec_start = " ".join(
        lines[lines.index(next(ln for ln in lines if ln.startswith("ExecStart="))) :]
    )
    assert "--bind 127.0.0.1:8016" in exec_start
    assert "--no-control-socket" in exec_start
    assert "--workers 2" in exec_start and "--timeout 60" in exec_start
    # An answer holds its thread while it streams.
    assert "--threads 16" in exec_start
    assert "--graceful-timeout 100" in exec_start and "TimeoutStopSec=110" in lines


@pytest.mark.parametrize("unit", APP_UNITS)
def test_app_units_run_modules_not_console_scripts(unit):
    """ssm-deploy.sh renames .venv.new to .venv: console-script shebangs go stale."""
    lines = _directives(_read(SYSTEMD / f"{unit}.service"))
    exec_start = next(ln for ln in lines if ln.startswith("ExecStart="))
    python = "/srv/wpia/wpia-api/.venv/bin/python"
    assert exec_start.startswith(f"ExecStart={python} -m ")


def test_gunicorn_may_write_the_media_dir_only():
    """ProtectSystem=full (never strict) + the uploads dir stated explicitly;
    MEDIA_ROOT itself comes from SSM, not from the unit."""
    lines = _directives(_read(SYSTEMD / "wpia-gunicorn.service"))
    assert [ln for ln in lines if ln.startswith("ReadWritePaths=")] == [
        "ReadWritePaths=/srv/wpia/media"
    ]
    assert not any("MEDIA_ROOT" in ln for ln in lines)


def test_env_fetch_unit_is_a_root_oneshot():
    lines = _directives(_read(SYSTEMD / "wpia-env-fetch.service"))
    for directive in (
        "Type=oneshot",
        "User=root",
        "RuntimeDirectory=wpia",
        "RuntimeDirectoryMode=0750",
        "RuntimeDirectoryPreserve=yes",
        "ProtectSystem=strict",
        "ProtectProc=invisible",
        "ExecStart=/usr/local/sbin/wpia-env-fetch.sh",
    ):
        assert directive in lines, directive


def _sections(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    current = ""
    for ln in _directives(text):
        if ln.startswith("[") and ln.endswith("]"):
            current = ln
            out[current] = []
        else:
            out.setdefault(current, []).append(ln)
    return out


def test_env_fetch_runtime_dir_keeps_the_wpia_group():
    """User=root alone: systemd chowns /run/wpia to root:root at each start, so
    a failed fetch would leave .env unreadable by wpia. Group=wpia keeps
    root:wpia."""
    service = _sections(_read(SYSTEMD / "wpia-env-fetch.service"))["[Service]"]
    assert "User=root" in service
    assert "Group=wpia" in service


def test_env_fetch_retries_at_boot():
    sections = _sections(_read(SYSTEMD / "wpia-env-fetch.service"))
    assert "Restart=on-failure" in sections["[Service]"]
    assert "RestartSec=10" in sections["[Service]"]
    # Rate-limit settings belong to [Unit] (systemd >= 230).
    assert "StartLimitIntervalSec=300" in sections["[Unit]"]
    assert "StartLimitBurst=5" in sections["[Unit]"]


def test_env_fetch_script_keeps_the_env_away_from_www_data():
    text = _read(DEPLOY / "fetch-env-from-ssm.sh")
    assert "www-data" not in text
    assert 'chown root:wpia "$OUT_DIR"' in text
    assert 'chmod 750 "$OUT_DIR"' in text
    assert 'OWNER="wpia:wpia"' in text
    assert 'chown "$OWNER" "$TMP_FILE"' in text
    assert 'chmod 640 "$TMP_FILE"' in text
    assert 'PREFIX="/wpia/prod"' in text


PRIVILEGED = DEPLOY / "wpia-deploy-privileged.sh"


def test_privileged_script_reads_only_the_mirror():
    text = _read(PRIVILEGED)
    assert 'git --git-dir="$M" show "$SHA:' in text
    # Every git invocation goes through the mirror, never a working tree.
    for line in _directives(text):
        if re.search(r"\bgit\s", line):
            assert 'git --git-dir="$M"' in line, line
    assert not re.search(r"\bcp\b[^\n]*/srv", text)
    assert not re.search(r"\binstall\b[^\n]*/srv/wpia/wpia-api/", text)
    assert "set -euo pipefail" in text


def test_privileged_script_installs_units_and_enables_them():
    text = _read(PRIVILEGED)
    for unit in ("wpia-env-fetch", *APP_UNITS):
        assert f"{unit}.service" in text
    assert "/usr/local/sbin/wpia-env-fetch.sh" in text
    assert "cmp -s" in text
    assert "systemctl enable --now wpia-env-fetch.service" in text
    assert "test -s /run/wpia/.env" in text
    enable = "systemctl enable " + " ".join(f"{u}.service" for u in APP_UNITS)
    assert enable in text


def test_privileged_script_creates_the_media_dir():
    """Rulebooks (copyright): wpia only, nginx cannot read them; outside the code
    tree, never a symlink."""
    text = _read(PRIVILEGED)
    assert "install -d -o wpia -g wpia -m 750 /srv/wpia/media" in text
    assert "[ ! -L /srv/wpia/media ]" in text
    assert text.index("[ ! -L /srv/wpia/media ]") < text.index(
        "install -d -o wpia -g wpia -m 750 /srv/wpia/media"
    )
    code_dir = "-m 750 /srv/wpia/wpia-api"
    assert f"install -d -o wpia -g wpia {code_dir}" in text
    # Never recursive on the media tree: uploaded files keep their own modes.
    assert not re.search(r"(chown|chmod) -R[^\n]*/srv/wpia/media", text)


def test_privileged_script_restores_the_vhost_when_nginx_t_fails():
    """Review Focus 2: a broken vhost never replaces the working one."""
    text = _read(PRIVILEGED)
    m = re.search(r"if nginx -t; then(.*?)\n    fi\n", text, re.S)
    assert m, "nginx -t branch not found"
    failure = m.group(1).split("else", 1)[1]
    assert 'mv -f "$VHOST.deploybak" "$VHOST"' in failure
    assert "exit 1" in failure
    assert 'cp -a "$VHOST" "$VHOST.deploybak"' in text


def test_ssm_deploy_script():
    text = _read(DEPLOY / "ssm-deploy.sh")
    assert "set -euo pipefail" in text and "umask 027" in text
    assert "\nPYTHON=/usr/bin/python3.14\n" in text
    assert '"$PYTHON" -m venv' in text
    assert "python3.12" not in text
    assert "--require-hashes --no-deps -r" in text
    assert "pip check" in text
    assert "manage.py migrate --noinput" in text
    assert "manage.py check --deploy --fail-level ERROR" in text
    code = "\n".join(_directives(text))
    assert "collectstatic" not in code
    # literal .env parsing, never sourced
    assert not re.search(r"^\s*(source|\.)\s+\S*\.env", code, re.M)
    assert 'load_env "$ENV_FILE"' in text
    assert '[ "$NEW" = "$APP/.bundle-new" ]' in text
    # migrate and check run BEFORE the swap (Review Focus 2: old code keeps serving).
    assert text.index("manage.py migrate") < text.index("# --- 4. Swap")


VHOST = DEPLOY / "nginx" / "wpia-api.foxugly.com"


def test_vhost_proxies_to_8016_with_tls_and_headers():
    text = _read(VHOST)
    assert "listen 443 ssl http2;" in text
    assert "server_name wpia-api.foxugly.com;" in text
    assert "proxy_pass http://127.0.0.1:8016;" in text
    assert "proxy_set_header X-Forwarded-Proto $scheme;" in text
    assert "Strict-Transport-Security" in text
    assert 'X-Content-Type-Options "nosniff"' in text
    assert "/etc/letsencrypt/live/foxugly.com/fullchain.pem" in text
    assert "/var/log/nginx/wpia-api-access.log" in text
    assert "location ^~ /api/v1/auth/" in text
    assert "client_max_body_size 1m;" in text
    assert "limit_req_zone $binary_remote_addr zone=wpia_auth:10m rate=30r/m;" in text
    assert set(re.findall(r"zone=(\w+)", text)) == {"wpia_auth"}


def _location(text: str, prefix: str) -> str:
    m = re.search(r"location " + re.escape(prefix) + r" \{(.*?)\n    \}", text, re.S)
    assert m, f"location {prefix} not found"
    return m.group(1)


def test_vhost_never_serves_the_rulebooks():
    code = "\n".join(_directives(_read(VHOST)))
    assert "media" not in code and "alias" not in code and "root " not in code


def test_vhost_streams_the_answers_only():
    text = _read(VHOST)
    ask = _location(text, "= /api/v1/ask/")
    assert "proxy_buffering off;" in ask and "proxy_read_timeout 180s;" in ask
    assert "\n".join(_directives(text)).count("proxy_buffering") == 1


def test_vhost_takes_a_rulebook_on_its_routes_only():
    text = _read(VHOST)
    upload = _location(text, "~ ^/api/v1/admin/versions/(preview/)?$")
    assert "client_max_body_size 31m;" in upload
    assert text.count("client_max_body_size") == 2


def test_old_conversations_are_purged_every_night():
    lines = _directives(_read(SYSTEMD / "wpia-purge.service"))
    for directive in (
        "User=wpia",
        "EnvironmentFile=/run/wpia/.env",
        "NoNewPrivileges=yes",
        "ProtectSystem=full",
    ):
        assert directive in lines, directive
    python = "/srv/wpia/wpia-api/.venv/bin/python"
    assert f"ExecStart={python} manage.py purge_conversations" in lines
    assert "Persistent=true" in _directives(_read(SYSTEMD / "wpia-purge.timer"))
    assert "systemctl enable --now wpia-purge.timer" in _read(PRIVILEGED)


def test_vhost_auth_location_is_rate_limited():
    auth = _location(_read(VHOST), "^~ /api/v1/auth/")
    assert "limit_req zone=wpia_auth burst=20 nodelay;" in auth
    assert "limit_req_status 429;" in auth


def test_cloudshell_scripts_target_wpia():
    iam = _read(DEPLOY / "iam-cloudshell.sh")
    for needle in (
        "1488274648",
        "1488274788",
        "362629935151",
        "i-0fe664678563bae5f",
        "wpia-deploy",
        "wpia-frontend-deploy",
        "builds/wpia-api/*",
        "builds/wpia-frontend/*",
        "SsmReadFleetAppConfig",
        "INSTANCE_POLICY=foxugly-fleet-app-config",
        "INSTANCE_ROLE=foxugly-fleet-ec2",
        'parameter/wpia/prod",',
        'parameter/wpia-frontend/prod",',
        "parameter/wpia/prod/*",
        "parameter/wpia-frontend/prod/*",
    ):
        assert needle in iam, needle
    assert "create-policy" not in iam
    ssm = _read(DEPLOY / "ssm-cloudshell.sh")
    for needle in (
        "/wpia/prod",
        "/wpia-frontend/prod",
        "generate_once SECRET_KEY",
        "generate_once WPIA_MFA_ENCRYPTION_KEY",
        "generate_once DB_PASSWORD",
        "put_secret GRAPH_CLIENT_SECRET",
        "put_secret TURNSTILE_SECRET_KEY",
        "put_secret ANTHROPIC_API_KEY",
        "put_secret VOYAGE_API_KEY",
        '"$P/STATE"                "PROD"',
        '"$P/ALLOWED_HOSTS"        "wpia-api.foxugly.com"',
        "SPA=https://wpia.foxugly.com",
        '"$P/CSRF_TRUSTED_ORIGINS" "$SPA"',
        '"$P/CORS_ALLOWED_ORIGINS" "$SPA"',
        '"$P/FRONTEND_URL"         "$SPA"',
        "redis://127.0.0.1:6379/14",
        '"$P/MEDIA_ROOT"           "/srv/wpia/media"',
        "apps.accounts.mail.GraphEmailBackend",
        "SENDER=hello@foxugly.com",
        '"$P/GRAPH_SENDER"         "$SENDER"',
        '"$P/DEFAULT_FROM_EMAIL"   "$SENDER"',
        '"$P/GRAPH_TENANT_ID"',
        '"$P/GRAPH_CLIENT_ID"',
        '"$P/SENTRY_ENVIRONMENT"   "production"',
        '"$P/SENTRY_DSN"',
        '"$F/API_BASE_URL" "https://wpia-api.foxugly.com"',
        '"$F/TURNSTILE_SITE_KEY"',
        '"$F/SENTRY_ENV"   "production"',
        '"$F/SENTRY_DSN"',
    ):
        assert needle in ssm, needle
    # Secrets are SecureString prompts with no echo, never a String.
    for secret in ("GRAPH_CLIENT_SECRET", "TURNSTILE_SECRET_KEY"):
        assert f'read -r -s -p "{secret}' in ssm, secret
        assert f'put_string "$P/{secret}"' not in ssm, secret


BASH = shutil.which("bash")


@pytest.mark.skipif(BASH is None, reason="bash not available")
@pytest.mark.parametrize("script", sorted(p.name for p in DEPLOY.glob("*.sh")))
def test_shell_scripts_parse(script):
    res = subprocess.run(
        [BASH, "-n", str(DEPLOY / script)], capture_output=True, text=True
    )
    assert res.returncode == 0, res.stderr


def test_there_are_shell_scripts_to_check():
    names = {p.name for p in DEPLOY.glob("*.sh")}
    assert {
        "fetch-env-from-ssm.sh",
        "wpia-deploy-privileged.sh",
        "ssm-deploy.sh",
        "iam-cloudshell.sh",
        "ssm-cloudshell.sh",
        "cloudshell-setup.sh",
        "run-on-box.sh",
        "box-setup.sh",
        "github-setup.sh",
    } <= names


def test_the_box_bootstrap_never_handles_the_db_password_in_clear():
    """Read from SSM on the box, sent to PostgreSQL as a SCRAM verifier through the
    environment: never typed, printed, written to a file or put on a command line."""
    code = "\n".join(_directives(_read(DEPLOY / "box-setup.sh")))
    assert "ssm_value /wpia/prod/DB_PASSWORD" in code
    assert "\\getenv verifier VERIFIER" in code
    assert "ALTER ROLE wpia LOGIN PASSWORD :'verifier';" in code
    assert "--preserve-env=VERIFIER" in code
    assert "PASSWORD '" not in code
    assert not re.search(r"echo[^\n]*\$(PW|SECRET|VERIFIER)", code)
    # The instance role, never root's static keys (OPERATIONS.md section 3.19).
    assert "AWS_SHARED_CREDENTIALS_FILE=/dev/null AWS_CONFIG_FILE=/dev/null" in code
    # apt must not restart PostgreSQL or Redis (section 3.29).
    assert "NEEDRESTART_SUSPEND=1" in code


def test_the_box_setup_keeps_the_layout_of_the_deploy():
    code = "\n".join(_directives(_read(DEPLOY / "box-setup.sh")))
    dirs = "/srv/wpia/wpia-api /srv/wpia/media"
    assert f"install -d -o wpia -g wpia -m 750 {dirs}" in code
    assert "--shell /usr/sbin/nologin wpia" in code
    assert "www-data" not in code
    assert "CREATE EXTENSION IF NOT EXISTS vector;" in code
    assert "createsuperuser --noinput --email" in code


def test_the_scram_verifier_is_what_postgresql_expects():
    """RFC 5803 form, checked against PostgreSQL's algorithm."""
    import base64
    import hashlib
    import hmac
    import os

    text = _read(DEPLOY / "box-setup.sh")
    start = text.index("python3 - <<'PY'\n") + len("python3 - <<'PY'\n")
    code = text[start : text.index("\nPY\n", start)]
    out = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "PW": "secret"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    m = re.fullmatch(r"SCRAM-SHA-256\$4096:([^$]+)\$([^:]+):(.+)", out)
    assert m
    salted = hashlib.pbkdf2_hmac("sha256", b"secret", base64.b64decode(m[1]), 4096)
    client = hmac.new(salted, b"Client Key", "sha256").digest()
    assert base64.b64decode(m[2]) == hashlib.sha256(client).digest()
    server = hmac.new(salted, b"Server Key", "sha256").digest()
    assert base64.b64decode(m[3]) == server


def test_the_cloudshell_setup_runs_every_step_in_order():
    text = _read(DEPLOY / "cloudshell-setup.sh")
    assert "STEPS=(preflight dns iam ssm box verify)" in text
    assert "54.229.220.110" in text and "i-0fe664678563bae5f" in text
    # A record that exists with another value is never overwritten.
    assert '\\"Action\\":\\"CREATE\\"' in text and "UPSERT" not in text


def test_github_setup_mirrors_the_fleet_settings():
    text = _read(DEPLOY / "github-setup.sh")
    assert "setup wpia-api wpia-deploy test pip-audit" in text
    assert "setup wpia-frontend wpia-frontend-deploy test drift" in text
    assert '"enforce_admins": False' in text
    assert '"protected_branches": true' in text
    # The PAT is typed by the owner, never written by the script.
    assert "gh secret set DEPENDABOT_AUTOMERGE_TOKEN --app dependabot" in text
    for line in text.splitlines():
        if "DEPENDABOT_AUTOMERGE_TOKEN" in line:
            assert "--body" not in line, line


# --- gunicorn arguments of the unit (final review, item 1) ---------------------

UNIT_ARGS = DEPLOY / "unit_exec_args.py"

# gunicorn.config imports grp/pwd and calls os.geteuid at import time: neither
# exists on Windows. The parser itself is portable, so stub them in a child
# process (never in the test process) to run the real argparser everywhere.
_PARSE = """
import json, os, sys, types
if os.name != "posix":
    for name in ("grp", "pwd", "fcntl"):
        sys.modules.setdefault(name, types.ModuleType(name))
    os.geteuid = os.getegid = lambda: 0
from gunicorn.config import Config
Config().parser().parse_args(json.loads(sys.argv[1]))
"""


def _gunicorn_args() -> list[str]:
    res = subprocess.run(
        [
            sys.executable,
            str(UNIT_ARGS),
            str(SYSTEMD / "wpia-gunicorn.service"),
            "gunicorn",
        ],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    return res.stdout.splitlines()


def test_unit_exec_args_extracts_the_gunicorn_arguments():
    args = _gunicorn_args()
    assert args[0] == "--no-control-socket"
    assert args[-1] == "config.wsgi:application"
    assert "--bind" in args and "127.0.0.1:8016" in args


def test_gunicorn_accepts_the_unit_arguments():
    """The pinned gunicorn parses ExecStart's arguments (23.x rejected one)."""
    res = subprocess.run(
        [sys.executable, "-c", _PARSE, json.dumps(_gunicorn_args())],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr[-2000:]


def test_ci_checks_the_gunicorn_config_from_the_unit():
    ci = _read(DEPLOY.parent / ".github" / "workflows" / "ci.yml")
    extract = "deploy/unit_exec_args.py deploy/systemd/wpia-gunicorn.service gunicorn"
    assert extract in ci
    assert 'python -m gunicorn --check-config "${args[@]}"' in ci
