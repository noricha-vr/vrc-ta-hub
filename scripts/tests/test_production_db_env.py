"""DBやopに接続せず、dotenv・Secret Managerの受け渡しとmake db-backupを検証する。"""

import fcntl
import gzip
import json
import os
from pathlib import Path
import pty
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts/production_db_env.py"


class ProductionDbEnvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env_file = self.root / "production settings.env"
        self.values = dict(
            DB_HOST="example.invalid",
            DB_NAME="fixture_db",
            DB_USER="fixture_user",
            DB_PASSWORD="fixture-password",
        )
        self.base = {"PATH": os.path.dirname(sys.executable) + ":/usr/bin:/bin", "HOME": self.tmp.name}
        self.write_env()

    def write_env(self, changes=None, extra=""):
        values = {**self.values, **(changes or {})}
        self.env_file.write_text("".join(f"{k}='{v}'\n" for k, v in values.items()) + extra)

    def run_command(self, *command, extra_env=None):
        return subprocess.run(
            [sys.executable, str(RUNNER), str(self.env_file), *command],
            env={**self.base, **(extra_env or {})},
            capture_output=True,
            text=True,
        )

    def test_exec_preserves_literal_values_without_shell_evaluation(self):
        value = f"$dollar $$two #hash space `touch {self.root}/bad` $(touch {self.root}/bad2) \\literal"
        self.write_env({"DB_PASSWORD": value}, "UNUSED_API_KEY=must-not-be-exported\n")
        code = (
            "import os,json; print(json.dumps({k:os.environ.get(k) for k in "
            "['DB_HOST','DB_NAME','DB_USER','DB_PASSWORD','UNUSED_API_KEY','OP_SERVICE_ACCOUNT_TOKEN']}))"
        )
        result = self.run_command(
            "--",
            sys.executable,
            "-c",
            code,
            extra_env={"DB_HOST": "stale.invalid", "OP_SERVICE_ACCOUNT_TOKEN": "fixture-token"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {**self.values, "DB_PASSWORD": value, "UNUSED_API_KEY": None, "OP_SERVICE_ACCOUNT_TOKEN": None},
        )
        self.assertFalse((self.root / "bad").exists())
        self.assertFalse((self.root / "bad2").exists())

    def test_compose_double_quotes(self):
        value = 'dollar$ quote" slash\\'
        encoded = json.dumps(value).replace("$", "$$")
        self.env_file.write_text(
            "".join(f"{k}={encoded if k == 'DB_PASSWORD' else v}\n" for k, v in self.values.items())
        )
        result = self.run_command(
            "--",
            sys.executable,
            "-c",
            "import os,json; print(json.dumps(os.environ['DB_PASSWORD']))",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), value)

    def test_invalid_input_never_runs_child_or_prints_value(self):
        for raw in ["'op://fixture/item/private'", "'private\x00value'", '"private\\nvalue"', "'private", "''"]:
            with self.subTest(raw=raw):
                self.env_file.write_text(
                    "".join(f"{k}={raw if k == 'DB_PASSWORD' else v}\n" for k, v in self.values.items())
                )
                result = self.run_command("--", sys.executable, "-c", "print('CHILD_EXECUTED')")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("private", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_quoted_trailing_comments_preserve_hash_inside_value(self):
        cases = [
            ("'fixture #literal $value' # rotated", "fixture #literal $value"),
            ('"fixture #literal $$value" # rotated', "fixture #literal $value"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.env_file.write_text(
                    "".join(f"{k}={raw if k == 'DB_PASSWORD' else v}\n" for k, v in self.values.items())
                )
                result = self.run_command(
                    "--",
                    sys.executable,
                    "-c",
                    "import os,json; print(json.dumps(os.environ['DB_PASSWORD']))",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), expected)

    def test_missing_or_duplicate_key_and_missing_file(self):
        self.env_file.write_text("DB_HOST=example.invalid\n")
        self.assertNotEqual(self.run_command("--check", extra_env=self.values).returncode, 0)
        self.write_env(extra="DB_HOST=duplicate.invalid\n")
        self.assertNotEqual(self.run_command("--check").returncode, 0)
        self.env_file.unlink()
        self.assertNotEqual(self.run_command("--check").returncode, 0)

    def test_check_is_quiet_and_child_exit_is_preserved(self):
        result = self.run_command("--check")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.run_command("--", sys.executable, "-c", "raise SystemExit(7)").returncode, 7)

    def test_make_backup_uses_env_not_password_argument(self):
        shutil.copy(ROOT / "Makefile", self.root / "Makefile")
        (self.root / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
        binary = self.root / "bin"
        binary.mkdir()
        docker = binary / "docker"
        docker.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "Path('docker-call.json').write_text(json.dumps({'args': sys.argv[1:], 'password': os.environ.get('MYSQL_PWD')}))\n"
            "print('CREATE TABLE fixture (id int);')\n"
        )
        docker.chmod(0o755)
        op = binary / "op"
        op.write_text("#!/bin/sh\nexit 99\n")
        op.chmod(0o755)
        result = subprocess.run(
            ["make", "db-backup", f"PROD_ENV_FILE={self.env_file}", "DATE=fixture", "PROD_DB_SOURCE=dotenv"],
            cwd=self.root,
            env={
                **self.base,
                "PATH": str(binary) + ":" + self.base["PATH"],
                "PROD_MYSQL_CLIENT_CANDIDATES": str(self.root / "empty"),
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        call = json.loads((self.root / "docker-call.json").read_text())
        self.assertEqual(call["password"], self.values["DB_PASSWORD"])
        self.assertNotIn(self.values["DB_PASSWORD"], " ".join(call["args"]))
        self.assertIn("mysqldump", call["args"])
        self.assertIn("--no-defaults", call["args"])
        self.assertIn("--protocol=TCP", call["args"])
        self.assertNotIn("printenv", call["args"])
        self.assertNotIn(self.values["DB_PASSWORD"], result.stdout + result.stderr)
        dump_dir = self.root / "backups/vrc-ta-hub"
        self.assertEqual(dump_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.root / "backups").stat().st_mode & 0o777, 0o700)
        dump_file = dump_dir / "production_fixture.sql.gz"
        self.assertEqual(dump_file.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.root / "dumps").exists())
        with gzip.open(dump_file, "rt") as source:
            self.assertIn("CREATE TABLE", source.read())

    def setup_cloud(
        self,
        *,
        fixture_host: str = "/cloudsql/sample-project:region-a:fixture-instance",
        proxy_mode: str = "ok",
    ) -> dict[str, str]:
        binary = self.root / "bin"
        binary.mkdir(exist_ok=True)
        cfg_file = self.root / "cloud_fixture.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "host": fixture_host,
                    "mode": proxy_mode,
                    "gcloud_record": str(self.root / "gcloud.json"),
                    "proxy_record": str(self.root / "proxy.json"),
                    "attempts_file": str(self.root / "attempts"),
                }
            )
        )
        gcloud = binary / "gcloud"
        gcloud.write_text(
            f"#!{sys.executable}\n"
            f"import json, os, sys\n"
            f"from pathlib import Path\n"
            f"cfg = json.loads(Path({str(cfg_file)!r}).read_text())\n"
            f"rec = Path(cfg['gcloud_record'])\n"
            f"calls = json.loads(rec.read_text()) if rec.exists() else []\n"
            f"calls.append({{'args': sys.argv[1:], 'bash_env': os.environ.get('BASH_ENV')}})\n"
            f"rec.write_text(json.dumps(calls))\n"
            f"args = sys.argv[1:]\n"
            f"if 'print-access-token' in args:\n"
            f"    print('fixture-token')\n"
            f"else:\n"
            f"    key = next(x.split('=', 1)[1] for x in args if x.startswith('--secret='))\n"
            f"    values = {{'DB_HOST': cfg['host'], 'DB_USER': 'fixture-user', 'DB_PASSWORD': 'fixture-password'}}\n"
            f"    sys.stdout.write(values[key])\n"
        )
        gcloud.chmod(0o755)
        proxy = binary / "cloud-sql-proxy"
        proxy.write_text(
            f"#!{sys.executable}\n"
            f"import json, os, socket, sys, time\n"
            f"from pathlib import Path\n"
            f"cfg = json.loads(Path({str(cfg_file)!r}).read_text())\n"
            f"mode = cfg['mode']\n"
            f"port = int(next(x.split('=', 1)[1] for x in sys.argv[1:] if x.startswith('--port=')))\n"
            f"Path(cfg['proxy_record']).write_text(json.dumps({{\n"
            f"    'args': sys.argv[1:],\n"
            f"    'token': os.environ.get('CSQL_PROXY_TOKEN'),\n"
            f"    'bash_env': os.environ.get('BASH_ENV'),\n"
            f"    'pid': os.getpid(),\n"
            f"}}))\n"
            f"if mode == 'fail':\n"
            f"    print('sensitive fixture-password', file=sys.stderr, flush=True)\n"
            f"    sys.exit(1)\n"
            f"if mode == 'foreign_listener_no_ready':\n"
            f"    print('starting proxy without ready log', flush=True)\n"
            f"    time.sleep(0.3)\n"
            f"    print('address already in use', file=sys.stderr, flush=True)\n"
            f"    sys.exit(1)\n"
            f"if mode == 'slow_for_signal':\n"
            f"    print('initializing...', flush=True)\n"
            f"    time.sleep(30)\n"
            f"    sys.exit(0)\n"
            f"if mode == 'collide':\n"
            f"    attempts = Path(cfg['attempts_file'])\n"
            f"    n = int(attempts.read_text()) if attempts.exists() else 0\n"
            f"    attempts.write_text(str(n + 1))\n"
            f"    if n < 2:\n"
            f"        print('address already in use', file=sys.stderr, flush=True)\n"
            f"        sys.exit(1)\n"
            f"srv = socket.socket()\n"
            f"srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
            f"srv.bind(('127.0.0.1', port))\n"
            f"srv.listen(5)\n"
            f"print('The proxy has started successfully and is ready for new connections!', flush=True)\n"
            f"while True:\n"
            f"    try:\n"
            f"        conn, _ = srv.accept()\n"
            f"        conn.close()\n"
            f"    except OSError:\n"
            f"        time.sleep(0.05)\n"
        )
        proxy.chmod(0o755)
        return {**self.base, "PATH": str(binary) + ":" + self.base["PATH"]}

    def test_secret_check_validation_and_failure_redaction(self):
        env = self.setup_cloud()
        command = [sys.executable, str(RUNNER), "--source", "secret-manager", "--check"]
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertFalse((self.root / "proxy.json").exists())

        env_bad = self.setup_cloud(fixture_host="other-host.invalid")
        result = subprocess.run(command, env=env_bad, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("other-host.invalid", result.stderr)

    def test_proxy_token_child_environment_allowlist_and_cleanup(self):
        env = {
            **self.setup_cloud(),
            "PROD_SQL_USE_GCLOUD_TOKEN": "1",
            "OP_SERVICE_ACCOUNT_TOKEN": "hidden",
            "BASH_ENV": str(self.root / "evil.sh"),
            "PYTHONSTARTUP": str(self.root / "evil.py"),
        }
        code = (
            "import json, os; print(json.dumps({k: os.environ.get(k) for k in "
            "['DB_HOST', 'DB_PORT', 'DB_DOCKER_HOST', 'CSQL_PROXY_TOKEN', "
            "'OP_SERVICE_ACCOUNT_TOKEN', 'BASH_ENV', 'PYTHONSTARTUP']}))"
        )
        result = subprocess.run(
            [sys.executable, str(RUNNER), "--source", "secret-manager", "--", sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        child = json.loads(result.stdout)
        self.assertEqual(child["DB_HOST"], "127.0.0.1")
        self.assertTrue(child["DB_PORT"].isdigit())
        self.assertEqual(child["DB_DOCKER_HOST"], "host.docker.internal")
        self.assertIsNone(child["CSQL_PROXY_TOKEN"])
        self.assertIsNone(child["OP_SERVICE_ACCOUNT_TOKEN"])
        self.assertIsNone(child["BASH_ENV"])
        self.assertIsNone(child["PYTHONSTARTUP"])

        gcloud_calls = json.loads((self.root / "gcloud.json").read_text())
        self.assertTrue(all(call["bash_env"] is None for call in gcloud_calls))

        record = json.loads((self.root / "proxy.json").read_text())
        self.assertEqual(record["token"], "fixture-token")
        self.assertIsNone(record["bash_env"])
        self.assertNotIn("fixture-token", " ".join(record["args"]))
        with self.assertRaises(ProcessLookupError):
            os.kill(record["pid"], 0)

    def test_proxy_failure_redacted(self):
        env = self.setup_cloud(proxy_mode="fail")
        result = subprocess.run(
            [sys.executable, str(RUNNER), "--source", "secret-manager", "--", "true"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("fixture-password", result.stderr)

    def test_foreign_listener_without_proxy_ready_never_runs_child(self):
        marker = self.root / "child_ran"
        env = self.setup_cloud(proxy_mode="foreign_listener_no_ready")
        result = subprocess.run(
            [
                sys.executable,
                str(RUNNER),
                "--source",
                "secret-manager",
                "--",
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertFalse(marker.exists())

    def test_signal_during_proxy_wait_never_starts_child_and_cleans_up_proxy(self):
        marker = self.root / "child_ran"
        env = self.setup_cloud(proxy_mode="slow_for_signal")
        with subprocess.Popen(
            [
                sys.executable,
                str(RUNNER),
                "--source",
                "secret-manager",
                "--",
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not (self.root / "proxy.json").exists():
                time.sleep(0.05)
            self.assertTrue((self.root / "proxy.json").exists())
            record = json.loads((self.root / "proxy.json").read_text())
            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=5)
            rc = proc.returncode
        self.assertEqual(rc, 128 + signal.SIGTERM)
        self.assertFalse(marker.exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(record["pid"], 0)

    def test_proxy_port_collision_retries_and_child_exit(self):
        env = self.setup_cloud(proxy_mode="collide")
        result = subprocess.run(
            [sys.executable, str(RUNNER), "--source", "secret-manager", "--", sys.executable, "-c", "raise SystemExit(7)"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual((self.root / "attempts").read_text(), "3")
        record = json.loads((self.root / "proxy.json").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(record["pid"], 0)

    def test_remote_docker_host_rejected_by_runner(self):
        env = {**self.setup_cloud(), "DOCKER_HOST": "tcp://192.0.2.10:2375"}
        result = subprocess.run(
            [sys.executable, str(RUNNER), "--source", "secret-manager", "--", "true"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("192.0.2.10", result.stderr)

    def test_tty_confirm_read_does_not_stop_with_sigttin(self):
        env = self.setup_cloud()
        master_fd, slave_fd = pty.openpty()

        def attach_ctty() -> None:
            os.setsid()
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)

        proc = subprocess.Popen(
            [
                sys.executable,
                str(RUNNER),
                "--source",
                "secret-manager",
                "--",
                "/bin/sh",
                "-c",
                'printf "PROMPT\\n"; read confirm </dev/tty; [ "$confirm" = "$DB_NAME" ]',
            ],
            env=env,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            preexec_fn=attach_ctty,
        )
        os.close(slave_fd)
        try:
            os.set_blocking(master_fd, False)
            buf = b""
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and b"PROMPT" not in buf:
                try:
                    chunk = os.read(master_fd, 4096)
                    if chunk:
                        buf += chunk
                except BlockingIOError:
                    time.sleep(0.05)
                except OSError:
                    break
            self.assertIn(b"PROMPT", buf, f"Prompt not received: {buf!r}")
            os.write(master_fd, b"vrc_ta_hub\n")
            end_deadline = time.monotonic() + 5.0
            while time.monotonic() < end_deadline and proc.poll() is None:
                try:
                    chunk = os.read(master_fd, 4096)
                    if chunk:
                        buf += chunk
                except BlockingIOError:
                    time.sleep(0.05)
                except OSError:
                    break
            rc = proc.wait(timeout=2)
            self.assertEqual(rc, 0, f"Unexpected exit {rc}: {buf!r}")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            os.close(master_fd)

    def test_mysql_clients_and_docker_fallback(self):
        binary = self.root / "clients"
        binary.mkdir()
        script = ROOT / "scripts/prod_mysql_exec.sh"
        version_env_record = self.root / "version_env.txt"
        client = binary / "mysql"
        client.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = --version ]; then\n'
            f'  printf "%s:%s" "${{MYSQL_PWD:-UNSET}}" "${{DB_PASSWORD:-UNSET}}" > {str(version_env_record)!r}\n'
            '  echo "mysql  Ver 8.4.13 for macos on arm64 (Homebrew)"\n'
            "else\n"
            '  printf "%s\\n" "$MYSQL_PWD" "$@"\n'
            "fi\n"
        )
        client.chmod(0o755)
        env = {
            **self.base,
            "PROD_MYSQL_CLIENT_CANDIDATES": str(binary),
            "DB_HOST": "127.0.0.1",
            "DB_PORT": "1234",
            "DB_USER": "fixture",
            "DB_PASSWORD": "secret",
        }
        result = subprocess.run([str(script), "mysql", "db"], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(version_env_record.read_text(), "UNSET:UNSET")
        self.assertIn("secret\n--no-defaults\n--protocol=TCP\n-h\n127.0.0.1\n-P\n1234", result.stdout)

        # MariaDB と未認識バージョン文字列は両方スキップされ Docker へフォールバックする
        docker = binary / "docker"
        docker.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "print(json.dumps([sys.argv[1:], os.environ.get('MYSQL_PWD'), os.environ.get('DOCKER_CONTEXT'), os.environ.get('DOCKER_CONFIG')]))\n"
        )
        docker.chmod(0o755)
        for bad_version in ["mysql from 12.1.2-MariaDB", "custom-wrapper 1.0"]:
            client.write_text(f"#!/bin/sh\necho {bad_version!r}\n")
            for os_name, expected_host, expected_flag, forbidden_flag in [
                ("Linux", "127.0.0.1", "--network", "--add-host=host.docker.internal:host-gateway"),
                ("Darwin", "host.docker.internal", None, "--add-host=host.docker.internal:host-gateway"),
            ]:
                with self.subTest(bad_version=bad_version, os_name=os_name):
                    result = subprocess.run(
                        [str(script), "mysql", "db"],
                        env={
                            **env,
                            "PATH": str(binary) + ":" + self.base["PATH"],
                            "PROD_MYSQL_HOST_OS": os_name,
                            "DOCKER_CONTEXT": "remote-ctx",
                            "DOCKER_CONFIG": str(self.root / "docker-cfg"),
                        },
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    args, password, docker_context, docker_config = json.loads(result.stdout)
                    self.assertEqual(args[:2], ["--context", "default"])
                    self.assertIsNone(docker_context)
                    self.assertIsNone(docker_config)
                    if expected_flag is not None:
                        self.assertIn(expected_flag, args)
                    self.assertNotIn(forbidden_flag, args)
                    self.assertIn(expected_host, args)
                    self.assertIn("--no-defaults", args)
                    self.assertIn("--protocol=TCP", args)
                    self.assertEqual(password, "secret")
                    self.assertNotIn("secret", args)
                    self.assertEqual(args[args.index("-e") + 1], "MYSQL_PWD")

        # 未許可コマンド・未許可 Docker イメージ・リモート DOCKER_HOST は拒否
        self.assertEqual(subprocess.run([str(script), "invalid"], env=env, capture_output=True).returncode, 2)
        bad_img = subprocess.run(
            [str(script), "mysql", "db"],
            env={
                **env,
                "PROD_MYSQL_CLIENT_CANDIDATES": str(self.root / "empty"),
                "PROD_MYSQL_IMAGE": "evil/image:latest",
                "PATH": str(binary) + ":" + self.base["PATH"],
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad_img.returncode, 1)
        bad_host = subprocess.run(
            [str(script), "mysql", "db"],
            env={
                **env,
                "PROD_MYSQL_CLIENT_CANDIDATES": str(self.root / "empty"),
                "DOCKER_HOST": "tcp://192.0.2.10:2375",
                "PATH": str(binary) + ":" + self.base["PATH"],
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad_host.returncode, 1)

    def test_make_backup_secret_manager(self):
        env = self.setup_cloud()
        binary = self.root / "bin"
        client = binary / "mysqldump"
        client.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = --version ]; then\n'
            '  echo "mysqldump  Ver 8.4.13 for macos on arm64 (Homebrew)"\n'
            "else\n"
            '  echo "CREATE TABLE fixture (id int);"\n'
            "fi\n"
        )
        client.chmod(0o755)
        shutil.copy(ROOT / "Makefile", self.root / "Makefile")
        (self.root / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
        result = subprocess.run(
            ["make", "db-backup", "DATE=fixture"],
            cwd=self.root,
            env={**env, "PROD_MYSQL_CLIENT_CANDIDATES": str(binary)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        dump_file = self.root / "backups/vrc-ta-hub/production_fixture.sql.gz"
        self.assertEqual(dump_file.stat().st_mode & 0o777, 0o600)
        with gzip.open(dump_file, "rt") as source:
            self.assertIn("CREATE TABLE", source.read())
        self.assertNotIn("fixture-password", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
