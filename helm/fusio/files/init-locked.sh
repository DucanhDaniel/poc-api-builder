#!/bin/bash
# Chạy khi đang giữ khoá fusio_k8s_init (with-lock.php). Mọi bước đều bỏ qua được nếu DB đã xong.
set -euo pipefail
cd /var/www/html/fusio

if php bin/fusio migrations:up-to-date; then
    echo "[fusio-k8s] schema da moi nhat"
else
    php bin/fusio migrations:migrate --no-interaction
fi

if php bin/fusio system:check user; then
    echo "[fusio-k8s] da co user backend"
else
    php bin/fusio adduser --role=1 --username="$FUSIO_BACKEND_USER" --email="$FUSIO_BACKEND_EMAIL" --password="$FUSIO_BACKEND_PW"
fi

php /opt/fusio-k8s/harden.php
php /opt/fusio-k8s/rates.php
