#!/usr/bin/env python3
"""
deploy-apps.py — Orchestrateur de déploiement multi-applications sur un VPS.

Usage :
    pip3 install pyyaml pynacl --break-system-packages
    python3 deploy-apps.py vps-config.yml

Ce script se connecte en SSH au VPS décrit dans le YAML et, pour chaque
application listée :
  1. S'assure que Traefik (reverse proxy partagé) tourne sur le VPS
  2. Clone/actualise le repo de déploiement de l'app
  3. Clone/actualise les repos SOURCES du backend et du frontend, puis
     construit leurs images Docker directement sur le VPS
  4. Génère les mots de passe .env manquants
  5. Ajoute les labels Traefik (routage par domaine + HTTPS auto) sans
     toucher au docker-compose.yml original de l'app
  6. Démarre les conteneurs
  7. Met à jour les secrets GitHub (VPS_HOST, VPS_USER, VPS_SSH_KEY,
     secrets applicatifs) sur les repos backend/frontend de l'app

Spécificité Tikali : le frontend (React/Vite) et le backend (Spring Boot)
sont construits depuis leurs sources sur le VPS ; le reverse proxy Traefik
assure le routage HTTPS. Les contextes de build sont configurables via .env
(BACKEND_BUILD_CONTEXT / FRONTEND_BUILD_CONTEXT / *_DOCKERFILE).

Ne modifie JAMAIS le docker-compose.yml de l'app : les labels Traefik sont
injectés via un docker-compose.override.yml généré séparément.
"""
import sys
import subprocess
import shlex
import base64
import json
import time
import secrets as pysecrets
import stat
import urllib.request
import urllib.error
from pathlib import Path

# Console Windows (cp1252) : éviter le crash sur les caractères non encodables
# (emoji, flèches) sans changer l'encodage des flux.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:
        pass

try:
    import yaml
except ImportError:
    sys.exit("PyYAML manquant. Lance : pip3 install pyyaml --break-system-packages")


def repo_slug(repo_ref):
    """Normalise une référence de dépôt (URL SSH git@..., HTTPS, ou déjà 'owner/repo') en 'owner/repo'."""
    ref = repo_ref.strip()
    if ref.startswith("git@"):
        ref = ref.split(":", 1)[-1]
    elif ref.startswith("https://") or ref.startswith("http://"):
        ref = ref.split("github.com/", 1)[-1]
    return ref.removesuffix(".git").strip("/")


def repo_ssh_url(repo_ref):
    """Retourne une URL SSH clonable pour une référence 'owner/repo' ou une URL."""
    ref = repo_ref.strip()
    if ref.startswith("git@"):
        return ref
    return f"git@github.com:{repo_slug(ref)}.git"


def urlopen_retry(req, attempts=3, delay=2):
    """urlopen avec quelques tentatives, pour absorber les coupures réseau/SSL transitoires."""
    last_err = None
    for i in range(attempts):
        try:
            return urllib.request.urlopen(req)
        except (urllib.error.URLError, ConnectionError) as e:
            last_err = e
            if isinstance(e, urllib.error.HTTPError):
                raise  # erreur applicative (4xx/5xx) : pas la peine de réessayer, on la propage telle quelle
            if i < attempts - 1:
                print(f"    (réseau instable, nouvelle tentative dans {delay}s...)")
                time.sleep(delay)
    raise last_err


def run_local(cmd):
    print(f"  $ {cmd}")
    subprocess.run(cmd, shell=True, check=True)


def ssh_cmd(vps, remote_cmd, as_user=None, attempts=3, delay=3, log=True):
    """Exécute une commande sur le VPS via SSH (en root par défaut, ou via su - <user>).
    Réessaie automatiquement en cas de coupure de connexion transitoire (code 255)."""
    key = vps["local_ssh_key"]
    host = vps["host"]
    user = vps["ssh_user"]
    if as_user:
        inner = shlex.quote(remote_cmd)
        remote_cmd = f"su - {as_user} -c {inner}"
    # Liste d'arguments (sans shell local) : indispensable sous Windows, où
    # shell=True passe par cmd.exe et casse les quotes POSIX / le || distant.
    args = [
        "ssh", "-i", key,
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=15",
        f"{user}@{host}", remote_cmd,
    ]
    if log:
        print(f"  $ {shlex.join(args)}")
    last_err = None
    for i in range(attempts):
        try:
            subprocess.run(args, check=True)
            return
        except subprocess.CalledProcessError as e:
            last_err = e
            if e.returncode == 255 and i < attempts - 1:
                print(f"    (connexion SSH interrompue, nouvelle tentative dans {delay}s...)")
                time.sleep(delay)
            else:
                raise
    raise last_err


