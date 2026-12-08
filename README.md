# wpia-api

API de **WPIA**, assistant de référence sur le règlement du water-polo : il répond en
français, uniquement à partir des textes officiels importés, et cite les articles.

Django / DRF, PostgreSQL + pgvector. Interface : `wpia-frontend`.

## Développement (Windows)

    docker compose up -d
    py -3.14 -m venv .venv
    .venv/Scripts/python -m pip install --require-hashes --no-deps -r requirements.txt
    .venv/Scripts/python -m pip install -r requirements-dev.txt
    $env:STATE='DEV'; $env:DB_PORT='5433'; $env:DB_PASSWORD='wpia'
    .venv/Scripts/python manage.py migrate
    .venv/Scripts/python manage.py createsuperuser
    .venv/Scripts/python -m pytest -q

Les variables sont listées dans `.env.example` ; l'application lit l'environnement du
processus. Les PDF des règlements vont dans `data/sources/`, ignoré par git.
