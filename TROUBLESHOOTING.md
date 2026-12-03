# Диагностика

## Бот не запускается

```bash
systemctl status vpn-bot
journalctl -u vpn-bot -n 100 --no-pager
```

Частые причины:

- неверный `BOT_TOKEN` — проверьте токен в @BotFather;
- не заполнены обязательные поля в `/opt/vpn-bot/.env`;
- в `.env` остался старый `ADMIN_WEB_PASSWORD` короче 12 символов;
- порт `WEB_PORT` уже занят;
- база или каталоги `data/logs` принадлежат не пользователю `vpn-bot`.

Проверка прав:

```bash
ls -la /opt/vpn-bot/.env
ls -ld /opt/vpn-bot/data /opt/vpn-bot/logs
```

## Telegram: конфликт polling (409)

Ошибка означает, что с одним `BOT_TOKEN` работает второй экземпляр бота.

```bash
systemctl list-units --type=service | grep -i vpn
ps aux | grep -E 'bot.main|aiogram'
```

Остановите лишний процесс или сервис. Не запускайте одновременно systemd-сервис и `docker compose` с тем же токеном.

## Не подключается 3x-ui

Проверьте из консоли:

```bash
curl -k -I https://panel.example.com:2053/
```

Типичные причины:

- `XUI_BASE_URL` указан без base path;
- API-токен не создан или отозван;
- панель доступна только с localhost, а бот стоит на другом сервере;
- самоподписанный сертификат, но `XUI_VERIFY_SSL=true`;
- неверный логин/пароль, если используется fallback-авторизация.

Проверка через приложение:

```bash
cd /opt/vpn-bot
sudo -u vpn-bot env HOME=/opt/vpn-bot ./venv/bin/python - <<'PY'
import asyncio
from services.xui_client import XUIClient

async def main():
    async with XUIClient() as xui:
        print(await xui.get_inbound_list())

asyncio.run(main())
PY
```

## Веб-панель отдаёт 502

```bash
curl -I http://127.0.0.1:8080/
systemctl status vpn-bot
journalctl -u vpn-bot -n 50 --no-pager
```

Если локальный адрес не отвечает, проблема в боте, а не в nginx. Если отвечает — проверьте `proxy_pass` в `/etc/nginx/sites-available/vpn-bot`.

## Не выпускается сертификат

- A-запись домена должна указывать на этот сервер.
- Порты `80` и `443` должны быть открыты.
- Let's Encrypt не выдаёт сертификаты на IP-адрес — нужен домен.
- Проверьте `certbot renew --dry-run` и логи `journalctl -u certbot` / `/var/log/letsencrypt/`.

## Не работает кнопка Mini App

Для Telegram Mini App нужен публичный HTTPS-адрес. Проверьте:

```bash
grep '^WEB_PUBLIC_URL=' /opt/vpn-bot/.env
curl -I https://vpn.example.com/
```

После изменения `WEB_PUBLIC_URL` перезапустите сервис. Меню бота обновляется при старте.

## Где смотреть ошибки

```bash
tail -f /opt/vpn-bot/logs/bot.log
journalctl -u vpn-bot -f
journalctl -u nginx -n 50 --no-pager
```

## Бэкапы

```bash
ls -lh /var/backups/vpn-bot
crontab -l | grep vpn-bot
```

Проверка целостности копии:

```bash
sqlite3 /var/backups/vpn-bot/<файл>.db 'PRAGMA integrity_check;'
```
