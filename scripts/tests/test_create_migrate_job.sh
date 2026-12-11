#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
export MOCK_DIR="$TMP_DIR"

cat > "$TMP_DIR/gcloud" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$@" >> "$MOCK_DIR/calls"
case "$*" in
  'run services describe '*'--format=value(status.latestReadyRevisionName)')
    printf '%s\n' "${MOCK_LATEST_READY-test-service-00002}"
    ;;
  'run services describe '*'--format=value(status.latestCreatedRevisionName)')
    printf '%s\n' "${MOCK_LATEST_CREATED-test-service-00002}"
    ;;
  'run revisions describe '*'--format=value(status.imageDigest)')
    [[ "${MOCK_DIGEST_FAIL:-0}" != 1 ]] || exit 1
    printf '%s\n' "${MOCK_IMAGE_DIGEST-example.invalid/test/service@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef}"
    ;;
  'run revisions describe '*'--format=value(spec.containers[0].image)')
    printf '%s\n' "${MOCK_REV_IMAGE-example.invalid/test/service:current}"
    ;;
  'run services describe '*'--format=value(spec.template.spec.containers[0].image)')
    printf '%s\n' "${MOCK_SPEC_IMAGE-example.invalid/test/service:current}"
    ;;
  'run services describe '*'--format=value(spec.template.spec.serviceAccountName)')
    printf 'test-service-account@example.invalid\n'
    ;;
  'run services describe '*'--format=json(spec.template.spec.containers[0].env)')
    cat "$MOCK_DIR/service.json"
    ;;
  'run jobs describe '*'--format=json(spec.template.spec.template.spec.containers[0].env)')
    [[ "$MOCK_CASE" != create ]] || exit 1
    cat "$MOCK_DIR/job.json"
    ;;
  'run jobs update '*|'run jobs create '*)
    printf '%s\n' "$@" > "$MOCK_DIR/args"
    if [[ " $* " == *' --remove-secrets='* && "${MOCK_FAIL_REMOVE:-0}" == 1 ]]; then exit 1; fi
    if [[ " $* " == *' --env-vars-file='* && "${MOCK_FAIL_FINAL:-0}" == 1 ]]; then exit 1; fi
    for arg in "$@"; do
      if [[ "$arg" == --env-vars-file=* ]]; then
        # 本物の gcloud は空の env-vars-file を「map-like data でない」として拒否する。
        [[ -s "${arg#--env-vars-file=}" ]] || exit 2
        cp "${arg#--env-vars-file=}" "$MOCK_DIR/env"
      fi
    done
    python3 - "$@" <<'PY'
import json
import os
import sys
from pathlib import Path

root = Path(os.environ["MOCK_DIR"])
args = sys.argv[1:]
job = json.loads((root / "job.json").read_text())
container = job["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]
env = container.get("env", []) if args[2] == "update" else []
options = dict(arg[2:].split("=", 1) for arg in args if arg.startswith("--") and "=" in arg)
removed = set(options.get("remove-secrets", "").split(","))
env = [e for e in env if not ((e.get("valueFrom") or {}).get("secretKeyRef") and
       (e["name"] in removed or "--clear-secrets" in args))]
if "env-vars-file" in options:
    plain = {}
    for line in Path(options["env-vars-file"]).read_text().splitlines():
        name, value = line.split(": ", 1)
        plain[json.loads(name)] = json.loads(value)
    if any(e["name"] in plain and (e.get("valueFrom") or {}).get("secretKeyRef") for e in env):
        print("ConfigurationError: secret conflicts with plain environment variable", file=sys.stderr)
        sys.exit(1)
    env = [e for e in env if "value" not in e and e["name"] not in plain]
    env.extend({"name": name, "value": value} for name, value in plain.items())
elif "--clear-env-vars" in args:
    env = [e for e in env if "value" not in e]
if "set-secrets" in options:
    env = [e for e in env if not (e.get("valueFrom") or {}).get("secretKeyRef")]
    for item in options["set-secrets"].split(","):
        name, ref = item.split("=", 1)
        secret, version = ref.rsplit(":", 1)
        env = [e for e in env if e["name"] != name]
        env.append({"name": name, "valueFrom": {"secretKeyRef": {"name": secret, "key": version}}})
container["env"] = env
(root / "job.json").write_text(json.dumps(job))
PY
    ;;
  *) exit 99 ;;