def ssh_capture(vps, remote_cmd, attempts=3, delay=3):
    """Comme ssh_cmd, mais capture et retourne stdout (pour lire une valeur à distance). Avec retry."""
    key = vps["local_ssh_key"]
    host = vps["host"]
    user = vps["ssh_user"]
    args = [
        "ssh", "-i", key,
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=15",
        f"{user}@{host}", remote_cmd,
    ]
    last_err = None
    for i in range(attempts):
        try:
            return subprocess.run(
                args, check=True, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            ).stdout.strip()
        except subprocess.CalledProcessError as e:
            last_err = e
            if e.returncode == 255 and i < attempts - 1:
                print(f"    (connexion SSH interrompue, nouvelle tentative dans {delay}s...)")
                time.sleep(delay)
            else:
                raise
    raise last_err


def ensure_dns_records(hostinger, root_domain, vps_host, full_domains):
    """Crée/actualise les enregistrements A pour chaque sous-domaine listé, via l'API Hostinger.
    N'écrase jamais les autres enregistrements existants (overwrite=false).
    Le token DNS peut venir d'un autre compte Hostinger que celui du VPS
    (hostinger.dns_token), sinon on retombe sur hostinger.api_token."""
    token = hostinger.get("dns_token") or hostinger.get("api_token")
    if not token or not root_domain or not full_domains:
        return

    zone_entries = []
    for domain in full_domains:
        if domain == root_domain:
            sub = "@"
        elif domain.endswith("." + root_domain):
            sub = domain[: -(len(root_domain) + 1)]
        else:
            print(f"    ⚠️  '{domain}' ne se termine pas par root_domain '{root_domain}' — DNS non automatisable pour celui-ci, à créer manuellement.")
            continue
        zone_entries.append({"name": sub, "type": "A", "ttl": 3600, "records": [{"content": vps_host}]})

    if not zone_entries:
        return

    print(f"  Création/mise à jour des enregistrements DNS sur '{root_domain}' ({len(zone_entries)} sous-domaine(s))...")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "curl/8.5.0"}
    body = json.dumps({"overwrite": False, "zone": zone_entries}).encode()
    req = urllib.request.Request(
        f"https://developers.hostinger.com/api/dns/v1/zones/{root_domain}",
        data=body, method="PUT", headers=headers,
    )
    try:
        urlopen_retry(req)
        print(f"    OK — DNS mis à jour pour : {', '.join(d for d in full_domains)}")
    except Exception as e:
        body_err = e.read().decode() if hasattr(e, "read") else str(e)
        print(f"    ⚠️  Échec de la mise à jour DNS : {e} — {body_err}")


def route_domains(route):
    """Retourne le domaine principal d'une route et ses alias, sans doublon."""
    primary = route.get("domain") or ""
    aliases = route.get("domain_aliases") or route.get("aliases") or []
    if isinstance(aliases, str):
        aliases = [aliases]
    return list(dict.fromkeys([d for d in [primary, *aliases] if d]))


def collect_routes(app):
    """Liste des services à exposer via Traefik.

    Format recommandé pour Tikali (frontend + API) :
        routes:
          - name: web
            domain: "test.tikali.cc"
            service: frontend
            port: 80
          - name: api
            domain: "api.tikali.cc"
            service: backend
            port: 8080

    Rétrocompatibilité : 'frontends' (liste) ou l'ancien format
    frontend_service / frontend_port / domain.
    """
    if app.get("routes"):
        return app["routes"]
    frontends = app.get("frontends")
    if frontends:
        return frontends
    return [{
        "name": "web",
        "domain": app.get("domain") or "",
        "domain_aliases": app.get("domain_aliases") or [],
        "service": app.get("frontend_service", "frontend"),
        "port": app.get("frontend_port", 80),
    }]


def read_public_key(private_key_path, label):
    """Lit localement la clé publique (.pub) correspondant à une clé privée."""
    priv = Path(private_key_path).expanduser()
    pub = Path(str(priv) + ".pub")
    if not pub.is_file():
        sys.exit(
            f"Erreur : clé publique introuvable pour {label} ({pub}). "
            f"Génère-la avec : ssh-keygen -y -f {priv} > {pub}"
        )
    key = pub.read_text().strip()
    if not key:
        sys.exit(f"Erreur : clé publique vide : {pub}")
    return key


