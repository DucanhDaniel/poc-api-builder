#!/bin/sh
# Build lại image FastAPI và tạo lại dap-api + dap-portal (dùng khi sửa code)
cd "$(dirname "$0")/.." && docker compose --profile dap build dap-api >/dev/null && \
docker compose --profile sso --profile netserve --profile dap up -d --no-deps dap-api dap-portal 2>&1 | grep -v "Running\|Healthy\|Waiting" ; \
for i in $(seq 1 40); do [ "$(docker inspect -f '{{.State.Health.Status}}' poc-dap-portal)" = healthy ] && [ "$(docker inspect -f '{{.State.Health.Status}}' poc-dap-api)" = healthy ] && echo ready && exit 0; sleep 3; done; echo "not healthy"; exit 1
