#!/bin/sh
# Khôi phục Postgres của DAPI từ /backup (bản nền hằng ngày + WAL).
#
#   restore.sh live ['YYYY-MM-DD HH:MM:SS']      dựng lại $PGDATA tới thời điểm đó (giờ UTC; bỏ trống = mới nhất có
#                                                thể). Data cũ được đổi tên thành <PGDATA>.before-<giờ>, không xóa.
#                                                dapi-db phải đang tắt. Cách chạy: README, mục "Backup Postgres".
#   restore.sh prepare <bản nền> <pgdata> <dòng cấu hình đích>     (backup.sh dùng để khôi phục thử)
set -eu
B=/backup

prepare() {   # $1 = thư mục bản nền, $2 = pgdata mới, $3 = dòng recovery_target_* (có thể rỗng)
  mkdir -p "$2"
  chmod 0700 "$2"
  tar xzf "$1/base.tar.gz" -C "$2"
  mkdir -p "$2/pg_wal"
  tar xzf "$1/pg_wal.tar.gz" -C "$2/pg_wal"
  # Bản nền có thể mang theo cấu hình của lần khôi phục trước: mốc cũ còn sót sẽ làm lần này dừng sai chỗ
  conf="$2/postgresql.auto.conf"
  touch "$conf"
  grep -v -E '^(restore_command|recovery_target)' "$conf" > "$conf.new" || true
  cat >> "$conf.new" <<CONF
restore_command = 'gunzip -c /backup/wal/%f.gz > "%p"'
recovery_target_action = 'promote'
$3
CONF
  mv "$conf.new" "$conf"
  chmod 0600 "$conf"
  touch "$2/recovery.signal"
}

case "${1:-}" in
  prepare) prepare "$2" "$3" "${4:-}" ;;
  live)
    [ ! -S /var/run/postgresql/.s.PGSQL.5432 ] || ! pg_isready -q -h /var/run/postgresql || {
      echo "dapi-db còn đang chạy: tắt trước đã" >&2; exit 1; }
    when="${2:-}"
    target=""
    [ -z "$when" ] || target="recovery_target_time = '$when UTC'"
    limit=$(printf '%s' "${when:-9999-12-31 00:00:00}" | sed -E 's/^(....)-(..)-(..) (..):(..):(..)$/\1\2\3T\4\5\6Z/')
    printf '%s' "$limit" | grep -q -E '^[0-9]{8}T[0-9]{6}Z$' || { echo "Thời điểm phải là 'YYYY-MM-DD HH:MM:SS' (UTC)" >&2; exit 1; }
    base=""
    for d in "$B"/base/*Z; do   # bản nền mới nhất bắt đầu trước thời điểm cần về
      [ -d "$d" ] || continue
      id=$(basename "$d")
      if [ "$(printf '%s\n%s\n' "$id" "$limit" | sort | head -n1)" = "$id" ]; then base="$d"; fi
    done
    [ -n "$base" ] || { echo "Không có bản nền nào trước $when UTC" >&2; exit 1; }
    new="$PGDATA.new"
    rm -rf "$new"
    prepare "$base" "$new" "$target"
    chown -R postgres:postgres "$new"
    if [ -d "$PGDATA" ]; then
      old="$PGDATA.before-$(date -u +%Y%m%dT%H%M%SZ)"
      mv "$PGDATA" "$old"
      echo "Data cũ: $old (xóa tay khi đã kiểm xong)"
    fi
    mv "$new" "$PGDATA"
    echo "Đã dựng từ $(basename "$base"), đích: ${when:-mới nhất}${when:+ UTC}. Bật dapi-db để Postgres chạy lại WAL." ;;
  *) sed -n 2,8p "$0"; exit 1 ;;
esac
