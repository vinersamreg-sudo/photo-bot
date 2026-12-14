#!/bin/sh
set -eu

case "${RENEWED_LINEAGE:-}" in
    /etc/letsencrypt/live/ravuna.ru|/etc/letsencrypt/live/pixoraai.ru)
        /usr/sbin/nginx -t
        /usr/bin/systemctl reload nginx
        ;;
esac