def ensure_base_setup(vps, pubkeys):
    """Crée l'utilisateur de déploiement, installe Docker et autorise les clés
    publiques fournies (clé locale + clé du CI/CD) dans ~deploy_user/.ssh/authorized_keys."""
    print("== Configuration de base du VPS (utilisateur, Docker, clés SSH) ==")
    deploy_user = vps["deploy_user"]
    ssh_cmd(vps, f"id {deploy_user} &>/dev/null || adduser --disabled-password --gecos '' {deploy_user}")
    ssh_cmd(vps, f"usermod -aG sudo {deploy_user}")
    ssh_cmd(vps, "command -v docker &>/dev/null || curl -fsSL https://get.docker.com | sh")
    ssh_cmd(vps, f"usermod -aG docker {deploy_user}")
    ssh_cmd(vps, f"mkdir -p /home/{deploy_user}/apps && "
                 f"chown -R {deploy_user}:{deploy_user} /home/{deploy_user}/apps")
    # .ssh absent ou mal permissionné : on (re)crée le dossier et le fichier avec
    # les bons droits, sans jamais réécrire authorized_keys.
    ssh_cmd(vps, f"install -d -m 700 -o {deploy_user} -g {deploy_user} /home/{deploy_user}/.ssh && "
                 f"touch /home/{deploy_user}/.ssh/authorized_keys && "
                 f"chown {deploy_user}:{deploy_user} /home/{deploy_user}/.ssh/authorized_keys && "
                 f"chmod 600 /home/{deploy_user}/.ssh/authorized_keys")
    for key in pubkeys:
        quoted = shlex.quote(key)
        ssh_cmd(vps, f"grep -qxF {quoted} /home/{deploy_user}/.ssh/authorized_keys || "
                     f"echo {quoted} >> /home/{deploy_user}/.ssh/authorized_keys")
    print(f"Base VPS prête ({len(pubkeys)} clé(s) publique(s) autorisée(s) pour {deploy_user}).\n")


def ensure_firewall(hostinger):
    """Crée et active un pare-feu (22/80/443) via l'API Hostinger, si un token est fourni."""
    token = hostinger.get("api_token")
    vps_id = hostinger.get("vps_id")
    if not token or not vps_id:
        print("Pas de token/ID Hostinger fourni — configure le pare-feu manuellement dans hPanel.\n")
        return

    print("== Pare-feu (Hostinger API) ==")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "curl/8.5.0"}
    api = "https://developers.hostinger.com/api/vps/v1/firewall"

    try:
        req = urllib.request.Request(api, data=json.dumps({"name": "deploy-apps-firewall"}).encode(), headers=headers, method="POST")
        with urlopen_retry(req) as r:
            fw_id = json.load(r).get("id")
    except Exception as e:
        body = e.read().decode() if hasattr(e, "read") else str(e)
        print(f"  ⚠️  Échec de la création du pare-feu : {e} — {body}\n")
        return

    if not fw_id:
        print("  ⚠️  Pare-feu créé mais ID introuvable dans la réponse — vérifie manuellement.\n")
        return

    for port in (22, 80, 443):
        try:
            req2 = urllib.request.Request(
                f"{api}/{fw_id}/rules",
                data=json.dumps({
                    "protocol": "TCP", "port": str(port),
                    "source": "any", "source_detail": "any", "action": "accept",
                }).encode(),
                headers=headers, method="POST",
            )
            urlopen_retry(req2)
        except Exception as e:
            body = e.read().decode() if hasattr(e, "read") else str(e)
            print(f"  ⚠️  Règle port {port} : {e} — {body}")

    try:
        req3 = urllib.request.Request(
            f"{api}/{fw_id}/activate/{int(vps_id)}",
            data=b"", headers=headers, method="POST",
        )
        urlopen_retry(req3)
        print("  Pare-feu créé et activé (ports 22, 80, 443).\n")
    except Exception as e:
        body = e.read().decode() if hasattr(e, "read") else str(e)
        print(f"  ⚠️  Échec de l'activation du pare-feu : {e} — {body}\n")


def ensure_traefik(vps, email):
    """Déploie le reverse proxy Traefik partagé s'il n'existe pas déjà."""
    print("== Vérification / déploiement de Traefik (reverse proxy partagé) ==")
    deploy_user = vps["deploy_user"]
    traefik_dir = f"/home/{deploy_user}/traefik"

    compose = f"""services:
  traefik:
    image: traefik:v3.6
    container_name: traefik
    restart: unless-stopped
    environment:
      - DOCKER_API_VERSION=1.44
    command:
      - "--providers.docker=true"
      - "--providers.docker.exposedbydefault=false"
      - "--entrypoints.web.address=:80"
      - "--entrypoints.websecure.address=:443"
      - "--certificatesresolvers.le.acme.tlschallenge=true"
      - "--certificatesresolvers.le.acme.email={email}"
      - "--certificatesresolvers.le.acme.storage=/letsencrypt/acme.json"
      - "--entrypoints.web.http.redirections.entrypoint.to=websecure"
      - "--entrypoints.web.http.redirections.entrypoint.scheme=https"
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - "/var/run/docker.sock:/var/run/docker.sock:ro"
      - "{traefik_dir}/letsencrypt:/letsencrypt"
    networks:
      - web

networks:
  web:
    external: true
"""
    remote_script = (
        f"mkdir -p {traefik_dir}/letsencrypt && "
        f"docker network inspect web >/dev/null 2>&1 || docker network create web && "
        f"cat > {traefik_dir}/docker-compose.yml << 'EOF'\n{compose}EOF\n"
        f"cd {traefik_dir} && docker compose up -d"
    )
    ssh_cmd(vps, remote_script, as_user=deploy_user)
    print("Traefik prêt.\n")


