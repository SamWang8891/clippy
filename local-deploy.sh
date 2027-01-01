#!/bin/bash
# Build from source and run locally using the dev docker-compose.yaml.
# For production (prebuilt image), use setup.sh instead.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$repo_root"

if [ ! -d "frontend" ] || [ ! -d "backend" ] || [ ! -d "docker" ]; then
    echo "Expected frontend/, backend/, and docker/ at $repo_root." >&2
    echo "Run this script from the repository root." >&2
    exit 1
fi

echo "==> Building frontend"
(cd frontend && npm install && npm run build)

echo "==> Preparing docker/ directories"
# Not data/: the rooms in there carry over, and on Linux it is not ours to delete.
find docker/backend -mindepth 1 ! -name '.gitkeep' ! -path 'docker/backend/data' ! -path 'docker/backend/data/*' -delete
find docker/frontend -mindepth 1 ! -name '.gitkeep' -delete

cp backend/.env.example docker/backend/.env
cp .env.example .env
# The frontend fetches /config.json and parses it as JSON (see
# frontend/src/utils/config.js). Writing the YAML example here meant the fetch
# always failed and the dev build silently fell back to the built-in default.
printf '{"url": "http://localhost:%s"}\n' "${WEB_PORT:-8080}" > docker/frontend/config.json

echo "==> Copying build artifacts"
cp -r frontend/dist/. docker/frontend/
cp backend/app.py docker/backend/
cp backend/requirements.txt docker/backend/

echo "==> Starting with docker compose"
docker compose up --build -d

echo ""
echo "Dev server running at http://localhost:${WEB_PORT:-8080}"
