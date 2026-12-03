# Установка VPN Bot

## 1. Подготовка сервера

Нужен VPS с Ubuntu 22.04/24.04 или Debian 12, root/sudo и отдельно работающий 3x-ui.

Для HTTPS заранее направьте A-запись домена на IP сервера:

```text
vpn.example.com -> 203.0.113.10
```

Порты `80` и `443` должны быть доступны из интернета.

## 2. Установка одной командой

```bash
git clone <URL-репозитория> vpn-bot
cd vpn-bot
sudo bash install.sh
```

Установщик задаёт все вопросы по очереди. Если поле уже было заполнено в старом `.env`, его можно принять клавишей Enter.

### Что понадобится заранее

- `BOT_TOKEN` от [@BotFather](https://t.me/BotFather).
- Ваш Telegram ID (например, узнать у @userinfobot).
- URL панели 3x-ui и API-токен (рекомендуется) либо логин/пароль.
- Базовый URL подписок 3x-ui. Обычно это тот же хост, но другой порт, например `https://subs.example.com:2095`.
- Реквизиты оплаты и контакт администратора (можно изменить позже).
- Пароль для входа в веб-панель администратора (минимум 12 символов).

## 3. Что проверить после установки

```bash
systemctl status vpn-bot
journalctl -u vpn-bot -n 50 --no-pager
curl -I http://127.0.0.1:8080/
```

Откройте:

- бот в Telegram — отправьте `/start`;
- админ-панель — `https://<домен>/admin`;
- личный кабинет — `https://<домен>/user`.

В 3x-ui должен быть включён inbound, а API-токен должен иметь доступ к клиентам и инбаундам.

## 4. Где что лежит

| Путь | Назначение |
|---|---|
| `/opt/vpn-bot` | код приложения |
| `/opt/vpn-bot/.env` | секреты и настройки, права `600` |
| `/opt/vpn-bot/data/vpn_bot.db` | SQLite-база |
| `/opt/vpn-bot/logs/bot.log` | лог приложения |
| `/opt/vpn-bot/INSTALL_NOTES.md` | краткая памятка после установки |
| `/var/backups/vpn-bot` | ежедневные бэкапы БД |
| `/etc/systemd/system/vpn-bot.service` | systemd-сервис |
| `/etc/nginx/sites-available/vpn-bot` | конфиг nginx |

## 5. Ручная установка (если не хотите использовать install.sh)

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip python3-dev \
  build-essential libssl-dev libffi-dev libjpeg-dev zlib1g-dev \
  sqlite3 curl ca-certificates openssl nginx certbot python3-certbot-nginx \
  cron logrotate

sudo useradd --system --home-dir /opt/vpn-bot --shell /usr/sbin/nologin vpn-bot
sudo mkdir -p /opt/vpn-bot/data /opt/vpn-bot/logs
sudo cp -a . /opt/vpn-bot/
sudo python3 -m venv /opt/vpn-bot/venv
sudo /opt/vpn-bot/venv/bin/pip install -r /opt/vpn-bot/requirements.txt

sudo cp /opt/vpn-bot/.env.example /opt/vpn-bot/.env
sudo nano /opt/vpn-bot/.env
sudo chown vpn-bot:vpn-bot /opt/vpn-bot/.env
sudo chmod 600 /opt/vpn-bot/.env
```

Создайте `/etc/systemd/system/vpn-bot.service`:

```ini
[Unit]
Description=VPN Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=vpn-bot
Group=vpn-bot
WorkingDirectory=/opt/vpn-bot
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/opt/vpn-bot/venv/bin/python -m bot.main
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/opt/vpn-bot/data /opt/vpn-bot/logs

[Install]
WantedBy=multi-user.target
```

Затем:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now vpn-bot
sudo systemctl status vpn-bot
```

Nginx-конфиг:

```nginx
server {
    listen 80;
    server_name vpn.example.com;

    client_max_body_size 20m;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/vpn-bot /etc/nginx/sites-enabled/vpn-bot
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d vpn.example.com
```

## 6. Обновление и откат

Обновление:

```bash
cd vpn-bot
git pull
sudo bash install.sh
```

Установщик делает резервную копию `.env` и БД перед перезапуском. Если новая версия не запускается:

```bash
journalctl -u vpn-bot -n 100 --no-pager
cp /opt/vpn-bot/.env.bak.<дата> /opt/vpn-bot/.env
systemctl restart vpn-bot
```

## 7. Удаление

```bash
sudo systemctl disable --now vpn-bot
sudo rm -f /etc/systemd/system/vpn-bot.service
sudo rm -f /etc/nginx/sites-enabled/vpn-bot /etc/nginx/sites-available/vpn-bot
sudo systemctl reload nginx
```

Перед удалением каталога `/opt/vpn-bot` сохраните `.env`, базу и бэкапы.
