#!/usr/bin/env bash
# sh から起動された場合も Bash の通常モードで関数への一時環境変数を扱う。
if [ -z "${BASH_VERSION:-}" ] || (set -o | grep -Eq '^posix[[:space:]]+on$'); then
  exec bash "$0" "$@"
fi
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
export CALLS_FILE="$TMP_DIR/calls.log"
export LOG_COUNT_FILE="$TMP_DIR/log-count"
export WAIT_COUNT_FILE="$TMP_DIR/wait-count"
export ARGS_FILE="$TMP_DIR/args"
export JOB_ARGS_LOCK_DIR="$TMP_DIR/job-args.lock"

fail() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}

assert_contains() {
  grep -Fq -- "$2" "$1" || fail "Expected '$2' in $1"
}

cat > "$TMP_DIR/gcloud" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf 'CALL\n' >> "$CALLS_FILE"
printf '%s\n' "$@" >> "$CALLS_FILE"
printf 'config=%s active=%s\n' "${CLOUDSDK_CONFIG:-}" "${CLOUDSDK_ACTIVE_CONFIG_NAME:-}" >> "$CALLS_FILE"
case "$*" in
  'run jobs describe '*)
    [[ "$MOCK_CASE" != describe_failure ]] || exit 1
    [[ "$MOCK_CASE" != empty_args ]] || exit 0
    if [[ "$MOCK_CASE" == busy_job ]]; then
      printf 'manage.py|other_command|--flag\n'
      exit 0
    fi
    printf 'manage.py|migrate|--noinput\n'
    ;;
  'run jobs update '*)
    for arg in "$@"; do
      if [[ "$arg" == '--args=^|^manage.py|migrate|--noinput' ]]; then
        [[ "$MOCK_CASE" != restore_failure ]] || exit 1
        exit 0
      fi
    done
    [[ "$MOCK_CASE" != update_failure ]] || exit 1
    for arg in "$@"; do
      [[ "$arg" != --args=* ]] || printf '%s\n' "${arg#--args=^|^}" > "$ARGS_FILE"
    done
    ;;
  'run jobs execute '*)
    [[ "$MOCK_CASE" != empty_execution ]] || exit 0
    # 実際の gcloud は --wait で失敗すると実行名を出さずに落ちる。--async だけが名前を返す。
    [[ "$*" == *--async* || "$MOCK_CASE" == apply_* ]] || exit 1
    [[ "$MOCK_CASE" != execute_failure ]] || exit 1
    [[ "$MOCK_CASE" != slow_execute ]] || sleep 2
    printf 'job-execution-this-call\n'
    ;;
  'run jobs executions describe job-execution-this-call '*containers*)
    # 実行が使った引数。args_hijacked は、差し替えと execute の間に別の実行が引数を変えた場合。
    if [[ "$MOCK_CASE" == args_hijacked ]]; then
      printf 'manage.py|apply_recording_opt_in|--keep-community-id=19\n'
    elif [[ "$MOCK_CASE" == args_unknown ]]; then
      exit 0
    elif [[ "$MOCK_CASE" == args_delayed && ! -e "$ARGS_FILE.seen" ]]; then
      # 実行の反映が遅れ、最初の問い合わせでは引数が取れない
      : > "$ARGS_FILE.seen"
      exit 1
    else
      cat "$ARGS_FILE"
    fi
    ;;
  'run jobs executions describe job-execution-this-call '*)
    waits=$(cat "$WAIT_COUNT_FILE")
    waits=$((waits + 1))
    printf '%s\n' "$waits" > "$WAIT_COUNT_FILE"
    [[ "$MOCK_CASE" != never_completes ]] || exit 0
    if [[ "$MOCK_CASE" == slow_execution && "$waits" -eq 1 ]]; then
      exit 0
    fi
    if [[ "$MOCK_CASE" == job_failure ]]; then
      printf '2026-10-09T00:00:00Z,,1\n'
    else
      printf '2026-10-09T00:00:00Z,1,\n'
    fi
    ;;
  'logging read '*)
    count=$(cat "$LOG_COUNT_FILE")
    count=$((count + 1))
    printf '%s\n' "$count" > "$LOG_COUNT_FILE"
    [[ "$MOCK_CASE" != logging_failure ]] || exit 1
    [[ "$MOCK_CASE" != empty_logs ]] || exit 0
    if [[ "$MOCK_CASE" == delayed_logs && "$count" -eq 1 ]]; then
      exit 0
    fi
    if [[ "$MOCK_CASE" == changing_logs ]]; then
      printf 'line %s\n' "$count"
      exit 0
    fi
    if [[ "$MOCK_CASE" == slow_ingest && "$count" -le 2 ]]; then
      printf 'RECORDING_OPT_IN_BACKUP {"communities": {}, "event_details": {}}\n'
      exit 0
    fi
    if [[ "$MOCK_CASE" == partial_logs && "$count" -eq 1 ]]; then
      printf 'RECORDING_OPT_IN_BACKUP {"communities": {}, "event_details": {}}\n'
      exit 0
    fi
    if [[ "$MOCK_CASE" == migrations_clean ]]; then
      printf '[X] event.0001_initial\n[X] event.0002_applied\n'
      exit 0
    fi
    if [[ "$MOCK_CASE" == migrations_pending ]]; then
      printf '[X] event.0001_initial\n[ ] event.0002_pending\n'
      exit 0
    fi
    if [[ "$MOCK_CASE" == migrations_delayed && "$count" -le 2 ]]; then
      printf 'Booting container...\n'
      exit 0
    fi
    if [[ "$MOCK_CASE" == migrations_delayed ]]; then
      printf 'Booting container...\n[X] event.0001_initial\n'
      exit 0
    fi
    printf 'RECORDING_OPT_IN_BACKUP {"communities": {}, "event_details": {}}\n変更はありません。\nRECORDING_OPT_IN_DONE dry_run=True\n'
    ;;
  *) exit 99 ;;