def write_env_file(vps, deploy_user, app_dir, env_dict):
    """Construit le .env directement depuis le YAML (indépendant de ce qui est commité dans le repo).
    Les valeurs "auto" sont générées côté serveur (alphanumériques : compatibles URL PostgreSQL et
    interpolation Docker Compose) et ne transitent jamais par la machine locale."""
    lines = []
    for key, val in env_dict.items():
        text = str(val)
        # Le .env est écrit via un heredoc non quoté (pour laisser le serveur
        # exécuter les $(openssl ...)) : certains caractères seraient interprétés.
        if any(ch in text for ch in ("$", "`", "\\")):
            sys.exit(f"Erreur : la valeur de {key} contient un caractère non supporté ($, ` ou \\).")
        if text.strip().lower() == "auto":
            lines.append(f"{key}=$(openssl rand -hex 24)")
        else:
            lines.append(f"{key}={text}")
    content = "\n".join(lines)
    remote = f"cat > {app_dir}/deploy/.env << ENVEOF\n{content}\nENVEOF\nchmod 600 {app_dir}/deploy/.env"
    ssh_cmd(vps, remote, as_user=deploy_user, log=False)
    print(f"  .env généré ({len(env_dict)} variables) sur le serveur.")


def ensure_repo(vps, deploy_user, key_path, repo_ref, dest):
    """Clone ou actualise un dépôt dans `dest` en utilisant la clé de déploiement de l'app.
    La clé est mémorisée dans core.sshCommand du clone pour que les futurs `git pull`
    (pipeline CI/CD) n'aient pas besoin de la variable GIT_SSH_COMMAND."""
    url = repo_ssh_url(repo_ref)
    ssh_opts = f"ssh -i {key_path} -o StrictHostKeyChecking=accept-new"
    parent = dest.rsplit("/", 1)[0]
    cmd = (
        f"mkdir -p {parent} && "
        f"if [ -d {dest}/.git ]; then "
        f"  GIT_SSH_COMMAND=\"{ssh_opts}\" git -C {dest} fetch --prune && "
        f"  (GIT_SSH_COMMAND=\"{ssh_opts}\" git -C {dest} reset --hard @{{u}} 2>/dev/null || "
        f"   GIT_SSH_COMMAND=\"{ssh_opts}\" git -C {dest} pull --ff-only); "
        f"else "
        f"  GIT_SSH_COMMAND=\"{ssh_opts}\" git clone {url} {dest}; "
        f"fi && "
        f"git -C {dest} config core.sshCommand \"{ssh_opts}\""
    )
    print(f"  Dépôt {repo_slug(repo_ref)} → {dest}")
    ssh_cmd(vps, cmd, as_user=deploy_user)


def encrypt_secret(repo, name, value, token):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/actions/secrets/public-key", headers=headers)
    with urlopen_retry(req) as r:
        pk = json.load(r)

    try:
        from nacl import encoding, public
    except ImportError:
        sys.exit("PyNaCl manquant. Lance : pip3 install pynacl --break-system-packages")

    public_key = public.PublicKey(pk["key"].encode(), encoding.Base64Encoder())
    encrypted = public.SealedBox(public_key).encrypt(value.encode())
    body = json.dumps({"encrypted_value": base64.b64encode(encrypted).decode(), "key_id": pk["key_id"]}).encode()

    req2 = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/secrets/{name}",
        data=body, method="PUT",
        headers={**headers, "Content-Type": "application/json"},
    )
    try:
        urlopen_retry(req2)
        print(f"    OK : secret {name} → {repo}")
    except Exception as e:
        print(f"    ERREUR pour {name} sur {repo} : {e}")


def get_repo_id(repo, token):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}", headers=headers)
    with urlopen_retry(req) as r:
        return json.load(r)["id"]


