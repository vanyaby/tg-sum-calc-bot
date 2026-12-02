# Деплой на бесплатный хостинг

Бот умеет два режима:

| Команда | Что делает | Для чего |
|---|---|---|
| `python bot.py` | long polling | свой компьютер, VPS |
| `python bot.py --webhook` | слушает `0.0.0.0:$PORT`, Telegram сам присылает апдейты | PaaS (Render и т.п.) |
| `python bot.py --check` | проверяет токен через `getMe` | диагностика |
| `python bot.py --demo` | считает примеры без сети | проверка формулы |

Токен берётся из переменной окружения `BOT_TOKEN` или из `token.txt`. В git токен не попадает.

---

## Вариант A. Render — $0, без карты, 5 минут

Бесплатный тариф: 750 часов машины в месяц (месяц ≈ 730 ч, влезает ровно один сервис),
512 МБ RAM. Минус: сервис засыпает после 15 минут без HTTP-трафика, пробуждение 30–60 с.
Поэтому бот работает через webhook, а чтобы не засыпал — внешний пинг (шаг 5).

### 1. Репозиторий на GitHub

```bash
cd tg-sum-bot
git init && git add . && git commit -m "sum bot: polling + webhook"
gh repo create tg-sum-bot --public --source=. --push   # или создать репо на github.com и git push
```

Проверьте, что `token.txt` **не** попал в коммит: `git ls-files | grep token` должен быть пустым.

### 2. Сервис на Render

1. <https://render.com> → **Get Started** → войти через GitHub (карта не нужна).
2. **New** → **Blueprint** → выбрать репозиторий `tg-sum-bot` → **Apply**.
   Render сам прочитает `render.yaml`: тип web, план free, старт `python bot.py --webhook`.
3. В открывшемся окне ввести `BOT_TOKEN` (токен от @BotFather) → **Create**.
   `WEBHOOK_SECRET` Render сгенерирует сам.

Если Blueprint недоступен — то же руками: **New → Web Service**, Runtime **Python 3**,
Build Command `pip install -r requirements.txt`, Start Command `python bot.py --webhook`,
Plan **Free**, и добавить переменные `BOT_TOKEN` и `WEBHOOK_SECRET` (любая строка).

### 3. Остановить локального бота

Webhook и polling взаимоисключающие: если локальный процесс продолжает крутиться,
он получит `409 Conflict` и будет мешать. На сервере при старте бот сам вызывает
`setWebhook`, поэтому локальный надо погасить:

```bash
kill "$(pgrep -f 'python3 -u bot.py')"
```

### 4. Проверить

```bash
curl https://<имя>.onrender.com/          # → ok  (health-check)
curl "https://api.telegram.org/bot$TOKEN/getWebhookInfo"
# ожидаем: "url": "https://<имя>.onrender.com/telegram", "pending_update_count": 0
```

В логе Render (`Logs`) должно быть:

```
Webhook установлен: https://<имя>.onrender.com/telegram
Бот @kazikornbot слушает 0.0.0.0:10000/telegram
```

### 5. Не давать сервису спать (важно для инлайна)

Бесплатный инстанс засыпает через 15 минут без запросов, а инлайн-режим ждёт ответ
сразу — на «проснувшемся» сервисе пользователь увидит те самые вечные спиннеры.
Лечится бесплатным пингом раз в 10 минут:

1. <https://cron-job.org> → регистрация → **Create cronjob**.
2. URL: `https://<имя>.onrender.com/`, метод **GET**, интервал **каждые 10 минут**.
3. Сохранить. Теперь сервис не спит и расходует ровно 750 ч/мес — в пределах лимита.

Альтернатива — UptimeRobot (бесплатно 50 мониторов, минимум 5 минут).

---

## Вариант B. Oracle Cloud Always Free — 24/7 без сна

Даёт бесплатную VM навсегда (`VM.Standard.E2.1.Micro`, 1 ГБ RAM). Минус: при регистрации
нужна карта для верификации (списаний нет), и надо самому настроить сервер.

```bash
# на сервере (Ubuntu 22.04+)
sudo apt update && sudo apt install -y python3
git clone <репозиторий> && cd tg-sum-bot
echo '<ТОКЕН>' | sudo tee /etc/sum-bot-token >/dev/null && sudo chmod 600 /etc/sum-bot-token
```

`/etc/systemd/system/sum-bot.service`:

```ini
[Unit]
Description=sum bot
After=network-online.target
[Service]
Environment=BOT_TOKEN=__
WorkingDirectory=/opt/tg-sum-bot
ExecStart=/usr/bin/python3 bot.py
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now sum-bot
journalctl -u sum-bot -f          # логи
```

Здесь нужен именно **polling** (без `--webhook`): домен и TLS не требуются.
Перед первым запуском снимите webhook, оставшийся от Render:
`curl "https://api.telegram.org/bot$TOKEN/deleteWebhook"`.

---

## Чек-лист «почему молчит»

| Симптом | Причина |
|---|---|
| `409 Conflict` в логе | включён webhook, а запущен polling (или два инстанса) |
| `401 Unauthorized` | неверный `BOT_TOKEN` |
| В личке отвечает, в группе нет | бот не добавлен в группу |
| Инлайн крутит спиннер | сервис спит / упал / не отвечает на `answerInlineQuery` |
| `pending_update_count` растёт | сервис не отвечает 200 или упал после `setWebhook` |
