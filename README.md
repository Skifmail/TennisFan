# TennisFan / Tennison

Основной сайт сети TennisFan / TennisTop: турниры, спарринги, клубы, тренировки,
рейтинги, детская лига и городские чаты.

## Стек

- Python 3.12, Django 6.1, Channels/Uvicorn
- PostgreSQL 16, Redis 7
- Шаблоны Django, статические CSS/JS без сборщика фронтенда
- Тесты: pytest + Django TestCase, браузерные сценарии Playwright

## Структура

- `apps/` — доменные приложения Django (`users`, `tournaments`, `sparring`, `clubs`, `training`, `chat`, `notifications`, `juniors` и др.)
- `config/` — настройки, маршрутизация, ASGI/WSGI
- `templates/` — HTML-шаблоны
- `static/` — исходные CSS, JS, изображения, шрифты и документы
- `scripts/` — служебные скрипты (сборка CSS, healthcheck и др.)
- `tests/` — unit/integration/e2e тесты
- `docs/` — эксплуатационная и техническая документация

## Локальный запуск

```bash
python3 -m venv venv
venv/bin/pip install --require-hashes -r requirements.lock
venv/bin/pip install --require-hashes -r requirements-dev.txt
cp .env.example .env
venv/bin/python manage.py migrate
venv/bin/python manage.py runserver
```

Для локальной разработки можно включить `DEBUG=True` и SQLite; production
использует PostgreSQL и Redis (см. `docker-compose.dokploy.yml`).

## CSS

Общий бандл `static/css/style.min.css` собирается и минифицируется из
`static/css/style.css` (базовые стили и переиспользуемые компоненты), а
страничные таблицы `static/css/pages/*.css` подключаются точечно через
`{% block extra_css %}` в соответствующих шаблонах:

```bash
venv/bin/python scripts/build_css_bundle.py
```

Файл `style.min.css` генерируется автоматически, редактировать его вручную не
нужно. В Docker-образе сборка CSS и `collectstatic` выполняются на этапе сборки.

## Проверки

```bash
venv/bin/pytest tests/ --no-cov -q
venv/bin/python manage.py check
venv/bin/python manage.py makemigrations --check --dry-run
venv/bin/ruff check apps config tests
venv/bin/black --check apps config tests
```

## Деплой

Production-деплой запускается автоматически при push в `main`:

1. GitHub Actions `.github/workflows/deployment-checks.yml` проверяет проект.
2. `.github/workflows/mirror-gitverse.yml` зеркалирует `main` в GitVerse и
   вызывает webhook Dokploy.
3. Dokploy собирает Docker-образ и перезапускает стек из
   `docker-compose.dokploy.yml`. CSS-бандл и `collectstatic` собираются внутри
   образа, поэтому изменения шаблонов, стилей и скриптов попадают в релиз
   автоматически.

Подробности, требования к окружению и порядок отката — в
[`docs/dokploy-runbook.md`](docs/dokploy-runbook.md) и
[`docs/DEPLOY_DOKPLOY.md`](docs/DEPLOY_DOKPLOY.md).

Не включайте второй путь деплоя (`DOKPLOY_DEPLOY_ENABLED`) одновременно с
webhook GitVerse и не пушьте напрямую в GitVerse.
