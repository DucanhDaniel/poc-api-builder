"""Keycloak Admin API, qua service account dapi-control (realm-management: manage-clients, view-clients)
của realm client S.CLIENT_REALM, tách khỏi realm người dùng (S.REALM).

Người dùng gọi API bằng OAuth2 client_credentials: mỗi client là một client Keycloak confidential, chỉ bật
client_credentials, token sống ngắn (CLIENT_TOKEN_LIFESPAN_SEC), audience "dapi-api" (client scope dùng chung
dapi-api-audience). Người dùng tự tạo trong SSA; guard của Data API nhận token, tra client_id -> người dùng trong Redis.
Mọi thao tác chỉ chạm client có tiền tố "dapi-": quyền manage-clients của Keycloak rộng hơn thế, nên ràng buộc này
nằm ở code."""

import time

import httpx

from . import settings as S
from .rt import http


class KeycloakError(Exception):
    pass


class KeycloakAdmin:
    def __init__(self) -> None:
        self._token = ""
        self._exp = 0.0
        self._scope_id = ""

    async def _get_token(self, force: bool = False) -> str:
        if not force and self._token and time.time() < self._exp - 30:
            return self._token
        r = await http.post(S.CLIENT_REALM_TOKEN_URL, data={"grant_type": "client_credentials"},
                            auth=(S.CONTROL_CLIENT_ID, S.CONTROL_CLIENT_SECRET))
        if r.status_code != 200:
            raise KeycloakError(f"dapi-control could not obtain a token: HTTP {r.status_code}")
        d = r.json()
        self._token, self._exp = d["access_token"], time.time() + d.get("expires_in", 60)
        return self._token

    async def _req(self, method: str, path: str, **kw) -> httpx.Response:
        url = S.CLIENT_REALM_ADMIN_URL + path
        try:
            for attempt in (0, 1):
                token = await self._get_token(force=attempt == 1)
                r = await http.request(method, url, headers={"Authorization": f"Bearer {token}"}, **kw)
                if r.status_code != 401:
                    return r
            return r
        except httpx.HTTPError as e:
            raise KeycloakError(f"Keycloak unreachable: {e}") from None

    async def _audience_scope_id(self) -> str:
        if not self._scope_id:
            r = await self._req("GET", "/client-scopes")
            if r.status_code != 200:
                raise KeycloakError(f"Could not read client scopes: HTTP {r.status_code}")
            hit = [x["id"] for x in r.json() if x["name"] == S.AUDIENCE_SCOPE]
            if not hit:
                raise KeycloakError(f"Client scope {S.AUDIENCE_SCOPE} is missing. "
                                    "Run: docker compose run --rm dapi-keycloak-init")
            self._scope_id = hit[0]
        return self._scope_id

    @staticmethod
    def _check(client_id: str) -> None:
        if not client_id.startswith(S.CLIENT_PREFIX):
            raise KeycloakError(f"Refusing to modify client outside the managed prefix: {client_id}")
        if client_id in S.RESERVED_CLIENT_IDS:
            raise KeycloakError(f"Refusing to modify DAPI's own client: {client_id}")

    async def get_secret(self, kc_id: str, client_id: str) -> str:
        """Đọc secret hiện tại (người dùng xem lại trong SSA; DAPI không lưu secret)."""
        self._check(client_id)
        return await self._secret(kc_id, client_id)

    async def _secret(self, kc_id: str, client_id: str) -> str:
        r = await self._req("GET", f"/clients/{kc_id}/client-secret")
        if r.status_code != 200:
            raise KeycloakError(f"Reading the secret of {client_id} failed: HTTP {r.status_code}")
        return r.json()["value"]

    async def create_client(self, client_id: str, username: str, description: str) -> tuple[str, str]:
        """Tạo client, trả (id nội bộ, secret). Secret chỉ đọc ở đây để hiện cho người dùng một lần."""
        self._check(client_id)
        body = {
            "clientId": client_id, "name": client_id, "description": description[:255], "enabled": True,
            "protocol": "openid-connect", "publicClient": False, "clientAuthenticatorType": "client-secret",
            "serviceAccountsEnabled": True, "standardFlowEnabled": False, "implicitFlowEnabled": False,
            "directAccessGrantsEnabled": False, "frontchannelLogout": False, "fullScopeAllowed": False,
            "attributes": {"access.token.lifespan": str(S.CLIENT_TOKEN_LIFESPAN_SEC),
                           "client_credentials.use_refresh_token": "false",
                           "dapi.managed": "true", "dapi.user": username},
        }
        r = await self._req("POST", "/clients", json=body)
        if r.status_code != 201:
            raise KeycloakError(f"Creating client {client_id} failed: HTTP {r.status_code} {r.text[:200]}")
        kc_id = r.headers["Location"].rstrip("/").rsplit("/", 1)[-1]
        # audience "dapi-api": gắn client scope dùng chung (job dapi-keycloak-init tạo). Keycloak không cho
        # manage-clients tự tạo protocol mapper -> control plane không tự chế được claim nào trong token.
        try:
            scope_id = await self._audience_scope_id()
            r = await self._req("PUT", f"/clients/{kc_id}/default-client-scopes/{scope_id}")
            if r.status_code not in (200, 204):
                raise KeycloakError(f"Adding the audience scope to {client_id} failed: HTTP {r.status_code}")
            return kc_id, await self._secret(kc_id, client_id)
        except Exception:
            await self._req("DELETE", f"/clients/{kc_id}")
            raise

    async def _get(self, kc_id: str, client_id: str) -> dict | None:
        r = await self._req("GET", f"/clients/{kc_id}")
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise KeycloakError(f"Reading {client_id} failed: HTTP {r.status_code}")
        rep = r.json()
        if rep.get("clientId") != client_id:
            raise KeycloakError(f"Keycloak client {kc_id} is not {client_id}")
        return rep

    async def regenerate_secret(self, kc_id: str, client_id: str) -> str:
        self._check(client_id)
        if await self._get(kc_id, client_id) is None:
            raise KeycloakError(f"Client {client_id} no longer exists in Keycloak")
        r = await self._req("POST", f"/clients/{kc_id}/client-secret")
        if r.status_code != 200:
            raise KeycloakError(f"Regenerating the secret of {client_id} failed: HTTP {r.status_code}")
        return r.json()["value"]

    async def set_enabled(self, kc_id: str, client_id: str, enabled: bool) -> None:
        self._check(client_id)
        rep = await self._get(kc_id, client_id)
        if rep is None or rep.get("enabled") == enabled:
            return
        rep["enabled"] = enabled
        r = await self._req("PUT", f"/clients/{kc_id}", json=rep)
        if r.status_code not in (200, 204):
            raise KeycloakError(f"Updating {client_id} failed: HTTP {r.status_code}")

    async def delete_client(self, kc_id: str, client_id: str) -> None:
        self._check(client_id)
        if await self._get(kc_id, client_id) is None:
            return
        r = await self._req("DELETE", f"/clients/{kc_id}")
        if r.status_code not in (204, 404):
            raise KeycloakError(f"Deleting {client_id} failed: HTTP {r.status_code}")


kc = KeycloakAdmin()
