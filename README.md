# Tikali — déploiement VPS

Configurations de déploiement de l'application **Tikali** (billetterie en ligne) :

| Composant | Dépôt | Rôle |
|---|---|---|
| Frontend | `dmplusdev-repo/tikali-frontend` | React 18 + Vite 5, PWA, servi par nginx sur le port 80 |
| Backend | `dmplusdev-repo/tikali-backend` | Spring Boot 4.2, Java 25, PostgreSQL 16, Flyway, port interne 8080 |
| Déploiement | ce dépôt | docker-compose, Dockerfiles, nginx, Traefik, `deploy-apps.py` |

Le script [deploy-apps.py](deploy-apps.py) déploie tout sur un VPS vierge :
utilisateur, Docker, pare-feu, Traefik (HTTPS automatique), clone des trois
dépôts privés, construction des images **depuis les sources sur le VPS**,
génération du `.env`, routage des domaines et mise à jour des secrets GitHub.

Le frontend est servi sur `test.tikali.cc` et l'API sur `api.tikali.cc` (deux
routes Traefik). Le navigateur appelle donc l'API en cross-origin :
`CORS_ALLOWED_ORIGINS` doit contenir `https://test.tikali.cc` et
`VITE_API_URL` vaut `https://api.tikali.cc`. Le relais nginx `/api/` reste
disponible pour un usage même-origine ou local. Les fichiers envoyés (pièces
KYC, affiches, stories) sont stockés dans un volume Docker persistant ; FFmpeg
est installé dans l'image backend pour le réencodage des vidéos de stories.
Il n'y a **pas d'images GHCR** : toutes les images sont construites localement
sur le VPS.

## 1. Prérequis

- Python 3 + `pyyaml` + `pynacl` sur la machine qui lance le déploiement :
  ```bash
  pip3 install pyyaml pynacl --break-system-packages
  ```
- Une clé SSH locale autorisée sur le VPS (`vps.local_ssh_key`). Son fichier
  public `.pub` doit exister à côté de la clé privée.
- Pour le pipeline GitHub Actions, une clé dédiée désignée par
  `vps_ssh_private_key_path` (ex. `~/.ssh/tikali_deploy_key`), avec son `.pub`
  à côté. Le script installe automatiquement les clés publiques dans
  `/home/<deploy_user>/.ssh/authorized_keys`. Créer la paire si besoin :
  ```bash
  ssh-keygen -t ed25519 -f ~/.ssh/tikali_deploy_key
  ```
- Un token GitHub pour enregistrer les deploy keys et les secrets. Les dépôts
  `tikali-deploy`, `tikali-backend` et `tikali-frontend` sont privés : ce token
  est obligatoire. En PAT classique : scope `repo`, plus `workflow` si tu dois
  pousser `.github/workflows/deploy.yml`. En fine-grained :
  `Administration: Read and write` (deploy keys) et
  `Secrets: Read and write` sur les trois dépôts, plus `Contents: Read` et
  `Workflows: Read and write` pour le fichier de CI.
- Optionnel : tokens API Hostinger. `hostinger.api_token` (compte du VPS) pour
  le pare-feu (22/80/443) et, à défaut, le DNS ; `hostinger.dns_token` (compte
  qui possède le domaine) pour créer les enregistrements A automatiquement si
  le domaine est sur un autre compte.
- Sur le VPS : Docker Engine et un plugin `docker compose` récent (le
  `docker-compose.override.yml` généré utilise `ports: !reset`). Le script
  installe Docker s'il est absent.

## 2. Configuration

```bash
cp vps-config.example.yml vps-config.yml
chmod 600 vps-config.yml
# éditer : IP du VPS, domaines, token GitHub, numéro/ mot de passe admin...
python3 deploy-apps.py vps-config.yml
```

`vps-config.yml` contient des secrets : il est ignoré par git.

Configuration de l'exemple : frontend sur `https://test.tikali.cc`, API sur
`https://api.tikali.cc`, avec `tikali.cc` comme domaine racine. Pour passer plus
tard le frontend en production sur `tikali.cc`, remplacer `test.tikali.cc` par
`tikali.cc` dans `apps[].domain`, la route `web`, `PUBLIC_WEB_URL` et
`CORS_ALLOWED_ORIGINS` ; la route API peut rester sur `api.tikali.cc`.

Les enregistrements DNS A sont créés automatiquement si
`hostinger.dns_token` (ou `hostinger.api_token` à défaut) et `root_domain` sont
renseignés, sinon à créer dans hPanel.

