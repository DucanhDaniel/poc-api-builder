#!/bin/bash
# Container web: chỉ Apache. Không cron, không messenger (worker riêng, 1 bản), không migrate (initContainer).
set -euo pipefail
cd /var/www/html/fusio

# điền ${API_URL} / ${APP_KEY} vào index.html của giao diện backend/developer theo FUSIO_URL
php bin/fusio marketplace:env -

chown -R www-data: cache log
rm -f /var/run/apache2/apache2.pid
source /etc/apache2/envvars
exec /usr/sbin/apache2 -D FOREGROUND
