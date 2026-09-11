#!/bin/bash
# Exécuté automatiquement par l'image postgres UNIQUEMENT à la toute première
# initialisation du volume (jamais rejoué sur un volume déjà existant).
#
# Keycloak doit avoir sa propre base, distincte de POSTGRES_DB (celle de
# l'application) : sans ça, ses tables font croire à Flyway que le schéma de
# l'appli n'est pas vide, et il saute la création des tables sur un
# environnement neuf.
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -c "CREATE DATABASE keycloak OWNER $POSTGRES_USER;"
