#!/usr/bin/env bash
# 本番DBの未適用 migration を一覧する（read-only）。
#
# run_manage_command.sh 経由で Cloud Run Job の showmigrations --plan を実行し、
# `[ ]` 行（未適用）を出す。排他ロック・引数復元・INT/TERM 時の後片付け・実行名特定は
# すべて run_manage_command.sh に委譲する（ロック二重取得を行わない）。
#
# 終了コード:
#   0: 未適用なし（"no pending migrations" を stdout へ出力）
#   1: 未適用あり（"pending migrations:" と該当行を stdout へ出力）
#   2: 実行失敗・ログ未取得・`[X]`/`[ ]` 0 行（未適用ゼロと誤認させない）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP_OUT="$(mktemp)"
CHILD_PID=''

cleanup() {
  rm -f "$TMP_OUT"
}

forward_signal() {
  local sig="$1"
  if [[ -n "$CHILD_PID" ]]; then
    # 非対話シェルのバックグラウンド起動では SIGINT が SIG_IGN になり得るため、
    # 子には必ず SIGTERM を送って restore_args とロック解放を確実に走らせる。
    kill -TERM "$CHILD_PID" 2>/dev/null || true
    wait "$CHILD_PID" 2>/dev/null || true
  fi
  cleanup
  if [[ "$sig" == INT ]]; then
    exit 130
  fi
  exit 143
}

trap cleanup EXIT
trap 'forward_signal INT' INT
trap 'forward_signal TERM' TERM

EXPECT_LOG_PREFIX='' EXPECT_LOG_REGEX='^\[[X ]\]' "$SCRIPT_DIR/run_manage_command.sh" showmigrations --plan > "$TMP_OUT" &
CHILD_PID=$!
status=0
wait "$CHILD_PID" || status=$?
CHILD_PID=''

if [[ "$status" -ne 0 ]]; then
  exit 2
fi

if ! grep -Eq '^\[[X ]\]' "$TMP_OUT"; then
  printf 'ERROR: No migration plan found in logs. Treating this as unknown, not as zero pending.\n' >&2
  exit 2
fi

PENDING="$(grep -E '^\[ \]' "$TMP_OUT" || true)"
if [[ -n "$PENDING" ]]; then
  printf 'pending migrations:\n%s\n' "$PENDING"
  exit 1
fi

printf 'no pending migrations\n'
