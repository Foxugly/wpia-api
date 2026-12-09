# wpia-api.foxugly.com: nginx reverse proxy to gunicorn (127.0.0.1:8016).
#
# Installed by the deploy from root's mirror (wpia-deploy-privileged.sh) as
# /etc/nginx/sites-available/wpia-api.foxugly.com, symlinked into
# sites-enabled, checked by `nginx -t` before the reload (rollback to .deploybak
# otherwise). Edit this file in the repo, never on the box.
#
# Ported from Fleet_server's fleet-api.foxugly.com. TLS uses the shared wildcard
# lineage `foxugly.com`, never a per-subdomain certbot cert (§3.6).
# No /static/, /admin/ or /media/: the imported rulebooks (/srv/wpia/media,
# wpia:wpia 750) are under copyright and never served as files.

# --- http context (this file is included through sites-enabled) --------------
# Names prefixed `wpia_`: zones are global to nginx (FoxHouse style, so the
# vhost and its zone are installed and rolled back as one file).
# /api/v1/auth/ (login, TOTP, refresh, register, password reset...): a coarse
# per-IP ceiling in front of the DRF throttles, which stay the fine-grained
# guard. 30 r/min with a burst of 20 never bites a human.
limit_req_zone $binary_remote_addr zone=wpia_auth:10m rate=30r/m;

server {
    listen 80;
    server_name wpia-api.foxugly.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name wpia-api.foxugly.com;

    ssl_certificate     /etc/letsencrypt/live/foxugly.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/foxugly.com/privkey.pem;
    include             /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam         /etc/letsencrypt/ssl-dhparams.pem;

    # The only source of HSTS for this vhost: Django sends none
    # (SECURE_HSTS_SECONDS = 0, config/settings.py), so the header goes out once.
    # nginx does not merge add_header across levels: no location sets one.
    add_header Strict-Transport-Security "max-age=63072000; includeSubDomains; preload" always;
    add_header X-Content-Type-Options "nosniff" always;

    # JSON API.
    client_max_body_size 1m;

    gzip on;
    gzip_vary on;
    gzip_proxied any;
    gzip_comp_level 6;
    gzip_min_length 1024;
    gzip_types text/plain application/json application/vnd.oai.openapi;

    location ^~ /api/v1/auth/ {
        limit_req zone=wpia_auth burst=20 nodelay;
        limit_req_status 429;

        proxy_pass http://127.0.0.1:8016;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_redirect off;
    }

    # An answer, sent piece by piece (server-sent events). The search and Claude's
    # first words can take a while: no cut before 180 s of silence.
    location = /api/v1/ask/ {
        proxy_buffering off;
        proxy_read_timeout 180s;

        proxy_pass http://127.0.0.1:8016;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_redirect off;
    }

    # « Rejouer la question »: a whole answer, waited for by the superadmin.
    location = /api/v1/admin/replay/ {
        proxy_read_timeout 180s;

        proxy_pass http://127.0.0.1:8016;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_redirect off;
    }

    # Rulebook import and its preview: the app caps a file at 30 MB.
    location ~ ^/api/v1/admin/versions/(preview/)?$ {
        client_max_body_size 31m;

        proxy_pass http://127.0.0.1:8016;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_redirect off;
    }

    # API (/api/v1/), /health/. No Celery: mails and embeddings run on background
    # threads, never in the request.
    location / {
        proxy_pass http://127.0.0.1:8016;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_redirect off;
    }

    access_log /var/log/nginx/wpia-api-access.log;
    error_log  /var/log/nginx/wpia-api-error.log;
}
