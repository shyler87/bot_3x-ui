#!/usr/bin/env bash
# VPN Bot interactive installer for Debian / Ubuntu.
#
# The installer asks for every deployment-specific value, installs the required
# system packages, creates a virtualenv, writes a protected .env, configures
# nginx + optional Let's Encrypt TLS, and starts the systemd service.
#
# Usage:
#   sudo bash install.sh
#
# Re-running the installer is safe: the database and the existing .env are
# preserved (a backup of .env is created before it is rewritten).

set -Eeuo pipefail

APP_USER="vpn-bot"
INSTALL_DIR="/opt/vpn-bot"
SERVICE_NAME="vpn-bot"
NGINX_SITE="/etc/nginx/sites-available/vpn-bot"
BACKUP_SCRIPT="/usr/local/bin/vpn-bot-backup.sh"
BACKUP_DIR="/var/backups/vpn-bot"
VENV="$INSTALL_DIR/venv"

C_RED=$'\033[0;31m'
C_GREEN=$'\033[0;32m'
C_YELLOW=$'\033[1;33m'
C_BLUE=$'\033[1;34m'
C_RESET=$'\033[0m'

info()  { printf '%s==>%s %s\n' "$C_BLUE" "$C_RESET" "$*"; }
ok()    { printf '%s✓%s %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn()  { printf '%s!%s %s\n' "$C_YELLOW" "$C_RESET" "$*" >&2; }
die()   { printf '%s✗%s %s\n' "$C_RED" "$C_RESET" "$*" >&2; exit 1; }

trap 'rc=$?; printf "%s✗ Ошибка на строке %s (код %s)%s\n" "$C_RED" "$LINENO" "$rc" "$C_RESET" >&2; exit "$rc"' ERR

# --------------------------------------------------------------------- helpers

ask() {
    # ask VAR "Prompt" "default" is_secret allow_empty
    local _var="$1" _label="$2" _default="${3-}" _secret="${4:-0}" _allow_empty="${5:-0}"
    local _value=""

    while true; do
        if [[ "$_secret" == "1" ]]; then
            if [[ -n "$_default" ]]; then
                printf '%s (Enter — оставить текущее): ' "$_label"
            else
                printf '%s: ' "$_label"
            fi
            IFS= read -rs _value || { printf '\n'; die "Ввод прерван."; }
            printf '\n'
        else
            if [[ -n "$_default" ]]; then
                printf '%s [%s]: ' "$_label" "$_default"
            else
                printf '%s: ' "$_label"
            fi
            IFS= read -r _value || die "Ввод прерван."
        fi

        _value="${_value:-$_default}"
        if [[ -n "$_value" || "$_allow_empty" == "1" ]]; then
            printf -v "$_var" '%s' "$_value"
            return 0
        fi
        warn "Значение обязательно."
    done
}

ask_yes_no() {
    # ask_yes_no "Question" y|n
    local _prompt="$1" _default="${2:-n}" _hint="[y/N]" _answer=""
    [[ "$_default" == "y" ]] && _hint="[Y/n]"

    while true; do
        printf '%s %s: ' "$_prompt" "$_hint"
        IFS= read -r _answer || die "Ввод прерван."
        _answer="${_answer:-$_default}"
        case "${_answer,,}" in
            y|yes|д|да) return 0 ;;
            n|no|н|нет) return 1 ;;
            *) warn "Ответьте y или n." ;;
        esac
    done
}

ask_int() {
    # ask_int VAR "Prompt" default min max
    local _var="$1" _label="$2" _default="$3" _min="$4" _max="$5" _value=""
    while true; do
        ask _value "$_label" "$_default"
        if [[ "$_value" =~ ^[0-9]+$ ]] && (( _value >= _min && _value <= _max )); then
            printf -v "$_var" '%s' "$_value"
            return 0
        fi
        warn "Введите число от $_min до $_max."
    done
}

normalize_host() {
    local _value="${1:-}"
    _value="${_value#http://}"
    _value="${_value#https://}"
    _value="${_value%%/*}"
    printf '%s' "$_value"
}

