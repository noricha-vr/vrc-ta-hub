.PHONY: up down build restart logs shell test migrate makemigrations superuser tunnel collectstatic sync db-backup db-backup-local db-pull db-restore-production-local db-verify-local db-push

# Docker
up:
	docker compose up -d

down:
	docker compose down

build:
	docker compose up -d --build

restart:
	docker compose down && docker compose up -d

logs:
	docker compose logs -f

shell:
	docker compose exec vrc-ta-hub bash

# Django
test:
	docker compose exec vrc-ta-hub python manage.py test

migrate:
	docker compose exec vrc-ta-hub python manage.py migrate

makemigrations:
	docker exec -it vrc-ta-hub bash -c "python manage.py makemigrations && python manage.py migrate"

superuser:
	docker compose exec vrc-ta-hub python manage.py createsuperuser

collectstatic:
	docker compose exec -e DEBUG=False vrc-ta-hub python manage.py collectstatic --noinput

# カレンダー同期
sync:
	docker compose exec vrc-ta-hub python manage.py generate_recurring_events

# Cloudflare Tunnel
tunnel:
	cloudflared tunnel run vrc-ta-hub-local

# ─── DB Sync ───────────────────────────────────────
SHELL := /bin/bash
.SHELLFLAGS := -o pipefail -c

DATE      := $(shell date +%Y%m%d_%H%M%S)
DUMPS_DIR ?= $(HOME)/backups/vrc-ta-hub

DB_SECRET_SUFFIX := PASSWORD
LOCAL_DB_NAME     = $(shell docker compose exec -T vrc-ta-hub printenv DB_NAME 2>/dev/null || grep '^DB_NAME=' .env.local | cut -d= -f2-)
LOCAL_DB_USER     = $(shell docker compose exec -T vrc-ta-hub printenv DB_USER 2>/dev/null || grep '^DB_USER=' .env.local | cut -d= -f2-)
LOCAL_DB_AUTH     = $(shell docker compose exec -T vrc-ta-hub printenv DB_$(DB_SECRET_SUFFIX) 2>/dev/null || grep '^DB_$(DB_SECRET_SUFFIX)=' .env.local | cut -d= -f2-)

COMPOSE_APP_SERVICE      ?= vrc-ta-hub
COMPOSE_DB_SERVICE       ?= db
DB_PULL_VERIFY_TABLE     ?= vket_collaboration
DB_PULL_VERIFY_MIN_ROWS  ?= 1

PROD_ENV_FILE ?= .env.production.local

# 本番 dump は Cloud SQL (MySQL 8) 向け。SSL を無効化しない。
# --set-gtid-purged=OFF は GTID を持たない Compose DB へ流し込むために必須。
PROD_DUMP_OPTS := --single-transaction --routines --triggers --no-tablespaces --set-gtid-purged=OFF
PROD_DB_SOURCE ?= secret-manager
PROD_GCP_PROJECT ?= vrc-ta-hub
PROD_DB_NAME ?= vrc_ta_hub
PROD_GCLOUD_CONFIGURATION ?=
PROD_SQL_GCLOUD_CONFIGURATION ?=

ifeq ($(PROD_DB_SOURCE),secret-manager)
PROD_DB_ENV = python3 scripts/production_db_env.py --source secret-manager --project "$(PROD_GCP_PROJECT)" --db-name "$(PROD_DB_NAME)" $(if $(PROD_GCLOUD_CONFIGURATION),--gcloud-configuration "$(PROD_GCLOUD_CONFIGURATION)") $(if $(PROD_SQL_GCLOUD_CONFIGURATION),--sql-gcloud-configuration "$(PROD_SQL_GCLOUD_CONFIGURATION)")
else ifeq ($(PROD_DB_SOURCE),dotenv)
PROD_DB_ENV = python3 scripts/production_db_env.py "$(PROD_ENV_FILE)"
else
$(error Unsupported PROD_DB_SOURCE)
endif
PROD_DB_RUN = $(PROD_DB_ENV) --
PROD_MYSQL_EXEC = scripts/prod_mysql_exec.sh

define require_prod_env
	@$(PROD_DB_ENV) --check
endef

# DROP/CREATE DATABASE に埋め込む前に識別子を検証する（scripts/db_pull_restore.sh と同基準）。
# バッククォート囲みだけでは、値に ` が混ざると SQL 文が壊れる。
define assert_prod_db_name_is_identifier
	case "$$DB_NAME" in *[!A-Za-z0-9_]*) \
		echo "ERROR: DB_NAME must contain only letters, numbers, and underscores." >&2; exit 1;; esac
endef

# `mysqldump | gzip` は dump が失敗しても gzip が成功するため、空でも正常な gz が残る。
# パイプの終了状態には頼らず、生成物にテーブル定義が入っていることで成否を判定する。
define assert_dump_is_usable
	@gunzip -t "$(1)" 2>/dev/null || \
		{ echo "ERROR: $(1) is corrupt or missing." >&2; rm -f "$(1)"; exit 1; }
	@gunzip -c "$(1)" | grep -q "CREATE TABLE" || \
		{ echo "ERROR: $(1) has no table definitions (dump likely failed)." >&2; rm -f "$(1)"; exit 1; }
endef

