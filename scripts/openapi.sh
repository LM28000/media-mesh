#!/usr/bin/env bash
# Régénère docs/api/openapi.json, le contrat de l'API lu par les apps (client Dart).
# Un test (gateway/tests/test_app_api.py) échoue tant que ce fichier ne correspond pas au code.
set -euo pipefail
cd "$(dirname "$0")/../gateway"
MESH_MASTER_KEY=openapi-0123456789abcdef0123456789 MESH_DB_PATH=/tmp/openapi-unused.db \
  uv run --quiet --python 3.12 --no-project --with 'fastapi>=0.115,<1' --with httpx --with 'pyjwt[crypto]' --with prometheus-client \
  python -c 'import json; from app.main import app; print(json.dumps(app.openapi(), ensure_ascii=False, indent=1, sort_keys=True))' \
  > ../docs/api/openapi.json
echo "docs/api/openapi.json à jour"
