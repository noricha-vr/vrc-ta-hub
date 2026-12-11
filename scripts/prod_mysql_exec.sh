#!/usr/bin/env bash
set -euo pipefail

command_name="${1:-}"
case "$command_name" in
  mysql|mysqldump) shift ;;
  *) echo 'ERROR: unsupported MySQL command' >&2; exit 2 ;;
esac

if [[ ${PROD_MYSQL_CLIENT_CANDIDATES+x} ]]; then
  candidates="$PROD_MYSQL_CLIENT_CANDIDATES"
else
  candidates="${MYSQL_CLIENT_BIN:-}:/opt/homebrew/opt/mysql-client@8.4/bin:/opt/homebrew/opt/mysql-client/bin:/usr/local/opt/mysql-client@8.4/bin:/usr/local/opt/mysql-client/bin:$PATH"
fi

# クライアント探索・バージョン確認時は DB_PASSWORD / MYSQL_PWD を含め資格情報を一切渡さない。
IFS=: read -r -a directories <<< "$candidates"
for dir in "${directories[@]}"; do
  [[ -n "$dir" && -x "$dir/$command_name" ]] || continue
  version=$(env -i PATH="$PATH" HOME="${HOME:-/tmp}" "$dir/$command_name" --version 2>/dev/null) || continue
  if [[ "$version" != *MariaDB* && "$version" =~ (^|[[:space:]])Ver[[:space:]]+(8|9)\.[0-9]+ ]]; then
    exec env MYSQL_PWD="$DB_PASSWORD" \
      "$dir/$command_name" --no-defaults --protocol=TCP \
      -h "$DB_HOST" -P "${DB_PORT:-3306}" -u "$DB_USER" "$@"
  fi
done

image="${PROD_MYSQL_IMAGE:-mysql:8.4}"
if [[ ! "$image" =~ ^mysql:(8\.[04](\.[0-9]+)?|9\.[0-9]+(\.[0-9]+)?)(@sha256:[0-9a-f]{64})?$ ]]; then
  echo 'ERROR: unsupported PROD_MYSQL_IMAGE' >&2
  exit 1
fi

# リモート Docker daemon への本番パスワード送信を防ぐため、DOCKER_HOST はローカル unix:// のみ許可する。
if [[ -n "${DOCKER_HOST:-}" && "$DOCKER_HOST" != unix://* ]]; then
  echo 'ERROR: DOCKER_HOST must be a local unix:// socket' >&2
  exit 1
fi

host="$DB_HOST"
host_os="${PROD_MYSQL_HOST_OS:-$(uname -s)}"
docker_args=(--context default run --rm -i)
if [[ "$host_os" == Linux ]]; then
  docker_args+=(--network host)
elif [[ "$host_os" == Darwin ]]; then
  # macOS (Docker Desktop / OrbStack) では標準の host.docker.internal 解決を維持する。
  if [[ "$host" == 127.0.0.1 || "$host" == localhost ]]; then
    host="${DB_DOCKER_HOST:-host.docker.internal}"
  fi
else
  docker_args+=(--add-host=host.docker.internal:host-gateway)
  if [[ "$host" == 127.0.0.1 || "$host" == localhost ]]; then
    host="${DB_DOCKER_HOST:-host.docker.internal}"
  fi
fi

# 値なしの `-e MYSQL_PWD` で環境から引き継ぎ、docker CLI の argv にパスワードを載せない。
# DOCKER_CONTEXT / DOCKER_CONFIG は除去し、ローカル default コンテキストへ固定する。
exec env -u DOCKER_CONTEXT -u DOCKER_CONFIG MYSQL_PWD="$DB_PASSWORD" \
  docker "${docker_args[@]}" -e MYSQL_PWD "$image" \
  "$command_name" --no-defaults --protocol=TCP \
  -h "$host" -P "${DB_PORT:-3306}" -u "$DB_USER" "$@"
