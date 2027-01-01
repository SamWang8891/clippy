#!/bin/sh
set -e

# See real_ip.conf. A value nginx cannot read stops it from starting, and with it
# the container, rather than leaving the wrong addresses trusted.
if [ -n "${REAL_IP_FROM:-}" ]; then
    echo "$REAL_IP_FROM" | tr ',' '\n' | sed -n 's/[[:space:]]//g; s/..*/set_real_ip_from &;/p' > /etc/nginx/real_ip.conf
fi

nginx
# `exec` so python becomes PID 1 and receives SIGTERM from `docker stop`.
# Without it, `sh` holds PID 1, never forwards the signal, and the container is
# SIGKILLed after the 10s grace period — skipping the lifespan shutdown flush
# and losing whatever session state had not yet been persisted.
exec python app.py