esac
EOF
chmod +x "$TMP_DIR/gcloud"
export PATH="$TMP_DIR:$PATH"
# 呼出元の設定に依存せず、必ず偽の gcloud から設定を読む。
unset IMAGE KEEP_JOB_ENV
export PROJECT_ID=test-project REGION=test-region SERVICE_NAME=test-service JOB_NAME=test-migrate

run_case() {
  export MOCK_CASE="$1"
  : > "$TMP_DIR/calls"
  rm -f "$TMP_DIR/args" "$TMP_DIR/env"
  python3 - <<'PY'
import json
import os
from pathlib import Path

root = Path(os.environ["MOCK_DIR"])


def plain(name, value):
    return {"name": name, "value": value}


def secret(name, ref, version="latest"):
    return {"name": name, "valueFrom": {"secretKeyRef": {"name": ref, "key": version}}}


service_env = [
    secret("DB_USER", "svc-db-user-secret"),
    secret("DB_PASSWORD", "svc-db-password-secret"),
    secret("DB_HOST", "svc-db-host-secret"),
    plain("APP_LABEL", 'service-label: "test"\nsecond line'),
    secret("SHARED_SECRET", "svc-shared-secret"),
]
job_env = [
    plain("DB_USER", "job-db-user"),
    secret("DB_PASSWORD", "job-db-password-secret", "7"),
    plain("DB_HOST", "job-db-host.example.invalid"),
    plain("APP_LABEL", "old-job-label"),
    plain("OLD_ENV", "old-job-value"),
    secret("OLD_SECRET", "old-job-secret"),
]
if os.environ["MOCK_CASE"] == "asymmetric":
    # Job にない保持項目は足さず、サービスにない保持項目も残す。
    job_env = [entry for entry in job_env if entry["name"] != "DB_USER"]
    service_env = [entry for entry in service_env if entry["name"] != "DB_HOST"]
elif os.environ["MOCK_CASE"] == "nosecret":
    # 保持した平文がサービスのシークレットをすべて置き換え、引き継ぐ参照が 0 件になる。
    service_env = [entry for entry in service_env if entry["name"] != "SHARED_SECRET"]
    job_env[1] = plain("DB_PASSWORD", "job-db-password")
elif os.environ["MOCK_CASE"] == "custom":
    # 任意の保持対象と、サービスの平文から Job のシークレット参照への切替。
    service_env[0] = plain("DB_USER", "svc-db-user")
    job_env[0] = secret("DB_USER", "job-db-user-secret", "3")
    job_env[3] = secret("APP_LABEL", "job-label-secret", "5")
elif os.environ["MOCK_CASE"] == "secret_to_plain":
    job_env[3] = secret("APP_LABEL", "job-label-secret", "5")

service = {"spec": {"template": {"spec": {"containers": [{"env": service_env}]}}}}
job = {"spec": {"template": {"spec": {"template": {"spec": {"containers": [{"env": job_env}]}}}}}}
(root / "service.json").write_text(json.dumps(service), encoding="utf-8")
(root / "job.json").write_text(json.dumps(job), encoding="utf-8")
(root / "original-job.json").write_text(json.dumps(job), encoding="utf-8")
PY

  bash "$REPO_ROOT/scripts/create_migrate_job.sh" > "$TMP_DIR/stdout" 2> "$TMP_DIR/stderr"
  python3 - <<'PY'
import json
import os
from pathlib import Path

root = Path(os.environ["MOCK_DIR"])
case = os.environ["MOCK_CASE"]
args = (root / "args").read_text().splitlines()
calls = (root / "calls").read_text()
logs = (root / "stdout").read_text() + (root / "stderr").read_text()
service = json.loads((root / "service.json").read_text())["spec"]["template"]["spec"]["containers"][0]["env"]
job = json.loads((root / "original-job.json").read_text())["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]["env"]

expected_image = os.environ.get(
    "EXPECTED_IMAGE",
    "example.invalid/test/service@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
)
assert args[:4] == ["run", "jobs", "create" if case == "create" else "update", "test-migrate"]
for expected in (
    "--project=test-project", "--region=test-region",
    f"--image={expected_image}",
    "--service-account=test-service-account@example.invalid",
    "--command=python", "--args=^|^manage.py|migrate|--noinput",
):
    assert expected in args, f"Missing inherited setting or migration argument: {expected}"
assert "--format=json(spec.template.spec.template.spec.containers[0].env)" in calls

expected_plain = {"APP_LABEL": 'service-label: "test"\nsecond line'}
expected_secrets = {"SHARED_SECRET=svc-shared-secret:latest"}
expected_log = None
if case in ("create", "disabled"):
    expected_secrets.update({
        "DB_USER=svc-db-user-secret:latest",
        "DB_PASSWORD=svc-db-password-secret:latest",
        "DB_HOST=svc-db-host-secret:latest",
    })
elif case == "custom":
    expected_plain = {}
    expected_secrets.update({
        "DB_USER=job-db-user-secret:3",
        "APP_LABEL=job-label-secret:5",
        "DB_PASSWORD=svc-db-password-secret:latest",
        "DB_HOST=svc-db-host-secret:latest",
    })
    expected_log = "Kept from job: DB_USER APP_LABEL"
elif case == "nosecret":
    expected_plain.update({
        "DB_USER": "job-db-user",
        "DB_PASSWORD": "job-db-password",
        "DB_HOST": "job-db-host.example.invalid",
    })
    expected_secrets = set()
    expected_log = "Kept from job: DB_USER DB_PASSWORD DB_HOST"
else:
    expected_plain["DB_HOST"] = "job-db-host.example.invalid"
    expected_secrets.add("DB_PASSWORD=job-db-password-secret:7")
    if case in ("update", "secret_to_plain"):
        expected_plain["DB_USER"] = "job-db-user"
        expected_log = "Kept from job: DB_USER DB_PASSWORD DB_HOST"
    else:
        assert case == "asymmetric"
        expected_log = "Kept from job: DB_PASSWORD DB_HOST"
env_file_args = [arg for arg in args if arg.startswith("--env-vars-file=")]
if expected_plain:
    assert len(env_file_args) == 1 and "--clear-env-vars" not in args
    # JSON 文字列でクォートされた YAML を読み、改行・引用符を含む値も比較する。
    actual_plain = {}
    for line in (root / "env").read_text().splitlines():
        if line:
            name, value = line.split(": ", 1)
            actual_plain[json.loads(name)] = json.loads(value)
    assert actual_plain == expected_plain, "Plain environment differs"
else:
    # 平文が無くなった更新は、空ファイルを渡さず既存の平文を消す。
    assert not env_file_args and "--clear-env-vars" in args, "Expected --clear-env-vars"
secret_args = [arg for arg in args if arg.startswith("--set-secrets=")]
if expected_secrets:
    assert len(secret_args) == 1 and "--clear-secrets" not in args, "Expected full secret replacement"
    assert set(secret_args[0].removeprefix("--set-secrets=").split(",")) == expected_secrets, "Secret references differ"
else:
    # 引き継ぐ参照が 0 件の更新は、Job に残る古い参照を消す。
    assert not secret_args and "--clear-secrets" in args, "Expected --clear-secrets"
assert not any(arg.startswith(("--update-env-vars=", "--update-secrets=")) for arg in args)
if expected_log:
    assert [line for line in logs.splitlines() if line.startswith("Kept from job:")] == [expected_log]
else:
    assert "Kept from job:" not in logs

# ケース 4: すべてのケースで平文値が引数・標準出力・ログに漏れないことを確認する。
for entry in service + job:
    if "value" in entry:
        assert entry["value"] not in calls + logs, "Plain value leaked"
        for line in entry["value"].splitlines():
            assert line not in calls + logs, "Plain value line leaked"
for arg in env_file_args:
    assert not Path(arg.removeprefix("--env-vars-file=")).exists(), "Temporary environment file was not removed"
PY
  printf 'PASS: create_migrate_job %s\n' "$MOCK_CASE"
}

# ケース 1: 既存 Job の平文・シークレット参照を残し、それ以外をサービスから引き継ぐ。
run_case update
# ケース 2: Job がなければ、保持対象もサービスから引き継いで新規作成する。
run_case create
# ケース 3: 明示した空文字列では、更新時もサービスの値に置き換える。
KEEP_JOB_ENV="" run_case disabled
run_case asymmetric
run_case nosecret
KEEP_JOB_ENV="DB_USER APP_LABEL" run_case custom
if grep -Fq -- '--remove-secrets=' "$TMP_DIR/calls"; then
  printf 'FAIL: kept secrets must not be removed\n' >&2
  exit 1
fi
run_case secret_to_plain
python3 - <<'PY'
import json
import os
from pathlib import Path
root = Path(os.environ["MOCK_DIR"])
calls = (root / "calls").read_text().splitlines()
assert calls.count("--remove-secrets=APP_LABEL") == 1
assert calls.index("--remove-secrets=APP_LABEL") < next(i for i, arg in enumerate(calls) if arg.startswith("--env-vars-file="))
env = json.loads((root / "job.json").read_text())["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]["env"]
assert next(e for e in env if e["name"] == "APP_LABEL")["value"] == 'service-label: "test"\nsecond line'
PY
# 同じ状態で再実行すると削除段階は不要になり、結果も変わらない。
cp "$TMP_DIR/job.json" "$TMP_DIR/job-after-first.json"
: > "$TMP_DIR/calls"
bash "$REPO_ROOT/scripts/create_migrate_job.sh" > "$TMP_DIR/stdout" 2> "$TMP_DIR/stderr"
if grep -Fq -- '--remove-secrets=' "$TMP_DIR/calls"; then
  printf 'FAIL: repeated update removed secrets again\n' >&2
  exit 1
fi
python3 - <<'PY'
import json
import os
from pathlib import Path
root = Path(os.environ["MOCK_DIR"])
assert json.loads((root / "job.json").read_text()) == json.loads((root / "job-after-first.json").read_text())
PY
printf 'PASS: secret-to-plain update is idempotent\n'
# 偽 gcloud 自体が事前削除なしの型衝突を拒否することを確認する。
cp "$TMP_DIR/original-job.json" "$TMP_DIR/job.json"
printf '"APP_LABEL": "new"\n' > "$TMP_DIR/conflict-env"
if gcloud run jobs update test-migrate --env-vars-file="$TMP_DIR/conflict-env" --set-secrets=SHARED_SECRET=secret:latest 2> "$TMP_DIR/conflict-error"; then
  printf 'FAIL: mock accepted a secret-to-plain collision\n' >&2
  exit 1
fi
grep -Fq 'ConfigurationError' "$TMP_DIR/conflict-error"
cmp -s "$TMP_DIR/job.json" "$TMP_DIR/original-job.json"
printf 'PASS: mock rejects secret-to-plain collision without changes\n'
# 各段階で失敗しても停止し、再実行で収束する。
for failed_stage in remove final; do
  cp "$TMP_DIR/original-job.json" "$TMP_DIR/job.json"
  : > "$TMP_DIR/calls"
  if [[ "$failed_stage" == remove ]]; then fail_var=MOCK_FAIL_REMOVE; else fail_var=MOCK_FAIL_FINAL; fi
  if env "$fail_var=1" bash "$REPO_ROOT/scripts/create_migrate_job.sh" > "$TMP_DIR/stdout" 2> "$TMP_DIR/stderr"; then
    printf 'FAIL: expected %s stage to fail\n' "$failed_stage" >&2
    exit 1
  fi
  if [[ "$failed_stage" == remove ]] && grep -Fq -- '--env-vars-file=' "$TMP_DIR/calls"; then
    printf 'FAIL: final update ran after removal failed\n' >&2
    exit 1
  fi
  bash "$REPO_ROOT/scripts/create_migrate_job.sh" > "$TMP_DIR/stdout" 2> "$TMP_DIR/stderr"
  python3 - <<'PY'
import json
import os
from pathlib import Path
root = Path(os.environ["MOCK_DIR"])
assert json.loads((root / "job.json").read_text()) == json.loads((root / "job-after-first.json").read_text())
PY
done
printf 'PASS: failed updates converge on retry\n'
# ケース 5: status.imageDigest が bare sha256:... でもリビジョンの image から repo@sha256:... を組み立てる。
MOCK_IMAGE_DIGEST="sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210" \
  EXPECTED_IMAGE="example.invalid/test/service@sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210" \
  run_case update
# ケース 6: IMAGE 明示指定時はリビジョン検索をスキップし、指定値をそのまま使う。
IMAGE="example.invalid/test/explicit@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" \
  EXPECTED_IMAGE="example.invalid/test/explicit@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" \
  run_case update
if grep -Fq "latestReadyRevisionName" "$TMP_DIR/calls"; then
  printf 'FAIL: explicit IMAGE should not query latestReadyRevisionName\n' >&2
  exit 1
fi
# ケース 7: latestCreatedRevisionName と latestReadyRevisionName が不一致なら異常終了し、Job を更新しない。
run_fail_case() {
  local label="$1"
  shift
  : > "$TMP_DIR/calls"
  rm -f "$TMP_DIR/args"
  if env "$@" bash "$REPO_ROOT/scripts/create_migrate_job.sh" > "$TMP_DIR/stdout" 2> "$TMP_DIR/stderr"; then
    printf 'FAIL: expected failure for %s\n' "$label" >&2
    exit 1
  fi
  if [[ -e "$TMP_DIR/args" ]]; then
    printf 'FAIL: job should not be updated on %s\n' "$label" >&2
    exit 1
  fi
  printf 'PASS: create_migrate_job fail-closed (%s)\n' "$label"
}
run_fail_case revision_mismatch MOCK_LATEST_CREATED=test-service-00003 MOCK_LATEST_READY=test-service-00002
grep -Fq 'Wait for the new build to become ready before retrying; an older image could omit pending migrations.' "$TMP_DIR/stderr"
run_fail_case mutable_tag_fallback MOCK_IMAGE_DIGEST="" MOCK_REV_IMAGE="example.invalid/test/service:mutable" MOCK_SPEC_IMAGE="example.invalid/test/service@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
run_fail_case invalid_nonempty_digest MOCK_IMAGE_DIGEST="example.invalid/test/service@sha256:bad" MOCK_REV_IMAGE="example.invalid/test/service@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
run_fail_case explicit_mutable_image IMAGE="example.invalid/test/service:latest"
run_fail_case explicit_invalid_digest IMAGE="example.invalid/test/service@sha256:bad"
run_fail_case digest_api_error MOCK_DIGEST_FAIL=1
# ケース 8: status.imageDigest が空でも対象リビジョンの spec.containers[0].image 自体が immutable なら採用する。
MOCK_IMAGE_DIGEST="" \
  MOCK_REV_IMAGE="example.invalid/test/service@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" \
  MOCK_SPEC_IMAGE="example.invalid/test/service@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc" \
  EXPECTED_IMAGE="example.invalid/test/service@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" \
  run_case update
printf 'PASS: no plaintext values in gcloud arguments or logs (all cases)\n'
