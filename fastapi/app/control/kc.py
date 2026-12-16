"""Keycloak Admin API, qua service account dap-control (realm-management: manage-clients, view-clients).

Mỗi credential của hệ thống kết nối là một client Keycloak confidential, chỉ bật client_credentials, token sống
ngắn (mặc định 5 phút), audience "dap-api" (qua client scope dùng chung dap-api-audience). Mọi thao tác chỉ chạm client có tiền tố "sys-": quyền manage-clients
của Keycloak rộng hơn thế, nên ràng buộc này nằm ở code (xem README, mục rủi ro)."""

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
        r = await http.post(f"{S.OIDC_INTERNAL}/token", data={"grant_type": "client_credentials"},
                            auth=(S.CONTROL_CLIENT_ID, S.CONTROL_CLIENT_SECRET))
        if r.status_code != 200:
            raise KeycloakError(f"dap-control could not obtain a token: HTTP {r.status_code}")
        d = r.json()
        self._token, self._exp = d["access_token"], time.time() + d.get("expires_in", 60)
        return self._token

    async def _req(self, method: str, path: str, **kw) -> httpx.Response:
        url = f"{S.KC_INTERNAL}/admin/realms/{S.REALM}{path}"
        for attempt in (0, 1):
            token = await self._get_token(force=attempt == 1)
            r = await http.request(method, url, headers={"Authorization": f"Bearer {token}"}, **kw)
            if r.status_code != 401:
                return r
        return r

    async def _audience_scope_id(self) -> str:
        if not self._scope_id:
            r = await self._req("GET", "/client-scopes")
            if r.status_code != 200:
                raise KeycloakError(f"Could not read client scopes: HTTP {r.status_code}")
            hit = [x["id"] for x in r.json() if x["name"] == S.AUDIENCE_SCOPE]
            if not hit:
                raise KeycloakError(f"Client scope {S.AUDIENCE_SCOPE} is missing. Run: docker compose run --rm dap-keycloak-init")
            self._scope_id = hit[0]
        return self._scope_id

    @staticmethod
    def _check(client_id: str) -> None:
        if not client_id.startswith(S.CRED_PREFIX):
            raise KeycloakError(f"Refusing to modify client outside the managed prefix: {client_id}")

    async def create_client(self, client_id: str, description: str) -> tuple[str, str]:
        """Tạo client, trả (id nội bộ, secret). Secret chỉ đọc một lần ở đây để hiện cho quản trị."""
        self._check(client_id)
        body = {
            "clientId": client_id, "name": client_id, "description": description[:255], "enabled": True,
            "protocol": "openid-connect", "publicClient": False, "clientAuthenticatorType": "client-secret",
            "serviceAccountsEnabled": True, "standardFlowEnabled": False, "implicitFlowEnabled": False,
            "directAccessGrantsEnabled": False, "frontchannelLogout": False, "fullScopeAllowed": False,
            "attributes": {"access.token.lifespan": str(S.CRED_TOKEN_LIFESPAN_SEC),
                           "client_credentials.use_refresh_token": "false",
                           "dap.managed": "true"},
        }
        r = await self._req("POST", "/clients", json=body)
        if r.status_code != 201:
            raise KeycloakError(f"Creating client {client_id} failed: HTTP {r.status_code} {r.text[:200]}")
        kc_id = r.headers["Location"].rstrip("/").rsplit("/", 1)[-1]
        # audience "dap-api": gắn client scope dùng chung (job dap-keycloak-init tạo). Keycloak không cho
        # manage-clients tự tạo protocol mapper -> control plane không tự chế được claim nào trong token.
        try:
            scope_id = await self._audience_scope_id()
            r = await self._req("PUT", f"/clients/{kc_id}/default-client-scopes/{scope_id}")
            if r.status_code not in (200, 204):
                raise KeycloakError(f"Adding the audience scope to {client_id} failed: HTTP {r.status_code}")
        except Exception:
            await self._req("DELETE", f"/clients/{kc_id}")
            raise
        r = await self._req("GET", f"/clients/{kc_id}/client-secret")
        if r.status_code != 200:
            raise KeycloakError(f"Reading the secret of {client_id} failed: HTTP {r.status_code}")
        return kc_id, r.json()["value"]

    async def set_enabled(self, kc_id: str, client_id: str, enabled: bool) -> None:
        self._check(client_id)
        r = await self._req("GET", f"/clients/{kc_id}")
        if r.status_code == 404:
            return
        rep = r.json()
        if rep.get("clientId") != client_id:
            raise KeycloakError("Sai client")
        rep["enabled"] = enabled
        r = await self._req("PUT", f"/clients/{kc_id}", json=rep)
        if r.status_code not in (200, 204):
            raise KeycloakError(f"Updating {client_id} failed: HTTP {r.status_code}")

    async def delete_client(self, kc_id: str, client_id: str) -> None:
        self._check(client_id)
        r = await self._req("DELETE", f"/clients/{kc_id}")
        if r.status_code not in (204, 404):
            raise KeycloakError(f"Deleting {client_id} failed: HTTP {r.status_code}")


kc = KeycloakAdmin()
