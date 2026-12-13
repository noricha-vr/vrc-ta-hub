#!/bin/sh
set -eu

REPO_ROOT=$(CDPATH='' cd -- "$(dirname "$0")/../.." && pwd)
TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT HUP INT TERM
mkdir -p "$TMP_DIR/project/app/scripts" "$TMP_DIR/bin"
cp "$REPO_ROOT/app/scripts/sync_events.sh" "$TMP_DIR/project/app/scripts/sync_events.sh"
cat > "$TMP_DIR/bin/docker" <<'STUB'
#!/bin/sh
set -eu
[ "$SINGLE" = 'single # value' ]
[ "$DOUBLE" = 'double # value' ]
[ "$URL" = 'https://example.com/a#frag' ]
[ "$COMMENT" = 'value' ]
[ "$TAB_COMMENT" = 'tabbed' ]
[ "$EMPTY" = '' ]
[ "$CRLF" = 'crlf' ]
[ "$NO_NEWLINE" = 'last' ]
[ "$DOLLAR" = '$(touch marker-dollar)' ]
[ "$BACKTICK" = '`touch marker-backtick`' ]
[ "$VARIABLE" = '$HOME' ]
printf '%s\n' "$*" >> "$CALLS_FILE"
STUB
chmod +x "$TMP_DIR/bin/docker"
export PATH="$TMP_DIR/bin:$PATH" CALLS_FILE="$TMP_DIR/calls"
{
  printf '%s\n' "SINGLE = 'single # value' # comment 'quoted'" 'DOUBLE="double # value" # comment "quoted"'
  printf '%s\n' 'URL=https://example.com/a#frag' 'COMMENT=  value  # comment  ' 'EMPTY='
  printf 'TAB_COMMENT=tabbed\t# comment\nCRLF=crlf\r\n'
  # shellcheck disable=SC2016
  printf '%s\n' 'DOLLAR=$(touch marker-dollar)' 'BACKTICK=`touch marker-backtick`' 'VARIABLE=$HOME'
  printf 'NO_NEWLINE=last'
} > "$TMP_DIR/project/.env.local"
sh "$TMP_DIR/project/app/scripts/sync_events.sh"
[ "$(wc -l < "$CALLS_FILE" | tr -d ' ')" = 2 ]
grep -Fx 'compose exec -T vrc-ta-hub python manage.py generate_recurring_events' "$CALLS_FILE" >/dev/null
grep -Fx 'compose exec -T vrc-ta-hub python manage.py sync_calendar' "$CALLS_FILE" >/dev/null
[ ! -e "$TMP_DIR/project/marker-dollar" ]
[ ! -e "$TMP_DIR/project/marker-backtick" ]
printf 'PASS: sync_events.sh\n'
