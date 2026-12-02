# Бот на сервере ho.ge (круглосуточно, без VPN)

Подходит любой Linux-сервер: LXC Cloud или KVM VPS на ho.ge, Ubuntu 22.04/24.04 или Debian 12.
Бот работает в режиме **polling**: ему нужно только исходящее соединение, домен и сертификат не нужны.

Что понадобится: сервер, его адрес (и порт SSH, если сервер за NAT — он написан в панели), пароль root
или ключ, токен бота от @BotFather.

---

## 1. Остановите бота на компьютере

Закройте вкладку терминала, где он запущен (или нажмите там Ctrl+C).
Два экземпляра с одним токеном мешают друг другу: Telegram отвечает ошибкой 409.

## 2. Загрузите файл на сервер

Загружается **только `bot.py`**. Файл `token.txt` на сервер не копируйте.

В PowerShell на компьютере (подставьте свой адрес; порт `-P` нужен, только если он не 22):

```powershell
scp -P 22 C:\tg-sum-bot\bot.py root@АДРЕС_СЕРВЕРА:/root/bot.py
```

Затем подключитесь к серверу (или откройте консоль в панели ho.ge):

```powershell
ssh -p 22 root@АДРЕС_СЕРВЕРА
```

Дальше все команды выполняются **на сервере**.

## 3. Проверьте Python и разложите файлы

```bash
python3 --version
```

Нужна версия 3.8 или новее. Если команды нет: `apt update && apt install -y python3`.

```bash
mkdir -p /opt/tg-sum-bot
mv /root/bot.py /opt/tg-sum-bot/bot.py
useradd --system --home /opt/tg-sum-bot --shell /usr/sbin/nologin sumbot
chown -R sumbot:sumbot /opt/tg-sum-bot
```

## 4. Положите токен

Токен хранится в отдельном файле, читать его может только root (это делает systemd):

```bash
nano /etc/sum-bot.env
```

В файл впишите одну строку (свой токен вместо `ТОКЕН`) и сохраните: Ctrl+O, Enter, Ctrl+X.

```
BOT_TOKEN=ТОКЕН
```

```bash
chmod 600 /etc/sum-bot.env
```

## 5. Создайте службу

Служба запускает бота при старте сервера и перезапускает его, если он упал.

```bash
cat > /etc/systemd/system/sum-bot.service <<'EOF'
[Unit]
Description=Telegram sum bot
After=network-online.target
Wants=network-online.target

[Service]
User=sumbot
WorkingDirectory=/opt/tg-sum-bot
EnvironmentFile=/etc/sum-bot.env
ExecStart=/usr/bin/python3 -u /opt/tg-sum-bot/bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
```

```bash
systemctl daemon-reload
systemctl enable --now sum-bot
```

## 6. Проверьте

```bash
systemctl status sum-bot --no-pager
journalctl -u sum-bot -n 20 --no-pager
```

В логе должно быть:

```
Подключено: @kazikornbot
INFO    Бот @kazikornbot запущен. Остановить: Ctrl+C
```

Затем напишите боту в Telegram `@kazikornbot 500+500 50 300+300 20` — ответ `(50) (500,500) (50) (300,300) (20)`.

Живой лог: `journalctl -u sum-bot -f` (выход — Ctrl+C, бот при этом продолжает работать).

---

## Как обновить бота после правок

На компьютере:

```powershell
scp -P 22 C:\tg-sum-bot\bot.py root@АДРЕС_СЕРВЕРА:/opt/tg-sum-bot/bot.py
```

На сервере:

```bash
chown sumbot:sumbot /opt/tg-sum-bot/bot.py
systemctl restart sum-bot
```

## Если что-то не так

| Симптом | Причина и что делать |
| --- | --- |
| В логе `409 Conflict` | Бот ещё запущен где-то ещё (на компьютере, на Render) или стоит webhook. Остановите другой экземпляр. Webhook снимает команда `curl "https://api.telegram.org/botТОКЕН/deleteWebhook"` |
| `401` / «Токен не подошёл» | Токен в `/etc/sum-bot.env` с ошибкой или с лишними пробелами. Исправьте и `systemctl restart sum-bot` |
| `Нет связи с Telegram` | Проверьте на сервере `curl -I https://api.telegram.org`. Если не отвечает — напишите в поддержку хостинга |
| `status` показывает `failed` | Смотрите причину: `journalctl -u sum-bot -n 50 --no-pager` |
| Бот молчит в группе | Бот не добавлен в группу (в личке и через `@` в любом чате он работает без добавления) |