esac
EOF
chmod +x "$TMP_DIR/gcloud"
export PATH="$TMP_DIR:$PATH"
export LOG_RETRIES=5 LOG_RETRY_INTERVAL_SEC=0 WAIT_RETRIES=3 WAIT_INTERVAL_SEC=0
export CLOUDSDK_CONFIG="$TMP_DIR/gcloud-config" CLOUDSDK_ACTIVE_CONFIG_NAME='caller-config'
unset PROJECT_ID REGION JOB_NAME
TEST_COUNT=0

run_case() {
  export MOCK_CASE="$1"
  local expected="$2" status=0
  shift 2
  : > "$CALLS_FILE"
  printf '0\n' > "$LOG_COUNT_FILE"
  printf '0\n' > "$WAIT_COUNT_FILE"
  bash "$REPO_ROOT/scripts/run_manage_command.sh" "$@" > "$TMP_DIR/stdout" 2> "$TMP_DIR/stderr" || status=$?
  [[ "$status" -eq "$expected" ]] || fail "$MOCK_CASE: expected exit $expected, got $status"
  TEST_COUNT=$((TEST_COUNT + 1))
}

assert_restored() {
  assert_contains "$CALLS_FILE" '--args=^|^manage.py|migrate|--noinput'
  # EXIT で最後に呼ぶのは元の引数への復元。
  tail -n 6 "$CALLS_FILE" | grep -Fq -- '--args=^|^manage.py|migrate|--noinput' || fail 'Restore was not last'
}

run_case success 0 apply_recording_opt_in --keep-community-id '19' --defaults-before '2026-09-28 16:57:12,x' --dry-run
assert_contains "$CALLS_FILE" '--args=^|^manage.py|apply_recording_opt_in|--keep-community-id|19|--defaults-before|2026-09-28 16:57:12,x|--dry-run'
assert_contains "$CALLS_FILE" '--project=vrc-ta-hub'
assert_contains "$CALLS_FILE" '--region=asia-northeast1'
assert_contains "$CALLS_FILE" '--async'
assert_contains "$CALLS_FILE" '--format=value(metadata.name)'
assert_contains "$CALLS_FILE" 'run.googleapis.com/execution_name"="job-execution-this-call"'
assert_contains "$CALLS_FILE" '--order=asc'
assert_contains "$CALLS_FILE" "config=$CLOUDSDK_CONFIG active=caller-config"
assert_contains "$TMP_DIR/stdout" 'RECORDING_OPT_IN_BACKUP '
assert_contains "$TMP_DIR/stdout" '変更はありません。'
assert_restored

