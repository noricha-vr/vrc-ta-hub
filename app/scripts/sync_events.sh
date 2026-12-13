#!/bin/sh
# 定期イベントの生成と同期を実行するスクリプト
set -eu

# スクリプトのディレクトリを取得
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

# .env.local を安全に読み込み（シェル評価せず行単位で KEY=VALUE を解釈）
ENV_FILE="$PROJECT_ROOT/.env.local"
if [ -f "$ENV_FILE" ]; then
  cr="$(printf '\r')"
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%"$cr"}"
    trimmed="$(printf '%s\n' "$line" | sed 's/^[[:space:]]*//')"
    case "$trimmed" in
      ''|'#'*) continue ;;
    esac
    case "$trimmed" in
      export[[:space:]]*) trimmed="$(printf '%s\n' "$trimmed" | sed 's/^export[[:space:]]*//')" ;;
    esac
    case "$trimmed" in
      *=*)
        key="${trimmed%%=*}"
        value="${trimmed#*=}"
        key="$(printf '%s\n' "$key" | sed 's/[[:space:]]*$//')"
        case "$key" in
          ''|[0-9]*|*[!A-Za-z0-9_]*) continue ;;
        esac
        case "$value" in
          \"*\")
            value="${value#\"}"
            value="${value%\"}"
            ;;
          \'*\')
            value="${value#\'}"
            value="${value%\'}"
            ;;
        esac
        export "$key=$value"
        ;;
    esac
  done < "$ENV_FILE"
fi

# Dockerコンテナで実行
cd "$PROJECT_ROOT"

printf '%s: 定期イベント生成開始\n' "$(date)"
docker compose exec -T vrc-ta-hub python manage.py generate_recurring_events

printf '%s: Googleカレンダー同期開始\n' "$(date)"
docker compose exec -T vrc-ta-hub python manage.py sync_calendar

printf '%s: 処理完了\n' "$(date)"
