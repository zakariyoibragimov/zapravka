#!/usr/bin/env sh
# Еженедельная уборка сервера: то, что копится вне приложения.
#   - старые образы Docker после обновлений (каждая сборка оставляет сотни МБ);
#   - кэш сборки Docker;
#   - системный журнал (journald) — оставляем последние 200 МБ.
# Данные приложения (база, фото, тома) НЕ трогаются: тома не удаляются.
#
# Установка (один раз, на сервере):
#   chmod +x scripts/server_cleanup.sh
#   (crontab -l 2>/dev/null; echo "30 4 * * 0 $(pwd)/scripts/server_cleanup.sh >> /var/log/ravil_cleanup.log 2>&1") | crontab -
set -eu

echo "== $(date '+%Y-%m-%d %H:%M') уборка сервера RAVIL"
df -h / | tail -1

# Образы, которые не использует ни один контейнер, старше 7 дней
docker image prune -af --filter "until=168h"
# Кэш сборки старше 7 дней
docker builder prune -af --filter "until=168h"
# Остановленные контейнеры (например, завершившийся migrate)
docker container prune -f --filter "until=168h"

if command -v journalctl >/dev/null 2>&1; then
  journalctl --vacuum-size=200M || true
fi

df -h / | tail -1
echo "== готово"
