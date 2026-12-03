"""Public subscription feed with signed, unguessable links.

VPN clients import ``https://<bot-host>/sub/<token>``. The token is an
HMAC-signed client e-mail (``services/sub_token.py``), so the link cannot be
guessed from the e-mail, while the panel keeps its normal ``subId`` addressing.

The feed is streamed from the 3x-ui subscription service; the client's
User-Agent is forwarded so the panel returns the same format it would return
for a direct request.
"""

import html
import urllib.parse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from core.logger import log
from services.sub_token import make_sub_token, parse_sub_token
from services.xui_client import XUIClient

router = APIRouter(tags=["subscription"])

# Response headers VPN clients understand (traffic, title, update interval).
_PASSED_HEADERS = (
    "profile-title",
    "profile-update-interval",
    "profile-web-page-url",
    "subscription-userinfo",
)


@router.get("/subscription/{client_id}", response_class=HTMLResponse)
async def subscription_page(client_id: str, request: Request):
    """Human-readable subscription page at a readable client address.

    The raw `/sub/<token>` endpoint intentionally returns a base64 feed for
    VPN clients, which looks blank when opened in a browser. This companion
    page is public and uses `/subscription/<client-email>` rather than a
    signed token. Old token-based page links redirect to the readable address.
    """
    signed_email = parse_sub_token(client_id)
    if signed_email:
        return RedirectResponse(
            url=f"/subscription/{urllib.parse.quote(signed_email, safe='')}",
            status_code=308,
        )

    email = client_id.strip()
    if not email:
        raise HTTPException(status_code=404, detail="Subscription not found")
    async with XUIClient() as xui:
        if not await xui.get_client(email):
            raise HTTPException(status_code=404, detail="Subscription not found")

    token = make_sub_token(email)
    link = f"{str(request.base_url).rstrip('/')}/sub/{urllib.parse.quote(token, safe='')}"
    safe_link = html.escape(link, quote=True)
    return HTMLResponse(
        f"""<!doctype html><html lang="ru"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>Подписка VPN</title>
<style>body{{margin:0;background:#0b0f1d;color:#eaf0ff;font:16px system-ui,sans-serif}}
main{{max-width:560px;margin:8vh auto;padding:24px}}.card{{background:#131a2e;border-radius:18px;padding:24px}}
code{{display:block;overflow-wrap:anywhere;background:#0b0f1d;padding:14px;border-radius:10px;color:#cbd5ff}}
button{{margin-top:14px;width:100%;padding:13px;border:0;border-radius:10px;background:#6d7dff;color:white;font-weight:700}}</style>
</head><body><main><div class="card"><h1>Подписка VPN</h1>
<p>Скопируйте ссылку и добавьте её в Happ или INCY: «+» → импорт из буфера / по ссылке.</p>
<code id="link">{safe_link}</code><button onclick="navigator.clipboard.writeText(document.getElementById('link').textContent).then(()=>this.textContent='Скопировано ✓')">Скопировать ссылку</button>
</div></main></body></html>""",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/sub/{token}")
async def subscription_feed(token: str, request: Request):
    email = parse_sub_token(token)
    if not email:
        raise HTTPException(status_code=404, detail="Subscription not found")

    async with XUIClient() as xui:
        client = await xui.get_client(email)
        if not client:
            log.warning(f"Subscription proxy: client {email} is not in the panel")
            raise HTTPException(status_code=404, detail="Subscription not found")

        sub_id = str(client.get("subId") or email)
        base = xui._subscription_base()
        if not base:
            raise HTTPException(
                status_code=503,
                detail="Subscription service is not configured",
            )

        url = f"{base}/sub/{urllib.parse.quote(sub_id, safe='')}"
        headers = {
            "User-Agent": request.headers.get("user-agent") or "v2rayN/6.0",
        }
        accept = request.headers.get("accept")
        if accept:
            headers["Accept"] = accept
        try:
            upstream = await xui.client.get(url, headers=headers)
        except Exception as e:  # noqa: BLE001 - panel is a remote service
            log.error(f"Subscription proxy: upstream failed for {email}: {e}")
            raise HTTPException(
                status_code=502, detail="Subscription service is unavailable"
            )

    if upstream.status_code == 404:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if upstream.status_code != 200:
        log.warning(
            f"Subscription proxy: upstream returned {upstream.status_code} "
            f"for {email}"
        )
        raise HTTPException(
            status_code=502, detail="Subscription service returned an error"
        )

    response_headers = {"Cache-Control": "no-store"}
    for name in _PASSED_HEADERS:
        value = upstream.headers.get(name)
        if value:
            response_headers[name.title()] = value
    # Starlette appends its own charset for text media types, so pass only the
    # type/subtype and add the upstream charset explicitly.
    upstream_type = (upstream.headers.get("content-type") or "text/plain").strip()
    media_type, _, params = upstream_type.partition(";")
    if not media_type:
        media_type = "text/plain"
    charset = ""
    for param in params.split(";"):
        key, _, value = param.partition("=")
        if key.strip().lower() == "charset" and value.strip():
            charset = value.strip().strip('"')
            break
    if charset:
        response_headers["Content-Type"] = f"{media_type}; charset={charset}"
    return Response(
        content=upstream.content,
        headers=response_headers,
        media_type=media_type,
    )
