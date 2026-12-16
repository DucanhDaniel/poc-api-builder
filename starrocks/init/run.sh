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

if [ -n "${DAP_RUNNER_PASSWORD:-}" ]; then
  echo "[init] Data API Platform: role theo nhóm, user JWT, user dịch vụ dap_runner/dap_grantor/dap_probe"
  jwt_props=$(printf '{"jwks_url": "%s", "principal_field": "preferred_username", "required_issuer": "%s", "required_audience": "%s"}' \
    "$JWT_JWKS_URL" "$JWT_ISSUER" "${JWT_AUDIENCE:-starrocks}")
  sed -e "s|__JWT_PROPS__|${jwt_props}|g" -e "s/__DAP_RUNNER_PASSWORD__/${DAP_RUNNER_PASSWORD}/g" \
      -e "s/__DAP_GRANTOR_PASSWORD__/${DAP_GRANTOR_PASSWORD}/g" -e "s/__DAP_PROBE_PASSWORD__/${DAP_PROBE_PASSWORD}/g" \
      /init/05-dap-identity.sql | $MYSQL
  if ! $MYSQL -N -s -e "SHOW RESOURCE GROUPS ALL" | grep -q "^rg_dap_api"; then
    # Cùng mức với rg_data_api của api_reader: API chạy bằng dap_runner không chiếm hết cụm
    $MYSQL -e "CREATE RESOURCE GROUP rg_dap_api TO (user = 'dap_runner') WITH ('cpu_weight' = '4', 'mem_limit' = '30%', 'concurrency_limit' = '20')"
  fi
  if ! $MYSQL -N -s -e "SHOW RESOURCE GROUPS ALL" | grep -q "^rg_dap_systems"; then
    # Request của mọi hệ thống gọi (user dap_sys_*, role dap_systems). Muốn tách riêng một hệ thống lớn: thêm
    # resource group TO (user = 'dap_sys_<mã>').
    $MYSQL -e "CREATE RESOURCE GROUP rg_dap_systems TO (role = 'dap_systems') WITH ('cpu_weight' = '4', 'mem_limit' = '30%', 'concurrency_limit' = '40')"
  fi
fi

echo "[init] bảng giả lập cho kịch bản SSA: default_catalog.xmon.sip_ebs_mapping"
$MYSQL < /init/06-ssa-demo.sql
if [ "$($MYSQL -N -s -e "SELECT COUNT(*) FROM xmon.sip_ebs_mapping")" = "0" ]; then
  $MYSQL < /init/06-ssa-demo-seed.sql
fi
if [ -n "${DAP_RUNNER_PASSWORD:-}" ]; then
  # Cùng mức nhạy cảm với cdr_daily: data-engineers đọc được (role grp_* tạo ở 05)
  $MYSQL -e "GRANT SELECT ON TABLE xmon.sip_ebs_mapping TO ROLE grp_data_engineers; GRANT SELECT ON ALL TABLES IN DATABASE xmon TO ROLE grp_api_admins"
fi

if [ "${STARROCKS_ACCESS_CONTROL:-native}" = "ranger" ] && [ -n "${DAP_RUNNER_PASSWORD:-}" ]; then
  # FE chạy access_control=ranger (starrocks/tls-start.sh): GRANT native ở trên vẫn nằm trong metadata nhưng không còn
  # tác dụng; quyền là policy của dịch vụ Ranger "starrocks" (ranger-init tạo policy nền, DAP tạo policy hệ thống).
  echo "[init] Ranger: group provider LDAP + file, security integration dap_jwt, user dò quyền dap_probe_<nhóm>"
  gps=$($MYSQL -N -s -e "SHOW GROUP PROVIDERS" | cut -f1)
  if ! printf '%s\n' "$gps" | grep -qx dap_ldap; then
    $MYSQL -e "CREATE GROUP PROVIDER dap_ldap PROPERTIES (\"type\"=\"ldap\", \"ldap_conn_url\"=\"${SR_LDAP_URL}\",
      \"ldap_bind_root_dn\"=\"cn=svc-keycloak,ou=services,dc=poc,dc=local\", \"ldap_bind_root_pwd\"=\"${LDAP_BIND_PASSWORD}\",
      \"ldap_bind_base_dn\"=\"ou=groups,dc=poc,dc=local\", \"ldap_group_filter\"=\"(objectClass=groupOfNames)\",
      \"ldap_group_identifier_attr\"=\"cn\", \"ldap_group_member_attr\"=\"member\", \"ldap_user_search_attr\"=\"uid=([^,]+)\",
      \"ldap_cache_refresh_interval\"=\"60\")"
  fi
  # Thành viên đọc từ fe/conf/dap_service_groups.txt (tls-start.sh ghi): mỗi user dò quyền thuộc đúng một nhóm
  printf '%s\n' "$gps" | grep -qx dap_service_groups || \
    $MYSQL -e "CREATE GROUP PROVIDER dap_service_groups PROPERTIES (\"type\"=\"file\", \"group_file_url\"=\"dap_service_groups.txt\")"
  # User LDAP đăng nhập bằng token Keycloak mà không cần tạo user trước; nhóm lấy từ LDAP lúc đăng nhập
  si_props="\"jwks_url\"=\"${JWT_JWKS_URL}\", \"principal_field\"=\"preferred_username\", \"required_issuer\"=\"${JWT_ISSUER}\",
    \"required_audience\"=\"${JWT_AUDIENCE:-starrocks}\", \"group_provider\"=\"dap_ldap\""
  if $MYSQL -N -s -e "SHOW SECURITY INTEGRATIONS" | cut -f1 | grep -qx dap_jwt; then
    $MYSQL -e "ALTER SECURITY INTEGRATION dap_jwt SET (${si_props})"
  else
    $MYSQL -e "CREATE SECURITY INTEGRATION dap_jwt PROPERTIES (\"type\"=\"authentication_jwt\", ${si_props},
      \"comment\"=\"User LDAP dang nhap bang token Keycloak (realm poc)\")"
  fi
  for g in ${DAP_PROBE_GROUPS:-api-admins data-engineers api-consumers}; do
    u="dap_probe_$(printf '%s' "$g" | tr '.-' '__')"
    $MYSQL -e "CREATE USER IF NOT EXISTS '$u'@'%' IDENTIFIED BY '${DAP_PROBE_PASSWORD}'; ALTER USER '$u'@'%' IDENTIFIED BY '${DAP_PROBE_PASSWORD}'"
  done
  # Bỏ user JWT tạo tay của chế độ native (05): còn user native cùng tên thì FE xét native trước, không qua integration
  for u in an.nguyen binh.tran cuong.le em.vo; do $MYSQL -e "DROP USER IF EXISTS '$u'@'%'"; done
fi

echo "[init] snapshot hiện tại của cdr_daily (dùng thử tham số snapshot_id):"
$MYSQL -e "SELECT snapshot_id, committed_at FROM iceberg_catalog.telecom.cdr_daily\$snapshots ORDER BY committed_at DESC LIMIT 3" \
  || echo "[init] (bảng metadata \$snapshots không khả dụng trên phiên bản này)"

echo "[init] xong"
