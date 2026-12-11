#!/bin/sh
# Chạy trong container starrocks-init (image allin1 có sẵn mysql client). Chạy lại nhiều lần vẫn an toàn.
set -eu

MYSQL="mysql -h ${STARROCKS_HOST:-starrocks} -P ${STARROCKS_PORT:-9030} -uroot"

echo "[init] Iceberg catalog + database + bảng (HMS/HDFS)"
$MYSQL < /init/01-iceberg.sql

count=$($MYSQL -N -s -e "SELECT COUNT(*) FROM iceberg_catalog.telecom.cdr_detail")
if [ "$count" = "0" ]; then
  echo "[init] seed ${SEED_ROWS} dòng cdr_detail + tổng hợp cdr_daily (ghi Iceberg)"
  sed "s/__SEED_ROWS__/${SEED_ROWS}/g" /init/02-seed.sql | $MYSQL
else
  echo "[init] cdr_detail đã có ${count} dòng, bỏ qua seed"
fi

echo "[init] view trong default_catalog.api_views"
$MYSQL < /init/03-api-views.sql

echo "[init] user api_reader, om_reader, data_viewer + quyền + resource group"
security_sql=$(sed -e "s/__API_READER_PASSWORD__/${API_READER_PASSWORD}/g" -e "s/__OM_READER_PASSWORD__/${OM_READER_PASSWORD}/g" -e "s/__DATA_VIEWER_PASSWORD__/${DATA_VIEWER_PASSWORD}/g" /init/04-security.sql)
if $MYSQL -N -s -e "SHOW RESOURCE GROUPS ALL" | grep -q "^rg_data_api"; then
  # Đã có resource group (chạy lại): bỏ lệnh CREATE RESOURCE GROUP ở cuối file
  security_sql=$(printf '%s\n' "$security_sql" | sed '/^CREATE RESOURCE GROUP/,$d')
fi
printf '%s\n' "$security_sql" | $MYSQL

echo "[init] snapshot hiện tại của cdr_daily (dùng thử tham số snapshot_id):"
$MYSQL -e "SELECT snapshot_id, committed_at FROM iceberg_catalog.telecom.cdr_daily\$snapshots ORDER BY committed_at DESC LIMIT 3" \
  || echo "[init] (bảng metadata \$snapshots không khả dụng trên phiên bản này)"

echo "[init] xong"
