#!/bin/sh
# Dev với VPS: sửa code ở máy này, đẩy lên VPS, chạy Docker Compose trên VPS (trừ StarRocks: xem "Tách đôi" bên dưới).
#
#   sh scripts/vps.sh sync [--with-apis]   đẩy code (bỏ .git, .env, .backup, docs; mặc định bỏ cả var/apis*
#                                          vì portal trên VPS ghi các file đó khi đăng API)
#   sh scripts/vps.sh env                  đẩy .env (bỏ VPS_*, thêm giá trị riêng của VPS ở cuối)
#   sh scripts/vps.sh compose <tham số>    docker compose trên VPS, vd: compose --profile dapi ps
#   sh scripts/vps.sh up                   bật phần chạy trên VPS (Keycloak, LDAP, netserve, DAPI, relay StarRocks)
#   sh scripts/vps.sh redeploy             sync + build lại + tạo lại dapi-api, dapi-portal, dapi-export-worker
#   & 'D:\apps\Git\bin\sh.exe' scripts/vps.sh tunnel               tunnel hai chiều, phải mở thì stack mới chạy:
#   -------------------------                                         -L 8095 portal, 8443 Keycloak (https://netserve:8443), 9443 Data API,
#                                               18180 Keycloak nội bộ (StarRocks máy này lấy JWKS),
#                                               6080 Ranger Admin (FE tải policy), 1389 LDAP (group provider của FE),
#                                               19900 MinIO (BE ghi file kết quả export), 13000 Grafana
#                                            -R 19030 trên VPS -> StarRocks máy này :9030 (DAPI trên VPS truy vấn)
#                                          (máy này cần dòng "127.0.0.1 netserve" trong hosts, như trước)
#
# Tách đôi vì CPU của VPS không có AVX2 (StarRocks đòi AVX2): StarRocks + HDFS + Hive chạy ở máy này
#   docker compose up -d starrocks && docker compose up starrocks-init
# phần còn lại chạy trên VPS (docker-compose.vps.yml).
#   sh scripts/vps.sh ssh [lệnh]           mở shell / chạy lệnh trong thư mục dự án trên VPS
#
# Đăng nhập bằng khóa ~/.ssh/poc_vps_ed25519 (không dùng mật khẩu). VPS_IP, VPS_USER lấy từ .env.
set -eu
cd "$(dirname "$0")/.."

VPS_IP=$(grep -m1 -E '^VPS_IP=' .env | cut -d= -f2-)
VPS_USER=$(grep -m1 -E '^VPS_USER=' .env | cut -d= -f2-)
KEY="${VPS_KEY:-$HOME/.ssh/poc_vps_ed25519}"
DIR="${VPS_DIR:-poc-api-builder}"            # tương đối với home trên VPS
SSH="ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes -o LogLevel=ERROR"
TARGET="$VPS_USER@$VPS_IP"

# Giá trị riêng của VPS, ghi đè .env của máy này
VPS_ENV_OVERRIDES='COMPOSE_FILE=docker-compose.yml:docker-compose.vps.yml
COMPOSE_PROFILES=sso,netserve,dapi,ranger,monitoring
DAPI_S3_ENDPOINT_FOR_STARROCKS=http://host.docker.internal:19900'
# Dịch vụ chạy trên VPS, theo thứ tự (--no-deps: không kéo theo starrocks/starrocks-init của máy dev)
VPS_SERVICES='sr-relay openldap keycloak-db keycloak pki-init netserve redis ranger-db ranger-admin dapi-db dapi-db-backup dapi-redis minio minio-init dapi-api dapi-portal dapi-export-worker prometheus grafana'

sync_code() {
  excl="--exclude=./.git --exclude=./.env --exclude=./.backup --exclude=./docs --exclude=*/__pycache__"
  [ "${1:-}" = "--with-apis" ] || excl="$excl --exclude=./var/apis --exclude=./var/apis-history"
  # shellcheck disable=SC2086
  # dapi-portal chạy bằng user nobody: bind mount trên Linux phải cho nobody ghi được (Docker Desktop thì không cần)
  tar czf - $excl . | $SSH "$TARGET" "mkdir -p $DIR && tar xzf - -C $DIR && cd $DIR && mkdir -p var/apis \
    var/apis-history && chmod 0777 var/apis var/apis-history"
  echo "[vps] đã đẩy code lên $TARGET:~/$DIR"
}

case "${1:-}" in
  sync) shift; sync_code "${1:-}" ;;
  env)
    { grep -v -E '^(VPS_|COMPOSE_FILE=|COMPOSE_PROFILES=|JWT_JWKS_URL=)' .env; printf '\n# ---- Ghi đè cho VPS (scripts/vps.sh env)\n%s\n' "$VPS_ENV_OVERRIDES"; } |
      $SSH "$TARGET" "mkdir -p $DIR && umask 077 && cat > $DIR/.env"
    echo "[vps] đã đẩy .env (bỏ VPS_*)" ;;
  up) $SSH "$TARGET" "cd $DIR && docker compose up -d --build --no-deps $VPS_SERVICES" ;;
  compose) shift; $SSH "$TARGET" "cd $DIR && docker compose $*" ;;
  redeploy) sync_code; $SSH "$TARGET" "cd $DIR && sh scripts/dapi_redeploy.sh" ;;
  tunnel)
    echo "[vps] tunnel: -L 8095 portal, 8443 Keycloak, 9443 Data API, 18180 Keycloak nội bộ, 6080 Ranger, 1389 LDAP, 19900 MinIO, 13000 Grafana; -R VPS:19030 -> StarRocks :9030"
    exec $SSH -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
      -L 8095:127.0.0.1:8095 -L 8443:127.0.0.1:8443 -L 9443:127.0.0.1:9443 -L 18180:127.0.0.1:8180 -L 6080:127.0.0.1:6080 -L 1389:127.0.0.1:1389 -L 19900:127.0.0.1:19900 -L 13000:127.0.0.1:13000 \
      -R 127.0.0.1:19030:127.0.0.1:9030 "$TARGET" ;;
  ssh) shift; if [ $# -gt 0 ]; then $SSH "$TARGET" "cd $DIR && $*"; else exec $SSH -t "$TARGET" "cd $DIR && exec \$SHELL -l"; fi ;;
  *) sed -n '2,24p' "$0"; exit 1 ;;
esac
