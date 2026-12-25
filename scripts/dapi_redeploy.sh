#!/bin/sh
# Build lại image FastAPI và tạo lại dapi-api + dapi-portal + dapi-export-worker (dùng khi sửa code)
cd "$(dirname "$0")/.." && docker compose --profile dapi build dapi-api >/dev/null && \
docker compose --profile sso --profile netserve --profile dapi up -d --no-deps dapi-api dapi-portal dapi-export-worker 2>&1 | grep -v "Running\|Healthy\|Waiting" ; \
for i in $(seq 1 40); do [ "$(docker inspect -f '{{.State.Health.Status}}' poc-dapi-portal)" = healthy ] && [ "$(docker inspect -f '{{.State.Health.Status}}' poc-dapi-api)" = healthy ] && echo ready && exit 0; sleep 3; done; echo "not healthy"; exit 1
