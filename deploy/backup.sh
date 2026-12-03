#!/usr/bin/env bash
# Ежедневный бэкап: база заказов, сессии Telegram, файлы клиентов и работ, .env и ключ Google.
# БД и .session — это SQLite в режиме WAL, поэтому копируются через `sqlite3 .backup`, а не
# cp (cp живого файла может дать неконсистентную копию). Архив содержит секреты —
# права 600; храните его и копию вне этого сервера в закрытом виде.
#
# Cron (от пользователя bots):   0 4 * * *  /opt/avtorskaya-bots/deploy/backup.sh
set -euo pipefail
umask 077

APP_DIR="${APP_DIR:-/opt/avtorskaya-bots}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/avtorskaya-bots}"
KEEP_DAYS="${KEEP_DAYS:-14}"

stamp="$(date +%Y%m%d-%H%M%S)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir -p "$BACKUP_DIR" "$work/db"

for db in "$APP_DIR"/data/bot.db "$APP_DIR"/data/session_*.session; do
    [ -f "$db" ] || continue
    sqlite3 "$db" ".backup '$work/db/$(basename "$db")'"
done

tar -czf "$BACKUP_DIR/bots-$stamp.tar.gz" \
    -C "$work" db \
    -C "$APP_DIR" --ignore-failed-read \
    data/uploads data/deliverables data/payment_proofs data/usage.jsonl data/lost_updates.jsonl \
    .env config

find "$BACKUP_DIR" -name 'bots-*.tar.gz' -mtime "+$KEEP_DAYS" -delete
echo "backup ok: $BACKUP_DIR/bots-$stamp.tar.gz"
