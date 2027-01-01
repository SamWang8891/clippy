#!/bin/bash
set -euo pipefail

# Check if docker + compose are available
for cmd in "docker --version" "docker compose version"; do
    if ! $cmd &> /dev/null; then
        echo "'$cmd' failed. Please install Docker with the Compose plugin."
        exit 1
    fi
done

# Handle existing installation
# The last two are from before the single image, or from local-deploy.sh. Left
# running they would keep the port.
existing=$(docker ps -a --format '{{.Names}}' | grep -xE 'clippy|clippy-nginx|clippy-python' || true)
if [ -n "$existing" ]; then
    echo ""
    read -r -p "Existing Clippy found. Reinstall? (yes/no): " confirm
    if [ "$confirm" != "yes" ]; then
        echo "Exiting..."
        exit 1
    fi
fi

# Get base URL
echo ""
echo "Enter the base URL for your Clippy installation."
echo "Include protocol and port if non-standard (e.g. http://localhost:8080, https://clippy.example.com)"
echo ""
while true; do
    read -r -p "Base URL: " baseurl
    while [[ "$baseurl" == */ ]]; do baseurl=${baseurl%/}; done
    [[ "$baseurl" =~ ^https?://[^/[:space:]]+ ]] && break
    echo "The base URL has to start with http:// or https://."
done
if [[ "$baseurl" == http://* && ! "$baseurl" =~ ^http://(localhost|127\.0\.0\.1)(:|/|$) ]]; then
    echo ""
    echo "Warning: browsers only allow encryption over https:// or on localhost, so"
    echo "Clippy will not work at ${baseurl} until HTTPS is set up in front of it."
fi

# Get expose port
echo ""
read -r -p "Port to expose (default 8080): " expose_port
expose_port=${expose_port:-8080}

# Get max upload size
echo ""
echo "Max file upload size in GiB (default 1)."
read -r -p "Max file size (GiB): " maxfilesize
maxfilesize=${maxfilesize:-1}

# Get connection ID length
echo ""
echo "Connection ID length (default 6, recommended 4-6)."
read -r -p "ID length: " idlength
idlength=${idlength:-6}

# Write config.json for frontend
cat > config.json <<EOF
{"url": "${baseurl}"}
EOF

# Write .env
# No ENCRYPTION_PASSPHRASE/SALT: the backend never read them. They implied a
# server-held secret protecting stored data, when the key is actually derived
# from the connection ID (see frontend/src/utils/encryption.js).
cat > .env <<EOF
WEB_PORT=${expose_port}
MAX_UPLOAD_SIZE_GIB=${maxfilesize}
MAX_CURL_UPLOAD_MIB=64
SESSION_TIMEOUT_SECONDS=3600
CONNECTION_ID_LENGTH=${idlength}
RAW_LINK_TTL_SECONDS=600
ALLOWED_ORIGINS=${baseurl}
EOF
chmod 600 .env

# Start — pull explicitly so a reinstall picks up a newer :latest rather than
# silently reusing whatever image is already cached locally.
docker compose -f docker-compose.prod.yaml pull
if [ -n "$existing" ]; then
    # Only now, so that what was running keeps running until its replacement is
    # here. Stopped before it is removed: the app saves its sessions on the way
    # out, and rm -f would kill it first. Volumes, and so the data, stay.
    echo "Stopping existing containers..."
    # shellcheck disable=SC2086 — one name per word.
    docker stop $existing
    # shellcheck disable=SC2086
    docker rm $existing
fi
docker compose -f docker-compose.prod.yaml up -d

echo ""
echo "Clippy is running at ${baseurl}"
