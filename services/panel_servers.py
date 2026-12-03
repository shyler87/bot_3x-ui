"""Structured server list for the Android client (``/api/v1/subscription``).

The 3x-ui subscription feed already returns ready VLESS/VMess links, but the
app also wants explicit connection parameters (Reality keys, SNI, flow) so it
can render its own server list. The internal ``clients/subLinks`` endpoint of
3x-ui is empty in this deployment, so the data is assembled from inbounds and
the client entry inside them.
"""

from typing import Any, Dict, List, Optional

from core.logger import log
from core.config import settings
from services.xui_client import XUIClient, XUIClientError


def _first(values: Optional[List[Any]]) -> str:
    if not values:
        return ""
    return str(values[0] or "")


async def build_server_list(
    xui: XUIClient, email: str, inbound_ids: List[int]
) -> List[Dict[str, Any]]:
    """Return one dict per inbound that contains this client."""
    target = (email or "").strip().lower()
    servers: List[Dict[str, Any]] = []

    for inbound_id in inbound_ids:
        try:
            inbound = await xui.get_inbound_obj(int(inbound_id))
        except (XUIClientError, Exception) as e:  # noqa: BLE001 - panel is remote
            log.warning(f"Servers: inbound {inbound_id} is unavailable: {e}")
            continue
        if not inbound:
            continue

        stream = xui._as_dict(inbound.get("streamSettings"))
        clients = xui._as_dict(inbound.get("settings")).get("clients") or []
        client = next(
            (
                c
                for c in clients
                if (c.get("email") or "").strip().lower() == target
            ),
            None,
        )
        if not client:
            continue

        protocol = (inbound.get("protocol") or "").lower()
        security = stream.get("security") or "none"
        network = stream.get("network") or "tcp"
        reality = xui._as_dict(stream.get("realitySettings"))
        # 3x-ui keeps the client-side Reality values under "settings".
        reality_meta = xui._as_dict(reality.get("settings"))
        tls = xui._as_dict(stream.get("tlsSettings"))

        address = xui._server_address(inbound)
        port = int(inbound.get("port") or 0)
        if settings.XUI_EXTERNAL_ADDRESS:
            address = settings.XUI_EXTERNAL_ADDRESS
            port = settings.XUI_EXTERNAL_PORT

        try:
            link = await xui._build_link_from_inbound(int(inbound_id), email)
        except Exception as e:  # noqa: BLE001 - link is optional
            log.warning(
                f"Servers: failed to build link for inbound {inbound_id}: {e}"
            )
            link = None

        servers.append(
            {
                "id": int(inbound_id),
                "remark": inbound.get("remark") or f"server-{inbound_id}",
                "protocol": protocol,
                "address": address,
                "port": port,
                "network": network,
                "security": security,
                "sni": (
                    _first(reality.get("serverNames"))
                    or str(tls.get("serverName") or "")
                ),
                "fingerprint": str(
                    reality.get("fingerprint")
                    or reality_meta.get("fingerprint")
                    or ""
                ),
                "flow": str(client.get("flow") or ""),
                "reality": (
                    {
                        "public_key": str(
                            reality.get("publicKey")
                            or reality_meta.get("publicKey")
                            or ""
                        ),
                        "short_id": _first(reality.get("shortIds")),
                        "server_name": (
                            _first(reality.get("serverNames"))
                            or str(reality_meta.get("serverName") or "")
                        ),
                        "spider_x": str(
                            reality.get("spiderX")
                            or reality_meta.get("spiderX")
                            or ""
                        ),
                    }
                    if security == "reality"
                    else None
                ),
                "link": link,
            }
        )

    return servers
