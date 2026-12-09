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

## Importer un règlement

Le **Markdown** est préférable au PDF : le texte barré (« non applicable en Belgique »)
disparaît à la lecture d'un PDF. Relire d'abord la liste des articles :

    manage.py ingest_rules data/sources/x.md --source frbn --edition 2030 --language fr --dry-run

## Évaluer la recherche

    manage.py run_eval --rules tests/fixtures/extrait-fictif.md   # extrait inventé
    manage.py run_eval data/questions.yaml                        # règlements en vigueur

Claude n'est appelé (payant) qu'avec `--answers --user <e-mail>`.
