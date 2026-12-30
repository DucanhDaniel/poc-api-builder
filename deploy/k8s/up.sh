#!/bin/sh
# Dựng DAPI (dapi-api + HPA + ingress, dapi-export-worker) trên minikube của VPS, cạnh stack compose đang chạy.
# Chạy trên VPS, trong thư mục chứa dapi/ và deploy/k8s/ (bản xuất sạch từ git, không phải thư mục compose):
#
#   sh deploy/k8s/up.sh                 dựng / cập nhật (build lại ảnh, nạp vào minikube, apply, khởi động lại pod)
#   sh deploy/k8s/up.sh down            xóa namespace dapi, gỡ minikube khỏi mạng compose, tắt minikube
#
# PROJECT = thư mục stack compose: lấy .env, var/apis (bộ API, thành ConfigMap), deploy/tls/ca.crt.
# Pod tới các dịch vụ ngoài cluster qua relay poc-k8s-relay (socat, mạng host) nghe trên gateway của mạng minikube
# (192.168.49.1): 8080 -> Keycloak, 9000 -> MinIO, 5432 -> dapi-db (IP container trong mạng compose), 9030 -> 127.0.0.1:19030 (tunnel ssh
# -> StarRocks máy dev). Không nối container minikube vào mạng compose: CLI minikube (status/start/image load) lỗi khi
# node có hai IP. Không dùng sr-relay của compose (172.17.0.1): trong node, 172.17.0.1 là docker0 của chính node.
# Container compose tạo lại (IP đổi) thì chạy lại up.sh.
set -eu
cd "$(dirname "$0")/../.."
PROJECT="${PROJECT:-$HOME/poc-api-builder}"
NET=poc-data-api-net
K="kubectl -n dapi"
CLIENT_USER="${CLIENT_USER:-cuong.le}"

envv() { grep -m1 -E "^$1=" "$PROJECT/.env" | cut -d= -f2- || true; }
ip_of() { docker inspect -f "{{(index .NetworkSettings.Networks \"$NET\").IPAddress}}" "$1"; }

if [ "${1:-}" = "down" ]; then
  kubectl delete namespace dapi --ignore-not-found
  kubectl -n ingress-nginx delete service ingress-pods --ignore-not-found
  docker rm -f poc-k8s-relay >/dev/null 2>&1 || true
  minikube stop
  exit 0
fi

echo "== minikube"
minikube status >/dev/null 2>&1 || minikube start
minikube addons enable metrics-server >/dev/null
minikube addons enable ingress >/dev/null
kubectl -n ingress-nginx wait --for=condition=ready pod -l app.kubernetes.io/component=controller --timeout=300s
MK_GW=$(docker network inspect minikube -f '{{(index .IPAM.Config 0).Gateway}}')
KC_IP=$(ip_of poc-keycloak); MINIO_IP=$(ip_of poc-dapi-minio); PG_IP=$(ip_of poc-dapi-db)
docker rm -f poc-k8s-relay >/dev/null 2>&1 || true
docker run -d --name poc-k8s-relay --restart unless-stopped --network host --entrypoint sh alpine/socat:1.8.0.3 -c "
  socat TCP-LISTEN:8080,bind=$MK_GW,fork,reuseaddr TCP:$KC_IP:8080 &
  socat TCP-LISTEN:9000,bind=$MK_GW,fork,reuseaddr TCP:$MINIO_IP:9000 &
  socat TCP-LISTEN:5432,bind=$MK_GW,fork,reuseaddr TCP:$PG_IP:5432 &
  socat TCP-LISTEN:9030,bind=$MK_GW,fork,reuseaddr TCP:127.0.0.1:${SR_TUNNEL_PORT:-19030} &
  wait" >/dev/null

echo "== ảnh poc-data-api/dapi:k8s"
docker build -q -t poc-data-api/dapi:k8s dapi/
# Tag theo mã ảnh: "minikube image load" không ghi đè được tag đang có pod dùng (không báo lỗi, pod cứ chạy ảnh cũ)
IMAGE="poc-data-api/dapi:k8s-$(docker image inspect -f '{{.Id}}' poc-data-api/dapi:k8s | cut -d: -f2 | cut -c1-12)"
docker tag poc-data-api/dapi:k8s "$IMAGE"
minikube image load "$IMAGE"
docker exec minikube docker image inspect "$IMAGE" >/dev/null || { echo "Không nạp được $IMAGE vào minikube" >&2; exit 1; }