is_ipv4() {
    [[ "${1:-}" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]
}

env_get() {
    # env_get KEY FILE default
    local _key="$1" _file="$2" _default="${3-}" _line="" _value=""
    [[ -f "$_file" ]] || { printf '%s' "$_default"; return; }
    _line="$(grep -m1 -E "^${_key}=" "$_file" || true)"
    [[ -n "$_line" ]] || { printf '%s' "$_default"; return; }
    _value="${_line#*=}"
    _value="${_value%$'\r'}"
    if [[ "$_value" == \"*\" && "$_value" == *\" ]]; then
        _value="${_value:1:${#_value}-2}"
        _value="${_value//\\n/$'\n'}"
        _value="${_value//\\\"/\"}"
        _value="${_value//\\\\/\\}"
    elif [[ "$_value" == \'*\' && "$_value" == *\' ]]; then
        _value="${_value:1:${#_value}-2}"
    fi
    # A multiline quoted value cannot be read from a single line: ignore it.
    if [[ "$_value" == \"* ]]; then
        _value=""
    fi
    printf '%s' "$_value"
}

env_quote() {
    local _value="${1-}"
    _value="${_value//\\/\\\\}"
    _value="${_value//\"/\\\"}"
    _value="${_value//$'\r'/}"
    _value="${_value//$'\n'/\\n}"
    printf '"%s"' "$_value"
}

telegram_get_me() {
    BOT_TOKEN="${1:-}" python3 - <<'PY'
import json
import os
import urllib.error
import urllib.request

token = os.environ.get("BOT_TOKEN", "")
try:
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/getMe")
    with urllib.request.urlopen(request, timeout=15) as response:
        data = json.load(response)
    username = (data.get("result") or {}).get("username") or ""
    if data.get("ok") and username:
        print("OK:" + username)
    else:
        print("INVALID")
except urllib.error.HTTPError:
    print("INVALID")
except Exception:
    print("NETWORK")
PY
}

copy_payload() {
    [[ "$SCRIPT_DIR" -ef "$INSTALL_DIR" ]] && return 0

    info "Копирую файлы проекта в $INSTALL_DIR"
    mkdir -p "$INSTALL_DIR"
    tar -C "$SCRIPT_DIR" \
        --exclude='./.git' --exclude='./.git/*' \
        --exclude='./.env' --exclude='./.env.*' \
        --exclude='./data' --exclude='./data/*' \
        --exclude='./logs' --exclude='./logs/*' \
        --exclude='./venv' --exclude='./venv/*' \
        --exclude='./backups' --exclude='./backups/*' \
        --exclude='__pycache__' --exclude='*/__pycache__/*' \
        --exclude='*.pyc' --exclude='*.pyo' \
        --exclude='./INSTALL_NOTES.md' \
        -cf - . | tar -C "$INSTALL_DIR" -xf -
}

run_as_app() {
    (
        cd "$INSTALL_DIR" || exit 1
        runuser -u "$APP_USER" -- env \
            HOME="$INSTALL_DIR" \
            PYTHONPATH="$INSTALL_DIR" \
            PYTHONDONTWRITEBYTECODE=1 \
            "$@"
    )
}

# ------------------------------------------------------------------ preflight

if [[ ! -t 0 ]]; then
    if [[ -r /dev/tty ]]; then
        exec </dev/tty
    else
        die "Нужен интерактивный терминал. Запустите: sudo bash install.sh"
    fi
fi

if [[ "${EUID}" -ne 0 ]]; then
    command -v sudo >/dev/null 2>&1 || die "Запустите установщик от root: sudo bash install.sh"
    info "Перезапускаю установщик через sudo"
    exec sudo -E bash "$0" "$@"
fi

[[ -f /etc/debian_version ]] || die "Поддерживаются Debian и Ubuntu."
command -v apt-get >/dev/null 2>&1 || die "Не найден apt-get."

# shellcheck disable=SC1091
. /etc/os-release
info "Система: ${PRETTY_NAME:-Debian/Ubuntu}"

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"

# ------------------------------------------------------------- system packages

info "Устанавливаю системные пакеты (Python, nginx, certbot, SQLite, cron)…"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
    python3 python3-venv python3-pip python3-dev \
    build-essential libssl-dev libffi-dev libjpeg-dev zlib1g-dev \
    sqlite3 curl ca-certificates openssl tar gzip \
    nginx certbot python3-certbot-nginx \
    cron logrotate ufw
ok "Системные пакеты установлены."

python3 - <<'PY' || die "Нужен Python 3.10 или новее."
import sys
raise SystemExit(0 if sys.version_info >= (3, 10) else 1)
PY

# ------------------------------------------------------------ user and folders

if ! id -u "$APP_USER" >/dev/null 2>&1; then
    info "Создаю системного пользователя $APP_USER"
    useradd --system --home-dir "$INSTALL_DIR" --shell /usr/sbin/nologin "$APP_USER"
fi

mkdir -p "$INSTALL_DIR" "$INSTALL_DIR/data" "$INSTALL_DIR/logs" "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
copy_payload
mkdir -p "$INSTALL_DIR/data" "$INSTALL_DIR/logs"
# Code and the virtualenv stay root-owned; only runtime data is writable by the
# service account.
chown -R root:root "$INSTALL_DIR"
chown -R "$APP_USER:$APP_USER" "$INSTALL_DIR/data" "$INSTALL_DIR/logs"
if [[ -f "$INSTALL_DIR/.env" ]]; then
    chown "$APP_USER:$APP_USER" "$INSTALL_DIR/.env"
    chmod 600 "$INSTALL_DIR/.env"
fi

# ------------------------------------------------------------------- existing

ENV_FILE="$INSTALL_DIR/.env"
if [[ -f "$ENV_FILE" ]]; then
    ENV_BACKUP="$ENV_FILE.bak.$(date -u +%Y%m%dT%H%M%SZ)"
    cp -a "$ENV_FILE" "$ENV_BACKUP"
    chmod 600 "$ENV_BACKUP" || true
    info "Найден существующий .env. Резервная копия: $ENV_BACKUP"
fi

BOT_TOKEN="$(env_get BOT_TOKEN "$ENV_FILE" "")"
ADMIN_TG_ID="$(env_get ADMIN_TG_ID "$ENV_FILE" "")"
BOT_USERNAME="$(env_get BOT_USERNAME "$ENV_FILE" "")"
XUI_BASE_URL="$(env_get XUI_BASE_URL "$ENV_FILE" "")"
XUI_API_TOKEN="$(env_get XUI_API_TOKEN "$ENV_FILE" "")"
XUI_USERNAME="$(env_get XUI_USERNAME "$ENV_FILE" "")"
XUI_PASSWORD="$(env_get XUI_PASSWORD "$ENV_FILE" "")"
XUI_VERIFY_SSL_RAW="$(env_get XUI_VERIFY_SSL "$ENV_FILE" "false")"
XUI_EXTERNAL_ADDRESS="$(env_get XUI_EXTERNAL_ADDRESS "$ENV_FILE" "")"
XUI_EXTERNAL_PORT="$(env_get XUI_EXTERNAL_PORT "$ENV_FILE" "443")"
SUBSCRIPTION_BASE_URL="$(env_get SUBSCRIPTION_BASE_URL "$ENV_FILE" "")"
SUBSCRIPTION_URL_TEMPLATE="$(env_get SUBSCRIPTION_URL_TEMPLATE "$ENV_FILE" "")"
TRIAL_DAYS="$(env_get TRIAL_DAYS "$ENV_FILE" "10")"
PLANS="$(env_get PLANS "$ENV_FILE" "30:150:1 месяц,90:400:3 месяца,180:700:6 месяцев,365:1200:12 месяцев")"
PAYMENT_CURRENCY="$(env_get PAYMENT_CURRENCY "$ENV_FILE" "₽")"
PAYMENT_DETAILS="$(env_get PAYMENT_DETAILS "$ENV_FILE" "Реквизиты для оплаты не настроены. Напишите администратору.")"
PAYMENT_CONTACT="$(env_get PAYMENT_CONTACT "$ENV_FILE" "")"
WEB_PUBLIC_URL="$(env_get WEB_PUBLIC_URL "$ENV_FILE" "")"
WEB_PORT="$(env_get WEB_PORT "$ENV_FILE" "8080")"
ADMIN_WEB_PASSWORD="$(env_get ADMIN_WEB_PASSWORD "$ENV_FILE" "")"
WEB_SECRET="$(env_get WEB_SECRET "$ENV_FILE" "")"

# ------------------------------------------------------------------ questions

cat <<'EOF'

╔══════════════════════════════════════════════════════════════════╗
║  VPN Bot — интерактивная настройка                               ║
║  Enter принимает значение в [скобках]. Секреты не отображаются.  ║
╚══════════════════════════════════════════════════════════════════╝

EOF

info "Telegram"
ask BOT_TOKEN "BOT_TOKEN из @BotFather" "$BOT_TOKEN" 1
TG_RESULT="$(telegram_get_me "$BOT_TOKEN")"
case "$TG_RESULT" in
    OK:*)
        BOT_USERNAME="${TG_RESULT#OK:}"
        ok "Токен принят Telegram. Бот: @$BOT_USERNAME"
        ;;
    INVALID)
        die "Telegram отклонил BOT_TOKEN. Проверьте токен в @BotFather и запустите установку снова."
        ;;
    *)
        warn "Не удалось проверить BOT_TOKEN через Telegram API (сеть недоступна?)."
        ask BOT_USERNAME "Имя бота без @ (например my_vpn_bot)" "$BOT_USERNAME"
        ;;
esac

while ! [[ "$ADMIN_TG_ID" =~ ^[1-9][0-9]*$ ]]; do
    ask ADMIN_TG_ID "Ваш Telegram ID (только цифры)"
done

info "Публичный адрес веб-панели"
DEFAULT_PUBLIC_HOST="$(normalize_host "$WEB_PUBLIC_URL")"
ask PUBLIC_HOST "Домен для панели (например vpn.example.com)" "$DEFAULT_PUBLIC_HOST"
PUBLIC_HOST="$(normalize_host "$PUBLIC_HOST")"
[[ "$PUBLIC_HOST" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] \
    || die "Некорректный домен: $PUBLIC_HOST"

DEFAULT_TLS="n"
[[ "$WEB_PUBLIC_URL" == https://* ]] && DEFAULT_TLS="y"
if ask_yes_no "Настроить HTTPS через Let's Encrypt?" "$DEFAULT_TLS"; then
    USE_TLS=1
    is_ipv4 "$PUBLIC_HOST" && die "Let's Encrypt не выдаёт сертификаты на IP. Используйте домен, например vpn.example.com."
    ask TLS_EMAIL "Email для Let's Encrypt (для уведомлений о сертификате)" ""
    [[ "$TLS_EMAIL" == *@*.* ]] || die "Некорректный email: $TLS_EMAIL"
    WEB_PUBLIC_URL="https://$PUBLIC_HOST"
else
    USE_TLS=0
    WEB_PUBLIC_URL="http://$PUBLIC_HOST"
    warn "Без HTTPS Telegram Mini App может не работать. Включить TLS можно повторным запуском установщика."
fi

ask_int WEB_PORT "Внутренний порт веб-панели (nginx проксирует на него)" "$WEB_PORT" 1024 65535

info "Подключение к 3x-ui"
ask XUI_BASE_URL "URL панели 3x-ui (например https://panel.example.com:2053)" "$XUI_BASE_URL"
[[ "$XUI_BASE_URL" =~ ^https?:// ]] || die "XUI_BASE_URL должен начинаться с http:// или https://"
XUI_BASE_URL="${XUI_BASE_URL%/}"

PANEL_SCHEME="${XUI_BASE_URL%%://*}"
PANEL_REST="${XUI_BASE_URL#*://}"
PANEL_HOSTPORT="${PANEL_REST%%/*}"
PANEL_HOST="${PANEL_HOSTPORT%%:*}"
DEFAULT_SUB_BASE="${PANEL_SCHEME}://${PANEL_HOST}:2095"
ask SUBSCRIPTION_BASE_URL "Базовый URL подписок 3x-ui (host:port, без /sub)" "${SUBSCRIPTION_BASE_URL:-$DEFAULT_SUB_BASE}"
[[ "$SUBSCRIPTION_BASE_URL" =~ ^https?:// ]] || die "SUBSCRIPTION_BASE_URL должен начинаться с http:// или https://"
SUBSCRIPTION_BASE_URL="${SUBSCRIPTION_BASE_URL%/}"

if [[ -z "$SUBSCRIPTION_URL_TEMPLATE" ]]; then
    SUBSCRIPTION_URL_TEMPLATE="${SUBSCRIPTION_BASE_URL}/sub/{subid}"
fi
ask SUBSCRIPTION_URL_TEMPLATE "Шаблон ссылки подписки" "$SUBSCRIPTION_URL_TEMPLATE"
[[ "$SUBSCRIPTION_URL_TEMPLATE" == *"{subid}"* || "$SUBSCRIPTION_URL_TEMPLATE" == *"{sub_id}"* || "$SUBSCRIPTION_URL_TEMPLATE" == *"{tg_id}"* ]] \
    || die "В шаблоне подписки нужен плейсхолдер {subid}."

if ask_yes_no "Использовать API-токен 3x-ui? (рекомендуется)" "y"; then
    ask XUI_API_TOKEN "XUI_API_TOKEN (Настройки → Безопасность → API Token)" "$XUI_API_TOKEN" 1
    XUI_USERNAME=""
    XUI_PASSWORD=""
else
    XUI_API_TOKEN=""
    ask XUI_USERNAME "Логин 3x-ui" "$XUI_USERNAME"
    ask XUI_PASSWORD "Пароль 3x-ui" "$XUI_PASSWORD" 1
fi

DEFAULT_VERIFY_SSL="n"
[[ "${XUI_VERIFY_SSL_RAW,,}" == "true" || "$XUI_VERIFY_SSL_RAW" == "1" ]] && DEFAULT_VERIFY_SSL="y"
if ask_yes_no "Проверять SSL-сертификат 3x-ui? (обычно нет для self-signed)" "$DEFAULT_VERIFY_SSL"; then
    XUI_VERIFY_SSL="True"
else
    XUI_VERIFY_SSL="False"
fi

ask XUI_EXTERNAL_ADDRESS "Внешний адрес для ссылок в клиентах (необязательно, Enter — пропустить)" "$XUI_EXTERNAL_ADDRESS" 0 1
if [[ -n "$XUI_EXTERNAL_ADDRESS" ]]; then
    ask_int XUI_EXTERNAL_PORT "Внешний порт для ссылок" "$XUI_EXTERNAL_PORT" 1 65535
else
    XUI_EXTERNAL_PORT="443"
fi

info "Тарифы и оплата"
ask_int TRIAL_DAYS "Пробный период, дней (0 — выключить)" "$TRIAL_DAYS" 0 3650
ask PLANS "Тарифы в формате дни:цена:название через запятую" "$PLANS"
[[ "$PLANS" =~ ^[0-9]+:[0-9]+:[^,]+(,[0-9]+:[0-9]+:[^,]+)*$ ]] \
    || die "Неверный формат PLANS. Пример: 30:150:1 месяц,90:400:3 месяца"
ask PAYMENT_CURRENCY "Валюта" "$PAYMENT_CURRENCY"
ask PAYMENT_DETAILS "Реквизиты оплаты одной строкой (можно изменить позже в админке)" "$PAYMENT_DETAILS" 0 1
ask PAYMENT_CONTACT "Контакт администратора, например @username (необязательно)" "$PAYMENT_CONTACT" 0 1

info "Пароль администратора веб-панели"
PREV_ADMIN_WEB_PASSWORD="$ADMIN_WEB_PASSWORD"
ask ADMIN_WEB_PASSWORD "Пароль (минимум 12 символов)" "$PREV_ADMIN_WEB_PASSWORD" 1
while (( ${#ADMIN_WEB_PASSWORD} < 12 )); do
    warn "Пароль слишком короткий."
    ask ADMIN_WEB_PASSWORD "Пароль (минимум 12 символов)" "" 1
done
if [[ "$ADMIN_WEB_PASSWORD" != "$PREV_ADMIN_WEB_PASSWORD" ]]; then
    ask ADMIN_WEB_PASSWORD_CONFIRM "Повторите пароль" "" 1
    [[ "$ADMIN_WEB_PASSWORD" == "$ADMIN_WEB_PASSWORD_CONFIRM" ]] || die "Пароли не совпадают."
fi

if [[ -z "$WEB_SECRET" ]]; then
    WEB_SECRET="$(openssl rand -hex 32)"
fi

# --------------------------------------------------------------- nginx + TLS

info "Настраиваю nginx"
systemctl enable --now nginx >/dev/null 2>&1 || true
rm -f /etc/nginx/sites-enabled/default
cat > "$NGINX_SITE" <<EOF
server {
    listen 80;
    server_name $PUBLIC_HOST;

    client_max_body_size 20m;

    location / {
        proxy_pass http://127.0.0.1:$WEB_PORT;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 120s;
    }
}
EOF
ln -sfn "$NGINX_SITE" /etc/nginx/sites-enabled/vpn-bot
nginx -t
systemctl reload nginx
ok "nginx настроен на $PUBLIC_HOST → 127.0.0.1:$WEB_PORT"

if [[ "$USE_TLS" == "1" ]]; then
    info "Запрашиваю сертификат Let's Encrypt для $PUBLIC_HOST"
    if ! certbot --nginx -d "$PUBLIC_HOST" \
        --non-interactive --agree-tos --email "$TLS_EMAIL" \
        --redirect --keep-until-expiring; then
        die "Не удалось получить HTTPS-сертификат. Проверьте, что A-запись $PUBLIC_HOST указывает на этот сервер и порт 80 открыт, затем запустите установщик снова."
    fi
    nginx -t
    systemctl reload nginx
    ok "HTTPS настроен."
fi

# ------------------------------------------------------------------- env file

info "Записываю $ENV_FILE"
ENV_TMP="$ENV_FILE.tmp"
umask 077
cat > "$ENV_TMP" <<EOF
# Generated by install.sh. Never commit this file.
# Telegram
BOT_TOKEN=$(env_quote "$BOT_TOKEN")
ADMIN_TG_ID=$ADMIN_TG_ID
BOT_USERNAME=$(env_quote "$BOT_USERNAME")
APP_DEEP_LINK=""

# 3x-ui
XUI_BASE_URL=$(env_quote "$XUI_BASE_URL")
XUI_API_TOKEN=$(env_quote "$XUI_API_TOKEN")
XUI_USERNAME=$(env_quote "$XUI_USERNAME")
XUI_PASSWORD=$(env_quote "$XUI_PASSWORD")
XUI_VERIFY_SSL=$XUI_VERIFY_SSL
XUI_EXTERNAL_ADDRESS=$(env_quote "$XUI_EXTERNAL_ADDRESS")
XUI_EXTERNAL_PORT=$XUI_EXTERNAL_PORT

# VLESS fallback (optional; normally links come from the 3x-ui API)
VLESS_SERVER=""
VLESS_PORT=443
VLESS_SNI=""
VLESS_SECURITY="tls"
VLESS_TYPE="tcp"

# Subscriptions
SUBSCRIPTION_BASE_URL=$(env_quote "$SUBSCRIPTION_BASE_URL")
SUBSCRIPTION_URL_TEMPLATE=$(env_quote "$SUBSCRIPTION_URL_TEMPLATE")
SUBSCRIPTION_PROXY_ENABLED=false
SUBSCRIPTION_PROXY_URL=$(env_quote "$WEB_PUBLIC_URL")

# Plans and payments
TRIAL_DAYS=$TRIAL_DAYS
PLANS=$(env_quote "$PLANS")
PAYMENT_CURRENCY=$(env_quote "$PAYMENT_CURRENCY")
PAYMENT_DETAILS=$(env_quote "$PAYMENT_DETAILS")
PAYMENT_CONTACT=$(env_quote "$PAYMENT_CONTACT")
AUTO_DISABLE_EXPIRED=True
EXPIRY_CHECK_INTERVAL_MINUTES=60
EXPIRY_REMINDER_ENABLED=True
EXPIRY_REMINDER_DAYS="10,3,1"

# Database and logs
DATABASE_URL="sqlite+aiosqlite:///./data/vpn_bot.db"
LOG_LEVEL=INFO
LOG_FILE="logs/bot.log"
LOG_ROTATION="00:00"
LOG_RETENTION="30 days"

# Web panel
WEB_SECRET=$(env_quote "$WEB_SECRET")
ADMIN_WEB_PASSWORD=$(env_quote "$ADMIN_WEB_PASSWORD")
WEB_HOST=127.0.0.1
WEB_PORT=$WEB_PORT
WEB_PUBLIC_URL=$(env_quote "$WEB_PUBLIC_URL")
WEB_TOKEN_TTL_SECONDS=86400
ADMIN_WEB_TOKEN_TTL_SECONDS=600
ADMIN_WEB_SESSION_TTL_SECONDS=86400
ADMIN_LOGIN_MAX_ATTEMPTS=5
ADMIN_LOGIN_WINDOW_SECONDS=900
ADMIN_LOGIN_BLOCK_SECONDS=900
INIT_DATA_MAX_AGE_SECONDS=86400
EOF
chmod 600 "$ENV_TMP"
chown "$APP_USER:$APP_USER" "$ENV_TMP"
mv -f "$ENV_TMP" "$ENV_FILE"
umask 022
ok ".env создан (права 600, владелец $APP_USER)."

# --------------------------------------------------------------------- venv

info "Создаю Python-окружение и устанавливаю зависимости…"
python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install --upgrade pip setuptools wheel
"$VENV/bin/pip" install --no-cache-dir -r "$INSTALL_DIR/requirements.txt"
"$VENV/bin/pip" check || warn "pip check сообщил о несовместимости зависимостей."
ok "Python-зависимости установлены."

info "Проверяю подключение к 3x-ui…"
XUI_LOG="$(mktemp)"
if run_as_app "$VENV/bin/python" - <<'PY' >"$XUI_LOG" 2>&1
import asyncio

from services.xui_client import XUIClient


async def main():
    async with XUIClient() as xui:
        inbounds = await xui.get_inbound_list()
        print(f"INBOUNDS={len(inbounds)}")


asyncio.run(main())
PY
then
    XUI_INBOUNDS="$(grep -E '^INBOUNDS=' "$XUI_LOG" | tail -n 1 | cut -d= -f2 || true)"
    ok "3x-ui доступен (инбаундов: ${XUI_INBOUNDS:-?})."
else
    warn "Не удалось подключиться к 3x-ui. Проверьте XUI_* и сеть; сервис всё равно будет запущен."
    tail -n 5 "$XUI_LOG" >&2 || true
fi
rm -f "$XUI_LOG"

# ---------------------------------------------------------------- systemd

info "Настраиваю systemd-сервис"
cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=VPN Bot (Telegram + web panel)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$INSTALL_DIR
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$VENV/bin/python -m bot.main
Restart=always
RestartSec=5
TimeoutStopSec=30
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths=$INSTALL_DIR/data $INSTALL_DIR/logs
LockPersonality=true
RestrictSUIDSGID=true

[Install]
WantedBy=multi-user.target
EOF

# A pre-upgrade database backup, if a database already exists.
if [[ -f "$INSTALL_DIR/data/vpn_bot.db" ]]; then
    PREINSTALL_DB="$BACKUP_DIR/preinstall_$(date -u +%Y%m%dT%H%M%SZ).db"
    if sqlite3 "$INSTALL_DIR/data/vpn_bot.db" ".backup '$PREINSTALL_DB'" 2>/dev/null; then
        chmod 600 "$PREINSTALL_DB" || true
        info "Резервная копия БД: $PREINSTALL_DB"
    else
        warn "Не удалось сделать резервную копию БД перед запуском."
    fi
fi

systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null
systemctl restart "$SERVICE_NAME"
sleep 3
if ! systemctl is-active --quiet "$SERVICE_NAME"; then
    journalctl -u "$SERVICE_NAME" -n 50 --no-pager || true
    die "Сервис $SERVICE_NAME не запустился. Исправьте ошибку и запустите: systemctl restart $SERVICE_NAME"
fi
ok "Сервис $SERVICE_NAME запущен."

WEB_OK=0
for _ in {1..15}; do
    if curl -fsS --max-time 2 "http://127.0.0.1:$WEB_PORT/" >/dev/null 2>&1; then
        WEB_OK=1
        break
    fi
    sleep 1
done
if [[ "$WEB_OK" == "1" ]]; then
    ok "Веб-панель отвечает на 127.0.0.1:$WEB_PORT."
else
    warn "Веб-панель пока не отвечает. Проверьте: journalctl -u $SERVICE_NAME -n 50 --no-pager"
fi

# ------------------------------------------------------------------ backups

info "Настраиваю ежедневный бэкап БД"
cat > "$BACKUP_SCRIPT" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
DB="/opt/vpn-bot/data/vpn_bot.db"
DEST="/var/backups/vpn-bot"
[[ -f "$DB" ]] || exit 0
mkdir -p "$DEST"
chmod 700 "$DEST"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
sqlite3 "$DB" ".backup '$DEST/vpn_bot_${STAMP}.db'"
find "$DEST" -type f -name 'vpn_bot_*.db' -mtime +14 -delete
EOF
chmod 755 "$BACKUP_SCRIPT"
systemctl enable --now cron >/dev/null 2>&1 || true
CRON_LINE="15 3 * * * $BACKUP_SCRIPT >/dev/null 2>&1"
if ! crontab -l 2>/dev/null | grep -Fq "$BACKUP_SCRIPT"; then
    { crontab -l 2>/dev/null || true; printf '%s\n' "$CRON_LINE"; } | crontab -
fi
ok "Бэкап: ежедневно в 03:15 UTC, хранение 14 дней ($BACKUP_DIR)."

# ------------------------------------------------------------------- firewall

if command -v ufw >/dev/null 2>&1; then
    if ask_yes_no "Включить UFW и открыть 22/80/443? (убедитесь, что SSH-порт стандартный)" "n"; then
        ufw allow OpenSSH 2>/dev/null || ufw allow 22/tcp
        ufw allow 'Nginx Full' 2>/dev/null || { ufw allow 80/tcp; ufw allow 443/tcp; }
        ufw --force enable
        ok "UFW включён."
    fi
fi

# ------------------------------------------------------------------ summary

cat > "$INSTALL_DIR/INSTALL_NOTES.md" <<EOF
# VPN Bot установлен

- Публичный адрес: $WEB_PUBLIC_URL
- Админ-панель: $WEB_PUBLIC_URL/admin
- Telegram-бот: @$BOT_USERNAME
- 3x-ui панель: $XUI_BASE_URL
- Подписки: $SUBSCRIPTION_BASE_URL
- База данных: $INSTALL_DIR/data/vpn_bot.db
- Systemd-сервис: $SERVICE_NAME
- Бэкапы: $BACKUP_DIR (ежедневно, хранение 14 дней)

## Быстрые команды

    systemctl status $SERVICE_NAME
    journalctl -u $SERVICE_NAME -f
    systemctl restart $SERVICE_NAME

    nano $INSTALL_DIR/.env
    systemctl restart $SERVICE_NAME

Не выполняйте \`source $INSTALL_DIR/.env\`: значения в нём не предназначены для bash.

## Первые шаги

1. Откройте Telegram и отправьте боту /start.
2. Проверьте админ-панель: $WEB_PUBLIC_URL/admin.
3. Убедитесь, что в 3x-ui есть включённый inbound (VLESS/VMess/Trojan).
4. Проверьте тарифы и реквизиты в разделе «Настройки» админ-панели.
5. Группы создаются и синхронизируются в веб-панели; 3x-ui остаётся отдельным сервисом.

## Обновление

Скопируйте новый код проекта на сервер и снова запустите \`sudo bash install.sh\`.
Установщик сохранит базу, сделает резервную копию \`.env\` и перезапустит сервис.
Не запускайте два экземпляра бота с одним \`BOT_TOKEN\` — Telegram вернёт конфликт polling (409).
EOF
chown root:root "$INSTALL_DIR/INSTALL_NOTES.md"
chmod 644 "$INSTALL_DIR/INSTALL_NOTES.md"

printf '\n%s══════════════════════════════════════════════════════════════════%s\n' "$C_GREEN" "$C_RESET"
printf '%s  Установка завершена%s\n' "$C_GREEN" "$C_RESET"
printf '%s══════════════════════════════════════════════════════════════════%s\n\n' "$C_GREEN" "$C_RESET"
cat "$INSTALL_DIR/INSTALL_NOTES.md"
printf '\nКраткая инструкция сохранена: %s\n' "$INSTALL_DIR/INSTALL_NOTES.md"