def ensure_environment(repo, env_name, token):
    """Crée l'environnement GitHub s'il n'existe pas déjà (PUT est idempotent)."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/environments/{env_name}",
        data=b"{}", method="PUT", headers={**headers, "Content-Type": "application/json"},
    )
    try:
        urlopen_retry(req)
        print(f"    Environnement '{env_name}' prêt sur {repo}.")
    except Exception as e:
        print(f"    ⚠️  Impossible de créer/vérifier l'environnement '{env_name}' sur {repo} : {e}")


def encrypt_environment_secret(repo, repo_id, env_name, name, value, token):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    req = urllib.request.Request(
        f"https://api.github.com/repositories/{repo_id}/environments/{env_name}/secrets/public-key",
        headers=headers,
    )
    with urlopen_retry(req) as r:
        pk = json.load(r)

    try:
        from nacl import encoding, public
    except ImportError:
        sys.exit("PyNaCl manquant. Lance : pip3 install pynacl --break-system-packages")

    public_key = public.PublicKey(pk["key"].encode(), encoding.Base64Encoder())
    encrypted = public.SealedBox(public_key).encrypt(value.encode())
    body = json.dumps({"encrypted_value": base64.b64encode(encrypted).decode(), "key_id": pk["key_id"]}).encode()

    req2 = urllib.request.Request(
        f"https://api.github.com/repositories/{repo_id}/environments/{env_name}/secrets/{name}",
        data=body, method="PUT",
        headers={**headers, "Content-Type": "application/json"},
    )
    try:
        urlopen_retry(req2)
        print(f"    OK : secret d'environnement {name} → {repo} [{env_name}]")
    except Exception as e:
        print(f"    ERREUR pour {name} (env {env_name}) sur {repo} : {e}")


def register_deploy_key(repo, pubkey, token, title):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    body = json.dumps({"title": title, "key": pubkey, "read_only": True}).encode()
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/keys", data=body, method="POST", headers=headers)
    try:
        urlopen_retry(req)
        print(f"  Deploy key enregistrée sur {repo}.")
    except urllib.error.HTTPError as e:
        if e.code == 422:
            print(f"  Deploy key déjà présente sur {repo}, on continue.")
        else:
            print(f"  ⚠️  Échec deploy key sur {repo} : {e}")


def build_monitoring_override(vps, deploy_user, app_name, monitoring_cfg):
    """Construit les blocs de service pour exposer Grafana/Prometheus via Traefik,
    protégés par authentification basique. Retourne (blocs_yaml, credentials_affichés)."""
    basic_user = monitoring_cfg.get("basic_auth_user", "admin")
    basic_pw = monitoring_cfg.get("basic_auth_password", "auto")
    if not basic_pw or str(basic_pw).strip().lower() == "auto":
        basic_pw = pysecrets.token_urlsafe(16)

    # Hash au format apr1 (compatible Traefik basicauth), généré côté serveur
    apr1_hash = ssh_capture(vps, f"openssl passwd -apr1 {shlex.quote(str(basic_pw))}")
    # Docker Compose interprète les '$' dans les labels : on les échappe en '$$'
    apr1_hash_escaped = apr1_hash.replace("$", "$$")
    middleware = f"{app_name}-monitoring-auth"

    blocks = []
    creds_shown = []
    for key in ("grafana", "prometheus"):
        svc_cfg = monitoring_cfg.get(key)
        if not svc_cfg or not svc_cfg.get("domain"):
            continue
        domain = svc_cfg["domain"]
        svc = svc_cfg.get("service", key)
        port = svc_cfg.get("port", 3000 if key == "grafana" else 9090)
        router = f"{app_name}-{key}"
        blocks.append(f"""  {svc}:
    networks:
      - web
    labels:
      - "traefik.enable=true"
      - "traefik.docker.network=web"
      - "traefik.http.routers.{router}.rule=Host(`{domain}`)"
      - "traefik.http.routers.{router}.entrypoints=websecure"
      - "traefik.http.routers.{router}.tls.certresolver=le"
      - "traefik.http.routers.{router}.middlewares={middleware}"
      - "traefik.http.services.{router}.loadbalancer.server.port={port}"
      - "traefik.http.middlewares.{middleware}.basicauth.users={basic_user}:{apr1_hash_escaped}"
