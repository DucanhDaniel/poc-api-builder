#!/bin/sh
# Dựng DAPI (dapi-api + HPA + ingress, dapi-export-worker) trên minikube của VPS, cạnh stack compose đang chạy.
# Chạy trên VPS, trong thư mục chứa dapi/ và deploy/k8s/ (bản xuất sạch từ git, không phải thư mục compose):
#
#   sh deploy/k8s/up.sh                 dựng / cập nhật (build lại ảnh, nạp vào minikube, apply, khởi động lại pod)
#   sh deploy/k8s/up.sh down            xóa namespace dapi, gỡ minikube khỏi mạng compose, tắt minikube
#
# PROJECT = thư mục stack compose: lấy .env, var/apis (bộ API, thành ConfigMap), deploy/tls/ca.crt.
# Minikube (driver docker) được nối vào mạng compose để pod tới được Keycloak, MinIO. StarRocks: relay riêng
# poc-sr-relay-k8s nghe trên gateway của mạng minikube (192.168.49.1:9030) -> 127.0.0.1:19030 (tunnel ssh -> StarRocks
# máy dev). Không dùng được sr-relay của compose (172.17.0.1): trong node minikube, 172.17.0.1 là docker0 của chính
# node. Các dịch vụ ngoài là Service không selector trỏ tới IP: container compose tạo lại (IP đổi) thì chạy lại up.sh.
set -eu
cd "$(dirname "$0")/../.."
PROJECT="${PROJECT:-$HOME/poc-api-builder}"
NET=poc-data-api-net
K="kubectl -n dapi"
CLIENT_USER="${CLIENT_USER:-cuong.le}"

envv() { grep -m1 -E "^$1=" "$PROJECT/.env" | cut -d= -f2- || true; }
ip_of() { docker inspect -f "{{(index .NetworkSettings.Networks \"$NET\").IPAddress}}" "$1"; }
connected() { docker inspect -f '{{json .NetworkSettings.Networks}}' minikube | grep -q "\"$NET\""; }

if [ "${1:-}" = "down" ]; then
  kubectl delete namespace dapi --ignore-not-found
  kubectl -n ingress-nginx delete service ingress-pods --ignore-not-found
  if connected; then docker network disconnect "$NET" minikube; fi
  docker rm -f poc-sr-relay-k8s >/dev/null 2>&1 || true
  minikube stop
  exit 0
fi

echo "== minikube"
minikube status >/dev/null 2>&1 || minikube start
minikube addons enable metrics-server >/dev/null
minikube addons enable ingress >/dev/null
connected || docker network connect "$NET" minikube
kubectl -n ingress-nginx wait --for=condition=ready pod -l app.kubernetes.io/component=controller --timeout=300s
MK_GW=$(docker network inspect minikube -f '{{(index .IPAM.Config 0).Gateway}}')
if [ -z "$(docker ps -q -f name=^poc-sr-relay-k8s$)" ]; then
  docker rm -f poc-sr-relay-k8s >/dev/null 2>&1 || true
  docker run -d --name poc-sr-relay-k8s --restart unless-stopped --network host alpine/socat:1.8.0.3 \
    "TCP-LISTEN:9030,bind=$MK_GW,fork,reuseaddr" "TCP:127.0.0.1:${SR_TUNNEL_PORT:-19030}" >/dev/null
fi

echo "== ảnh poc-data-api/dapi:k8s"
docker build -q -t poc-data-api/dapi:k8s dapi/
minikube image load --overwrite=true poc-data-api/dapi:k8s

echo "== cấu hình, secret, dịch vụ ngoài cluster"
kubectl create namespace dapi --dry-run=client -o yaml | kubectl apply -f -
$K create configmap dapi-apis --from-file="$PROJECT/var/apis" --dry-run=client -o yaml | kubectl apply -f -
$K create configmap dapi-ca --from-file=ca.crt="$PROJECT/deploy/tls/ca.crt" --dry-run=client -o yaml | kubectl apply -f -
KC_PUBLIC=$(envv KEYCLOAK_PUBLIC_URL); PUBLIC_API=$(envv DAPI_PUBLIC_API_URL); S3_FOR_SR=$(envv DAPI_S3_ENDPOINT_FOR_STARROCKS)
$K create configmap dapi-config --dry-run=client -o yaml \
  --from-literal=OIDC_ISSUER="${KC_PUBLIC:-http://localhost:8180}/realms/poc" \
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
{ ext keycloak 8080 "$(ip_of poc-keycloak)"; ext minio 9000 "$(ip_of poc-dapi-minio)"
  ext starrocks 9030 "$MK_GW"; } | kubectl apply -f -

echo "== DAPI"
existed=$($K get deployment dapi-api -o name 2>/dev/null || true)
kubectl apply -f deploy/k8s/dapi.yaml
# Ảnh cùng tag: lần cập nhật phải khởi động lại pod để nhận ảnh mới (lần đầu thì không cần)
[ -z "$existed" ] || $K rollout restart deployment dapi-api dapi-export-worker >/dev/null
$K rollout status deployment dapi-redis --timeout=120s
$K rollout status deployment dapi-api --timeout=300s
$K rollout status deployment dapi-export-worker --timeout=600s
python3 deploy/k8s/seed.py client "$PROJECT" "$CLIENT_USER"
$K get pods,hpa,ingress -o wide