export PROJECT_ID=custom-project REGION=custom-region JOB_NAME=custom-job
run_case success 0 showmigrations --plan
assert_contains "$CALLS_FILE" 'custom-job'
assert_contains "$CALLS_FILE" '--project=custom-project'
assert_contains "$CALLS_FILE" '--region=custom-region'
assert_restored
unset PROJECT_ID REGION JOB_NAME

run_case success 2
[[ ! -s "$CALLS_FILE" ]] || fail 'No args should fail before gcloud'
run_case success 2 shell '--command=print("a|b")'
[[ ! -s "$CALLS_FILE" ]] || fail 'Delimiter should fail before gcloud'

for scenario in describe_failure empty_args; do
  run_case "$scenario" 2 showmigrations --plan
  if grep -Fq 'update' "$CALLS_FILE"; then
    fail "$scenario should not change args"
  fi
done

for scenario in update_failure execute_failure empty_execution never_completes empty_logs logging_failure changing_logs restore_failure; do
  run_case "$scenario" 2 showmigrations --plan
  assert_restored
done

run_case delayed_logs 0 showmigrations --plan
[[ "$(cat "$LOG_COUNT_FILE")" -eq 3 ]] || fail 'Logs should be retried until they are stable'

# 途中のログが 2 回同じでも、完了の印が出るまで成功にしない。
EXPECT_LOG_PREFIX=RECORDING_OPT_IN_DONE run_case slow_ingest 0 apply_recording_opt_in --keep-community-id 19 --dry-run
assert_contains "$TMP_DIR/stdout" 'RECORDING_OPT_IN_DONE'
[[ "$(cat "$LOG_COUNT_FILE")" -eq 4 ]] || fail 'Should wait for the completion marker'
EXPECT_LOG_PREFIX=NO_SUCH_MARKER run_case success 2 showmigrations --plan
assert_contains "$TMP_DIR/stdout" '変更はありません。'
assert_contains "$TMP_DIR/stderr" 'NO_SUCH_MARKER'
assert_restored
assert_contains "$TMP_DIR/stdout" 'RECORDING_OPT_IN_BACKUP '
assert_restored

# 取り込み途中（バックアップ行だけ）で終えず、出そろったログを出す。
run_case partial_logs 0 showmigrations --plan
assert_contains "$TMP_DIR/stdout" '変更はありません。'
assert_restored

run_case slow_execution 0 showmigrations --plan
[[ "$(cat "$WAIT_COUNT_FILE")" -eq 2 ]] || fail 'Execution should be polled until it completes'
assert_restored

# 実行が失敗しても、管理コマンドのエラー出力を表示してから失敗で終える。
run_case job_failure 2 showmigrations --plan
assert_contains "$TMP_DIR/stdout" '変更はありません。'
assert_contains "$TMP_DIR/stderr" 'job-execution-this-call'
assert_restored

# shellcheck disable=SC2016
for value in 'a[$(touch "$TMP_DIR/injected")]' '-1' '1e9' '08'; do
  LOG_RETRIES="$value" run_case success 2 showmigrations --plan
  [[ ! -s "$CALLS_FILE" ]] || fail "Invalid LOG_RETRIES should fail before gcloud: $value"
done
[[ ! -e "$TMP_DIR/injected" ]] || fail 'LOG_RETRIES must not be evaluated'

# ほかの実行が Job の引数を差し替えている最中は、何も変えずに断る。
run_case busy_job 2 apply_recording_opt_in --dry-run
grep -Fq 'jobs update' "$CALLS_FILE" && fail 'busy_job should not change args'
grep -Fq -- '--args=' "$CALLS_FILE" && fail 'busy_job should not change args'
assert_contains "$TMP_DIR/stderr" 'Another run may be in progress'

# 差し替えた後に別の実行が引数を変え、意図と違うコマンドが動いたら、ログを出してから失敗にする。
run_case args_hijacked 2 apply_recording_opt_in --keep-community-id=19 --dry-run
assert_contains "$TMP_DIR/stdout" '変更はありません。'
assert_contains "$TMP_DIR/stderr" 'not the requested'
assert_restored