""")
        creds_shown.append((key, domain))

    return blocks, creds_shown, basic_user, basic_pw


def source_repos_for(app):
    """Retourne [(nom_local, repo)] des sources à cloner à côté du repo deploy."""
    repos = []
    if app.get("backend_repo"):
        repos.append(("backend", app["backend_repo"]))

    frontend_repos = []
    if app.get("frontend_repo"):
        frontend_repos.append(app["frontend_repo"])
    for f in app.get("frontends") or []:
        if f.get("repo") and f["repo"] not in frontend_repos:
            frontend_repos.append(f["repo"])

    for i, repo in enumerate(frontend_repos):
        repos.append(("frontend" if i == 0 else f"frontend-{i + 1}", repo))
    return repos


def ensure_app_key(vps, deploy_user, app_name, local_name):
    """Génère (si besoin) une clé de déploiement dédiée à un dépôt et retourne (chemin, clé publique).

    GitHub n'autorise pas la même clé de déploiement sur plusieurs dépôts : il faut
    donc une clé par dépôt (deploy, backend, frontend)."""
    key_path = f"/home/{deploy_user}/.ssh/{app_name}_{local_name}_key"
    ssh_cmd(vps, f"mkdir -p /home/{deploy_user}/.ssh && chmod 700 /home/{deploy_user}/.ssh && "
                 f"[ -f {key_path} ] || ssh-keygen -t ed25519 -f {key_path} -N '' -C 'vps-{app_name}-{local_name}-read'",
            as_user=deploy_user)
    return key_path, ssh_capture(vps, f"cat {key_path}.pub")


def deploy_app(vps, github_token_default, hostinger, app):
    name = app["name"]
    deploy_user = vps["deploy_user"]
    app_dir = f"/home/{deploy_user}/apps/{name}"
    github_token = app.get("github_token") or github_token_default

    routes = collect_routes(app)
    primary_domain = app.get("domain") or (routes[0].get("domain") if routes else "")

    print(f"\n========== Déploiement de '{name}' ==========")

    app_sources = source_repos_for(app)
    deploy_repo_slug = repo_slug(app["deploy_repo"])

    # 1. Une clé de déploiement par dépôt (deploy, backend, frontend) : GitHub
    #    refuse la même clé sur plusieurs repos. Chaque clé est enregistrée sur
    #    son dépôt, puis utilisée pour le clone correspondant.
    repo_targets = [("deploy", app["deploy_repo"]), *app_sources]
    repo_keys = {}
    for local_name, repo in repo_targets:
        key_path, pubkey = ensure_app_key(vps, deploy_user, name, local_name)
        repo_keys[local_name] = key_path
        if github_token:
            register_deploy_key(repo_slug(repo), pubkey, github_token, f"vps-{name}-{local_name}-read")

    # 2. Repo de déploiement (docker-compose, Dockerfiles, configuration nginx).
    ensure_repo(vps, deploy_user, repo_keys["deploy"], app["deploy_repo"], f"{app_dir}/deploy")

    # 2 bis. Sources backend/frontend, construites sur place.
    for local_name, repo in app_sources:
        ensure_repo(vps, deploy_user, repo_keys[local_name], repo, f"{app_dir}/{local_name}")

    # 2 ter. Fichiers de build copiés DANS chaque contexte de build. Le nom
    # Dockerfile.tikali évite d'écraser un éventuel Dockerfile du dépôt applicatif.
    if any(local_name == "backend" for local_name, _ in app_sources):
        ssh_cmd(vps, f"cp {app_dir}/deploy/backend.Dockerfile {app_dir}/backend/Dockerfile.tikali && "
                     f"cp {app_dir}/deploy/backend.dockerignore {app_dir}/backend/.dockerignore",
                as_user=deploy_user)
    if any(local_name == "frontend" for local_name, _ in app_sources):
        ssh_cmd(vps, f"cp {app_dir}/deploy/frontend.Dockerfile {app_dir}/frontend/Dockerfile.tikali && "
                     f"cp {app_dir}/deploy/frontend.dockerignore {app_dir}/frontend/.dockerignore && "
                     f"cp {app_dir}/deploy/nginx.conf {app_dir}/frontend/nginx.conf",
                as_user=deploy_user)

    # 3. Fichier .env : construit depuis le YAML (app["env"]) UNIQUEMENT s'il n'existe pas déjà —
    #    le réécrire à chaque run régénérerait des mots de passe "auto" différents à chaque fois,
    #    désynchronisant Postgres (dont le volume garde l'ancien mot de passe) et l'appli.
    env_check = ssh_capture(vps, f"test -f {app_dir}/deploy/.env && echo yes || echo no")

    if env_check == "yes":
        print("  .env déjà présent sur le serveur — conservé tel quel (évite de casser Postgres après redéploiement).")
        print("  Pour forcer une régénération : supprime .env sur le serveur, ou 'docker compose down -v' puis relance.")
    elif app.get("env"):
        write_env_file(vps, deploy_user, app_dir, app["env"])
    else:
        env_fix = (
            f"ENV_FILE={app_dir}/deploy/.env; "
            f"if [ -f \"$ENV_FILE\" ]; then "
            f"for VAR in POSTGRES_PASSWORD JWT_SECRET QR_SECRET; do "
            f"grep -qE \"^${{VAR}}=(changeme)?$\" \"$ENV_FILE\" && "
            f"sed -i \"s|^${{VAR}}=.*|${{VAR}}=$(openssl rand -hex 24)|\" \"$ENV_FILE\"; "
            f"done; chmod 600 \"$ENV_FILE\"; "
            f"else echo '⚠️  Aucun .env trouvé et aucun app[\"env\"] fourni dans le YAML — l app tournera sans variables d environnement.'; fi"
        )
        ssh_cmd(vps, env_fix, as_user=deploy_user)

    # 4. Routage : une route = un service + un domaine. Pour Tikali, le
    #    frontend est exposé sur test.tikali.cc et le backend sur api.tikali.cc.
    monitoring_cfg = app.get("monitoring") or {}
    monitoring_has_domain = any((monitoring_cfg.get(k) or {}).get("domain") for k in ("grafana", "prometheus"))
    any_domain = any(route_domains(r) for r in routes) or monitoring_has_domain
    compose_files = "-f docker-compose.yml"

    if any_domain and app.get("root_domain"):
        all_domains = []
        for r in routes:
            all_domains.extend(route_domains(r))
        all_domains += [monitoring_cfg[k]["domain"] for k in ("grafana", "prometheus") if (monitoring_cfg.get(k) or {}).get("domain")]
        ensure_dns_records(hostinger, app["root_domain"], vps["host"], all_domains)

    if any_domain:
        override_services = []
        for r in routes:
            rdomains = route_domains(r)
            if not rdomains:
                continue  # cette route n'a pas de domaine, le service garde son exposition de port propre
            svc = r.get("service", "frontend")
            port = r.get("port", 80)
            router = f"{name}-{r.get('name', svc)}".replace(".", "-").replace("_", "-")
            host_rule = " || ".join(f"Host(`{domain}`)" for domain in rdomains)
            override_services.append(f"""  {svc}:
    ports: !reset []
    networks:
      - web
    labels:
      - "traefik.enable=true"
      - "traefik.docker.network=web"
      - "traefik.http.routers.{router}.rule={host_rule}"
      - "traefik.http.routers.{router}.entrypoints=websecure"
      - "traefik.http.routers.{router}.tls.certresolver=le"
      - "traefik.http.services.{router}.loadbalancer.server.port={port}"
