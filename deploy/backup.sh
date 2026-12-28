#!/usr/bin/env bash
# Бэкапы (issues.md #130), запускают таймеры systemd, см. deploy/DEPLOY.md, шаг 6:
#   backup.sh db   — только база заказов, каждые 15 минут, хранится 2 дня;
#   backup.sh      — всё: база, сессии Telegram, файлы клиентов и работ, .env и ключ Google; каждую ночь, хранится 14 дней.
# БД и .session — это SQLite в режиме WAL, поэтому копируются через `sqlite3 .backup`, а не
# cp (cp живого файла может дать неконсистентную копию). Архив содержит секреты —
# права 600; храните его и копию вне этого сервера в закрытом виде.
# Готовое имя файл получает последним шагом, после проверки: недописанной или битой копии под ним не бывает.
set -euo pipefail
umask 077

APP_DIR="${APP_DIR:-/opt/avtorskaya-bots}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/avtorskaya-bots}"
KEEP_DAYS="${KEEP_DAYS:-14}"
KEEP_DB_MINUTES="${KEEP_DB_MINUTES:-2880}"

cd /        # find не работает из папки, которую пользователь bots не может прочитать
stamp="$(date +%Y%m%d-%H%M%S)"
work="$(mktemp -d)"
trap 'rm -rf "$work"; rm -f "$BACKUP_DIR"/.*."$$" "$BACKUP_DIR"/db/.*."$$"' EXIT
mkdir -p "$BACKUP_DIR/db" "$work/db"

copy_db() {
    sqlite3 -cmd ".timeout 30000" "$1" ".backup '$work/db/$(basename "$1")'"
    [ "$(sqlite3 "$work/db/$(basename "$1")" 'PRAGMA integrity_check')" = ok ] || { echo "bad copy of $1" >&2; exit 1; }
}

if [ "${1:-}" = db ]; then
    copy_db "$APP_DIR/data/bot.db"
    temp="$BACKUP_DIR/db/.bot.$$"
    gzip -c "$work/db/bot.db" > "$temp"
    mv "$temp" "$BACKUP_DIR/db/bot-$stamp.db.gz"
    find "$BACKUP_DIR/db" -name 'bot-*.db.gz' -mmin "+$KEEP_DB_MINUTES" -delete
    echo "backup ok: $BACKUP_DIR/db/bot-$stamp.db.gz"
    exit 0
fi

copy_db "$APP_DIR/data/bot.db"
for db in "$APP_DIR"/data/session_*.session; do
    [ -f "$db" ] && copy_db "$db"
done

files=()
for path in data/uploads data/deliverables data/payment_proofs data/usage.jsonl data/lost_updates.jsonl .env config; do
    [ -e "$APP_DIR/$path" ] && files+=("$path")
done
temp="$BACKUP_DIR/.bots.$$"
# код 1 — файл дописали, пока его читали (журнал, загрузка клиента): архив цел
tar -czf "$temp" -C "$work" db -C "$APP_DIR" "${files[@]}" || [ $? -eq 1 ]
gzip -t "$temp"
mv "$temp" "$BACKUP_DIR/bots-$stamp.tar.gz"

find "$BACKUP_DIR" -maxdepth 1 -name 'bots-*.tar.gz' -mtime "+$KEEP_DAYS" -delete
echo "backup ok: $BACKUP_DIR/bots-$stamp.tar.gz"
