# Đo tải Fusio (kết quả 08/12: mục 9 của "So sánh Fusio và Data API Platform (FastAPI).md").
# Git Bash, cần profile fusio đang chạy:
#   source loadtest/fusio/lt.sh
#   py lt_setup.py && py lt_burst.py token        # tạo app/rate thử, lấy token
#   py lt_burst.py rate 10 PT1M; reset_all; py lt_burst.py burst 50    # bắn dồn thẳng vào Fusio
#   reset_all; pyp lt_burst.py burst 50                                 # bắn dồn qua netserve
#   run_case "PT1S" 10000000 PT1S; seed 1000000; run_keep "P1D" 10000000 P1D
#   reset_all; py lt_cleanup.py; cleanup_scope                           # dọn
# Xem từng câu SQL của 1 request: thay mysql-1g.yml bằng mysql-genlog.yml (log ở /tmp/general.log, có token: xóa sau khi xem)
# Buffer pool 1 GB khi đo: docker compose -f docker-compose.yml -f loadtest/fusio/mysql-1g.yml --profile fusio up -d --no-deps fusio-mysql
export MSYS_NO_PATHCONV=1
LT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -W 2>/dev/null || pwd)"   # thư mục chứa script, mount vào /t
LT_START="${LT_START:-$(date -u "+%Y-%m-%d %H:%M:%S")}"   # chỉ xóa khóa IP / firewall log tạo từ lúc này
py() { ADMIN_PW=$(grep '^FUSIO_BACKEND_PASSWORD=' $LT/../../.env | cut -d= -f2-) \
  docker run --rm --network poc-data-api-net -e ADMIN_PW -v "$LT:/t" -w /t python:3.12-slim python -X utf8 "$@"; }
sql() { docker exec poc-fusio-mysql sh -c "mysql -ufusio -p\"\$MYSQL_PASSWORD\" fusio -N -e \"$1\" 2>/dev/null"; }
reset_log() { sql "DELETE FROM fusio_log WHERE user_id = $(grep USER_ID $LT/lt.env | cut -d= -f2)"; }
k6run() { docker run --rm --network poc-data-api-net -v "$LT:/t" -e TOKEN="$(cat "$LT/lt.token")" -e SUFFIX="$(grep SUFFIX $LT/lt.env | cut -d= -f2)" "$@" grafana/k6:0.55.0 run --quiet /t/lt.js; }
reset_fw() { sql "DELETE FROM fusio_firewall WHERE name LIKE 'Ban-%' AND expire >= '$LT_START'; DELETE FROM fusio_firewall_log WHERE insert_date >= '$LT_START'"; }
reset_all() { reset_log; reset_fw; }
hrn() { sql "show global status where Variable_name in ('Handler_read_next','Com_select','Com_insert','Com_update')" | awk '{printf "%s=%s ", $1, $2}'; }
run_case() {  # label limit span [seed]
  reset_all; py lt_burst.py rate $2 $3 >/dev/null; reset_log; [ -n "$4" ] && seed $4
  local a=$(hrn); ( sleep 12; docker stats --no-stream --format "{{.Name}} {{.CPUPerc}}" poc-fusio poc-fusio-mysql poc-starrocks | tr '\n' ' ' ) > "$LT/st.txt" &
  local out=$(k6run -e MODE=vus -e VUS=50 -e DUR=30s 2>&1 | grep -E "code_200|code_other|http_req_duration|http_reqs" | tr -s ' ' | tr '\n' ' ')
  wait; local b=$(hrn)
  echo "== $1 | $out"; echo "   cpu: $(cat "$LT/st.txt")"; echo "   before: $a"; echo "   after:  $b"
}
seed() {  # seed N dòng log cho user của app thử, rải trong 22 giờ qua (~8 phút cho 1M dòng ở buffer pool 64 MB)
  local cols="tenant_id, category_id, operation_id, app_id, user_id, ip, user_agent, method, path, header, date"
  sql "INSERT INTO fusio_log ($cols) VALUES (NULL,1,NULL,NULL,$(grep USER_ID $LT/lt.env | cut -d= -f2),'10.0.0.1','seed','GET','/lt/static','', NOW() - INTERVAL 1 HOUR)"
  while :; do
    local n=$(sql "select count(*) from fusio_log where user_id=$(grep USER_ID $LT/lt.env | cut -d= -f2)"); [ "$n" -ge "$1" ] && break
    local add=$(( $1 - n )); [ $add -gt $n ] && add=$n
    sql "INSERT INTO fusio_log ($cols) SELECT tenant_id, category_id, operation_id, app_id, user_id, ip, user_agent, method, path, header, NOW() - INTERVAL FLOOR(60 + RAND()*79000) SECOND FROM fusio_log WHERE user_id=$(grep USER_ID $LT/lt.env | cut -d= -f2) AND user_agent='seed' LIMIT $add"
  done
  echo "   seeded: $(sql "select count(*) from fusio_log where user_id=$(grep USER_ID $LT/lt.env | cut -d= -f2)")"
}
run_keep() {  # như run_case nhưng giữ log đã seed
  reset_fw; py lt_burst.py rate $2 $3 >/dev/null
  local a=$(hrn); ( sleep 12; docker stats --no-stream --format "{{.Name}} {{.CPUPerc}}" poc-fusio poc-fusio-mysql poc-starrocks | tr '\n' ' ' ) > "$LT/st.txt" &
  local out=$(k6run -e MODE=vus -e VUS=50 -e DUR=30s 2>&1 | grep -E "code_200|code_other|http_req_duration|http_reqs" | tr -s ' ' | tr '\n' ' ')
  wait; local b=$(hrn)
  echo "== $1 | $out"; echo "   cpu: $(cat "$LT/st.txt")"; echo "   before: $a"; echo "   after:  $b"
}
pyp() { docker run --rm --network poc-partner-net -e VIA=netserve -v "$LT:/t" -v "$LT/../../tls/ca.crt:/ca/ca.crt:ro" -w /t python:3.12-slim python -X utf8 "$@"; }
cleanup_scope() {  # app xóa mềm vẫn giữ scope -> gỡ liên kết rồi xóa mềm scope
  local s=$(grep SUFFIX $LT/lt.env | cut -d= -f2); local sid=$(sql "select id from fusio_scope where name='loadtest$s'")
  sql "DELETE FROM fusio_app_scope WHERE scope_id=$sid AND app_id IN (SELECT id FROM fusio_app WHERE status=4); DELETE FROM fusio_user_scope WHERE scope_id=$sid AND user_id IN (SELECT id FROM fusio_user WHERE status=0); UPDATE fusio_scope SET status=0 WHERE id=$sid"
  reset_log; rm -f "$LT/lt.env" "$LT/lt.token" "$LT/st.txt"
}
