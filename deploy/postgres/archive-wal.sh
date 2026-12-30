#!/bin/sh
# archive_command của dapi-db: archive-wal.sh <đường dẫn segment> <tên>. Trả 0 chỉ khi segment đã nằm trên đĩa;
# lỗi thì Postgres giữ segment lại và gọi lại. Trùng tên: cùng nội dung là đã lưu rồi, khác nội dung thì báo lỗi.
set -eu
dst="/backup/wal/$2.gz"
if [ -f "$dst" ]; then
  if gunzip -c "$dst" | cmp -s - "$1"; then exit 0; fi
  echo "archive-wal: $dst đã có với nội dung khác" >&2
  exit 1
fi
gzip -c "$1" > "$dst.tmp"
sync "$dst.tmp"
mv "$dst.tmp" "$dst"
sync /backup/wal