""")

        monitoring_creds = None
        if monitoring_has_domain:
            mon_blocks, creds_shown, basic_user, basic_pw = build_monitoring_override(vps, deploy_user, name, monitoring_cfg)
            override_services.extend(mon_blocks)
            monitoring_creds = (creds_shown, basic_user, basic_pw)

        override = "services:\n" + "\n".join(override_services) + "\nnetworks:\n  web:\n    external: true\n"
        write_override = f"cat > {app_dir}/deploy/docker-compose.override.yml << 'EOF'\n{override}EOF"
        ssh_cmd(vps, write_override, as_user=deploy_user, log=False)
        compose_files = "-f docker-compose.yml -f docker-compose.override.yml"
        for r in routes:
            rdomains = route_domains(r)
            if rdomains:
                print(f"  Route '{r.get('name', r.get('service'))}' → {', '.join('https://' + d for d in rdomains)}")
        if monitoring_creds:
            creds_shown, basic_user, basic_pw = monitoring_creds
            for key, domain in creds_shown:
                print(f"  {key.capitalize()} → https://{domain}")
            print(f"  Authentification Basic configurée pour {basic_user} sur les domaines de monitoring.")
            print("  Le mot de passe est conservé uniquement dans le fichier .env sécurisé du serveur.")
    else:
        ssh_cmd(vps, f"rm -f {app_dir}/deploy/docker-compose.override.yml", as_user=deploy_user)
        print("  Pas de domaine défini — l'app garde l'exposition de port définie dans son propre docker-compose.yml (ex: 80:80).")

    # 5. Construction des images depuis les sources, puis démarrage.
    ssh_cmd(
        vps,
        f"cd {app_dir}/deploy && docker compose {compose_files} build && "
        f"docker compose {compose_files} up -d --remove-orphans && "
        f"docker image prune -f",
        as_user=deploy_user,
    )

    # 6. Secrets GitHub sur backend + frontend(s) + le dépôt de déploiement
    #    (standards + personnalisés + environnement)
    if github_token:
        environment = app.get("environment") or ""
        custom_repo_secrets = (app.get("secrets") or {}).get("repo") or {}
        custom_env_secrets = (app.get("secrets") or {}).get("environment") or {}

        app_repos = [repo_slug(r) for _, r in app_sources]

        # Jeton utilisé par les dépôts applicatifs pour notifier ce dépôt de
        # déploiement (repository_dispatch) à chaque push sur main.
        for repo in app_repos:
            encrypt_secret(repo, "DEPLOY_DISPATCH_TOKEN", github_token, github_token)

        # Secrets standards (accès VPS) : sur les repos applicatifs ET sur le
        # dépôt de déploiement lui-même, dont le pipeline a besoin pour son SSH.
        for repo in list(dict.fromkeys([*app_repos, deploy_repo_slug])):
            print(f"  Secrets GitHub → {repo}")
            encrypt_secret(repo, "VPS_HOST", vps["host"], github_token)
            encrypt_secret(repo, "VPS_USER", deploy_user, github_token)

            # Clé privée SSH utilisée par le pipeline CI/CD pour se connecter au VPS
            ssh_key_path = app.get("vps_ssh_private_key_path")
            if ssh_key_path:
                key_content = Path(ssh_key_path).expanduser().read_text()
                encrypt_secret(repo, "VPS_SSH_KEY", key_content, github_token)

        # Secrets personnalisés (applicatifs) : uniquement sur backend/frontend, pas
        # sur le dépôt de déploiement qui n'en a pas l'usage.
        for repo in app_repos:
            for secret_name, secret_value in custom_repo_secrets.items():
                encrypt_secret(repo, secret_name, str(secret_value), github_token)

            if environment and custom_env_secrets:
                ensure_environment(repo, environment, github_token)
                repo_id = get_repo_id(repo, github_token)
                for secret_name, secret_value in custom_env_secrets.items():
                    encrypt_environment_secret(repo, repo_id, environment, secret_name, str(secret_value), github_token)

    if primary_domain:
        print(f"'{name}' déployé → https://{primary_domain} (le certificat HTTPS peut prendre 1-2 min à s'activer)")
    else:
        frontend_port = str((app.get("env") or {}).get("FRONTEND_PORT", "80"))
        print(f"'{name}' déployé → http://{vps['host']}:{frontend_port} (pas de domaine configuré — accès direct par IP)")


def main():
    if len(sys.argv) != 2:
        sys.exit("Usage : python3 deploy-apps.py vps-config.yml")

    config_path = Path(sys.argv[1]).expanduser()
    # Sur Windows, les modes POSIX ne sont pas exploitables : on ne peut pas
    # vérifier les permissions du fichier de secrets, on le signale simplement.
    if sys.platform == "win32":
        print("⚠️  Windows : vérifie toi-même que vps-config.yml n'est lisible que par toi (ACL restrictive).")
    else:
        mode = stat.S_IMODE(config_path.stat().st_mode)
        if mode & 0o077:
            sys.exit(f"Erreur : {config_path} contient des secrets et doit être lisible uniquement par son propriétaire (chmod 600).")
    config_text = config_path.read_text()
    if "REDACTED_USE_PRIVATE_FILE" in config_text:
        sys.exit(
            f"Erreur : {config_path} est un modèle sans secrets. "
            "Copie-le en vps-config.yml, remplis les valeurs, puis protège-le en chmod 600."
        )
    config = yaml.safe_load(config_text)
    vps = config["vps"]
    vps["local_ssh_key"] = str(Path(vps["local_ssh_key"]).expanduser())
    apps = config["apps"]

    # Clés publiques autorisées à se connecter en deploy_user :
    #   - la clé locale (accès manuel / script) ;
    #   - la clé du CI/CD (vps_ssh_private_key_path) si elle est fournie, pour que
    #     le workflow GitHub Actions puisse se connecter sur le premier run.
    pubkeys = [read_public_key(vps["local_ssh_key"], "vps.local_ssh_key")]
    for app in apps:
        ci_key_path = app.get("vps_ssh_private_key_path")
        if ci_key_path:
            pubkeys.append(read_public_key(ci_key_path, f"apps[{app.get('name')}].vps_ssh_private_key_path"))
    pubkeys = list(dict.fromkeys(pubkeys))

    ensure_base_setup(vps, pubkeys)
    ensure_firewall(config.get("hostinger", {}))

    if any(route_domains(r) for app in apps for r in collect_routes(app)):
        email = config.get("letsencrypt_email") or ""
        if not email:
            sys.exit("Erreur : au moins une app a un 'domain' défini, mais 'letsencrypt_email' est vide. Remplis-le pour activer HTTPS (Traefik/Let's Encrypt en a besoin).")
        ensure_traefik(vps, email)
    else:
        print("Aucune app avec domaine défini — Traefik n'est pas nécessaire, on le saute.\n")

    github_token_default = config.get("github", {}).get("token", "")
    if not github_token_default:
        sys.exit("Erreur : github.token est obligatoire (dépôts privés : deploy keys + secrets GitHub).")
    hostinger = config.get("hostinger", {})

    for app in apps:
        deploy_app(vps, github_token_default, hostinger, app)

    print("\n=== Terminé ===")
    print("Vérifie chaque app sur son domaine dans quelques minutes (propagation DNS + certificat HTTPS).")


if __name__ == "__main__":
    main()

