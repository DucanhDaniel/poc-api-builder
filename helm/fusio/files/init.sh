#!/bin/bash
# initContainer của pod web: phần "cài đặt" trong /docker-entrypoint.sh của image gốc, nhưng chạy trong khoá DB.
# Image gốc chạy migrate/adduser ở MỌI container khởi động, không khoá -> nhiều replica lên cùng lúc là đua nhau.
set -euo pipefail
cd /var/www/html/fusio

php bin/fusio system:wait_for

exec php /opt/fusio-k8s/with-lock.php fusio_k8s_init "${LOCK_TIMEOUT:-600}" /opt/fusio-k8s/init-locked.sh