# 実行が使った引数を確かめられない時も、成功にしない。
run_case args_unknown 2 showmigrations --plan
assert_contains "$TMP_DIR/stderr" '<unknown>'
assert_restored
[[ ! -e "$JOB_ARGS_LOCK_DIR" ]] || fail 'Lock should be released after a failure'

# 別の実行がロックを持っている間は、gcloud を呼ばずに断る。
mkdir -p "$JOB_ARGS_LOCK_DIR" && printf '%s\n' "$$" > "$JOB_ARGS_LOCK_DIR/pid"
run_case success 2 showmigrations --plan
[[ ! -s "$CALLS_FILE" ]] || fail 'A held lock should stop before gcloud'
assert_contains "$TMP_DIR/stderr" 'another run holds'
[[ "$(cat "$JOB_ARGS_LOCK_DIR/pid")" == "$$" ]] || fail 'Another run must not release a lock it does not hold'

# 持ち主が居ないロック（異常終了の残り）も自動では消さず、消し方を示して断る。
printf '999999\n' > "$JOB_ARGS_LOCK_DIR/pid"
run_case success 2 showmigrations --plan
[[ ! -s "$CALLS_FILE" ]] || fail 'A stale lock should stop before gcloud'
assert_contains "$TMP_DIR/stderr" 'stale lock'
[[ -e "$JOB_ARGS_LOCK_DIR" ]] || fail 'A stale lock must not be removed automatically'
rm -rf "$JOB_ARGS_LOCK_DIR"

run_case success 0 showmigrations --plan
[[ ! -e "$JOB_ARGS_LOCK_DIR" ]] || fail 'Lock should be released after success'

# 2 本を同時に動かすと、後から来た方は Job に触らずに断る。
export MOCK_CASE=slow_execute
: > "$CALLS_FILE"; printf '0\n' > "$LOG_COUNT_FILE"; printf '0\n' > "$WAIT_COUNT_FILE"
bash "$REPO_ROOT/scripts/run_manage_command.sh" showmigrations --plan > "$TMP_DIR/first.out" 2>&1 &
first=$!
for _ in $(seq 1 50); do [[ -e "$JOB_ARGS_LOCK_DIR/pid" ]] && break; sleep 0.1; done
second_status=0
bash "$REPO_ROOT/scripts/run_manage_command.sh" apply_recording_opt_in --dry-run > "$TMP_DIR/second.out" 2>&1 || second_status=$?
first_status=0
wait "$first" || first_status=$?
[[ "$second_status" -eq 2 ]] || fail "Concurrent run should be refused, got $second_status"
[[ "$first_status" -eq 0 ]] || fail "First run should succeed, got $first_status"
grep -Fq 'another run holds' "$TMP_DIR/second.out" || fail 'Second run should report the held lock'
grep -Fq 'apply_recording_opt_in' "$CALLS_FILE" && fail 'Second run must not change the job args'
TEST_COUNT=$((TEST_COUNT + 1))

# check_pending_migrations.sh も同じロックを使い、保持中は Job に触らない。
mkdir -p "$JOB_ARGS_LOCK_DIR" && printf '%s\n' "$$" > "$JOB_ARGS_LOCK_DIR/pid"
: > "$CALLS_FILE"
pending_status=0
MOCK_CASE=success bash "$REPO_ROOT/scripts/check_pending_migrations.sh" > "$TMP_DIR/pending.out" 2>&1 || pending_status=$?
[[ "$pending_status" -eq 2 ]] || fail "check_pending_migrations.sh should be refused, got $pending_status"
grep -Fq 'jobs update' "$CALLS_FILE" && fail 'check_pending_migrations.sh must not change the job args'
grep -Fq 'another run holds' "$TMP_DIR/pending.out" || fail 'check_pending_migrations.sh should report the held lock'
rm -rf "$JOB_ARGS_LOCK_DIR"
TEST_COUNT=$((TEST_COUNT + 1))