db-backup: ## 本番DBバックアップ → $(DUMPS_DIR)
	$(require_prod_env)
	@install -d -m 700 "$(HOME)/backups" "$(DUMPS_DIR)"
	@(umask 077; $(PROD_DB_RUN) sh -c '\
		echo "Backing up production DB ($$DB_NAME)..." >&2; \
		$(PROD_MYSQL_EXEC) mysqldump $(PROD_DUMP_OPTS) "$$DB_NAME"' \
		| gzip > "$(DUMPS_DIR)/production_$(DATE).sql.gz")
	$(call assert_dump_is_usable,$(DUMPS_DIR)/production_$(DATE).sql.gz)
	@echo "Done: $(DUMPS_DIR)/production_$(DATE).sql.gz"

db-backup-local: ## ローカルDBバックアップ → $(DUMPS_DIR)
	@install -d -m 700 "$(HOME)/backups" "$(DUMPS_DIR)"
	@echo "Backing up Docker Compose local DB ($(LOCAL_DB_NAME))..."
	@(umask 077; docker compose exec -T -e MYSQL_PWD="$(LOCAL_DB_AUTH)" db mysqldump -u "$(LOCAL_DB_USER)" --single-transaction --routines --triggers --no-tablespaces "$(LOCAL_DB_NAME)" \
		| gzip > "$(DUMPS_DIR)/local_$(DATE).sql.gz")
	@echo "Done: $(DUMPS_DIR)/local_$(DATE).sql.gz"

db-pull: ## 本番DB → ローカルDB
	$(require_prod_env)
	@install -d -m 700 "$(HOME)/backups" "$(DUMPS_DIR)"
	@(umask 077; $(PROD_DB_RUN) sh -c '\
		echo "Dumping production DB ($$DB_NAME)..." >&2; \
		$(PROD_MYSQL_EXEC) mysqldump $(PROD_DUMP_OPTS) "$$DB_NAME"' \
		| gzip > "$(DUMPS_DIR)/production.sql.gz")
	$(call assert_dump_is_usable,$(DUMPS_DIR)/production.sql.gz)
	@echo "Restoring to Docker Compose DB service ($(COMPOSE_DB_SERVICE))..."
	@APP_SERVICE="$(COMPOSE_APP_SERVICE)" \
		DB_SERVICE="$(COMPOSE_DB_SERVICE)" \
		DB_PULL_VERIFY_TABLE="$(DB_PULL_VERIFY_TABLE)" \
		DB_PULL_VERIFY_MIN_ROWS="$(DB_PULL_VERIFY_MIN_ROWS)" \
		scripts/db_pull_restore.sh "$(DUMPS_DIR)/production.sql.gz"
	@echo "Done: production → Docker Compose DB"

db-restore-production-local: db-backup-local db-pull ## ローカルDBを退避してから本番DBをローカルDBへ完全復元

db-verify-local: ## アプリコンテナ経由でローカルDB復元結果を検証
	@docker compose exec -T vrc-ta-hub python manage.py shell -c "from community.models import Community; from event.models import Event; from vket.models import VketCollaboration; print('local DB verify:', {'communities': Community.objects.count(), 'events': Event.objects.count(), 'vket_collaborations': VketCollaboration.objects.count()}); assert Community.objects.exists(); assert Event.objects.exists();"

db-push: ## ローカルDB → 本番DB（確認プロンプト + 自動backup）
	$(require_prod_env)
	@echo "WARNING: This will OVERWRITE the production database with local data."
	@install -d -m 700 "$(HOME)/backups" "$(DUMPS_DIR)"
	@echo "Dumping Docker Compose local DB ($(LOCAL_DB_NAME))..."
	@(umask 077; docker compose exec -T -e MYSQL_PWD="$(LOCAL_DB_AUTH)" db mysqldump -u "$(LOCAL_DB_USER)" --single-transaction --routines --triggers --no-tablespaces "$(LOCAL_DB_NAME)" \
		| gzip > "$(DUMPS_DIR)/local.sql.gz")
	$(call assert_dump_is_usable,$(DUMPS_DIR)/local.sql.gz)
	@$(PROD_DB_RUN) bash -e -o pipefail -c '\
		umask 077; \
		$(assert_prod_db_name_is_identifier); \
		printf "Type the production DB name (%s) to continue: " "$$DB_NAME"; \
		read confirm </dev/tty; \
		[ "$$confirm" = "$$DB_NAME" ] || { echo "Aborted."; exit 1; }; \
		echo "Auto-backup: production DB..."; \
		BACKUP="$(DUMPS_DIR)/production_before_push_$(DATE).sql.gz"; \
		$(PROD_MYSQL_EXEC) mysqldump $(PROD_DUMP_OPTS) "$$DB_NAME" \
			| gzip > "$$BACKUP"; \
		gunzip -t "$$BACKUP" || { echo "ERROR: backup is corrupt. Aborting before DROP." >&2; exit 1; }; \
		gunzip -c "$$BACKUP" | grep -q "CREATE TABLE" || \
			{ echo "ERROR: backup has no table definitions. Aborting before DROP." >&2; exit 1; }; \
		echo "Saved: $$BACKUP"; \
		echo "Restoring to production DB ($$DB_NAME)..."; \
		$(PROD_MYSQL_EXEC) mysql \
			-e "DROP DATABASE IF EXISTS \`$$DB_NAME\`; CREATE DATABASE \`$$DB_NAME\`;"; \
		gunzip -c "$(DUMPS_DIR)/local.sql.gz" \
			| $(PROD_MYSQL_EXEC) mysql "$$DB_NAME"'
	@echo "Done: $(LOCAL_DB_NAME) → production"
