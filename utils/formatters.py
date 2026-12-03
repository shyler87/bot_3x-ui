"""Data formatting utilities."""

from datetime import datetime, timezone, timedelta
from typing import Optional

# Vladivostok time (UTC+10), used for all user-facing date/time output
VL_TZ = timezone(timedelta(hours=10))


def to_vl(dt: Optional[datetime]) -> Optional[datetime]:
    """Convert datetime to Vladivostok time (UTC+10).

    Naive datetimes are treated as UTC (current storage convention).
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(VL_TZ)


def now_vl() -> datetime:
    """Current time in Vladivostok (UTC+10)."""
    return datetime.now(VL_TZ)


def format_traffic_gb(bytes_value: int) -> str:
    """
    Convert bytes to gigabytes with 2 decimal places.
    
    Args:
        bytes_value: Traffic in bytes
    
    Returns:
        Formatted string like "1.23 ГБ"
    """
    gb = bytes_value / (1024 ** 3)
    return f"{gb:.2f} ГБ"


def format_traffic_mb(bytes_value: int) -> str:
    """
    Convert bytes to megabytes with 2 decimal places.
    
    Args:
        bytes_value: Traffic in bytes
    
    Returns:
        Formatted string like "123.45 МБ"
    """
    mb = bytes_value / (1024 ** 2)
    return f"{mb:.2f} МБ"


def format_datetime(dt: Optional[datetime]) -> str:
    """Format datetime to readable string in Vladivostok time (UTC+10)."""
    v = to_vl(dt)
    return v.strftime("%d.%m.%Y %H:%M") if v else "—"


def format_date(dt: Optional[datetime]) -> str:
    """Format datetime to date string in Vladivostok time (UTC+10)."""
    v = to_vl(dt)
    return v.strftime("%d.%m.%Y") if v else "—"


def format_expiry(dt) -> str:
    """Format subscription expiry in Vladivostok time with remaining time."""
    if not dt:
        return "без ограничения срока"

    text = format_datetime(dt)
    # stored as naive UTC; compare in UTC for correct remaining time
    dt_utc = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    now_utc = datetime.now(timezone.utc)
    if dt_utc <= now_utc:
        return f"{text} (истекла)"

    remaining = dt_utc - now_utc
    days = remaining.days
    hours = remaining.seconds // 3600
    if days > 0:
        return f"{text} (осталось {days} дн.)"
    return f"{text} (осталось {hours} ч.)"


def format_status(is_active: bool) -> str:
    """
    Format active status to emoji and text.
    
    Args:
        is_active: Boolean status
    
    Returns:
        Formatted string with emoji
    """
    return "✅ Активен" if is_active else "❌ Деактивирован"


def format_approval_status(is_approved: bool) -> str:
    """
    Format approval status to emoji and text.
    
    Args:
        is_approved: Boolean approval status
    
    Returns:
        Formatted string with emoji
    """
    return "✅ Одобрен" if is_approved else "⏳ Ожидает одобрения"
