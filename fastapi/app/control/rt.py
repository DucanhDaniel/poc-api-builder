"""Client dùng chung trong control plane."""

import httpx
import redis.asyncio as aioredis

from app.guard import Jwks

from . import settings as S

redis = aioredis.Redis.from_url(S.REDIS_URL, decode_responses=True, socket_timeout=3, socket_connect_timeout=3)
# Kết nối riêng cho vòng đọc usage: XREADGROUP BLOCK 5s cần socket_timeout dài hơn thời gian chờ
redis_stream = aioredis.Redis.from_url(S.REDIS_URL, decode_responses=True, socket_timeout=15, socket_connect_timeout=3)
http = httpx.AsyncClient(timeout=15)
jwks = Jwks(f"{S.OIDC_INTERNAL}/certs")
