#!/usr/bin/env bash
# 本番デプロイ運用の定義（Makefile の本番DBターゲット / migrate Job スクリプト）の静的検証。
# 実際に本番DB・GCP へ接続する検証は行わない。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

MAKEFILE="$REPO_ROOT/Makefile"
MIGRATE_JOB_SCRIPT="$REPO_ROOT/scripts/create_migrate_job.sh"

fail() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}

assert_file_contains() {
  local file="$1" pattern="$2"
  grep -Fq -- "$pattern" "$file" || fail "Expected '$pattern' in $(basename "$file")"
}

assert_file_not_contains() {
  local file="$1" pattern="$2"
  if grep -Fq -- "$pattern" "$file"; then
    fail "Did not expect '$pattern' in $(basename "$file")"
  fi
}

# Make の展開結果（実際に走るコマンド列）で検証する。
# 変数定義の見た目ではなく、ターゲット実行時に何が起きるかが振る舞い。
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
mkdir "$TMP_DIR/bin"
printf '#!/bin/sh\ntouch "%s"\nexit 1\n' "$TMP_DIR/gcloud-called" > "$TMP_DIR/bin/gcloud"
chmod +x "$TMP_DIR/bin/gcloud"
export PATH="$TMP_DIR/bin:$PATH"

expand_target() {
  local target="$1"
  local out="$TMP_DIR/$target.expanded"

  if [[ ! -f "$out" ]]; then
    make -C "$REPO_ROOT" -n "$target" LOCAL_DB_NAME=test_db LOCAL_DB_USER=test_user LOCAL_DB_AUTH=test_password > "$out" 2>/dev/null \
      || fail "make -n $target failed"
  fi
  printf '%s\n' "$out"
}

assert_expansion_contains() {
  local target="$1" pattern="$2"
  grep -Fq -- "$pattern" "$(expand_target "$target")" \
    || fail "make -n $target should contain '$pattern'"
}

assert_expansion_not_contains() {
  local target="$1" pattern="$2"
  if grep -Fq -- "$pattern" "$(expand_target "$target")"; then
    fail "make -n $target should not contain '$pattern'"
  fi
}

# 本番 DB は既定で Secret Manager を使い、dotenv も選べる。
for target in db-backup db-pull db-push; do
  assert_expansion_contains "$target" 'production_db_env.py --source secret-manager'
  assert_expansion_contains "$target" 'scripts/prod_mysql_exec.sh'
  assert_expansion_contains "$target" '--check'
  assert_expansion_not_contains "$target" 'op run'
  make -C "$REPO_ROOT" -n "$target" PROD_DB_SOURCE=dotenv LOCAL_DB_NAME=test_db LOCAL_DB_USER=test_user LOCAL_DB_AUTH=test_password > "$TMP_DIR/dotenv" 2>/dev/null || fail "dotenv expansion failed"
  grep -Fq 'production_db_env.py ".env.production.local" --check' "$TMP_DIR/dotenv" || fail "dotenv check missing"
done
assert_file_contains "$REPO_ROOT/scripts/prod_mysql_exec.sh" '-e MYSQL_PWD '
assert_file_contains "$REPO_ROOT/scripts/prod_mysql_exec.sh" 'env -i '
assert_file_contains "$REPO_ROOT/scripts/prod_mysql_exec.sh" '--context default'
assert_file_contains "$REPO_ROOT/scripts/prod_mysql_exec.sh" '--no-defaults --protocol=TCP'
assert_file_not_contains "$MAKEFILE" '$(shell gcloud'
[[ ! -e "$TMP_DIR/gcloud-called" ]] || fail "make -n invoked gcloud"

# 本番DBを DROP する前に識別子検証とバックアップ健全性チェックを通す
assert_expansion_contains db-push "gunzip -t"
assert_expansion_contains db-push "must contain only letters, numbers, and underscores"
# 内側シェルに -e / pipefail が無いと、バックアップ失敗後も DROP DATABASE が続行する
assert_expansion_contains db-push "bash -e -o pipefail -c"

