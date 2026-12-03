"""Application configuration loaded from environment variables / .env."""

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings for the Telegram bot, web panel and 3x-ui integration.

    Required values are intentionally left without production defaults so a
    fresh clone cannot accidentally start with somebody else's server, bot or
    admin credentials.
    """

    # Telegram Bot
    BOT_TOKEN: str = Field(min_length=1)
    ADMIN_TG_ID: int = Field(gt=0)
    # Public bot username (without @) shown in the user web panel
    BOT_USERNAME: str = ""
    # Deep link the bot opens after the Android app hand-off is ready.
    # Leave empty unless you ship a custom Android app.
    APP_DEEP_LINK: str = ""

    # 3x-ui API
    XUI_BASE_URL: str = Field(min_length=1)  # Example: https://panel.example.com:2053/base-path
    XUI_API_TOKEN: str = ""  # Scoped Bearer token (Settings -> Security -> API Token)
    XUI_USERNAME: str = ""  # Fallback: username/password session login
    XUI_PASSWORD: str = ""
    XUI_VERIFY_SSL: bool = False  # False for self-signed panel certificates
    XUI_EXTERNAL_ADDRESS: str = ""  # External host for generated client links
    XUI_EXTERNAL_PORT: int = Field(default=443, ge=1, le=65535)
    # Subscription URL base (host:port only, no path). If empty, the panel
    # host:port is used. Set this when subscriptions are served on a different
    # port than the panel API.
    SUBSCRIPTION_BASE_URL: str = ""  # e.g. https://subs.example.com:2095
    # Full subscription URL template. Use {subid} as placeholder.
    # Example: https://subs.example.com:2095/sub/{subid}
    SUBSCRIPTION_URL_TEMPLATE: str = ""

    # VLESS connection fallback settings (optional). Links normally come from
    # the 3x-ui API; these values are used only if the API cannot build one.
    VLESS_SERVER: str = ""
    VLESS_PORT: int = Field(default=443, ge=1, le=65535)
    VLESS_SNI: str = ""
    VLESS_SECURITY: str = "tls"
    VLESS_TYPE: str = "tcp"

    # Subscriptions and payments
    TRIAL_DAYS: int = Field(default=10, ge=0, le=3650)
    # Comma-separated plans in the form: days:price:title
    PLANS: str = (
        "30:150:1 месяц,"
        "90:400:3 месяца,"
        "180:700:6 месяцев,"
        "365:1200:12 месяцев"
    )
    PAYMENT_CURRENCY: str = "₽"
    PAYMENT_DETAILS: str = (
        "Реквизиты для оплаты не настроены. "
        "Напишите администратору, чтобы получить реквизиты."
    )
    PAYMENT_CONTACT: str = ""  # Optional admin contact, e.g. @username
    AUTO_DISABLE_EXPIRED: bool = True
    EXPIRY_CHECK_INTERVAL_MINUTES: int = Field(default=60, ge=0)
    EXPIRY_REMINDER_ENABLED: bool = True
    EXPIRY_REMINDER_DAYS: str = "10,3,1"

    # Database
    DATABASE_URL: str = "sqlite+aiosqlite:///./data/vpn_bot.db"

    # Logging
    LOG_LEVEL: str = "INFO"
    LOG_FILE: str = "logs/bot.log"
    LOG_ROTATION: str = "00:00"
    LOG_RETENTION: str = "30 days"

    # Web interface
    WEB_SECRET: str = ""  # Secret for web tokens (derived from BOT_TOKEN if empty)
    ADMIN_WEB_PASSWORD: str = Field(min_length=12)  # Admin panel password
    WEB_HOST: str = "127.0.0.1"
    WEB_PORT: int = Field(default=8080, ge=1024, le=65535)
    WEB_PUBLIC_URL: str = Field(min_length=1)
    WEB_TOKEN_TTL_SECONDS: int = 86400
    ADMIN_WEB_TOKEN_TTL_SECONDS: int = 600
    ADMIN_WEB_SESSION_TTL_SECONDS: int = 86400

    # Brute-force protection for the admin password form
    ADMIN_LOGIN_MAX_ATTEMPTS: int = 5
    ADMIN_LOGIN_WINDOW_SECONDS: int = 900
    ADMIN_LOGIN_BLOCK_SECONDS: int = 900

    # Telegram Mini App initData older than this is rejected (replay defence)
    INIT_DATA_MAX_AGE_SECONDS: int = 86400

    # Hand out the panel's direct /sub/<subId> URL. Compatible with Happ and INCY.
    SUBSCRIPTION_PROXY_ENABLED: bool = False
    # Public base URL for proxied links; empty means WEB_PUBLIC_URL
    SUBSCRIPTION_PROXY_URL: str = ""

    # App download links shown in the user panel (editable from admin settings)
    HAPP_DOWNLOAD_URL: str = "https://www.happ.su/main/"
    INCY_DOWNLOAD_URL: str = "https://incy.app/"
    HAPP_IOS_DOWNLOAD_URL: str = "https://apps.apple.com/app/happ-proxy-utility/id6504287215"
    HAPP_ANDROID_DOWNLOAD_URL: str = "https://play.google.com/store/apps/details?id=com.happproxy"
    HAPP_WINDOWS_DOWNLOAD_URL: str = "https://github.com/Happ-proxy/happ-desktop/releases/latest"
    HAPP_MACOS_DOWNLOAD_URL: str = "https://github.com/Happ-proxy/happ-desktop/releases/latest"
    HAPP_LINUX_DOWNLOAD_URL: str = "https://github.com/Happ-proxy/happ-desktop/releases/latest"
    INCY_IOS_DOWNLOAD_URL: str = "https://incy.app/"
    INCY_ANDROID_DOWNLOAD_URL: str = "https://incy.app/"

    @field_validator("BOT_USERNAME")
    @classmethod
    def _normalize_bot_username(cls, value: str) -> str:
        return (value or "").strip().lstrip("@")

    @field_validator("WEB_PUBLIC_URL")
    @classmethod
    def _normalize_public_url(cls, value: str) -> str:
        value = (value or "").strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("WEB_PUBLIC_URL must start with http:// or https://")
        return value

    @field_validator("XUI_BASE_URL")
    @classmethod
    def _normalize_xui_url(cls, value: str) -> str:
        value = (value or "").strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("XUI_BASE_URL must start with http:// or https://")
        return value

    @model_validator(mode="after")
    def _validate_panel_auth(self) -> "Settings":
        if not self.XUI_API_TOKEN and not (self.XUI_USERNAME and self.XUI_PASSWORD):
            raise ValueError(
                "Set XUI_API_TOKEN, or both XUI_USERNAME and XUI_PASSWORD"
            )
        return self

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
    )


# Global settings instance
settings = Settings()