### Domaine acheté sur un autre compte Hostinger

Le domaine peut rester sur son compte d'origine : il suffit de pointer son DNS
vers l'IP du VPS. Deux possibilités :

1. **DNS manuel (le plus simple)** : dans le hPanel du compte qui possède le
   domaine, ouvrir la zone DNS de `tikali.cc` et ajouter un enregistrement `A`
   pour le sous-domaine `test` **et** pour `api`, tous deux vers l'IP publique
   du VPS (`@` pour le domaine racine). Laisser `hostinger.api_token` et
   `hostinger.dns_token` vides. Ouvrir les ports 22/80/443 dans le pare-feu du
   compte qui héberge le VPS.
2. **DNS automatique** : créer un token API dans le compte Hostinger qui possède
   le domaine et le renseigner dans `hostinger.dns_token`. Le token du compte du
   VPS (pare-feu) reste dans `hostinger.api_token`. Le script crée alors les
   enregistrements A tout seul pour chaque route : avec `root_domain:
   "tikali.cc"`, `test.tikali.cc` et `api.tikali.cc`, il crée les enregistrements
   `A` pour `test` et `api`.

Ne pas changer les serveurs de noms si le DNS reste géré chez Hostinger. Traefik
obtient le certificat HTTPS automatiquement une fois le DNS propagé et les ports
80/443 ouverts.

Le premier administrateur est créé au démarrage du backend à partir de
`ADMIN_WHATSAPP`, `ADMIN_PASSWORD` et `ADMIN_EMAIL`. Change le mot de passe
après la première connexion, et laisse ces variables vides ensuite si le
compte existe déjà.

## 3. Ce que fait un déploiement

Sur le VPS, l'arborescence obtenue est :

```
/home/deploy/apps/tikali/
├── deploy/      # ce dépôt (docker-compose.yml, Dockerfiles, nginx, override Traefik)
├── backend/     # clone de tikali-backend
└── frontend/    # clone de tikali-frontend
```

1. Une clé de déploiement **par dépôt** est générée et enregistrée sur GitHub
   (GitHub refuse la même clé sur plusieurs dépôts).
