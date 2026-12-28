# Деплой TennisFan (Tennison) на сервер с Dokploy

Пошаговая инструкция: от настройки сервера до автоматического обновления по пушу в репозиторий. Настройки и привязки Telegram-ботов хранятся в Dokploy и не сбрасываются при деплое.

---

## 1. Подготовка сервера

### 1.1 Требования

- **ОС:** Ubuntu 22.04 LTS (рекомендуется) или другой дистрибутив с поддержкой Docker.
- **Ресурсы:** минимум 2 GB RAM, 2 vCPU, 20 GB SSD.
- **Доступ:** root или пользователь с sudo.

### 1.2 Обновление и базовые пакеты

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y curl git
```

### 1.3 Установка Docker

Официальный скрипт (Docker Engine + Docker Compose plugin):

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
```

Выйдите из SSH и зайдите снова, чтобы применилась группа `docker`. Проверка:

```bash
docker --version
docker compose version
```

### 1.4 Файрвол (опционально, но рекомендуется)

```bash
sudo ufw allow 22/tcp    # SSH
sudo ufw allow 80/tcp    # HTTP (Traefik)
sudo ufw allow 443/tcp   # HTTPS
sudo ufw enable
```

---

## 2. Установка Dokploy

Dokploy **не ставится** через `git clone` и `docker compose`: в репозитории нет готового `docker-compose.yml`. Установка делается **официальным скриптом**, который поднимает сервисы через Docker Swarm.

### 2.1 Установка скриптом (рекомендуется)

На сервере (root или sudo) выполните:

```bash
curl -sSL https://dokploy.com/install.sh | sh
```

Скрипт:

- при необходимости установит Docker;
- инициализирует Docker Swarm;
- создаст сеть `dokploy-network`;
- поднимет PostgreSQL, Redis и сам Dokploy как сервисы Swarm;
- поднимет Traefik (порты 80, 443);
- опубликует веб-интерфейс на порту **3000**.

Перед запуском убедитесь, что свободны порты **80**, **443** и **3000**:

```bash
ss -tulnp | grep -E ':80 |:443 |:3000 '
```

