#!/bin/sh
# Kiểm DAPI trên minikube (sau up.sh). Client chạy trong cluster (Job, ảnh dapi:k8s), gọi qua ingress-nginx.
#
#   sh deploy/k8s/test.sh load [CONC] [DURATION] [vary]   tải liên tục (vary: không trúng cache) -> HPA scale lên; hết tải -> scale về 2
#   sh deploy/k8s/test.sh spread [SINCE]           số request mỗi pod dapi-api đã nhận (log truy cập), mặc định 10m
#   sh deploy/k8s/test.sh watch                    số pod + CPU theo HPA mỗi 15 s
#   sh deploy/k8s/test.sh export                   một job export bình thường
#   sh deploy/k8s/test.sh redis                    xóa pod dapi-redis: pod mới phải đọc lại đủ khóa từ PVC
#   sh deploy/k8s/test.sh drain                    gửi job export, xóa pod worker đang chạy nó: job vẫn phải SUCCEEDED
set -eu
cd "$(dirname "$0")/../.."
K="kubectl -n dapi"
IMAGE=$($K get deployment dapi-api -o jsonpath='{.spec.template.spec.containers[0].image}')

job() {   # job <tên> <MODE> <CONC> <DURATION>
  $K delete job "$1" --ignore-not-found --wait=true >/dev/null
  $K create configmap dapi-loadtest-script --from-file=deploy/k8s/loadtest.py --dry-run=client -o yaml \
    | kubectl apply -f - >/dev/null
  cat <<EOF | kubectl apply -f - >/dev/null
apiVersion: batch/v1
kind: Job
metadata: {name: $1, namespace: dapi}
spec:
  backoffLimit: 0
  ttlSecondsAfterFinished: 3600
  template:
    metadata: {labels: {app: dapi-test}}
    spec:
      restartPolicy: Never
      containers:
        - name: t
          image: $IMAGE
          imagePullPolicy: Never
          command: ["python", "-u", "/t/loadtest.py"]
          env: [{name: MODE, value: "$2"}, {name: CONC, value: "$3"}, {name: DURATION, value: "$4"}, {name: VARY, value: "${5:-}"}]
          envFrom: [{secretRef: {name: dapi-loadtest}}]
          resources: {requests: {cpu: 200m, memory: 128Mi}, limits: {cpu: "1", memory: 512Mi}}
          volumeMounts: [{name: t, mountPath: /t}]
      volumes: [{name: t, configMap: {name: dapi-loadtest-script}}]
EOF
  $K wait --for=condition=ready pod -l job-name="$1" --timeout=60s >/dev/null 2>&1 || true
}

case "${1:-}" in
  load)
    job dapi-load load "${2:-8}" "${3:-180}" "$([ "${4:-}" = vary ] && echo 1 || true)"
    $K logs -f job/dapi-load ;;
  spread)
    for p in $($K get pods -l app=dapi-api -o name); do
      printf '%s  %s request\n' "$p" "$($K logs "$p" --since="${2:-10m}" | grep -c '"GET /v1/' || true)"
    done ;;
  watch)
    while true; do
      printf '%s  HPA ' "$(date +%T)"
      $K get hpa dapi-api -o jsonpath='cpu={.status.currentMetrics[0].resource.current.averageUtilization}% pods={.status.currentReplicas} -> {.status.desiredReplicas}{"\n"}'
      $K top pods -l app=dapi-api --no-headers 2>/dev/null | sed 's/^/    /'
      sleep 15
    done ;;
  export)
    job dapi-export export 1 0
    $K wait --for=condition=complete job/dapi-export --timeout=300s >/dev/null || true
    $K logs job/dapi-export ;;
  redis)
    keys() { $K exec deploy/dapi-redis -- redis-cli --scan | sort; }
    $K exec deploy/dapi-redis -- redis-cli SET dapi:test:pvc 1 EX 600 >/dev/null; sleep 2
    before=$(keys)
    $K delete pod -l app=dapi-redis --wait=true >/dev/null
    $K rollout status deployment dapi-redis --timeout=120s
    after=$(keys)
    [ "$before" = "$after" ] && echo "đạt: còn đủ $(echo "$after" | wc -l) khóa" || { echo "MẤT KHÓA"; exit 1; } ;;
  drain)
    job dapi-drain export 1 0
    # Đợi job export có worker nhận, lấy tên pod (worker = <hostname>:<pid>)
    pod=$(docker exec poc-dapi-db sh -c 'for i in $(seq 1200); do
        w=$(psql -U dapi -d dapi_k8s -Atc "SELECT split_part(worker, chr(58), 1) FROM export_job WHERE status = \$\$RUNNING\$\$ LIMIT 1")
        [ -n "$w" ] && echo "$w" && break
        sleep 0.05; done')
    [ -n "$pod" ] || { echo "không thấy job nào chạy sau 60 s"; exit 1; }
    echo "job đang chạy trên $pod: xóa pod này (SIGTERM)"
    $K logs -f "$pod" --since=1s > /tmp/dapi-drain-worker.log 2>&1 &
    $K delete pod "$pod" --wait=false
    $K wait --for=condition=complete job/dapi-drain --timeout=300s >/dev/null || true
    echo "--- client"; $K logs job/dapi-drain
    sleep 3; echo "--- log của pod worker bị xóa"; grep -E "dừng|xong|lỗi|WORKER_LOST|bỏ" /tmp/dapi-drain-worker.log || true ;;
  *) sed -n 2,10p "$0"; exit 1 ;;
esac
