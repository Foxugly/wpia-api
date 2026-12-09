# Mise en ligne de WPIA

Procédure complète, dans l'ordre, de rien jusqu'aux premiers utilisateurs. Le détail
technique (ce que fait chaque déploiement, l'exploitation) est dans `README.md`.

**Règle : tous les prérequis d'abord, la fusion en dernier.** Fusionner les pull requests de
déploiement (`wpia-api#8` puis `wpia-frontend#5`) *est* la mise en ligne. Ne rien laisser
« à remplir plus tard » dans SSM.

**Aucune valeur secrète ne passe par le chat ni par un fichier.** Les clés se tapent dans
CloudShell (sans écho) ou sont générées dans AWS. Le mot de passe de la base est généré
dans SSM et lu par le serveur lui-même : personne ne le voit.

## Vue d'ensemble

| Phase | Quoi | Qui | Où | Durée |
|---|---|---|---|---|
| A | Clés et comptes externes : Anthropic, Voyage, Turnstile, Sentry | toi | navigateur | 20 min |
| B | Mail : application Entra + droit Exchange + SSM | toi | PC, PowerShell | 10 min |
| C | AWS et serveur : DNS, IAM, SSM, utilisateur, base, contrôles | toi | CloudShell, un script | 15 min |
| D | GitHub : protections, environnement, secrets | Claude (+ toi pour 1 jeton) | PC | 5 min |
| E | Contrôle final avant fusion | Claude | PC | 5 min |
| F | Mise en ligne : API puis interface | Claude, avec ton feu vert | GitHub | 15 min |
| G | Premier compte, règlements, invitations | toi (+ Claude) | navigateur | 30 min |
| H | Surveillance, Fleet, documentation | toi + Claude | navigateur, PR | 15 min |

Pourquoi le mail : WPIA n'a pas d'inscription libre. Les comptes sont créés **sur
invitation** et l'invitation part par mail. Le mail sert aussi au « mot de passe oublié ».
L'envoi passe par Microsoft Graph depuis `hello@foxugly.com`.

---

## A. Clés et comptes externes (toi, navigateur)

Garde chaque valeur dans ton gestionnaire de mots de passe : tu la colleras dans CloudShell
en phase C.

1. **Anthropic** (console.anthropic.com) : crée une clé API nommée « WPIA prod ». Fixe une
   **limite de dépense mensuelle** sur son espace de travail : une boucle ou un abus ne
   coûtera jamais plus que ce plafond.
2. **Voyage AI** (dash.voyageai.com) : crée une clé API « WPIA prod » et vérifie la
   facturation. Elle sert à indexer les règlements et à chaque recherche.
3. **Cloudflare Turnstile** : ajoute un widget « WPIA », mode *Managed*, nom d'hôte
   `wpia.foxugly.com`. Note la **clé de site** (publique) et la **clé secrète**. Elles
   protègent le « mot de passe oublié ». Les deux ou aucune.
4. **Sentry** (organisation `foxugly-srl`) : crée les projets `wpia-backend` (Django) et
   `wpia-frontend` (Angular), et note les deux **DSN**. Claude peut aussi les créer via
   Sentry si tu le lui demandes.

## B. Mail : Entra + Exchange + SSM (toi, PC)

Dans PowerShell 7, depuis `D:\Projects\PycharmProjects\wpia-api` :

```powershell
pwsh -ExecutionPolicy Bypass -File .\deploy\m365-setup.ps1 -Expediteur hello@foxugly.com
```

Le script te demande de te connecter (compte administrateur Microsoft 365), puis :

- crée l'application Entra « WPIA » et un secret valable 24 mois, sans aucune permission
  Graph dans Entra ;
- l'enregistre dans Exchange avec **le seul droit d'envoyer, et seulement depuis
  `hello@foxugly.com`** ;
- écrit `GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID`, `GRAPH_CLIENT_SECRET`, `GRAPH_SENDER`,
  `DEFAULT_FROM_EMAIL` et `EMAIL_BACKEND` dans SSM `/wpia/prod`. Si la CLI AWS du PC n'en a
  pas le droit, il prépare un fichier et affiche la commande à lancer dans CloudShell.

**Note la date d'expiration affichée** : Claude la reportera dans `OPERATIONS.md` (phase H).

## C. AWS et serveur (toi, CloudShell, un seul script)

Ouvre AWS CloudShell en **eu-west-1**, avec ton identité administrateur, puis :

```bash
git clone -b feat/deploy https://github.com/Foxugly/wpia-api.git && cd wpia-api
bash deploy/cloudshell-setup.sh
```

Le script enchaîne six étapes. Il demande confirmation avant chaque changement et s'arrête
à la première erreur. On peut le relancer sans risque, en entier ou étape par étape
(`bash deploy/cloudshell-setup.sh dns`, par exemple).

| Étape | Ce qu'elle fait | Change quelque chose ? |
|---|---|---|
| `preflight` | Bon compte AWS, IP élastique sur la bonne instance ; sur le serveur : port 8016 libre, base Redis 14 vide, Python 3.14, PostgreSQL 16, paquet pgvector disponible, mémoire, connexions PostgreSQL | non |
| `dns` | Enregistrements A `wpia` et `wpia-api.foxugly.com` → `54.229.220.110`. Refuse si l'un existe déjà avec une autre valeur | oui |
| `iam` | Rôles de déploiement `wpia-deploy` et `wpia-frontend-deploy` (liés à chaque dépôt, environnement `production`). Le rôle du serveur peut lire `/wpia/prod` et `/wpia-frontend/prod` (ancienne politique sauvegardée, différence affichée) | oui |
| `ssm` | Génère `SECRET_KEY`, `WPIA_MFA_ENCRYPTION_KEY` et `DB_PASSWORD` (jamais remplacés ensuite). Écrit les valeurs fixes et te demande le reste (tableau ci-dessous) | oui |
| `box` | Sur le serveur : utilisateur Unix `wpia`, dossiers `/srv/wpia`, paquet pgvector (sans redémarrer PostgreSQL), rôle et base `wpia` avec l'extension `vector`. Le mot de passe est lu dans SSM par le serveur | oui |
| `verify` | Relit tout depuis le serveur, avec ses propres droits : chaque valeur SSM présente, connexion à la base, et **chaque clé essayée** (jeton Graph, clé Claude, clé Voyage, secret Turnstile), DNS, dossiers. N'affiche aucun secret | non |

Réponses à l'étape `ssm` (Entrée = garder la valeur existante) :

| Question | Réponse |
|---|---|
| `GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID`, `GRAPH_CLIENT_SECRET` | Entrée (écrits en phase B) |
| `TURNSTILE_SECRET_KEY` | clé secrète Turnstile (A3) |
| `ANTHROPIC_API_KEY` | clé Anthropic (A1) |
| `VOYAGE_API_KEY` | clé Voyage (A2) |
| `TURNSTILE_SITE_KEY` | clé de site Turnstile (A3) |
| `SENTRY_DSN` de `wpia-backend`, puis de `wpia-frontend` | les deux DSN (A4) |

**Fin de la phase C** : l'étape `verify` doit finir par `All good.`. Sinon, corrige la ligne
`FAIL` (souvent une clé mal collée : relance `bash deploy/cloudshell-setup.sh ssm`, puis
`verify`). Envoie-moi juste la sortie de `verify` : elle ne contient aucun secret.

## D. GitHub (Claude, PC)

Claude lance `bash deploy/github-setup.sh`. Pour chacun des deux dépôts :

- alertes Dependabot et correctifs de sécurité, analyse CodeQL ;
- `main` protégée : les tests CI sont obligatoires (`test` et `pip-audit` pour l'API, `test`
  et `drift` pour l'interface), les administrateurs restent exemptés comme partout ;
- environnement `production` réservé aux branches protégées, avec `AWS_DEPLOY_ROLE_ARN`
  et `EC2_INSTANCE_ID`.

Pour toi, deux gestes dans GitHub :

1. **Jeton de fusion automatique** : le script ne peut pas le taper à ta place. Dans ton
   propre terminal :
   `gh secret set DEPENDABOT_AUTOMERGE_TOKEN --app dependabot -R Foxugly/wpia-api`, puis la
   même chose avec `-R Foxugly/wpia-frontend`. Colle le jeton personnel déjà utilisé par
   les autres dépôts. S'il est limité à certains dépôts, ajoute d'abord les deux dépôts WPIA
   dans ses réglages.
2. **Jeton `fleet-read`** (réglages GitHub › Developer settings › jetons à accès fin) :
   ajoute `wpia-api` et `wpia-frontend` à ses dépôts, sinon Fleet ne les verra pas.

## E. Contrôle final avant fusion (Claude)

- La sortie de `verify` : tout en `ok`.
- `gh secret list --env production` sur les deux dépôts, et les protections de `main`.
- Les deux noms DNS répondent `54.229.220.110` depuis le PC.
- Les deux pull requests de déploiement sont à jour avec `main` et leur CI est verte.

Claude te donne alors un compte rendu et **attend ton feu vert**.

## F. Mise en ligne (Claude, après ton feu vert)

1. **Fusion de `wpia-api#8`** : la CI tourne, puis le déploiement. Celui-ci installe les
   services, le site nginx, l'environnement Python, fait les migrations et démarre l'API.
   Il se termine par un contrôle de `https://wpia-api.foxugly.com/health/`, qui doit
   renvoyer la version déployée.
2. Contrôles sur le serveur (lecture seule) : services durcis, droits des fichiers,
   `.env` illisible par les autres sites, minuterie de purge active (liste dans `README.md`,
   « After going live »).
3. **Fusion de `wpia-frontend#5`** : construction, publication, contrôle de
   `https://wpia.foxugly.com/` (configuration et version présentes).

Toujours l'API d'abord : l'interface l'appelle dès son chargement.

En cas d'échec, l'ancienne version (ici : rien) continue de tourner. On corrige et on relance
le déploiement. Pour revenir en arrière, on annule le commit sur `main` (voir `README.md`).

## G. Premier compte et contenu

1. **Compte administrateur** (Claude ou toi, CloudShell) :
   `bash deploy/cloudshell-setup.sh admin <ton-adresse>`. Le compte est créé **sans mot de
   passe**.
2. **Toi** : sur `https://wpia.foxugly.com`, « Mot de passe oublié » avec cette adresse. Le
   mail qui arrive prouve que tout fonctionne : Graph, Turnstile, liens vers l'interface.
   Choisis ton mot de passe, puis configure la double authentification (application TOTP).
3. **Toi**, dans « Administration » :
   - crée les sources (World Aquatics, FRBN, Water Polo 4s) ;
   - importe chaque règlement **en Markdown, pas en PDF** (le texte barré se perd dans un
     PDF) ; les fichiers sont dans `data/sources/` sur le PC ;
   - vérifie l'aperçu (nombre d'articles, sections), lance l'indexation, attends qu'elle
     soit complète, puis active la version.
4. **Toi** : pose quelques questions dont tu connais la réponse, et vérifie les citations.
5. **Facultatif (Claude)** : `run_eval` sur le serveur (README, « Évaluer la recherche »),
   pour vérifier la recherche et régler le seuil `SEARCH_MAX_DISTANCE` à partir de
   `eval/questions.yaml`.
6. **Toi** : dans « Formules », vérifie les limites (Gratuit 5, Starter 10, Pro 50, Ultimate
   illimité par jour). Les visiteurs s'inscrivent seuls (formule par défaut) ; tu changes la
   formule d'un compte dans « Utilisateurs », avec une date de fin facultative. Tu peux aussi
   inviter. Le plafond global `ASK_DAILY_GLOBAL` (500 par jour, SSM) protège la facture.

## H. Surveillance, Fleet, documentation

- **Toi, UptimeRobot** : un moniteur par adresse publique.
  - `https://wpia-api.foxugly.com/health/`, mot-clé `"status": "ok"` ;
  - `https://wpia.foxugly.com/`, mot-clé `__WPIA__`.
- **Toi, Fleet** (« Inventaire », TOTP), nouvelle application :

  | Champ | Valeur |
  |---|---|
  | slug | `wpia` |
  | repos | `Foxugly/wpia-api`, `Foxugly/wpia-frontend` |
  | vhosts | `wpia-api.foxugly.com`, `wpia.foxugly.com` |
  | health_path | `/health/` |
  | sentry_projects | les deux noms de projet Sentry de A4 |
  | python_locks | `Foxugly/wpia-api:requirements.txt` |
  | npm_locks | `Foxugly/wpia-frontend:package-lock.json` |
  | deployed | oui |
  | actions_allowed | non |

- **Claude**, une PR sur `foxugly-ops` puis la copie sur le serveur : `OPERATIONS.md` (§2 bloc
  wpia, §3.4 port 8016 et Redis 14 pris, prochains libres 8017 et 15, §3.11 tableau des
  dépôts, date d'expiration du secret Entra). Ensuite les tableaux des `CLAUDE.md` et la
  mémoire.

## Abandon ou retour en arrière complet

Dans cet ordre : désactiver le déploiement (ne pas fusionner, ou annuler sur `main`), arrêter
et désactiver `wpia-gunicorn` et `wpia-purge.timer`, retirer le site nginx, **supprimer les
deux enregistrements DNS** (sinon ils pointent vers un site disparu), puis les rôles IAM, les
paramètres SSM, la base et l'utilisateur. Rien de tout ça ne touche aux autres sites.