echo "== Postgres: database dapi_k8s (job export của cluster, tách khỏi job của compose)"
PSQL="docker exec -i poc-dapi-db psql -q -v ON_ERROR_STOP=1 -U dapi"
[ -n "$($PSQL -d dapi -Atc "SELECT 1 FROM pg_roles WHERE rolname = 'dapi_jobs'")" ] || {
  echo "Chưa có role dapi_jobs: cập nhật dapi-portal của compose trước (portal tạo role này)" >&2; exit 1; }
[ -n "$($PSQL -d dapi -Atc "SELECT 1 FROM pg_database WHERE datname = 'dapi_k8s'")" ] || $PSQL -d dapi -c "CREATE DATABASE dapi_k8s"
{ docker run --rm poc-data-api/dapi:k8s python -c "from app.export import JOB_SCHEMA; print(JOB_SCHEMA)"
  echo "GRANT SELECT, INSERT, UPDATE, DELETE ON export_job TO dapi_jobs;"; } | $PSQL -d dapi_k8s

echo "== cấu hình, secret, dịch vụ ngoài cluster"
kubectl create namespace dapi --dry-run=client -o yaml | kubectl apply -f -
$K create configmap dapi-apis --from-file="$PROJECT/var/apis" --dry-run=client -o yaml | kubectl apply -f -
$K create configmap dapi-ca --from-file=ca.crt="$PROJECT/deploy/tls/ca.crt" --dry-run=client -o yaml | kubectl apply -f -
KC_PUBLIC=$(envv KEYCLOAK_PUBLIC_URL); PUBLIC_API=$(envv DAPI_PUBLIC_API_URL); S3_FOR_SR=$(envv DAPI_S3_ENDPOINT_FOR_STARROCKS)
$K create configmap dapi-config --dry-run=client -o yaml \
  --from-literal=OIDC_ISSUER="${KC_PUBLIC:-http://localhost:8180}/realms/dapi" \
  --from-literal=DAPI_PUBLIC_API_URL="${PUBLIC_API:-https://netserve:9443}" \
  --from-literal=EXPORT_S3_ENDPOINT_FOR_STARROCKS="${S3_FOR_SR:-http://host.docker.internal:19900}" | kubectl apply -f -
python3 deploy/k8s/seed.py secrets "$PROJECT"

ext() {   # Service không selector + EndpointSlice: tên dịch vụ compose -> IP container
  cat <<EOF
apiVersion: v1
kind: Service
metadata: {name: $1, namespace: dapi}
spec: {ports: [{name: p, port: $2, targetPort: $2}]}
---
apiVersion: discovery.k8s.io/v1
kind: EndpointSlice
metadata: {name: $1-ext, namespace: dapi, labels: {kubernetes.io/service-name: $1}}
addressType: IPv4
ports: [{name: p, port: $2}]
endpoints: [{addresses: ["$3"]}]
---
EOF
}
{ ext keycloak 8080 "$MK_GW"; ext minio 9000 "$MK_GW"; ext starrocks 9030 "$MK_GW"; ext postgres 5432 "$MK_GW"; } | kubectl apply -f -

echo "== DAPI"
old=$($K get deployment dapi-api -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null || true)
sed "s#image: poc-data-api/dapi:k8s\$#image: $IMAGE#" deploy/k8s/dapi.yaml | kubectl apply -f -
# Ảnh không đổi thì apply không thay pod: tự khởi động lại để nhận Secret / ConfigMap mới
[ "$old" != "$IMAGE" ] || $K rollout restart deployment dapi-api dapi-export-worker >/dev/null
$K rollout status deployment dapi-redis --timeout=120s
$K rollout status deployment dapi-api --timeout=300s
$K rollout status deployment dapi-export-worker --timeout=600s
python3 deploy/k8s/seed.py client "$PROJECT" "$CLIENT_USER"
# Dọn ảnh DAPI cũ trên máy và trong node (ảnh còn container dùng thì docker tự từ chối xóa)
for t in $(docker images --format '{{.Repository}}:{{.Tag}}' poc-data-api/dapi | grep ':k8s-' | grep -vF "$IMAGE"); do
  docker rmi "$t" >/dev/null 2>&1 || true; done
for t in $(docker exec minikube docker images --format '{{.Repository}}:{{.Tag}}' poc-data-api/dapi | grep -vF "$IMAGE"); do
  docker exec minikube docker rmi "$t" >/dev/null 2>&1 || true; done
$K get pods,hpa,ingress -o wide
