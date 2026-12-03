"""Generate official INCY ``crypt1`` subscription import links."""

from typing import Optional


def make_incy_deeplink(subscription_url: str, name: str = "VPN") -> Optional[str]:
    """Return an INCY-compatible one-tap import link.

    INCY does not accept the old ``incy://add/<url>`` form. Its documented
    import format is ``incy://crypt1/<AES-GCM payload>``. The encoder is
    vendored from INCY-DEV's MIT-licensed reference implementation.
    """
    if not subscription_url:
        return None
    try:
        from services._vendor.incy_link import encrypt_link

        return encrypt_link(subscription_url, name=name)
    except Exception:
        return None
