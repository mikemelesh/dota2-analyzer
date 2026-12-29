# Бесплатный 24/7 деплой: Render (Free) + Neon PostgreSQL

Связка работает за **\$0 и без банковской карты**:
- **Render Free Web Service** — 750 бесплатных часов/месяц (= 24/7 для одного сервиса), собирает наш `Dockerfile` напрямую из GitHub.
- **Neon PostgreSQL (уже подключён)** — проект `fancy-cake-43294229`, постоянное хранение замороженных прогнозов и подписчиков Telegram-бота.
- **Keep-Alive** — GitHub Actions workflow `.github/workflows/keepalive.yml` (и/или бесплатный https://cron-job.org) пингует `/health` каждые 10 минут, чтобы контейнер не засыпал через 15 минут простоя.

---

## Шаг 1. Запушить изменения в GitHub

Убедитесь, что `.env` и `*.db` не попали в коммит (они в `.gitignore`), и запушьте ветку на GitHub:
```powershell
git add -A
git commit -m "Add Telegram bot, Neon Postgres support, and Render deploy config"
git push origin develop
```

---

## Шаг 2. Создать сервис на Render (2 минуты)

1. Откройте https://render.com и войдите через **GitHub** (карта не нужна).
2. Нажмите **New + → Blueprint** (или **New + → Web Service** → выберите репозиторий `dota2-analyzer` и ветку `develop`).
   - При выборе **Blueprint** Render автоматически прочитает `render.yaml` (`runtime: docker`, `plan: free`, `healthCheckPath: /health`).
3. Заполните переменные окружения (**Environment Variables**):
   - `DATABASE_URL` — строка подключения из вашего локального `.env` (или из https://console.neon.tech/app/projects/fancy-cake-43294229/ → Connect)
   - `TELEGRAM_BOT_TOKEN` — токен бота `@dota2_winrate_guessr_bot` (из локального `.env`)
   - `TELEGRAM_CHAT_ID` — ID вашего канала/чата (если нужен автопостинг в канал, иначе оставьте пустым — личная подписка через `/start` работает всегда)
   - `APP_PUBLIC_URL` — URL сервиса после создания (например, `https://dota2-analyzer.onrender.com`)
4. Нажмите **Deploy** и дождитесь статуса **Live** (~3–4 минуты на первую сборку React + Python).
5. Проверьте в браузере:
   - `https://<ваш-сервис>.onrender.com/health` → `{"status":"online"}`
   - `https://<ваш-сервис>.onrender.com/api/bot/status` → `"running": true`
   - Напишите `@dota2_winrate_guessr_bot` в Telegram команду `/start` и `/stats`.

---

## Шаг 3. Включить Keep-Alive (1 минута)

Чтобы Render не усыплял контейнер при отсутствии посетителей сайта:

**Способ A — через уже добавленный GitHub Actions workflow:**
1. В репозитории на GitHub откройте **Settings → Secrets and variables → Actions → Variables → New repository variable**.
2. Name: `RENDER_HEALTH_URL`
3. Value: `https://<ваш-сервис>.onrender.com/health`

**Способ B — более точный по расписанию (рекомендуется в дополнение к A):**
1. На https://cron-job.org (бесплатно, без карты) создайте задачу:
   - URL: `https://<ваш-сервис>.onrender.com/health`
   - Расписание: каждые **10 минут**.

> **Важно:** когда бот запущен на Render, не запускайте одновременно локальный бот с тем же токеном (иначе Telegram вернёт `409 Conflict`). Для локального запуска сайта поставьте `TELEGRAM_BOT_ENABLED=false` в локальном `.env`.
