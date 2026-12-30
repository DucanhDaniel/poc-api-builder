#!/bin/sh
# Backup Postgres của DAPI (container dapi-db-backup). WAL do chính dapi-db đẩy sang /backup/wal (archive-wal.sh).
#
#   backup.sh loop     bản nền mỗi 24 giờ, lần đầu ngay khi khởi động; lỗi thì thử lại sau 10 phút
#   backup.sh once     một bản nền ngay bây giờ
#   backup.sh health   0 nếu lần backup + khôi phục thử thành công gần nhất chưa quá 26 giờ
#
# Một lần: pg_basebackup -> pg_verifybackup -> đặt mốc tên trong WAL -> dựng thử một Postgres tạm từ bản vừa tạo, chạy
# WAL trong kho tới đúng mốc đó, so audit_log -> xong mới tính là có backup và dọn bản cũ. Thiếu một segment WAL là
# không tới được mốc -> lần backup đó lỗi.
# Giữ BACKUP_KEEP_DAYS ngày: khôi phục được về mọi thời điểm trong khoảng đó.
set -eu
B=/backup
KEEP_DAYS="${BACKUP_KEEP_DAYS:-7}"
DB="${BACKUP_DB:-dapi}"
export PGHOST=/var/run/postgresql PGUSER="${BACKUP_USER:-dapi}" PGDATABASE="$DB"
T=/tmp/restore-check

say() { echo "[backup] $(date -u +%FT%TZ) $*"; }

check_restore() {   # $1 = bản nền, $2 = tên mốc, $3 = số dòng audit_log trước mốc
  rm -rf "$T"
  sh /scripts/restore.sh prepare "$1" "$T/data" "recovery_target_name = '$2'"
  # archive_mode=off: bản thử không được ghi vào kho WAL
  pg_ctl -D "$T/data" -s -w -t 600 -l "$T/log" \
    -o "-c listen_addresses='' -c unix_socket_directories=$T -c archive_mode=off" start || true
  # Hết recovery = đã tới mốc. Không tới được mốc (thiếu WAL) thì Postgres tự dừng.
  until [ "$(psql -h "$T" -Atc "SELECT pg_is_in_recovery()" 2>/dev/null)" = f ]; do
    if ! pg_ctl -D "$T/data" status >/dev/null 2>&1; then
      tail -n 20 "$T/log" >&2
      say "khôi phục thử không tới được mốc $2" >&2
      return 1
    fi
    sleep 1
  done
  got=$(psql -h "$T" -Atc "SELECT count(*) FROM audit_log" || echo -1)
  pg_ctl -D "$T/data" -s -m immediate stop || true
  rm -rf "$T"
  # audit_log chỉ ghi thêm: bản khôi phục phải có ít nhất chừng đó dòng
  [ "$got" -ge "$3" ] || { say "bản khôi phục có $got dòng audit_log, cần ít nhất $3" >&2; return 1; }
}

prune() {   # giữ mọi bản trong KEEP_DAYS ngày + một bản ngay trước đó (để về được đầu khoảng), rồi bỏ WAL không còn cần
  cutoff=$(date -u -d "@$(($(date +%s) - KEEP_DAYS * 86400))" +%Y%m%dT%H%M%SZ)
  prev=""
  for d in "$B"/base/*Z; do
    id=$(basename "$d")
    if [ "$(printf '%s\n%s\n' "$id" "$cutoff" | sort | head -n1)" = "$id" ]; then
      [ -z "$prev" ] || rm -rf "$prev"
      prev="$d"
    fi
  done
  for d in "$B"/base/*Z; do oldest="$d"; break; done
  first=$(tar xzOf "$oldest/base.tar.gz" backup_label | sed -n 's/^START WAL LOCATION: .*(file \([0-9A-F]*\)).*/\1/p')
  [ -n "$first" ] && pg_archivecleanup -x .gz "$B/wal" "$first"
}

once() {
  id=$(date -u +%Y%m%dT%H%M%SZ)
  tmp="$B/base/$id.tmp"
  rm -rf "$B"/base/*.tmp
  pg_basebackup -D "$tmp" -Ft -z -X stream -c fast
  pg_verifybackup -n "$tmp" >/dev/null
  rows=$(psql -Atc "SELECT count(*) FROM audit_log")
  seg=$(psql -Atc "SELECT pg_walfile_name(pg_create_restore_point('check_$id'))")
  psql -Atc "SELECT pg_switch_wal()" >/dev/null
  i=0
  while [ ! -f "$B/wal/$seg.gz" ]; do
    i=$((i + 1))
    [ "$i" -le 120 ] || { say "dapi-db chưa lưu được WAL $seg sau 120 s (xem log dapi-db)" >&2; exit 1; }
    sleep 1
  done
  check_restore "$tmp" "check_$id" "$rows"
  mv "$tmp" "$B/base/$id"
  prune
  date +%s > "$B/last_ok"
  say "xong $id: $(du -sh "$B/base/$id" | cut -f1), khôi phục thử đạt ($rows dòng audit_log); cả kho $(du -sh "$B" | cut -f1)"
}

age() { echo $(($(date +%s) - $(cat "$B/last_ok" 2>/dev/null || echo 0))); }

if [ "$(id -u)" = 0 ]; then
  mkdir -p "$B/wal" "$B/base"
  chown postgres:postgres "$B" "$B/wal" "$B/base"
  chmod 0700 "$B"
  exec gosu postgres sh "$0" "$@"
fi
case "${1:-}" in
  once) once ;;
  health) [ "$(age)" -lt 93600 ] ;;
  loop)
    trap 'exit 0' TERM INT     # sh là PID 1: không có trap thì docker stop phải chờ 10 giây rồi kill
    while true; do
      if [ "$(age)" -ge 86400 ]; then
        until pg_isready -q; do sleep 2; done
        sh "$0" once || say "LỖI: backup không thành công, thử lại sau 10 phút" >&2
      fi
      sleep 600 &
      wait $!
    done ;;
  *) sed -n 2,7p "$0"; exit 1 ;;
esac
