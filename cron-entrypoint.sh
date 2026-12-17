#!/bin/bash
set -euo pipefail
umask 077
# Compose запускает cron только после успешной readiness-пробы web.
python -m scripts.save_cron_environment
python manage.py crontab add

# Ежеминутные задачи крутятся в одном прогретом процессе Django без холодного
# старта каждую минуту (убирает минутные пики CPU до 100%).
python manage.py run_minute_cron_tasks --loop &
LOOP_PID=$!
trap 'kill -TERM "$LOOP_PID" 2>/dev/null || true' EXIT TERM INT

cron -f &
CRON_PID=$!
wait -n "$LOOP_PID" "$CRON_PID"
EXIT_CODE=$?
kill -TERM "$LOOP_PID" "$CRON_PID" 2>/dev/null || true
wait || true
exit "$EXIT_CODE"
