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

## Interprétations

Une interprétation complète le règlement ; elle est liée à un ou plusieurs articles d'une
même version. Seules les interprétations **validées** sont lues par les réponses.

- **Brouillon de Claude** : sur une question « À traiter » ou un signalement, l'admin écrit
  sa correction ; Claude rédige un brouillon (texte + articles) à partir de la question, de
  la réponse et des articles cités. L'admin le relit, le corrige, puis le valide.
- **Nouvelle édition** : quand une version est remplacée par une version active de la même
  source et langue, ses interprétations passent « À reporter ». L'admin compare les textes
  des articles (modifié / identique / absent), puis reporte (copie liée aux nouveaux
  articles) ou archive. Jamais de report automatique : la règle a pu changer.
  - Un numéro absent ou un article réécrit : les articles les plus proches par le sens
    sont proposés (embeddings déjà stockés, aucun appel payant) ; cochés d'office au-delà
    de `CARRY_TICK_SIMILARITY` (0,8), proposés au-delà de `CARRY_SUGGEST_SIMILARITY` (0,5).
  - Les numéros d'articles cités dans le texte (« article 16.3.2 », « art. 5 »,
    « 16.3.2 ») sont repérés ; l'écran propose de les mettre à jour.
  - « Proposer une mise à jour (Claude) » : Claude réécrit l'interprétation pour les
    nouveaux textes ; c'est un brouillon (coût `carry`) ; l'ancienne reste « À reporter »
    jusqu'à sa validation. Reporter à la main ou archiver supprime ce brouillon.
- **Historique** : chaque création, modification, validation, report et archivage garde
  une révision (titre, texte, articles, statut, auteur, date), jamais modifiée.

## Compte de vérification visuelle

`manage.py test_admin on --password-stdin | off | status` : superadmin
`visual-check@wpia.invalid`, pour regarder les écrans de production. Le mot de passe
arrive sur l'entrée standard uniquement ; `off` coupe aussi ses sessions
(`deploy/README.md`).

## Importer un règlement

Le **Markdown** est préférable au PDF : le texte barré (« non applicable en Belgique »)
disparaît à la lecture d'un PDF. Relire d'abord la liste des articles :

    manage.py ingest_rules data/sources/x.md --source frbn --edition 2030 --language fr --dry-run

## Évaluer la recherche

`eval/questions.yaml` : une quarantaine de questions (fr, nl, en ; arbitres, joueurs,
entraîneurs ; numéros d'articles ; quelques hors sujet) avec, par source, les numéros des
articles attendus — **jamais de texte des règlements**. La clé d'une source est son slug
(`frbn`, `world-aquatics`) ; `--source world-aquatics=wa` si le slug en base diffère.

Le rapport (Markdown) donne le rappel@k et le MRR (rang réciproque moyen) au total, par
langue et par source, puis, avec les embeddings, la distribution des distances cosinus
(articles attendus, autres résultats, hors sujet) et un `SEARCH_MAX_DISTANCE` suggéré
(95 % des articles attendus sous le seuil). Sous un seuil (`--min-recall 0.8`,
`--min-mrr 0.6`, appliqués au total et à chaque groupe), la commande sort en erreur.
Par défaut (`--as-answer`), elle mesure ce qu'une réponse lit : les k premiers résultats
et le même numéro dans les autres règlements (`counterparts`) ; le rapport donne ce mode
et le nombre de passages lus. `--raw-search` mesure la recherche seule (k résultats).

Deux variantes se mesurent avant d'être mises en service :

- `--rerank` : le reclasseur de Voyage (`VOYAGE_RERANK_MODEL`, `rerank-2.5`) trie les
  30 premiers résultats fusionnés ; un article cité par son numéro reste en tête ; si
  Voyage échoue, l'ordre fusionné reste. Environ 0,05 centime par question. En service
  avec `/wpia/prod/SEARCH_RERANK=true` (défaut `false`), seulement si le rappel progresse.
- `--reader-language` : chaque question cherche dans l'édition de sa langue quand un
  règlement l'a (FRBN en néerlandais pour une question en néerlandais), au lieu du
  français d'abord. En service avec `/wpia/prod/SEARCH_READER_LANGUAGE=true` (défaut
  `false`) : la langue est lue dans les petits mots de la question
  (`apps/search/language.py`), sinon dans la question d'avant, sinon dans la langue
  de l'interface ; une réponse n'est réutilisée que pour la même édition. Une
  disposition belge s'écrit « FRBN n » en français et « KBZB n » en néerlandais :
  la recherche par numéro et `run_eval` acceptent les deux.

    manage.py run_eval tests/fixtures/questions-fictif.yaml --rules tests/fixtures/extrait-fictif.md
    manage.py run_eval --min-recall 0.8      # eval/questions.yaml, règlements en vigueur
    manage.py run_eval --from-db             # + les questions ajoutées depuis l'administration

« Ajouter au jeu de test » (administration, après « Rejouer la question ») enregistre la
question et ses articles attendus en base (`EvalCase`), jamais dans ce dépôt : `--from-db`
les ajoute à celles du fichier.

La CI ne la lance pas sur les vrais règlements (pas de texte dans le dépôt, Voyage payant :
une quarantaine de requêtes, quelques centimes). **Sur le serveur**, après un import ou une
modification de la recherche, en `wpia` avec la configuration de production
(`deploy/README.md`, « Operations ») :

    sudo systemd-run --quiet --pipe --wait --collect --uid=wpia --gid=wpia       -p EnvironmentFile=/run/wpia/.env -p WorkingDirectory=/srv/wpia/wpia-api       -p UMask=0027       /srv/wpia/wpia-api/.venv/bin/python manage.py run_eval --min-recall 0.8; echo "exit $?"

Un nouveau seuil se règle dans SSM (`/wpia/prod/SEARCH_MAX_DISTANCE`), puis
`wpia-env-fetch` et `wpia-gunicorn` sont redémarrés (`deploy/README.md`, « Secret rotation »).
Claude n'est appelé (payant) qu'avec `--answers --user <e-mail>`.
