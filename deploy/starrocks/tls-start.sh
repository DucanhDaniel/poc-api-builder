#!/bin/sh
# Bọc entrypoint của image allin1: bật TLS cho cổng MySQL 9030 (StarRocks >= 3.4.1) rồi chạy entrypoint gốc.
#
# Vì sao: plugin authentication_openid_connect_client (đăng nhập user JWT) chỉ gửi token qua kết nối TLS. Ở cấu hình
# tách đôi, token còn đi qua internet (VPS -> tunnel -> máy dev). Cert cho tên "starrocks" do CA nội bộ của PoC
# (volume pki, mount chỉ đọc ở /pki) ký; client kiểm bằng deploy/tls/ca.crt. Không có /pki/ca.key thì chạy không TLS.
set -eu
FE_CONF=/data/deploy/starrocks/fe/conf/fe.conf
SSL_DIR=/data/deploy/starrocks/fe/meta/ssl          # nằm trong volume fe_meta: giữ qua các lần tạo lại container
KS="$SSL_DIR/starrocks.p12"

if [ -r /pki/ca.key ] && [ -r /pki/ca.crt ]; then
  if [ ! -s "$KS" ]; then
    mkdir -p "$SSL_DIR" && cd "$SSL_DIR"
    pw=$(openssl rand -hex 16)
    openssl req -new -newkey rsa:2048 -nodes -keyout sr.key -subj "/CN=starrocks" -out sr.csr 2>/dev/null
    printf 'subjectAltName=DNS:starrocks,DNS:localhost,IP:127.0.0.1\nextendedKeyUsage=serverAuth\n' > ext.cnf
    openssl x509 -req -in sr.csr -CA /pki/ca.crt -CAkey /pki/ca.key -CAcreateserial -CAserial "$SSL_DIR/ca.srl" \
      -days 825 -sha256 -extfile ext.cnf -out sr.crt 2>/dev/null
    cat sr.crt /pki/ca.crt > chain.crt
    openssl pkcs12 -export -name starrocks -inkey sr.key -in chain.crt -out "$KS" -passout "pass:$pw"
    printf '%s' "$pw" > ks.pass && chmod 600 ks.pass "$KS" sr.key
    rm -f sr.csr ext.cnf chain.crt
    echo "[tls] đã tạo keystore $KS (CN=starrocks, CA nội bộ PoC)"
  fi
  pw=$(cat "$SSL_DIR/ks.pass")
  sed -i '/^# >>> tls-start/,/^# <<< tls-start/d' "$FE_CONF"
  cat >> "$FE_CONF" <<EOF
# >>> tls-start (deploy/starrocks/tls-start.sh)
ssl_keystore_location = $KS
ssl_keystore_password = $pw
ssl_key_password = $pw
# <<< tls-start
EOF
  echo "[tls] bật TLS cổng 9030"
else
  echo "[tls] không có /pki/ca.key: chạy không TLS"
fi

# ---------------------------------------------------------------- phân quyền: native (mặc định) hoặc Apache Ranger
# STARROCKS_ACCESS_CONTROL=ranger: FE tải policy của dịch vụ Ranger "starrocks" (RANGER_URL), mọi kiểm quyền trên
# StarRocks (kể cả catalog Iceberg) đi qua Ranger; GRANT native vẫn nằm trong metadata nhưng không còn tác dụng.
# Nhóm của user lấy từ LDAP (group provider dapi_ldap, tạo ở starrocks-init) + file dapi_service_groups.txt (user dò
# quyền theo nhóm của DAPI). User LDAP đăng nhập bằng token Keycloak qua security integration dapi_jwt.
# Đổi chế độ phải khởi động lại FE (tài liệu StarRocks yêu cầu).
CONF_DIR=/data/deploy/starrocks/fe/conf
sed -i '/^# >>> ranger-start/,/^# <<< ranger-start/d' "$FE_CONF"
rm -f "$CONF_DIR/ranger-starrocks-security.xml"
if [ "${STARROCKS_ACCESS_CONTROL:-native}" = "ranger" ]; then
  : "${RANGER_URL:?STARROCKS_ACCESS_CONTROL=ranger cần RANGER_URL}"
  CACHE=/data/deploy/starrocks/fe/meta/ranger-cache   # trong volume fe_meta: FE khởi động lúc Ranger không tới được
  mkdir -p "$CACHE"                                   # vẫn có bộ policy lần trước, không chặn hết
  cat > "$CONF_DIR/ranger-starrocks-security.xml" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<configuration>
  <property><name>ranger.plugin.starrocks.service.name</name><value>${RANGER_SERVICE:-starrocks}</value></property>
  <property><name>ranger.plugin.starrocks.policy.source.impl</name><value>org.apache.ranger.admin.client.RangerAdminRESTClient</value></property>
  <property><name>ranger.plugin.starrocks.policy.rest.url</name><value>${RANGER_URL}</value></property>
  <property><name>ranger.plugin.starrocks.policy.pollIntervalMs</name><value>${RANGER_POLL_MS:-5000}</value></property>
  <property><name>ranger.plugin.starrocks.policy.cache.dir</name><value>${CACHE}</value></property>
  <property><name>ranger.plugin.starrocks.policy.rest.client.connection.timeoutMs</name><value>10000</value></property>
  <property><name>ranger.plugin.starrocks.policy.rest.client.read.timeoutMs</name><value>30000</value></property>
</configuration>
EOF
  # Nhóm của user dò quyền: dapi_probe_<nhóm> thuộc đúng một nhóm (production: tài khoản dịch vụ trong LDAP)
  : > "$CONF_DIR/dapi_service_groups.txt"
  for g in ${DAPI_PROBE_GROUPS:-admins data-engineers api-consumers}; do
    printf '%s:dapi_probe_%s\n' "$g" "$(printf '%s' "$g" | tr '.-' '__')" >> "$CONF_DIR/dapi_service_groups.txt"
  done
  cat >> "$FE_CONF" <<EOF
# >>> ranger-start (deploy/starrocks/tls-start.sh)
access_control = ranger
group_provider = dapi_ldap,dapi_service_groups
authentication_chain = native,dapi_jwt
# <<< ranger-start
EOF
  echo "[ranger] access_control=ranger, policy từ ${RANGER_URL} (poll ${RANGER_POLL_MS:-5000} ms)"
else
  echo "[ranger] phân quyền native"
fi

cd /data/deploy && exec ./entrypoint.sh
