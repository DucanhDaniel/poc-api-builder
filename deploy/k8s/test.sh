#!/bin/sh
# Kiểm DAPI trên minikube (sau up.sh). Client chạy trong cluster (Job, ảnh dapi:k8s), gọi qua ingress-nginx.
#
#   sh deploy/k8s/test.sh load [CONC] [DURATION]   tải liên tục -> HPA scale lên; hết tải -> scale về 2
#   sh deploy/k8s/test.sh spread [SINCE]           số request mỗi pod dapi-api đã nhận (log truy cập), mặc định 10m
#   sh deploy/k8s/test.sh watch                    số pod + CPU theo HPA mỗi 15 s
#   sh deploy/k8s/test.sh export                   một job export bình thường
#   sh deploy/k8s/test.sh drain                    gửi job export, xóa pod worker đang chạy nó: job vẫn phải SUCCEEDED
set -eu
cd "$(dirname "$0")/../.."
K="kubectl -n dapi"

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
          image: poc-data-api/dapi:k8s
          imagePullPolicy: Never
          command: ["python", "-u", "/t/loadtest.py"]
          env: [{name: MODE, value: "$2"}, {name: CONC, value: "$3"}, {name: DURATION, value: "$4"}]
          envFrom: [{secretRef: {name: dapi-loadtest}}]
          resources: {requests: {cpu: 200m, memory: 128Mi}, limits: {cpu: "1", memory: 512Mi}}
          volumeMounts: [{name: t, mountPath: /t}]
      volumes: [{name: t, configMap: {name: dapi-loadtest-script}}]
EOF
  $K wait --for=condition=ready pod -l job-name="$1" --timeout=60s >/dev/null 2>&1 || true
}

case "${1:-}" in
  load)
    job dapi-load load "${2:-16}" "${3:-180}"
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
  drain)
    job dapi-drain export 1 0
    # Đợi job export có worker nhận (dapi:export:running + trường worker), lấy tên pod (worker = <hostname>:<pid>)
    pod=$($K exec deploy/dapi-redis -- sh -c 'while true; do
        id=$(redis-cli ZRANGE dapi:export:running 0 0)
        [ -n "$id" ] && redis-cli GET "dapi:export:job:$id" | grep -o "\"worker\": *\"[^\":]*" | grep -o "[^\"]*$" && break
        sleep 0.05; done')
    echo "job đang chạy trên $pod: xóa pod này (SIGTERM)"
    $K logs -f "$pod" --since=1s > /tmp/dapi-drain-worker.log 2>&1 &
    $K delete pod "$pod" --wait=false
    $K wait --for=condition=complete job/dapi-drain --timeout=300s >/dev/null || true
    echo "--- client"; $K logs job/dapi-drain
    sleep 3; echo "--- log của pod worker bị xóa"; grep -E "dừng|xong|lỗi|WORKER_LOST|bỏ" /tmp/dapi-drain-worker.log || true ;;
  *) sed -n 2,9p "$0"; exit 1 ;;
esac
