#!/bin/bash
# Tạo schema Hive Metastore trên Postgres đúng 1 lần (chạy trong container hive-metastore-init).
# Image apache/hive có ENTRYPOINT riêng nên schematool phải chạy ở job tách biệt, metastore chạy với IS_RESUME=true.
set -euo pipefail

SCHEMATOOL=/opt/hive/bin/schematool

if "$SCHEMATOOL" -dbType postgres -info >/tmp/schema-info.log 2>&1; then
  echo "[hms-init] schema đã có, bỏ qua"
  grep -i "schema version" /tmp/schema-info.log || true
  exit 0
fi

echo "[hms-init] chưa có schema, khởi tạo"
"$SCHEMATOOL" -dbType postgres -initSchema
echo "[hms-init] xong"
