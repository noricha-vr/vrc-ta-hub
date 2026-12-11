#!/usr/bin/env python3
"""本番DBの接続情報を読み、必要な変数を子プロセスへ渡す。"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DB_KEYS = ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD")
ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
CLOUDSQL_HOST_RE = re.compile(r"/cloudsql/[a-z][a-z0-9-]{4,29}:[a-z0-9-]+:[a-zA-Z0-9_-]+")
DB_NAME_RE = re.compile(r"[A-Za-z0-9_]+")

GCLOUD_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "TMPDIR",
    "USER",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "CLOUDSDK_CONFIG",
    "CLOUDSDK_ACTIVE_CONFIG_NAME",
    "CLOUDSDK_PYTHON",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
)
PROXY_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "TMPDIR",
    "USER",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
)
CHILD_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "TMPDIR",
    "USER",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "PROD_MYSQL_CLIENT_CANDIDATES",
    "PROD_MYSQL_IMAGE",
    "PROD_MYSQL_HOST_OS",
    "MYSQL_CLIENT_BIN",
    "COMPOSE_PROJECT_NAME",
    "DUMPS_DIR",
)


class ConfigurationError(ValueError):
    """秘密値を含まない設定エラー。"""


class _SignalInterrupt(BaseException):
    """OSError / Exception に捕捉されないシグナル中断例外。"""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


def _filtered_env(allowlist: tuple[str, ...]) -> dict[str, str]:
    return {key: os.environ[key] for key in allowlist if key in os.environ}


def read_db_env(path: Path) -> dict[str, str]:
    """単一行の値を読む。単引用符はliteral、二重引用符はCompose互換。"""
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise ConfigurationError("環境ファイルをUTF-8で読み込めません") from None
    values: dict[str, str] = {}
    for line in text.split("\n"):
        match = ASSIGNMENT.fullmatch(line)
        if not match or match[1] not in DB_KEYS:
            continue
        key, raw = match[1], match[2].strip()
        if key in values:
            raise ConfigurationError(f"{key} が重複しています")
        if raw.startswith("'"):
            quoted = re.fullmatch(r"'([^']*)'(?:\s+#.*)?", raw)
            if quoted is None:
                raise ConfigurationError(f"{key} の単引用符が不正です")
            value = quoted[1]
        elif raw.startswith('"'):
            quoted = re.fullmatch(r'(\"(?:[^\"\\]|\\.)*\")(?:\s+#.*)?', raw)
            if quoted is None:
                raise ConfigurationError(f"{key} の二重引用符が不正です")
            try:
                value = json.loads(quoted[1])
            except (ValueError, TypeError):
                raise ConfigurationError(f"{key} の二重引用符が不正です") from None
            value = value.replace("$$", "$")
        else:
            value = re.split(r"\s+#", raw, maxsplit=1)[0].rstrip()
            if any(c in value for c in ("'", '"', "\\")):
                raise ConfigurationError(f"{key} は引用符で囲んでください")
        if not value or any(c in value for c in ("\0", "\r", "\n")):
            raise ConfigurationError(f"{key} が空か制御文字を含みます")
        if "op://" in value:
            raise ConfigurationError(f"{key} のop参照を環境ファイル内の実値へ復元してください")
        values[key] = value
    missing = [key for key in DB_KEYS if key not in values]
    if missing:
        raise ConfigurationError("必須変数がありません: " + ", ".join(missing))
    return values


def checked_value(key: str, value: str) -> str:
    if not value or any(c in value for c in ("\0", "\r", "\n")) or "op://" in value:
        raise ConfigurationError(f"{key} が空か不正です")
    return value


def gcloud(args: list[str], configuration: str | None) -> str:
    command = ["gcloud"]
    if configuration:
        command.append(f"--configuration={configuration}")
    try:
        result = subprocess.run(
            command + args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_filtered_env(GCLOUD_ENV_ALLOWLIST),
            check=True,
        )
        return result.stdout.decode("utf-8")
    except (OSError, subprocess.CalledProcessError, UnicodeDecodeError):
        raise ConfigurationError("gcloud の実行に失敗しました") from None


def stop_process(proc: subprocess.Popen[bytes], *, process_group: bool = False) -> None:
    if proc.poll() is None:
        try:
            if process_group:
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            if process_group:
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        proc.wait()


def _pick_ephemeral_port(used_ports: set[int]) -> int:
    try:
        for _ in range(10):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = int(sock.getsockname()[1])
            if port not in used_ports:
                used_ports.add(port)
                return port
    except OSError:
        raise ConfigurationError("Proxy 用ポートを確保できません") from None
    raise ConfigurationError("別の Proxy 用ポートを確保できません")


def run_proxy(args: argparse.Namespace, values: dict[str, str], command: list[str]) -> int:
    proxy_env = _filtered_env(PROXY_ENV_ALLOWLIST)
    if (
        args.sql_gcloud_configuration
        or os.environ.get("CLOUDSDK_CONFIG")
        or os.environ.get("PROD_SQL_USE_GCLOUD_TOKEN") == "1"
    ):
        token = gcloud(["auth", "print-access-token"], args.sql_gcloud_configuration).rstrip("\n")
        # 環境変数は同一 OS ユーザーから ps eww で参照できる（argv 露出より狭い範囲に限定）。
        proxy_env["CSQL_PROXY_TOKEN"] = checked_value("access token", token)

    child_env = _filtered_env(CHILD_ENV_ALLOWLIST)
    docker_host = os.environ.get("DOCKER_HOST")
    if docker_host:
        if not docker_host.startswith("unix://"):
            raise ConfigurationError("DOCKER_HOST はローカル unix:// ソケットのみ許可されます")
        child_env["DOCKER_HOST"] = docker_host
    proxy: subprocess.Popen[bytes] | None = None
    child: subprocess.Popen[bytes] | None = None
    old_handlers: dict[int, object] = {}

    def interrupted(signum: int, _frame: object) -> None:
        raise _SignalInterrupt(signum)

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handlers[sig] = signal.signal(sig, interrupted)
        with tempfile.TemporaryFile(mode="w+b") as log:
            used_ports: set[int] = set()
            for attempt in range(3):
                port = _pick_ephemeral_port(used_ports)
                log.seek(0)
                log.truncate()
                try:
                    proxy = subprocess.Popen(
                        [
                            "cloud-sql-proxy",
                            values["DB_HOST"][len("/cloudsql/") :],
                            "--address=127.0.0.1",
                            f"--port={port}",
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=log,
                        env=proxy_env,
                        start_new_session=True,
                    )
                except OSError:
                    raise ConfigurationError("Cloud SQL Proxy を起動できません") from None

                deadline = time.monotonic() + 15.0
                ready = False
                while time.monotonic() < deadline:
                    if proxy.poll() is not None:
                        break
                    log.seek(0)
                    log_bytes = log.read().lower()
                    if b"address already in use" in log_bytes:
                        break
                    # Proxy 自身の準備完了ログと 127.0.0.1:<port> 疎通の両方を確認し、別リスナー誤接続を防ぐ。
                    if b"ready for new connections" in log_bytes:
                        try:
                            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                                pass
                            if proxy.poll() is None:
                                ready = True
                                break
                        except OSError:
                            pass
                    time.sleep(0.1)

                if ready:
                    run_env = {
                        **child_env,
                        **values,
                        "DB_HOST": "127.0.0.1",
                        "DB_PORT": str(port),
                        "DB_DOCKER_HOST": "host.docker.internal",
                    }
                    try:
                        # 制御端末のフォアグラウンドを維持し、db-push の read </dev/tty が SIGTTIN で止まらないようにする。
                        child = subprocess.Popen(command, env=run_env)
                    except OSError:
                        raise ConfigurationError("DB操作コマンドを起動できません") from None
                    rc = child.wait()
                    child = None
                    return rc if rc >= 0 else 128 - rc

                log.seek(0)
                # ログの生内容は出さず、競合の有無だけを判定して秘密値の流出を防ぐ。
                collision = b"address already in use" in log.read().lower()
                stop_process(proxy)
                proxy = None
                if collision and attempt < 2:
                    continue
                raise ConfigurationError(
                    "Cloud SQL Proxy の起動に失敗しました" + ("（ポート競合）" if collision else "")
                )
    except _SignalInterrupt as exc:
        if child is not None:
            stop_process(child)
            child = None
        return 128 + exc.signum
    finally:
        if child is not None:
            stop_process(child)
        if proxy is not None:
            stop_process(proxy)
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
    return 1


def main(argv: list[str]) -> int:
    if len(argv) > 1 and not argv[1].startswith("--"):
        if len(argv) < 3 or (argv[2:] != ["--check"] and (argv[2] != "--" or len(argv) < 4)):
            print("Usage: production_db_env.py ENV_FILE --check | -- COMMAND [ARGS...]", file=sys.stderr)
            return 2
        try:
            values = read_db_env(Path(argv[1]))
            if argv[2:] == ["--check"]:
                return 0
            environment = os.environ.copy()
            environment.pop("OP_SERVICE_ACCOUNT_TOKEN", None)
            environment.update(values)
            os.execvpe(argv[3], argv[3:], environment)
        except ConfigurationError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
        except OSError:
            print("ERROR: DB操作コマンドを起動できません", file=sys.stderr)
        return 1

    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True, choices=("dotenv", "secret-manager"))
    parser.add_argument("--env-file")
    parser.add_argument("--project", default="vrc-ta-hub")
    parser.add_argument("--db-name", default=os.environ.get("PROD_DB_NAME", "vrc_ta_hub"))
    parser.add_argument("--gcloud-configuration")
    parser.add_argument("--sql-gcloud-configuration")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv[1:])
    if args.command and args.command[0] == "--":
        args.command.pop(0)
    if args.check == bool(args.command):
        parser.error("--check または -- COMMAND を指定してください")
    if args.source == "dotenv":
        if not args.env_file:
            parser.error("dotenv には --env-file が必要です")
        return main([argv[0], args.env_file] + (["--check"] if args.check else ["--", *args.command]))

    try:
        if not DB_NAME_RE.fullmatch(args.db_name):
            raise ConfigurationError("DB_NAME が不正です")
        values = {
            key: checked_value(
                key,
                gcloud(
                    [
                        "secrets",
                        "versions",
                        "access",
                        "latest",
                        f"--secret={key}",
                        f"--project={args.project}",
                    ],
                    args.gcloud_configuration,
                ),
            )
            for key in ("DB_HOST", "DB_USER", "DB_PASSWORD")
        }
        values["DB_NAME"] = args.db_name
        if not CLOUDSQL_HOST_RE.fullmatch(values["DB_HOST"]):
            raise ConfigurationError("DB_HOST は Cloud SQL 接続名である必要があります")
        if shutil.which("cloud-sql-proxy") is None:
            raise ConfigurationError("cloud-sql-proxy が見つかりません")
        return 0 if args.check else run_proxy(args, values, args.command)
    except ConfigurationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