# `mysqldump | gzip` は dump が失敗しても gzip 側が成功するため、パイプの終了状態では
# 空バックアップを検知できない。生成物にテーブル定義があることまで確認する。
for target in db-backup db-pull db-push; do
  assert_expansion_contains "$target" "has no table definitions"
done

# ローカルへ流し込むため GTID を落とす
assert_expansion_contains db-pull "--set-gtid-purged=OFF"

# 本番接続で SSL を無効化しない（Cloud SQL）
assert_expansion_not_contains db-pull "--skip-ssl"
assert_expansion_not_contains db-backup "--skip-ssl"
assert_expansion_not_contains db-push "--skip-ssl"

# 生値の先読み（op:// がそのまま渡る原因）が残っていないこと
for var in DB_HOST DB_USER DB_PASSWORD DB_NAME; do
  assert_file_not_contains "$MAKEFILE" "grep '^${var}=' \"\$(PROD_ENV_FILE)\""
done

# 依存関係の維持
assert_file_contains "$MAKEFILE" "db-restore-production-local: db-backup-local db-pull"

# ローカル向けターゲットの挙動は変えない
assert_expansion_not_contains db-backup-local "op run"

# --- 課題2: migrate Job 作成スクリプト ---

[[ -x "$MIGRATE_JOB_SCRIPT" ]] || fail "create_migrate_job.sh must be executable"
bash -n "$MIGRATE_JOB_SCRIPT" || fail "create_migrate_job.sh has a syntax error"

# 稼働中サービスから引き継ぐ（ハードコードしない）
assert_file_contains "$MIGRATE_JOB_SCRIPT" "gcloud run services describe"
assert_file_contains "$MIGRATE_JOB_SCRIPT" "--service-account="
assert_file_contains "$MIGRATE_JOB_SCRIPT" "--set-secrets="

# 冪等（あれば update / なければ create）
assert_file_contains "$MIGRATE_JOB_SCRIPT" "gcloud run jobs describe"
assert_file_contains "$MIGRATE_JOB_SCRIPT" 'ACTION="update"'
assert_file_contains "$MIGRATE_JOB_SCRIPT" 'ACTION="create"'

# 既定のカンマ区切りだと manage.py migrate が壊れるため ^|^ を使う
assert_file_contains "$MIGRATE_JOB_SCRIPT" '^|^manage.py|migrate|--noinput'
# イメージの CMD は supervisord なので python を明示する
assert_file_contains "$MIGRATE_JOB_SCRIPT" "--command=python"

# migration の多重実行を防ぐ
assert_file_contains "$MIGRATE_JOB_SCRIPT" "--max-retries="
assert_file_contains "$MIGRATE_JOB_SCRIPT" 'TASK_TIMEOUT="10m"'

# 環境変数の値は一時ファイル経由で渡し、確実に削除する
# （trap の書き方には依存させない。ENV_VARS_FILE が EXIT trap で消えることだけを見る）
assert_file_contains "$MIGRATE_JOB_SCRIPT" "--env-vars-file="
if ! grep -E '^trap .*rm -f .*\$ENV_VARS_FILE.* EXIT$' "$MIGRATE_JOB_SCRIPT" >/dev/null; then
  printf 'FAIL: ENV_VARS_FILE must be removed by an EXIT trap in %s\n' "$MIGRATE_JOB_SCRIPT" >&2
  exit 1
fi
# 値を標準出力・ログに出さない
assert_file_not_contains "$MIGRATE_JOB_SCRIPT" "--set-env-vars"
assert_file_not_contains "$MIGRATE_JOB_SCRIPT" 'echo "$ENV_VARS_FILE"'

assert_file_contains "$MIGRATE_JOB_SCRIPT" 'REGION="${REGION:-asia-northeast1}"'
assert_file_contains "$MIGRATE_JOB_SCRIPT" 'PROJECT_ID="${PROJECT_ID:-vrc-ta-hub}"'

printf 'PASS: deploy ops config (Makefile / create_migrate_job.sh)\n'

# CIの既存エントリポイントから、ダミー値だけを使う実行検証も回す。
python3 -m unittest discover -s "$SCRIPT_DIR" -p test_production_db_env.py