# 短い名前と完全な名前で指定しても、同じロックになる。
short_dir="$(unset JOB_ARGS_LOCK_DIR; PROJECT_ID=p REGION=r JOB_NAME=job bash -c 'source "$1"; printf "%s" "$JOB_ARGS_LOCK_DIR"' _ "$REPO_ROOT/scripts/job_args_lock.sh")"
full_dir="$(unset JOB_ARGS_LOCK_DIR; PROJECT_ID=p REGION=r JOB_NAME=projects/p/locations/r/jobs/job bash -c 'source "$1"; printf "%s" "$JOB_ARGS_LOCK_DIR"' _ "$REPO_ROOT/scripts/job_args_lock.sh")"
[[ -n "$short_dir" && "$short_dir" == "$full_dir" ]] || fail "Lock dir should not depend on the job name form: $short_dir vs $full_dir"
TEST_COUNT=$((TEST_COUNT + 1))

# 実行の引数がすぐに取れなくても、読み直して取れれば成功にする。
rm -f "$ARGS_FILE.seen"
run_case args_delayed 0 showmigrations --plan
[[ -e "$ARGS_FILE.seen" ]] || fail 'args_delayed should hit the first failed describe'
assert_restored

# check_pending_migrations.sh も、Job の引数が既定でなければ Job に触らずに断る。
: > "$CALLS_FILE"
pending_status=0
MOCK_CASE=busy_job bash "$REPO_ROOT/scripts/check_pending_migrations.sh" > "$TMP_DIR/pending.out" 2>&1 || pending_status=$?
[[ "$pending_status" -eq 2 ]] || fail "check_pending_migrations.sh should refuse a busy job, got $pending_status"
grep -Fq -- '--args=' "$CALLS_FILE" && fail 'check_pending_migrations.sh must not change a busy job'
grep -Fq 'Another run may be in progress' "$TMP_DIR/pending.out" || fail 'check_pending_migrations.sh should report the busy job'
[[ ! -e "$JOB_ARGS_LOCK_DIR" ]] || fail 'Lock should be released after a refusal'
TEST_COUNT=$((TEST_COUNT + 1))

# apply_migrations.sh: 同じロックの中で、既定の引数を確かめてから Job を更新して実行する。
cat > "$TMP_DIR/create_job" <<'STUB'
#!/usr/bin/env bash
printf 'CREATE_JOB\n' >> "$CALLS_FILE"
STUB
chmod +x "$TMP_DIR/create_job"
apply_case() {
  export MOCK_CASE="$1"
  local expected="$2" status=0
  : > "$CALLS_FILE"
  CREATE_JOB_SCRIPT="$TMP_DIR/create_job" bash "$REPO_ROOT/scripts/apply_migrations.sh" > "$TMP_DIR/apply.out" 2>&1 || status=$?
  [[ "$status" -eq "$expected" ]] || fail "apply $MOCK_CASE: expected exit $expected, got $status"
  TEST_COUNT=$((TEST_COUNT + 1))
}
apply_case apply_ok 0
assert_contains "$CALLS_FILE" 'CREATE_JOB'
assert_contains "$CALLS_FILE" '--wait'
[[ ! -e "$JOB_ARGS_LOCK_DIR" ]] || fail 'apply should release the lock'

# ほかの実行の最中（引数が既定でない）なら、Job を更新も実行もしない。
MOCK_CASE=busy_job apply_case busy_job 2
grep -Fq 'CREATE_JOB' "$CALLS_FILE" && fail 'apply must not update a busy job'
grep -Fq 'jobs execute' "$CALLS_FILE" && fail 'apply must not execute a busy job'

# ロック保持中も同じ。
mkdir -p "$JOB_ARGS_LOCK_DIR" && printf '%s\n' "$$" > "$JOB_ARGS_LOCK_DIR/pid"
apply_case apply_ok 2
[[ ! -s "$CALLS_FILE" ]] || fail 'apply should stop before gcloud while the lock is held'
rm -rf "$JOB_ARGS_LOCK_DIR"

# EXPECT_LOG_REGEX: 完了正規表現に一致する行が出るまで待機し、未一致なら exit 2。
EXPECT_LOG_REGEX='^\[[X ]\]' run_case migrations_delayed 0 showmigrations --plan
assert_contains "$TMP_DIR/stdout" '[X] event.0001_initial'
[[ "$(cat "$LOG_COUNT_FILE")" -eq 4 ]] || fail 'EXPECT_LOG_REGEX should wait until regex matches and stabilizes'
assert_restored

