#!/bin/bash
# Container worker (đúng 1 bản, Deployment Recreate): cron của Fusio + messenger:consume.
#  - cron: system:cronjob mỗi phút (cronjob do người dùng tạo trong Fusio), log_rotate và clean hằng tháng.
#    Image gốc bật cron ở mọi container -> N replica web = cronjob chạy N lần.
#  - messenger: action async, webhook, event (transport doctrine trong DB của Fusio).
set -euo pipefail
cd /var/www/html/fusio

# cron không kế thừa biến môi trường của container: run_cron.sh đọc env.sh (giống image gốc)
{ echo '#!/bin/bash'; declare -px | sed 's/^declare -x /export /g' | grep -E '^export FUSIO'; } > env.sh
chown www-data: env.sh
chmod 700 env.sh

chown -R www-data: cache log
service cron start

child=0
stop() { [ "$child" -ne 0 ] && kill -TERM "$child" 2>/dev/null; service cron stop; exit 0; }
trap stop TERM INT

# messenger:consume tự thoát sau 1 giờ (tránh rò bộ nhớ) -> vòng lặp chạy lại
while true; do
    runuser -u www-data -- php bin/fusio messenger:consume --time-limit=3600 &
    child=$!
    wait "$child" || sleep 5
done