2. Les trois dépôts sont clonés / mis à jour (`reset --hard` sur l'upstream).
3. `backend.Dockerfile`, `frontend.Dockerfile`, `nginx.conf` et les
   `.dockerignore` sont copiés dans les contextes de build sous le nom
   `Dockerfile.tikali` (sans écraser un éventuel Dockerfile du dépôt source).
4. `.env` est construit depuis `apps[].env` **uniquement s'il n'existe pas**.
   Les valeurs `"auto"` deviennent des secrets alphanumériques générés sur le
   serveur, jamais transmis ni affichés.
5. `docker-compose.override.yml` est généré avec les labels Traefik : le
   `docker-compose.yml` du dépôt n'est jamais modifié. Le port public du
   frontend est retiré (Traefik route le domaine).
6. `docker compose build` puis `up -d` : les images backend et frontend sont
   compilées sur le VPS.
7. Les secrets `VPS_HOST`, `VPS_USER`, `VPS_SSH_KEY` et les secrets
   applicatifs (`apps[].secrets`) sont poussés sur les dépôts backend,
   frontend et deploy.

## 4. Mise à jour continue

Le workflow [`.github/workflows/deploy.yml`](.github/workflows/deploy.yml)
met à jour les trois dépôts par `git pull`, recopie les Dockerfiles, reconstruit
les images et redémarre la stack. Il attend que `backend` et `frontend` soient
réellement `healthy`, sinon il affiche les journaux et fait échouer le
déploiement.

Il se déclenche sur un push sur `main` de ce dépôt, manuellement
(`workflow_dispatch`) ou par `repository_dispatch` (`tikali-backend-updated` /
`tikali-frontend-updated`). Les dépôts `tikali-backend` et `tikali-frontend`
contiennent chacun un workflow `.github/workflows/notify-deploy.yml` qui, à
chaque push sur `main`, envoie cet événement à `tikali-deploy`. Un push sur l'un
des deux dépôts applicatifs déclenche donc automatiquement le déploiement.

Ce workflow applicatif utilise le secret `DEPLOY_DISPATCH_TOKEN` (PAT avec accès
à `tikali-deploy`). `deploy-apps.py` le renseigne automatiquement sur
`tikali-backend` et `tikali-frontend` avec `github.token` ; il peut être
surchargé par un secret dédié dans `apps[].secrets.repo`.

Secrets nécessaires sur `tikali-deploy` (créés par le premier déploiement) :

| Secret | Rôle |
|---|---|
| `VPS_HOST` | Adresse du VPS |
| `VPS_USER` | Utilisateur SSH de déploiement (`deploy`) |
| `VPS_SSH_KEY` | Clé privée SSH de cet utilisateur |

Variable de dépôt optionnelle : `TIKALI_APP_DIR` (défaut
`/home/deploy/apps/tikali`), racine contenant `deploy/`, `backend/` et
`frontend/`.

## 5. Variables d'environnement importantes

Le fichier complet est [`.env.example`](.env.example) ; en production il est
généré depuis `vps-config.yml`.

- `PUBLIC_WEB_URL` (**obligatoire**) : adresse HTTPS publique du frontend.
  Utilisée dans les liens d'e-mails, les liens de partage des stories et les
  liens d'accès des contrôleurs.
- `POSTGRES_PASSWORD`, `JWT_SECRET`, `QR_SECRET` : obligatoires. Le backend
  refuse de démarrer si `JWT_SECRET` ou `QR_SECRET` fait moins de 32 caractères.
  Les valeurs `"auto"` du YAML sont générées en 48 caractères hexadécimaux.
- `ADMIN_WHATSAPP`, `ADMIN_PASSWORD`, `ADMIN_EMAIL` : premier administrateur.
- `NOTIFICATIONS_CHANNEL` / `MAIL_PROVIDER` : `EMAIL` + `log` par défaut
  (codes dans les journaux) ; passer à `smtp` pour un envoi réel.
- `WHATSAPP_PROVIDER` : `log` (défaut) ou `meta`.
- `EBILLING_*` / `SHAP_*` : identifiants Billing Easy. Les URL par défaut
  pointent vers le LAB ; les surcharger pour la production.
- `VITE_API_URL` est **figée au build** : elle vaut ici
  `https://api.tikali.cc`. Après l'avoir modifiée, reconstruire le frontend.
  `CORS_ALLOWED_ORIGINS` doit contenir l'origine du frontend
  (`https://test.tikali.cc`). Pour un déploiement même-origine, mettre `/`
  dans `VITE_API_URL` et laisser `CORS_ALLOWED_ORIGINS` vide.
- `STORAGE_ROOT` et `STORIES_STAGING_DIR` sont fixés dans le compose vers le
  volume persistant `tikali_backend_data`.

## 6. Exploitation

- Journaux : `docker compose logs -f backend` / `frontend`.
- Santé : `docker inspect --format '{{.State.Health.Status}}' $(docker compose ps -q backend)`.
- Mise à jour : relancer le workflow (ou un push sur ce dépôt).
- Retour arrière : se placer sur le commit souhaité dans `backend/` et/ou
  `frontend/` sur le VPS, puis relancer le workflow (ou
  `docker compose build && docker compose up -d`).
- Volumes : `tikali_postgres_data` (base) et `tikali_backend_data` (fichiers).
  `docker compose down` ne les supprime pas ; `docker compose down -v` les
  supprime définitivement.
- Ne pas éditer `docker-compose.override.yml` à la main : il est régénéré.
  Le `.env` n'est jamais écrasé. Pour repartir de zéro :
  `docker compose down -v && rm .env`, puis relancer `deploy-apps.py`.

La supervision Prometheus/Grafana du modèle SIGAP n'est pas reprise : le
backend Tikali n'expose pas d'endpoint de métriques Prometheus (seulement
`/actuator/health` et `/actuator/info`).

## 7. Test local (sans VPS)

Le compose attend les sources dans `../backend` et `../frontend`. En local, les
dépôts s'appellent `tikali-backend` et `tikali-frontend` ; il faut donc copier
les fichiers de build et pointer les contextes :

```bash
cp backend.Dockerfile ../tikali-backend/Dockerfile.tikali
cp backend.dockerignore ../tikali-backend/.dockerignore
cp frontend.Dockerfile ../tikali-frontend/Dockerfile.tikali
cp frontend.dockerignore ../tikali-frontend/.dockerignore
cp nginx.conf ../tikali-frontend/nginx.conf

cp .env.example .env   # renseigner les valeurs obligatoires
FRONTEND_PORT=8080 \
BACKEND_BUILD_CONTEXT=../tikali-backend \
FRONTEND_BUILD_CONTEXT=../tikali-frontend \
docker compose up --build
```

En production, ces copies sont faites automatiquement par `deploy-apps.py` et
par le workflow.
