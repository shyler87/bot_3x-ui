"""3x-ui API client for VPN management.

Supports the 3x-ui v3.x panel API (`/panel/api/clients/*`) which replaced the
legacy `addClient`/`updateClient`/`delClient` endpoints. Authentication uses a
scoped Bearer API token when ``XUI_API_TOKEN`` is configured; otherwise the
client falls back to a CSRF-protected cookie session.
"""

import base64
import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode

import httpx

from core.config import settings
from core.logger import log


class XUIClientError(Exception):
    """Custom exception for XUI client errors."""


# Characters the panel accepts in a client email (it rejects spaces, Cyrillic, etc.)
_EMAIL_SAFE_CHARS = re.compile(r"[^A-Za-z0-9_.@+-]")

# Simple Cyrillic -> Latin transliteration for client names
_CYRILLIC_TO_LATIN = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def transliterate(text: str) -> str:
    """Transliterate Cyrillic text to Latin script."""
    result = []
    for char in (text or ""):
        lower = char.lower()
        if lower in _CYRILLIC_TO_LATIN:
            replacement = _CYRILLIC_TO_LATIN[lower]
            if char.isupper():
                replacement = replacement.capitalize()
            result.append(replacement)
        else:
            result.append(char)
    return "".join(result)


def sanitize_email(email: str, fallback: str = "user") -> str:
    """Return an email the 3x-ui panel accepts.

    Cyrillic characters are transliterated to Latin before sanitizing,
    so names like 'Иван' become 'Ivan' instead of '___'.
    """
    email = transliterate(email or "")
    cleaned = _EMAIL_SAFE_CHARS.sub("_", email.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_.@-")
    return cleaned or fallback


class XUIClient:
    """HTTP client for the 3x-ui panel API."""

    def __init__(self):
        self.base_url = settings.XUI_BASE_URL.rstrip("/")
        self.api_token = getattr(settings, "XUI_API_TOKEN", "") or ""
        self.username = getattr(settings, "XUI_USERNAME", "") or ""
        self.password = getattr(settings, "XUI_PASSWORD", "") or ""
        self.session_cookie: Optional[str] = None
        self._csrf_token: Optional[str] = None
        self.client: Optional[httpx.AsyncClient] = None

    async def __aenter__(self):
        """Async context manager entry."""
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0),
            follow_redirects=True,
            verify=settings.XUI_VERIFY_SSL,
        )
        if not self.api_token:
            await self.login()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        if self.client:
            await self.client.aclose()

    # ------------------------------------------------------------------ auth

    def _auth_headers(self) -> Dict[str, str]:
        if self.api_token:
            return {"Authorization": f"Bearer {self.api_token}"}
        headers = {"X-Requested-With": "XMLHttpRequest"}
        if self._csrf_token:
            headers["X-CSRF-Token"] = self._csrf_token
        return headers

    async def _fetch_csrf_token(self) -> str:
        url = f"{self.base_url}/csrf-token"
        response = await self.client.get(
            url,
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        if response.status_code != 200:
            raise XUIClientError(
                f"Failed to fetch CSRF token: HTTP {response.status_code}"
            )
        data = response.json()
        token = data.get("obj") or data.get("token") or ""
        if not token:
            raise XUIClientError("CSRF token not present in panel response")
        self._csrf_token = token
        return token

    async def login(self) -> bool:
        """Authenticate with username/password and store the session cookie."""
        if self.api_token:
            log.info("Using 3x-ui API token authentication")
            return True

        login_url = f"{self.base_url}/login"
        try:
            log.info(f"Authenticating with 3x-ui panel: {self.base_url}")
            # Prime the session cookie.
            await self.client.get(
                f"{self.base_url}/", headers={"X-Requested-With": "XMLHttpRequest"}
            )
            token = await self._fetch_csrf_token()

            response = await self.client.post(
                login_url,
                json={"username": self.username, "password": self.password},
                headers={
                    "Content-Type": "application/json",
                    "X-Requested-With": "XMLHttpRequest",
                    "X-CSRF-Token": token,
                },
            )

            if response.status_code != 200:
                log.error(
                    f"Authentication failed: HTTP {response.status_code} - "
                    f"{response.text[:300]}"
                )
                raise XUIClientError(
                    f"Authentication failed with status {response.status_code}"
                )

            data = response.json()
            if not data.get("success"):
                log.error(f"Authentication rejected: {data}")
                raise XUIClientError(
                    f"Authentication failed: {data.get('msg', 'unknown error')}"
                )

            cookie_header = "; ".join(
                f"{name}={value}" for name, value in self.client.cookies.items()
            )
            self.session_cookie = cookie_header or None
            log.info("Successfully authenticated with 3x-ui panel")
            return True

        except httpx.ConnectError as e:
            log.error(f"Connection error during login: {e}")
            raise XUIClientError(f"Connection failed: Cannot connect to {login_url}")
        except httpx.TimeoutException as e:
            log.error(f"Timeout error during login: {e}")
            raise XUIClientError(f"Connection timeout to {login_url}")
        except XUIClientError:
            raise
        except Exception as e:
            log.error(f"Login error: {type(e).__name__} - {e}")
            raise XUIClientError(f"Login failed: {type(e).__name__} - {e}")

    # --------------------------------------------------------------- requests

    async def _make_request(
        self,
        method: str,
        endpoint: str,
        data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        retry_on_auth_error: bool = True,
    ) -> Dict[str, Any]:
        """Make an HTTP request with token/cookie auth, retries and error handling."""
        if not self.client:
            raise XUIClientError("Client not initialized. Use async context manager.")

        url = f"{self.base_url}{endpoint}"
        headers = self._auth_headers()

        try:
            start_time = datetime.now()

            if method.upper() == "GET":
                response = await self.client.get(url, headers=headers, params=params)
            elif method.upper() == "POST":
                response = await self.client.post(
                    url, json=data, headers=headers, params=params
                )
            else:
                raise XUIClientError(f"Unsupported HTTP method: {method}")

            elapsed = (datetime.now() - start_time).total_seconds()
            log.info(
                f"XUI API {method} {endpoint} - Status: {response.status_code} "
                f"- Time: {elapsed:.2f}s"
            )

            # Session auth expired -> re-login once (CSRF flow needs a fresh token
            # for POST requests as well).
            if response.status_code in (401, 403) and retry_on_auth_error:
                log.warning(
                    f"XUI API returned {response.status_code}, re-authenticating..."
                )
                if self.api_token:
                    raise XUIClientError(
                        "3x-ui API token is invalid or expired. Update XUI_API_TOKEN."
                    )
                await self.login()
                return await self._make_request(
                    method, endpoint, data, params, retry_on_auth_error=False
                )

            if response.status_code >= 400:
                log.error(f"XUI API error: {response.status_code} - {response.text}")
                raise XUIClientError(
                    f"API request failed with status {response.status_code}"
                )

            return response.json()

        except httpx.RequestError as e:
            log.error(f"Network error during XUI API request: {e}")
            raise XUIClientError(f"Network error: {e}")
        except json.JSONDecodeError as e:
            log.error(f"Failed to parse JSON response: {e}")
            raise XUIClientError(f"Invalid JSON response: {e}")

    @staticmethod
    def _unwrap(result: Dict[str, Any], action: str) -> Any:
        if not result.get("success"):
            raise XUIClientError(f"{action}: {result.get('msg') or 'unknown error'}")
        return result.get("obj")

    @staticmethod
    def _as_dict(value: Any, default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        return default or {}

    # --------------------------------------------------------------- inbounds

    async def get_inbound_list(self) -> List[Dict[str, Any]]:
        """Get the list of all inbounds."""
        log.info("Getting inbound list")
        result = await self._make_request("GET", "/panel/api/inbounds/list")
        if result.get("success"):
            return result.get("obj") or []
        return []

    async def get_inbound_options(self) -> List[Dict[str, Any]]:
        """Get a lightweight inbound picker projection."""
        result = await self._make_request("GET", "/panel/api/inbounds/options")
        if result.get("success"):
            return result.get("obj") or []
        return []

    # ----------------------------------------------------------- client groups

    async def list_client_groups(self) -> List[Dict[str, Any]]:
        result = await self._make_request("GET", "/panel/api/clients/groups")
        return list(self._unwrap(result, "list_client_groups") or [])

    async def get_client_group_emails(self, name: str) -> List[str]:
        encoded = quote(name, safe="")
        result = await self._make_request(
            "GET", f"/panel/api/clients/groups/{encoded}/emails"
        )
        obj = self._unwrap(result, "get_client_group_emails") or []
        return [str(item) for item in obj if item]

    async def create_client_group(self, name: str) -> bool:
        result = await self._make_request(
            "POST", "/panel/api/clients/groups/create", {"name": name}
        )
        self._unwrap(result, "create_client_group")
        return True

    async def rename_client_group(self, old_name: str, new_name: str) -> bool:
        result = await self._make_request(
            "POST",
            "/panel/api/clients/groups/rename",
            {"oldName": old_name, "newName": new_name},
        )
        self._unwrap(result, "rename_client_group")
        return True

    async def delete_client_group(self, name: str) -> bool:
        result = await self._make_request(
            "POST", "/panel/api/clients/groups/delete", {"name": name}
        )
        self._unwrap(result, "delete_client_group")
        return True

    async def bulk_add_clients_to_group(self, emails: List[str], group: str) -> int:
        if not emails:
            return 0
        result = await self._make_request(
            "POST",
            "/panel/api/clients/groups/bulkAdd",
            {"emails": emails, "group": group},
        )
        obj = self._unwrap(result, "bulk_add_clients_to_group") or {}
        return int(obj.get("affected") or 0)

    async def bulk_remove_clients_from_group(self, emails: List[str]) -> int:
        if not emails:
            return 0
        result = await self._make_request(
            "POST",
            "/panel/api/clients/groups/bulkRemove",
            {"emails": emails},
        )
        obj = self._unwrap(result, "bulk_remove_clients_from_group") or {}
        return int(obj.get("affected") or 0)

    async def get_inbound(self, inbound_id: int) -> Dict[str, Any]:
        """Get full inbound configuration by ID (raw API envelope)."""
        log.info(f"Getting inbound configuration: id={inbound_id}")
        return await self._make_request(
            "GET", f"/panel/api/inbounds/get/{int(inbound_id)}"
        )

    async def get_inbound_obj(self, inbound_id: int) -> Optional[Dict[str, Any]]:
        """Get the inbound object by ID, or ``None``."""
        result = await self.get_inbound(inbound_id)
        if result.get("success"):
            return result.get("obj")
        return None

    async def get_server_status(self) -> Optional[Dict[str, Any]]:
        """Get the panel's server status widget data (CPU, RAM, disk, Xray)."""
        result = await self._make_request("GET", "/panel/api/server/status")
        if result.get("success"):
            status = result.get("obj")
            return status if isinstance(status, dict) else None
        return None

    async def get_node_list(self) -> List[Dict[str, Any]]:
        """Get the nodes from the 3x-ui 'Nodes' section with availability data."""
        result = await self._make_request("GET", "/panel/api/nodes/list")
        if result.get("success"):
            nodes = result.get("obj")
            return nodes if isinstance(nodes, list) else []
        return []

    async def set_inbound_enabled(self, inbound_id: int, enable: bool) -> bool:
        """Enable or disable an inbound in 3x-ui itself (not just provisioning).

        In 3x-ui v3 the generic ``inbounds/update`` endpoint deliberately keeps
        the stored ``enable`` flag. The dedicated ``setEnable`` endpoint is the
        supported way to toggle it (and also updates Xray on remote nodes).
        """
        result = await self._make_request(
            "POST",
            f"/panel/api/inbounds/setEnable/{int(inbound_id)}",
            {"enable": bool(enable)},
        )
        if not result.get("success"):
            raise XUIClientError(
                f"Failed to update inbound: {result.get('msg') or 'unknown error'}"
            )
        log.info(f"Inbound {inbound_id} enable={enable} updated in 3x-ui")
        return True

    # ---------------------------------------------------------------- clients

    async def get_all_clients(self) -> List[Dict[str, Any]]:
        """Return every client with its attached inbound IDs and traffic record."""
        log.info("Getting all clients")
        result = await self._make_request("GET", "/panel/api/clients/list")
        if result.get("success"):
            return result.get("obj") or []
        return []

    async def get_client(self, email: str) -> Optional[Dict[str, Any]]:
        """Get one client plus inbound IDs / external links."""
        quoted = quote(email, safe="")
        result = await self._make_request("GET", f"/panel/api/clients/get/{quoted}")
        if result.get("success"):
            return result.get("obj")
        return None

    async def get_client_by_panel_id(self, panel_id: int) -> Optional[Dict[str, Any]]:
        """Find a client record by its numeric panel ID."""
        for client in await self.get_all_clients():
            if client.get("id") == panel_id:
                return client
        return None

    async def find_client_in_all_inbounds(self, email: str) -> Optional[Dict[str, Any]]:
        """Find a client by email across all inbounds."""
        log.info(f"Searching for client with email: {email}")
        clients = await self.get_all_clients()
        record = next((c for c in clients if c.get("email") == email), None)
        if not record:
            log.info(f"Client {email} not found in any inbound")
            return None

        inbound_ids = record.get("inboundIds") or []
        inbound_id = inbound_ids[0] if inbound_ids else None
        inbound_remark = "Unknown"
        if inbound_id is not None:
            inbounds = await self.get_inbound_list()
            inbound = next((i for i in inbounds if i.get("id") == inbound_id), None)
            if inbound:
                inbound_remark = inbound.get("remark") or "Unknown"

        log.info(f"Found client {email} in inbound {inbound_id}")
        return {
            "inbound_id": inbound_id,
            "inbound_remark": inbound_remark,
            "client": record,
        }

    async def create_client(
        self,
        email: str,
        uuid: str,
        inbound_ids: list[int],
        enable: bool = True,
        tg_id: Optional[int] = None,
    ) -> bool:
        """Create a client and attach it to the given inbounds.

        ``tg_id`` is stored both as ``tgId`` (for panel-side filtering) and as
        ``subId`` (the subscription identifier), so the subscription link
        ``https://.../sub/{tg_id}`` is derived from the Telegram user ID.
        """
        email = sanitize_email(email)
        inbound_ids = [int(i) for i in inbound_ids]
        log.info(
            f"Creating client: email={email}, uuid={uuid}, inbound_ids={inbound_ids}, "
            f"tg_id={tg_id}"
        )

        existing_client = await self.find_client_in_all_inbounds(email)
        if existing_client:
            inbound_remark = existing_client["inbound_remark"]
            log.warning(f"Client {email} already exists in inbound '{inbound_remark}'")
            raise XUIClientError(
                f"Клиент с таким именем уже существует в инбаунде "
                f"'{inbound_remark}'. Попросите пользователя выбрать другое имя."
            )

        # Use the first inbound for protocol detection (flow settings).
        first_inbound = await self.get_inbound_obj(inbound_ids[0])
        if not first_inbound:
            raise XUIClientError(f"Инбаунд ID:{inbound_ids[0]} не найден в панели.")

        protocol = (first_inbound.get("protocol") or "").lower()
        flow = ""
        if protocol == "vless":
            stream_settings = self._as_dict(first_inbound.get("streamSettings"))
            security = (stream_settings.get("security") or "").lower()
            network = (stream_settings.get("network") or "tcp").lower()
            if security == "reality" and network == "tcp":
                flow = "xtls-rprx-vision"
                log.info("Reality inbound detected: flow=xtls-rprx-vision")

        client_data: Dict[str, Any] = {
            "email": email,
            "id": uuid,
            "enable": enable,
            "totalGB": 0,
            "expiryTime": 0,
            "limitIp": 0,
            "tgId": tg_id or 0,
            # Subscription ID is the user name, so the link looks like
            # https://<panel>:2095/sub/<user_name>
            "subId": email,
        }
        if flow:
            client_data["flow"] = flow

        payload = {"client": client_data, "inboundIds": inbound_ids}
        log.info(f"Sending clients/add request: {payload}")

        try:
            result = await self._make_request(
                "POST", "/panel/api/clients/add", payload
            )
        except httpx.HTTPError as e:  # pragma: no cover - defensive
            log.error(f"clients/add request failed: {e}")
            raise XUIClientError(f"Request failed: {e}")

        if result.get("success"):
            log.info(f"Successfully created client: {email}")
            return True

        error_msg = result.get("msg") or "Unknown error"
        log.error(f"Failed to create client with email '{email}': {result}")

        lowered = error_msg.lower()
        if "duplicate" in lowered or "already exists" in lowered:
            raise XUIClientError(
                f"В 3x-ui уже существует клиент с email '{email}'. "
                f"Удалите его через панель 3x-ui."
            )
        if "invalid character" in lowered:
            raise XUIClientError(
                f"3x-ui отклонила email '{email}': {error_msg}. "
                f"Допустимы только латиница, цифры и символы _ . @ + -"
            )
        raise XUIClientError(f"Failed to create client: {error_msg}")

    async def get_client_traffic(self, email: str) -> Dict[str, int]:
        """Get used traffic counters for a client by email."""
        log.info(f"Getting traffic stats for client: {email}")
        quoted = quote(email, safe="")
        result = await self._make_request(
            "GET", f"/panel/api/clients/traffic/{quoted}"
        )

        if result.get("success") and result.get("obj"):
            obj = result["obj"]
            up = int(obj.get("up") or 0)
            down = int(obj.get("down") or 0)
            traffic = {
                "up": up,
                "down": down,
                "total": up + down,
                "limit": int(obj.get("total") or 0),
            }
            log.info(f"Traffic for {email}: {traffic}")
            return traffic

        log.warning(f"No traffic data found for {email}")
        return {"up": 0, "down": 0, "total": 0, "limit": 0}

    async def update_client(
        self,
        email: str,
        fields: Dict[str, Any],
    ) -> bool:
        """Update a client by email, keeping the rest of its configuration.

        3x-ui v3 replaces the whole client row, so the current record is loaded
        first and only the requested fields are overridden.
        """
        log.info(f"Updating client {email}: {list(fields)}")
        quoted = quote(email, safe="")
        current = await self.get_client(email)
        if not current:
            raise XUIClientError(f"Client not found: {email}")

        client = current.get("client") if isinstance(current, dict) else None
        if not isinstance(client, dict):
            # Defensive: some panel versions may return the client directly.
            client = current if isinstance(current, dict) else {}

        payload: Dict[str, Any] = dict(client)
        # 3x-ui v3 panel expects client id as a string (UUID); the panel may
        # return it as a number, so coerce it to str to avoid Go unmarshal errors.
        if "id" in payload and payload["id"] is not None:
            payload["id"] = str(payload["id"])
        # The get/response may return allowedIPs as a string (""), but the
        # update endpoint expects []string. Coerce known array fields.
        for array_field in ("allowedIPs", "clientHostRuleIds"):
            if array_field in payload and not isinstance(payload[array_field], list):
                payload[array_field] = [] if payload[array_field] in (None, "") else [payload[array_field]]
        payload.update(fields)
        payload["email"] = email

        result = await self._make_request(
            "POST", f"/panel/api/clients/update/{quoted}", payload
        )
        if not result.get("success"):
            raise XUIClientError(
                f"Failed to update client: {result.get('msg') or 'unknown error'}"
            )
        log.info(f"Successfully updated client: {email}")
        return True

    async def set_client_expiry(
        self,
        email: str,
        expires_at: Optional[datetime],
        enable: bool = True,
    ) -> bool:
        """Set the client's expiry time (``None``/0 means unlimited)."""
        expiry_ms = 0
        if expires_at is not None:
            aware = (
                expires_at
                if expires_at.tzinfo is not None
                else expires_at.replace(tzinfo=timezone.utc)
            )
            expiry_ms = int(aware.timestamp() * 1000)

        return await self.update_client(email, {"expiryTime": expiry_ms, "enable": enable})

    async def attach_client(
        self,
        email: str,
        inbound_ids: list[int],
    ) -> bool:
        """Attach an existing client to additional inbounds."""
        inbound_ids = [int(i) for i in inbound_ids]
        log.info(f"Attaching client {email} to inbounds: {inbound_ids}")
        quoted = quote(email, safe="")
        results = []
        for inbound_id in inbound_ids:
            try:
                result = await self._make_request(
                    "POST",
                    f"/panel/api/clients/{quoted}/attach",
                    {"inboundId": inbound_id},
                )
                results.append(result)
            except XUIClientError as e:
                log.warning(f"Failed to attach {email} to inbound {inbound_id}: {e}")
        return len(results) > 0

    async def update_client_status(
        self,
        email: str,
        enable: bool,
        uuid: Optional[str] = None,
        inbound_id: Optional[int] = None,
    ) -> bool:
        """Enable or disable a client by email (all attached inbounds)."""
        log.info(f"Updating client status: email={email}, enable={enable}")
        endpoint = (
            "/panel/api/clients/bulkEnable"
            if enable
            else "/panel/api/clients/bulkDisable"
        )
        result = await self._make_request("POST", endpoint, {"emails": [email]})

        if not result.get("success"):
            raise XUIClientError(
                f"Failed to update client: {result.get('msg') or 'unknown error'}"
            )

        obj = result.get("obj") or {}
        skipped = obj.get("skipped") or []
        for item in skipped:
            if item.get("email") == email and "not found" in (
                item.get("reason") or ""
            ).lower():
                raise XUIClientError(f"Client not found: {email}")

        log.info(f"Successfully updated client status: {email}")
        return True

    async def delete_client(
        self,
        email: str,
        inbound_id: Optional[int] = None,
        keep_traffic: bool = False,
    ) -> bool:
        """Delete a client by email from every attached inbound."""
        log.info(f"Deleting client: email={email}, inbound_id={inbound_id}")
        quoted = quote(email, safe="")
        result = await self._make_request(
            "POST",
            f"/panel/api/clients/del/{quoted}",
            params={"keepTraffic": 1 if keep_traffic else 0},
        )

        if result.get("success"):
            log.info(f"Successfully deleted client: {email}")
            return True

        error_msg = result.get("msg") or "Unknown error"
        if "not found" in str(error_msg).lower():
            # Stale local records: the panel client is already gone. Callers
            # deciding whether this is fatal should handle this XUIClientError.
            log.warning(f"Client not found during delete: {email}")
        else:
            log.error(f"Failed to delete client: {result}")
        raise XUIClientError(f"Failed to delete client: {error_msg}")

    async def delete_client_from_all_inbounds(self, email: str) -> bool:
        """Delete a client by email; return ``False`` when it does not exist."""
        try:
            return await self.delete_client(email)
        except XUIClientError as e:
            message = str(e).lower()
            if "not found" in message:
                log.warning(f"Client {email} not found in any inbound")
            else:
                log.error(f"Failed to delete client {email}: {e}")
            return False

    async def get_client_link(
        self, inbound_id: int, email: str
    ) -> Optional[str]:
        """Return a connection URL for the client on the given inbound."""
        log.info(f"Getting client link: inbound_id={inbound_id}, email={email}")
        try:
            quoted = quote(email, safe="")
            result = await self._make_request(
                "GET", f"/panel/api/clients/links/{quoted}"
            )
            links = result.get("obj") or []
            if isinstance(links, list) and links:
                inbound = await self.get_inbound_obj(inbound_id)
                port = inbound.get("port") if inbound else None
                chosen = self._pick_link_for_port(links, port)
                log.info(f"Got link from panel API: {chosen[:60]}...")
                return chosen

            # Fallback: build the link manually from the inbound configuration.
            log.info("No links returned by panel; falling back to manual generation")
            return await self._build_link_from_inbound(inbound_id, email)

        except Exception as e:
            log.error(f"Error getting client link: {e}")
            return None

    @staticmethod
    def _subscription_base() -> Optional[str]:
        """Base URL of the panel's subscription service (host:port)."""
        template = (settings.SUBSCRIPTION_URL_TEMPLATE or "").strip()
        if not template:
            return None
        base = template
        for marker in ("{subid}", "{sub_id}", "{tg_id}"):
            if marker in base:
                base = base.split(marker, 1)[0]
                break
        if "/sub/" in base:
            base = base.split("/sub/", 1)[0]
        return base.rstrip("/") or None

    async def get_subscription_info(self, sub_id: str) -> Optional[Dict[str, Any]]:
        """Return the subscription info page model (traffic, expiry, online).

        The panel exposes it as JSON via ``/sub/{subid}?format=info``.
        """
        base = self._subscription_base()
        if not base:
            return None
        url = f"{base}/sub/{quote(str(sub_id), safe='')}?format=info"
        log.info(f"Getting subscription info for {sub_id}")
        try:
            response = await self.client.get(
                url,
                headers={
                    "User-Agent": "v2rayN/6.0",
                    "Accept": "application/json",
                },
            )
            if response.status_code != 200:
                log.warning(
                    f"Subscription info for {sub_id} returned {response.status_code}"
                )
                return None
            return response.json()
        except Exception as e:
            log.error(f"Error getting subscription info for {sub_id}: {e}")
            return None

    async def get_subscription_links(self, sub_id: str) -> List[str]:
        """Return all protocol URLs (vless://, vmess://, ...) for a subId."""
        log.info(f"Getting subscription links for subId: {sub_id}")
        quoted = quote(str(sub_id), safe="")
        result = await self._make_request(
            "GET", f"/panel/api/clients/subLinks/{quoted}"
        )
        if not result.get("success"):
            raise XUIClientError(
                f"Failed to get subscription links: {result.get('msg') or 'unknown error'}"
            )
        obj = result.get("obj") or []
        if isinstance(obj, str):
            return [obj]
        if isinstance(obj, list):
            return [str(link) for link in obj if link]
        return []

    async def get_subscription_link(self, email: str, tg_id: Optional[int] = None) -> Optional[str]:
        """Return the subscription URL for a client (for importing into apps).

        Format: {base_url_without_path}/sub/{subId}
        where subId is the Telegram user ID (set when creating the client).
        Falls back to tg_id or email if subId is not available in the panel.
        """
        log.info(f"Getting subscription link for client: {email}")
        try:
            client = await self.get_client(email)
            if not client:
                log.warning(f"Client {email} not found for subscription link")
                return None

            # Default: hand out a signed link served by the bot. The panel's own
            # /sub/{subId} is guessable because subId equals the client e-mail.
            if settings.SUBSCRIPTION_PROXY_ENABLED:
                proxy_base = (
                    settings.SUBSCRIPTION_PROXY_URL or settings.WEB_PUBLIC_URL
                ).strip().rstrip("/")
                if proxy_base:
                    from services.sub_token import make_sub_token

                    sub_url = f"{proxy_base}/sub/{make_sub_token(email)}"
                    log.info(f"Subscription link (proxy): {sub_url[:100]}...")
                    return sub_url

            # Extract subId from the client record (top-level or nested).
            sub_id = None
            client_obj = None
            if isinstance(client, dict):
                sub_id = client.get("subId")
                client_obj = client.get("client") if client.get("client") else client
                if isinstance(client_obj, dict) and not sub_id:
                    sub_id = client_obj.get("subId")

            # Build subscription URL using base URL without the panel path,
            # with /sub/{subId} as the subscription path, where subId is the
            # Telegram user ID. Falls back to tg_id or email if subId is unavailable.
            sub_identifier = sub_id if sub_id else (tg_id if tg_id else email)

            # Use SUBSCRIPTION_URL_TEMPLATE if configured, otherwise derive the URL.
            template = settings.SUBSCRIPTION_URL_TEMPLATE.strip()
            if template:
                sub_url = template.replace("{subid}", quote(str(sub_identifier), safe=""))
                sub_url = sub_url.replace("{sub_id}", quote(str(sub_identifier), safe=""))
                sub_url = sub_url.replace("{tg_id}", quote(str(sub_identifier), safe=""))
            else:
                # Use SUBSCRIPTION_BASE_URL if configured, otherwise derive from panel URL.
                sub_base = settings.SUBSCRIPTION_BASE_URL.strip() if settings.SUBSCRIPTION_BASE_URL else ""
                if not sub_base:
                    # Strip the panel base path (everything after host:port)
                    # https://host:port/some/path -> https://host:port
                    sub_base = self.base_url.rstrip("/")
                    parts = sub_base.split("://", 1)
                    if len(parts) == 2:
                        scheme, rest = parts
                        if "/" in rest:
                            host_port = rest.split("/", 1)[0]
                        else:
                            host_port = rest
                        sub_base = f"{scheme}://{host_port}"

                base_url = sub_base.rstrip("/")
                sub_url = f"{base_url}/sub/{quote(str(sub_identifier), safe='')}"

            log.info(f"Subscription link: {sub_url[:100]}...")
            return sub_url

        except Exception as e:
            log.error(f"Error getting subscription link: {e}")
            return None

    @staticmethod
    def _pick_link_for_port(links: List[str], port: Optional[int]) -> str:
        if port is None:
            return links[0]
        pattern = re.compile(r"@[^/?#]*:(\d+)")
        for link in links:
            match = pattern.search(link)
            if match and int(match.group(1)) == int(port):
                return link
        return links[0]

    async def _build_link_from_inbound(
        self, inbound_id: int, email: str
    ) -> Optional[str]:
        inbound = await self.get_inbound_obj(inbound_id)
        if not inbound:
            return None

        settings_dict = self._as_dict(inbound.get("settings"))
        clients = settings_dict.get("clients") or []
        target_client = next(
            (c for c in clients if c.get("email") == email), None
        )
        if not target_client:
            log.error(f"Client not found in inbound settings: {email}")
            return None

        stream_settings = self._as_dict(inbound.get("streamSettings"))
        protocol = (inbound.get("protocol") or "").lower()
        port = inbound.get("port")
        network = stream_settings.get("network", "tcp")
        security = stream_settings.get("security", "none")

        if protocol == "vless":
            return await self._build_vless_link(
                target_client, inbound, stream_settings, port, network, security
            )
        if protocol == "vmess":
            return await self._build_vmess_link(
                target_client, inbound, stream_settings, port, network, security
            )
        if protocol == "trojan":
            return await self._build_trojan_link(
                target_client, inbound, stream_settings, port, network, security
            )

        log.warning(f"Unsupported protocol for manual link build: {protocol}")
        return None

    # --------------------------------------------------------- manual builders

    def _server_address(self, inbound: Dict[str, Any]) -> str:
        if settings.XUI_EXTERNAL_ADDRESS:
            return settings.XUI_EXTERNAL_ADDRESS
        server = inbound.get("listen") or ""
        if server in ("", "0.0.0.0", "::", "localhost"):
            server = (
                self.base_url.replace("https://", "")
                .replace("http://", "")
                .split(":")[0]
            )
        return server

    async def _build_vless_link(
        self,
        client: dict,
        inbound: dict,
        stream_settings: dict,
        port: int,
        network: str,
        security: str,
    ) -> str:
        """Build a VLESS connection link."""
        uuid = client.get("id")
        email = client.get("email", "")
        flow = client.get("flow", "")

        if settings.XUI_EXTERNAL_ADDRESS:
            server = settings.XUI_EXTERNAL_ADDRESS
            port = settings.XUI_EXTERNAL_PORT
        else:
            server = self._server_address(inbound)

        params: Dict[str, Any] = {"type": network, "encryption": "none"}

        if security == "tls":
            params["security"] = "tls"
            tls_settings = stream_settings.get("tlsSettings", {}) or {}
            sni = tls_settings.get("serverName", "")
            if sni:
                params["sni"] = sni
            alpn = tls_settings.get("alpn", [])
            if alpn:
                params["alpn"] = ",".join(alpn)

        elif security == "reality":
            params["security"] = "reality"
            reality_settings = stream_settings.get("realitySettings", {}) or {}
            # 3x-ui keeps client-side Reality values under "settings".
            reality_meta = reality_settings.get("settings") or {}
            pbk = reality_settings.get("publicKey") or reality_meta.get(
                "publicKey", ""
            )
            if pbk:
                params["pbk"] = pbk
            fp = reality_settings.get("fingerprint") or reality_meta.get(
                "fingerprint", ""
            )
            if fp:
                params["fp"] = fp
            server_names = reality_settings.get("serverNames", [])
            if server_names:
                params["sni"] = server_names[0]
            short_ids = reality_settings.get("shortIds", [])
            if short_ids and short_ids[0]:
                params["sid"] = short_ids[0]
            spider_x = reality_settings.get("spiderX") or reality_meta.get(
                "spiderX", ""
            )
            if spider_x:
                params["spx"] = quote(spider_x)

        if flow:
            params["flow"] = flow

        if network == "ws":
            ws_settings = stream_settings.get("wsSettings", {}) or {}
            params["path"] = quote(ws_settings.get("path", "/"))
            host = (ws_settings.get("headers", {}) or {}).get("Host", "")
            if host:
                params["host"] = host
        elif network == "grpc":
            grpc_settings = stream_settings.get("grpcSettings", {}) or {}
            service_name = grpc_settings.get("serviceName", "")
            if service_name:
                params["serviceName"] = service_name
        elif network == "tcp":
            tcp_settings = stream_settings.get("tcpSettings", {}) or {}
            header_type = (tcp_settings.get("header", {}) or {}).get("type", "none")
            if header_type != "none":
                params["headerType"] = header_type

        inbound_remark = inbound.get("remark", "VPN")
        remark = f"{inbound_remark} - {email}"
        query_string = urlencode(params, safe="/:,")
        return f"vless://{uuid}@{server}:{port}?{query_string}#{quote(remark)}"

    async def _build_vmess_link(
        self,
        client: dict,
        inbound: dict,
        stream_settings: dict,
        port: int,
        network: str,
        security: str,
    ) -> str:
        """Build a VMess connection link."""
        uuid = client.get("id")
        email = client.get("email", "")
        server = self._server_address(inbound)

        vmess_config = {
            "v": "2",
            "ps": email,
            "add": server,
            "port": str(port),
            "id": uuid,
            "aid": "0",
            "net": network,
            "type": "none",
            "host": "",
            "path": "",
            "tls": security if security == "tls" else "",
        }

        if network == "ws":
            ws_settings = stream_settings.get("wsSettings", {}) or {}
            vmess_config["path"] = ws_settings.get("path", "/")
            vmess_config["host"] = (ws_settings.get("headers", {}) or {}).get(
                "Host", ""
            )

        vmess_json = json.dumps(vmess_config)
        vmess_base64 = base64.b64encode(vmess_json.encode()).decode()
        return f"vmess://{vmess_base64}"

    async def _build_trojan_link(
        self,
        client: dict,
        inbound: dict,
        stream_settings: dict,
        port: int,
        network: str,
        security: str,
    ) -> str:
        """Build a Trojan connection link."""
        password = client.get("password", "")
        email = client.get("email", "")
        server = self._server_address(inbound)

        params: Dict[str, Any] = {"type": network, "security": security}
        if security == "tls":
            tls_settings = stream_settings.get("tlsSettings", {}) or {}
            sni = tls_settings.get("serverName", "")
            if sni:
                params["sni"] = sni

        query_string = urlencode(params)
        return f"trojan://{password}@{server}:{port}?{query_string}#{quote(email)}"
