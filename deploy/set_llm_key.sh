#!/usr/bin/env bash
# Записывает ключ OpenRouter в .env как OPENROUTER_API_KEY. Ключ вводится скрыто: не виден на
# экране, не попадает в историю команд и в чат. Боты эту переменную сами не читают — она нужна
# scripts/model_ab.py (сравнение моделей); на OpenRouter сами боты переключаются отдельным
# шагом (LLM_API_KEY / LLM_BASE_URL / LLM_MODEL в .env + перезапуск).
#
#   ssh -t root@<сервер> "bash /opt/avtorskaya-bots/deploy/set_llm_key.sh"
set -euo pipefail

ENV_FILE="${ENV_FILE:-/opt/avtorskaya-bots/.env}"
OWNER="${ENV_OWNER:-bots}"

read -rsp "Ключ OpenRouter (ввод скрыт): " KEY
echo
KEY="$(printf %s "$KEY" | tr -d '[:space:]')"
[ -n "$KEY" ] || { echo "Пустой ключ — ничего не изменено."; exit 1; }

# Проверка ключа: ключ передаётся через stdin, а не аргументом, чтобы не светиться в `ps`.
code="$(printf 'header = "Authorization: Bearer %s"\n' "$KEY" \
    | curl -sS -K - -o /dev/null -w '%{http_code}' https://openrouter.ai/api/v1/auth/key || true)"
if [ "$code" != "200" ]; then
    echo "OpenRouter ответил HTTP $code — ключ не принят, ничего не изменено."
    exit 1
fi

sed -i '/^OPENROUTER_API_KEY=/d' "$ENV_FILE"
[ -z "$(tail -c1 "$ENV_FILE")" ] || echo >> "$ENV_FILE"
printf 'OPENROUTER_API_KEY=%s\n' "$KEY" >> "$ENV_FILE"
chown "$OWNER:$OWNER" "$ENV_FILE" 2>/dev/null || true
chmod 600 "$ENV_FILE"
echo "Ключ принят (HTTP 200) и записан в $ENV_FILE как OPENROUTER_API_KEY."
