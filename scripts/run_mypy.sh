#!/bin/bash
# mypy を warn-only で実行する補助スクリプト。
#
# 目的:
# - 段階導入中の mypy エラー件数をローカル/CI で簡単に観測できるようにする。
# - CI 連携時にそのまま流用できる (mypy の型エラー自体は exit code 0 で報告し、
#   環境不備で mypy が起動できなかった場合だけ非 0 で失敗させる)。
#
# 使い方:
#   # ローカル（ホストに mypy が無ければ自動で Docker 実行へフォールバック）
#   bash scripts/run_mypy.sh
#
#   # 強制的に Docker コンテナ内で実行したい場合（.env.local の無い worktree でも動作）
#   RUN_MYPY_VIA_DOCKER=1 bash scripts/run_mypy.sh
#
#   # 使用する Docker イメージを明示したい場合
#   MYPY_DOCKER_IMAGE=vrc-ta-hub-vrc-ta-hub:latest RUN_MYPY_VIA_DOCKER=1 bash scripts/run_mypy.sh
#
# 仕様:
# - 対象は app/event/services/ のみ (段階導入の第一弾)。
# - 設定は pyproject.toml の [tool.mypy] / [[tool.mypy.overrides]] を参照する。
# - django-stubs プラグインが Django 設定を初期化するため、未設定の必須 env には
#   CI (.github/workflows/ci.yml) と同じダミー値を補完する。
# - 詳細は docs/mypy.md を参照。
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

DUMMY_ENV=(
  "SECRET_KEY=${SECRET_KEY:-test-secret-key-for-mypy}"
  "DEBUG=${DEBUG:-True}"
  "TESTING=${TESTING:-1}"
  "ALLOWED_HOSTS=${ALLOWED_HOSTS:-localhost,127.0.0.1}"
  "CSRF_TRUSTED_ORIGIN=${CSRF_TRUSTED_ORIGIN:-https://localhost}"
  "GOOGLE_API_KEY=${GOOGLE_API_KEY:-dummy-google-api-key}"
  "GOOGLE_CALENDAR_ID=${GOOGLE_CALENDAR_ID:-dummy-calendar-id@group.calendar.google.com}"
  "GEMINI_API_KEY=${GEMINI_API_KEY:-dummy-gemini-api-key}"
  "OPENAI_API_KEY=${OPENAI_API_KEY:-dummy-openai-api-key}"
  "OPENROUTER_API_KEY=${OPENROUTER_API_KEY:-dummy-openrouter-api-key}"
  "X_API_KEY=${X_API_KEY:-dummy-x-api-key}"
  "X_API_SECRET=${X_API_SECRET:-dummy-x-api-secret}"
  "X_ACCESS_TOKEN=${X_ACCESS_TOKEN:-dummy-x-access-token}"
  "X_ACCESS_TOKEN_SECRET=${X_ACCESS_TOKEN_SECRET:-dummy-x-access-token-secret}"
  "DISCORD_WEBHOOK_URL=${DISCORD_WEBHOOK_URL:-https://discord.invalid/offline-test}"
  "REQUEST_TOKEN=${REQUEST_TOKEN:-dummy-request-token}"
)

resolve_docker_image() {
  if [[ -n "${MYPY_DOCKER_IMAGE:-}" ]]; then
    printf '%s\n' "$MYPY_DOCKER_IMAGE"
    return 0
  fi
  local dir_name candidate
  dir_name="$(basename "$REPO_ROOT" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9_-' '-')"
  for candidate in "${dir_name}-vrc-ta-hub:latest" "vrc-ta-hub-vrc-ta-hub:latest"; do
    if docker image inspect "$candidate" >/dev/null 2>&1; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  echo "ERROR: mypy 用の Docker イメージが見つかりません。先に 'docker compose build vrc-ta-hub' を実行してください。" >&2
  return 2
}

run_mypy() {
  if [[ "${RUN_MYPY_VIA_DOCKER:-0}" != "1" ]] && command -v mypy >/dev/null 2>&1; then
    (cd "$REPO_ROOT/app" && env "${DUMMY_ENV[@]}" mypy event/services/ --config-file ../pyproject.toml)
    return $?
  fi

  local image
  image="$(resolve_docker_image)" || return $?

  local docker_env_args=()
  local kv
  for kv in "${DUMMY_ENV[@]}"; do
    docker_env_args+=(-e "$kv")
  done
  docker run --rm --network=none \
    -v "$REPO_ROOT/app:/app" \
    -v "$REPO_ROOT/pyproject.toml:/pyproject.toml:ro" \
    "${docker_env_args[@]}" \
    "$image" \
    mypy event/services/ --config-file /pyproject.toml --cache-dir=/tmp/.mypy_cache
}

echo "=== mypy: app/event/services/ ==="
set +e
OUTPUT="$(run_mypy 2>&1)"
MYPY_RC=$?
set -e
printf '%s\n' "$OUTPUT"

# mypy 本体が型チェックを完走せず環境エラーで落ちた場合は「0件」と誤認させない
if [[ "$MYPY_RC" -ne 0 ]] && ! printf '%s\n' "$OUTPUT" | grep -qE '(Success: no issues found|Found [0-9]+ error)'; then
  echo "ERROR: mypy の実行自体が失敗しました (exit=$MYPY_RC)" >&2
  exit "$MYPY_RC"
fi

echo ""
echo "=== mypy エラー件数 ==="
printf '%s\n' "$OUTPUT" | grep -c "error:" || true