EXPECT_LOG_REGEX='^NO_SUCH_REGEX$' run_case success 2 showmigrations --plan
assert_contains "$TMP_DIR/stdout" '変更はありません。'
assert_contains "$TMP_DIR/stderr" '^NO_SUCH_REGEX$'
assert_restored

EXPECT_LOG_PREFIX='MISSING_PREFIX' EXPECT_LOG_REGEX='MISSING_REGEX' run_case success 2 showmigrations --plan
assert_contains "$TMP_DIR/stderr" 'MISSING_PREFIX'
assert_contains "$TMP_DIR/stderr" 'MISSING_REGEX'
assert_restored

# check_pending_migrations.sh: 未適用なし -> exit 0 ("no pending migrations")
run_pending_case() {
  export MOCK_CASE="$1"
  local expected="$2" status=0
  : > "$CALLS_FILE"
  printf '0\n' > "$LOG_COUNT_FILE"
  printf '0\n' > "$WAIT_COUNT_FILE"
  bash "$REPO_ROOT/scripts/check_pending_migrations.sh" > "$TMP_DIR/pending.stdout" 2> "$TMP_DIR/pending.stderr" || status=$?
  [[ "$status" -eq "$expected" ]] || fail "check_pending_migrations $MOCK_CASE: expected exit $expected, got $status"
  TEST_COUNT=$((TEST_COUNT + 1))
}

EXPECT_LOG_PREFIX='UNRELATED_PREFIX' run_pending_case migrations_clean 0
assert_contains "$TMP_DIR/pending.stdout" 'no pending migrations'
assert_restored
[[ ! -e "$JOB_ARGS_LOCK_DIR" ]] || fail 'check_pending_migrations clean should release lock'

# check_pending_migrations.sh: 未適用あり -> exit 1 + [ ] 行を出力
run_pending_case migrations_pending 1
assert_contains "$TMP_DIR/pending.stdout" 'pending migrations:'
assert_contains "$TMP_DIR/pending.stdout" '[ ] event.0002_pending'
assert_restored
[[ ! -e "$JOB_ARGS_LOCK_DIR" ]] || fail 'check_pending_migrations pending should release lock'

# check_pending_migrations.sh: [X]/[ ] が 0 行（通常ログのみ / 空ログ） -> exit 2
for scenario in success empty_logs; do
  run_pending_case "$scenario" 2
  grep -Fq 'no pending migrations' "$TMP_DIR/pending.stdout" && fail "$scenario must not report no pending migrations"
  assert_restored
  [[ ! -e "$JOB_ARGS_LOCK_DIR" ]] || fail "check_pending_migrations $scenario should release lock"
done

# check_pending_migrations.sh: INT / TERM 受信時に Job 引数を復元してロックを解放する。
for sig_spec in 'TERM:143' 'INT:130'; do
  sig="${sig_spec%%:*}"
  expected_exit="${sig_spec##*:}"
  export MOCK_CASE=slow_execute
  : > "$CALLS_FILE"
  printf '0\n' > "$LOG_COUNT_FILE"
  printf '0\n' > "$WAIT_COUNT_FILE"
  # 非対話シェルの `&` は SIGINT を SIG_IGN にするため、SIGINT を既定に戻してから起動する。
  python3 -c 'import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_DFL); os.execvp(sys.argv[1], sys.argv[1:])' \
    bash "$REPO_ROOT/scripts/check_pending_migrations.sh" > "$TMP_DIR/sig.out" 2>&1 &
  sig_pid=$!
  for _ in $(seq 1 50); do
    [[ -e "$JOB_ARGS_LOCK_DIR/pid" ]] && grep -Fq 'showmigrations' "$CALLS_FILE" && break
    sleep 0.1
  done
  kill "-$sig" "$sig_pid"
  sig_status=0
  wait "$sig_pid" || sig_status=$?
  [[ "$sig_status" -eq "$expected_exit" ]] || fail "check_pending_migrations SIG$sig: expected exit $expected_exit, got $sig_status"
  assert_restored
  [[ ! -e "$JOB_ARGS_LOCK_DIR" ]] || fail "check_pending_migrations SIG$sig should release lock"
  TEST_COUNT=$((TEST_COUNT + 1))
done

printf 'PASS: run_manage_command.sh (%s cases)\n' "$TEST_COUNT"