Если что-то занято — остановите сервис или выберите другой способ установки (см. [Manual Installation](https://docs.dokploy.com/docs/core/manual-installation)).

После установки подождите 15–30 секунд и откройте в браузере:

**http://IP_ВАШЕГО_СЕРВЕРА:3000**

При первом заходе создайте учётную запись супер-админа (логин и пароль).

### 2.2 Первый вход

- Войдите под учётной записью супер-админа.
- При первом запуске может потребоваться смена пароля или подтверждение настроек — следуйте подсказкам в UI.

---

## 3. Создание проекта и приложения в Dokploy

### 3.1 Проект

1. В боковом меню: **Project** → **Create Project**.
2. Укажите имя, например: `tennisfan`.
3. Сохраните.

### 3.2 Docker Compose приложение

1. В проекте нажмите **Add Service** → **Docker Compose**.
2. Заполните:
   - **Name:** например `tennisfan-app`.
   - **Source:** **Git**.
   - **Repository URL:** URL вашего репозитория (HTTPS или SSH), например  
     `https://github.com/your-username/Tennison.git`.
   - **Branch:** ветка для деплоя (обычно `main` или `master`).
   - **Compose file path:** `docker-compose.dokploy.yml`  
     (в репозитории должен быть файл `docker-compose.dokploy.yml` в корне).
3. Сохраните (кнопка **Save** или **Create**).

---

## 4. Переменные окружения (критично для ботов и настроек)

Переменные задаются в Dokploy и **не хранятся в репозитории**. Они подставляются в `docker-compose.dokploy.yml` при деплое и **сохраняются между деплоями**.

1. Откройте созданное приложение Docker Compose.
2. Вкладка **Environment** (или **Env**).
3. Добавьте переменные по одной (ключ и значение). Используйте список ниже.

### 4.1 Обязательные

| Переменная | Пример / описание |
|------------|-------------------|
| `SECRET_KEY` | Длинная случайная строка (Django). Если в строке есть символ `$`, в Dokploy замените его на `$$`, иначе Compose будет трактовать `$буквы` как переменную (например `$iu` → предупреждение и пустая подстановка). |
| `ALLOWED_HOSTS` | `tennisfan.ru,www.tennisfan.ru,tennistop.ru,www.tennistop.ru` |
| `CSRF_TRUSTED_ORIGINS` | Добавьте все боевые origin: `https://tennisfan.ru,https://www.tennisfan.ru,https://tennistop.ru,https://www.tennistop.ru` |
| `POSTGRES_DB` | `tennisfan` |
| `POSTGRES_USER` | `tennisfan` |
| `POSTGRES_PASSWORD` | Надёжный пароль БД |
| `TELEGRAM_BOT_TOKEN` | Токен бота уведомлений админа |
| `TELEGRAM_SUPPORT_BOT_TOKEN` | Токен бота поддержки |
| `TELEGRAM_USER_BOT_TOKEN` | Токен бота ЛК |
| `TELEGRAM_ADMIN_CHAT_ID` | ID чата для уведомлений админа |
| `TELEGRAM_BOT_SITE_BASE_URL` | `https://tennisfan.ru` (без слэша в конце). Это основной домен для ссылок в письмах, Telegram и canonical SEO. |
| `SITE_DOMAIN` | `tennisfan.ru` — основной SEO-домен для `sitemap.xml` и `canonical`. Второй домен можно подключить параллельно, но основным лучше оставить один. |
| `TELEGRAM_PRIVATE_COMMUNITY_CHAT_ID` | ID приватного чата (если есть) |
| `TELEGRAM_PUBLIC_COMMUNITY_URL` | Например `https://t.me/TennisFanu` |

В `docker-compose.dokploy.yml` для сервисов приложения используется **`POSTGRES_HOST=db`** (внутреннее имя сервиса PostgreSQL). Отдельно задавать `POSTGRES_HOST` в Environment не нужно, если используете этот compose.

### 4.2 Остальные (по необходимости)

- **Яндекс:** `YANDEX_MAPS_API_KEY`, `YANDEX_GEOCODER_API_KEY`, `YANDEX_GEOCODER_REFERER`; опционально `YANDEX_SEARCH_API_KEY` (отдельный ключ для «API Поиска по организациям», ключи Геокодера и JS API Карт к нему не подходят)
- **2ГИС (автопоиск кортов):** `TWOGIS_API_KEY` (ключ Places API из `platform.2gis.ru`, доступен бесплатный демо-ключ на 30 дней). Поиск идёт по рубрикам теннисных/падел-кортов и отсеивает непрофильные организации; если ключ не отдаёт `contact_groups` (сайт/телефон), контакты, часы и фото резервно подтягиваются с публичных Яндекс Карт, а затем с сайта клуба.
- **GigaChat (AI Studio):** `GIGACHAT_API_KEY` (ключ вида `aisk_...` из `aistudio.giga.chat`; URL и модель `GigaChat-4-37B-A4B` подставляются автоматически), опционально `GIGACHAT_MODEL`
- **Верификация поисковиков:** `GOOGLE_SITE_VERIFICATION`, `YANDEX_VERIFICATION`. Если для `tennisfan.ru` и `tennistop.ru` будут разные meta-токены, укажите оба через запятую.
- **Почта:** `EMAIL_BACKEND`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS`, `EMAIL_USE_SSL`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `DEFAULT_FROM_EMAIL`
- **Redis cache:** `USE_REDIS=True`, `REDIS_URL=redis://redis:6379/1`, `CACHE_KEY_PREFIX=tennison`, `CACHE_DEFAULT_TIMEOUT=300`, `CACHE_SOCKET_CONNECT_TIMEOUT=2.0`, `CACHE_SOCKET_TIMEOUT=2.0`
- **Сессии (рекомендуемо):** `SESSION_ENGINE=django.contrib.sessions.backends.db` (выход завершает сессию на сервере). Не используйте `signed_cookies`: скопированная cookie действует и после выхода
- **S3:** `USE_S3`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_BUCKET_NAME`, `S3_ENDPOINT_URL`, `S3_REGION`
- **Опционально:** `TELEGRAM_USER_BOT_WEBHOOK_SECRET`, `TELEGRAM_SUPPORT_WEBHOOK_SECRET`, `ADMIN_URL`
- **Первый вход в админку:** чтобы при первом деплое автоматически создать суперпользователя, добавьте в Environment:
  - `DJANGO_SUPERUSER_EMAIL` — email для входа (например `admin@tennisfan.ru`);
  - `DJANGO_SUPERUSER_PASSWORD` — пароль.
  В админку входите **по этому email и паролю** (логин = email). После первого входа переменные можно удалить из Environment. Если суперпользователь уже есть, они игнорируются.

Можно взять полный список из `.env.example` в репозитории и перенести ключи и значения в Environment в Dokploy (значения — свои, продакшен).

После добавления переменных снова нажмите **Save**.

---

## 5. Домен и HTTPS

1. В приложении откройте вкладку **Domains**.
2. **Add Domain**:
   - Добавьте домены: `tennisfan.ru`, `www.tennisfan.ru`, `tennistop.ru`, `www.tennistop.ru`.
   - Привяжите их к сервису `web`.
   - Основным SEO-доменом оставьте `tennisfan.ru`: сайт будет открываться по обоим доменам, но `canonical` и `sitemap` будут указывать на него.
3. Выберите сервис, к которому привязать домен: **web** (порт 8000).
4. Включите **HTTPS** (Let's Encrypt), если Dokploy это поддерживает в вашей конфигурации.

В DNS у регистратора создайте A-записи:

- `tennisfan.ru` → IP вашего сервера  
- `www.tennisfan.ru` → IP вашего сервера  
- `tennistop.ru` → IP вашего сервера  
- `www.tennistop.ru` → IP вашего сервера  

(или CNAME на домен Dokploy/Traefik, если так задумано.)

---

## 6. Первый деплой

1. Убедитесь, что в **Environment** сохранены все нужные переменные.
2. Вкладка **Deployments** (или **General** → кнопка деплоя).
3. Нажмите **Deploy** (или **Redeploy**).
4. Дождитесь окончания сборки и запуска контейнеров (логи смотрите в **Logs**).

Порядок запуска в compose:

- Поднимаются **db** (PostgreSQL) и **redis**, затем **web** и **cron**.
- **web** при старте: ожидание БД → `migrate` → `collectstatic` → **`set_telegram_webhooks`** → gunicorn.
- **cron** при старте: ожидание БД → `crontab add` → демон cron.

Таким образом, при каждом деплое webhook’и Telegram переустанавливаются автоматически и не «слетают».

### 6.1 Проверка Redis-кеша после деплоя

Выполните в контейнере `web`:

```bash
python manage.py check
python manage.py check_telegram_notify_cache
```

Ожидаемый результат:

- в выводе `check_telegram_notify_cache` backend — Redis (`django.core.cache.backends.redis.RedisCache`);
- команда пишет, что кэш общий, и `set/get/delete` выполняются успешно;
- в логах `web`/`cron` нет ошибок подключения к `redis`.

---

## 7. Авто-деплой после слияния в main

Сервер качает код с GitHub по 12–50 КБ/с, поэтому берёт его из копии в GitVerse. Главным остаётся GitHub:

1. Пул-реквест вливается в `main` на GitHub.
2. Workflow `.github/workflows/mirror-gitverse.yml` отправляет `main` в GitVerse и сверяет коммит.
3. Тот же workflow вызывает Webhook URL Dokploy, и начинается деплой.
4. Dokploy скачивает код из GitVerse, собирает образ и обновляет сайт.

Запустить всё ещё раз вручную: GitHub → **Actions** → **GitVerse mirror** → **Run workflow**, или кнопка **Deploy** в Dokploy.

### 7.1 Что настроено

| Где | Что |
|---|---|
| GitHub → Settings → Secrets and variables → Actions | `GITVERSE_SSH_KEY` — закрытый ключ с правом записи в GitVerse; `DOKPLOY_WEBHOOK_URL` — Webhook URL со страницы **Deployments** |
| GitVerse → Настройки → Ключи развертывания | открытая часть ключа GitHub (с правом записи) и ключа Dokploy (только чтение) |
| Dokploy → `site` → General | Provider **Git**, `git@gitverse.ru:Skifmail/TennisFan.git`, ветка `main`, Compose Path `docker-compose.dokploy.yml`, **Auto Deploy** включён |

### 7.2 Чего не делать

- **Не добавлять Webhook URL Dokploy в GitHub → Settings → Webhooks.** Такой вебхук срабатывает сразу после слияния, раньше отправки в GitVerse, и сервер скачает прошлую версию.
- **Не включать вместе с этим** `DOKPLOY_DEPLOY_ENABLED`: получится два деплоя.
- **Не пушить в GitVerse мимо GitHub.** Копии разойдутся, и отправка остановится с ошибкой: историю она не перезаписывает.

Если на шаге деплоя ошибка «Branch Not Match», ветка в Dokploy не `main`. Если «Automatic deployments are disabled», включите **Auto Deploy**. Если «Compose Not Found», Webhook URL в Dokploy обновили: скопируйте новый в секрет.

Автотестов деплой не ждёт. Переменные окружения и домены при нём не меняются — обновляется только код.

---

## 8. Что не слетает при обновлении

- **Переменные окружения** — хранятся в Dokploy (вкладка Environment), не в репозитории.
- **Токены и привязки ботов** — заданы в переменных; при каждом старте контейнера **web** вызывается `set_telegram_webhooks`, поэтому webhook’и снова привязываются к вашему домену.
- **База данных** — хранится в volume `postgres_data`; при пересборке образов и перезапуске контейнеров данные не удаляются.
- **Статика** — в volume `static_data`; при деплое заново выполняется `collectstatic`.
- **Cron-задачи** — контейнер **cron** при старте снова выполняет `crontab add` по настройкам из кода.

---

## 9. Проверка после деплоя

1. Откройте сайт: `https://tennisfan.ru` (или ваш домен).
2. Проверьте админку: `https://tennisfan.ru/admin/` (или ваш `ADMIN_URL`).
3. Telegram:
   - Бот ЛК: команда /start или кнопка «Открыть ЛК» — должна открываться ссылка на сайт.
   - Бот поддержки: отправка сообщения — должна дойти до админов.
4. В Dokploy откройте **Logs** сервиса **web** и убедитесь, что нет ошибок при `set_telegram_webhooks` и при обработке запросов.

При необходимости выполните установку webhook’ов вручную внутри контейнера:

```bash
# В Dokploy: выберите сервис web → Advanced → Execute Command (или аналог)
python manage.py set_telegram_webhooks
```

(Команда уже вызывается в entrypoint при каждом старте.)

---

## 10. Полезные замечания

- **Первый деплой:** убедитесь, что в репозитории в корне есть файл **`docker-compose.dokploy.yml`** и в настройках приложения в Dokploy указан путь к нему.
- **Миграции** выполняются при каждом старте контейнера **web** (в `entrypoint.sh`).
- **Cron** описан в `docs/CRON_DEPLOY.md` и в `crontab.example`; в Docker-деплое используется контейнер **cron** с `cron-entrypoint.sh`.
- Резервное копирование: настройте бэкапы volume **postgres_data** (через Dokploy Volume Backups или свой скрипт).
- Логи и мониторинг смотрите во вкладках **Logs** и **Monitoring** по каждому сервису в Dokploy.

Если что-то пойдёт не так, в первую очередь проверьте логи **web** и **db** и список переменных окружения (нет ли опечаток и пустых значений для обязательных ключей).

---

## 11. Долгая сборка и медленные загрузки при деплое

Сборка может идти 20–40 минут, хотя сервер и канал в порядке. Причины обычно не в CPU (на сборке он почти простаивает), а в сети до CDN:

- **Slow start у конкретных IP `files.pythonhosted.org`.** Это CDN Fastly с несколькими адресами; часть из них отдаёт пакеты по 20–200 КБ/с вместо 5–10 МБ/с. В логах сборки это выглядит как «ползёт по 45 КБ/с» на отдельных пакетах.
- **Нестабильный DNS внутри build-контейнера.** Docker по умолчанию пробрасывает `8.8.8.8`/`8.8.4.4`; из России Google DNS периодически теряет пакеты, и pip получает «Temporary failure in name resolution».
- **Периодические задержки до GitHub.** Dokploy клонирует репозиторий с `--depth 1`, но канал до `codeload.github.com`/`github.com` изредка проседает — тогда клонирование занимает десятки минут.

Что уже сделано в репозитории:

- В `Dockerfile` установка зависимостей идёт через зеркало PyPI (`PIP_INDEX_URL`, по умолчанию `https://mirrors.aliyun.com/pypi/simple/`), с `--timeout 60 --retries 10`. Хэши из `requirements.lock` проверяются и через зеркало. Вернуть оригинальный PyPI можно сборкой с `--build-arg PIP_INDEX_URL=https://pypi.org/simple/`.
- Для Debian уже используется зеркало Яндекса (`DEBIAN_MIRROR`).

Что можно дополнительно сделать на сервере (по желанию):

```bash
# 1) Резолверы вместо Google DNS для Docker (затем перезапуск dockerd)
sudo tee /etc/docker/daemon.json <<'EOF'
{ "dns": ["77.88.8.8", "77.88.8.1", "1.1.1.1"] }
EOF
sudo systemctl restart docker

# 2) BBR как алгоритм управления перегрузкой (лучше держит каналы с потерями)
echo 'net.ipv4.tcp_congestion_control = bbr' | sudo tee /etc/sysctl.d/99-bbr.conf
sudo sysctl --system
```

Проверить скорость конкретного адреса CDN можно так:

```bash
curl -4 -L -o /dev/null --resolve files.pythonhosted.org:443:151.101.0.223 \
  -w 'speed=%{speed_download} B/s\n' \
  'https://files.pythonhosted.org/packages/5e/fa/9d178231a76bcfbf70335e39dabdb7ab78ab31ed8b88592c2e984fc7f506/django-6.1.4-py3-none-any.whl'
```
