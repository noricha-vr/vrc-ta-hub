# マイグレーション Rollback 手順

Django migration を本番・staging・開発環境で巻き戻すための手順をまとめる。障害発生時に**事前手順を読み返さずに最短で対応**できるよう、コマンド・実例・落とし穴を一通り集約してある。

## なぜ Rollback 手順が必要か

- 本番反映直後にバグや性能劣化が発覚した場合、**先にスキーマを戻す**ことで影響範囲を最小化できる
- migration の中には rollback できないもの（DROP TABLE / `noop` reverse）があり、**事前に判別**しておかないと「戻せると思っていたが戻せない」という最悪パターンに陥る
- Cloud SQL（本番）/ MySQL（ローカル）の双方で同じ判断基準を共有しておくと、障害対応時の意思決定が速くなる

## 基本コマンド

### 1. 現在の適用状態を確認する

```bash
docker compose exec vrc-ta-hub python manage.py showmigrations <app>
```

`[X]` が付いているものが適用済み。直前に流したものが何かを必ず確認してから rollback に進む。

```bash
# 全アプリを一気に確認
docker compose exec vrc-ta-hub python manage.py showmigrations
```

### 2. これから実行される SQL を確認する

```bash
docker compose exec vrc-ta-hub python manage.py migrate <app> <revision_name> --plan
```

`--plan` を付けると、実際の DB 変更はせず「これから何が走るか」だけを表示できる。本番でいきなり `migrate` を叩く前に必ず通す。

```bash
# 特定の revision に向かう SQL を確認
docker compose exec vrc-ta-hub python manage.py sqlmigrate <app> <revision_name>
```

### 3. 特定リビジョンへ rollback する

```bash
docker compose exec vrc-ta-hub python manage.py migrate <app> <target_revision>
```

`<target_revision>` には**戻したい先のリビジョン名**を指定する。`0021` を取り消して `0020` の状態に戻したいなら `migrate community 0020`。

```bash
# アプリ全体を初期状態に戻す（開発環境のリセット用、本番では絶対に使わない）
docker compose exec vrc-ta-hub python manage.py migrate <app> zero
```

## 実例 1: 直近 migration を 1 つ戻す

`community/migrations/0021_xxx.py` を適用した直後に問題が見つかったケース。

```bash
# 1) 現状確認（0021 が [X] になっているはず）
docker compose exec vrc-ta-hub python manage.py showmigrations community

# 2) 0020 まで戻す SQL を確認
docker compose exec vrc-ta-hub python manage.py migrate community 0020 --plan

# 3) 実行
docker compose exec vrc-ta-hub python manage.py migrate community 0020

# 4) 再度確認（0021 の [X] が外れる）
docker compose exec vrc-ta-hub python manage.py showmigrations community
```

`AlterField` 系（`app/community/migrations/0020_alter_community_notification_webhook_url.py` のようにバリデータを変えるだけのもの）は副作用が小さく、rollback も安全に通る。

## 実例 2: data migration を含む場合の注意

`RunPython` を含む migration は、`reverse_code` に何を渡したかで挙動が変わる。

```python
# 例: app/user_account/migrations/0009_hash_apikeys.py 相当
operations = [
    migrations.RunPython(hash_existing_api_keys, migrations.RunPython.noop),
]
```

- `migrations.RunPython.noop` が `reverse_code` に渡されているケースは「**スキーマ上は戻せるが、データは戻らない**」。上記の例では、ハッシュ化された API キーは平文には**戻らない**ため、rollback してもユーザーは再発行が必要
- データを安全に戻したい場合は、新しい migration 側で `reverse_code` に**実際の戻し処理**を書いておく必要がある（DB バックアップから復元する運用と組み合わせる）

判断の流れ:

1. 対象 migration の `reverse_code` を読む
2. `noop` なら「rollback してもデータは元に戻らない」前提でユーザー影響を確認
3. 影響が大きいなら、rollback せず**新しい forward migration で修正**する方を選ぶ

## 実例 3: 本番 (Cloud Run) での rollback

vrc-ta-hub の本番は Cloud Run + Cloud SQL。rollback の選択肢は 2 通り。

### 方式 A（推奨）: Cloud Run Job（`scripts/run_manage_command.sh`）で実行

本番と同じイメージ・Secret Manager の環境変数・migration 用 DB ユーザーで実行できるため、通常はこちらを使う。

```bash
# 1) 計画を確認（読み取り専用）
bash scripts/run_manage_command.sh migrate community 0020 --plan

# 2) 計画を確認してから本番へ適用（不可逆操作は事前に承認を取る）
bash scripts/run_manage_command.sh migrate community 0020
```

- `scripts/run_manage_command.sh` は `vrc-ta-hub-migrate` Job の引数を一時差し替えし、実行後に元の引数へ自動で戻す
- 必ず `--plan` を 1 回挟む。本番でいきなり実行しない

### 方式 B: Cloud SQL Proxy 経由でローカルの Docker コンテナから実行

Cloud Run Job を使わず手元から確認・実行したい場合は、`cloud-sql-proxy` で Cloud SQL へ接続し、アプリコンテナ自身の環境変数（API キー等のアプリ設定）を維持したまま DB 接続先だけを上書きする。

```bash
# 1) 別ターミナルで Cloud SQL Proxy を起動（127.0.0.1 のポート 3306 で待ち受け）
cloud-sql-proxy <PROJECT>:asia-northeast1:<INSTANCE> --address=127.0.0.1 --port=3306

# 2) migration 権限のある DB 資格情報を環境変数で渡して --plan を確認
docker compose exec -T \
  -e DB_HOST=host.docker.internal \
  -e DB_NAME=vrc_ta_hub \
  -e DB_USER \
  -e DB_PASSWORD \
  vrc-ta-hub python manage.py migrate community 0020 --plan
```

- Secret Manager のアプリ用ユーザーには DDL 権限がない場合があるため、rollback 実行時は migration 用ユーザーの資格情報を使う
- DB パスワードは `-e DB_PASSWORD=<値>` のように引数へ直書きせず、値なしの `-e DB_PASSWORD` で親環境から引き継ぐ
- ローカルからの本番バックアップ取得は `make db-backup`（Secret Manager + `cloud-sql-proxy` 既定）を使う

### user_account 0015 の適用前監査

`user_account.0015_backfill_verified_email_addresses` は既存ユーザーを確認済みにする前に、
空メール・別ユーザー所有の `EmailAddress`・同一ユーザーの重複行がないことを確認する。
新しいイメージで次の読み取り専用コマンドを実行し、`audit passed` を確認してから migration を適用する。
出力は件数のみで、メールアドレスやユーザー ID はログに残さない。

```bash
python manage.py audit_email_verification_backfill
python manage.py migrate user_account 0015 --plan
python manage.py migrate user_account 0015
```

監査または migration が停止した場合は、所有者を推測して修正せず、対象データの確認後に再実行する。

### user_account 0017 / 0018 の適用前監査と戻し方

`0017_emailownership` はメールアドレスの持ち主の表 `user_account_emailownership`（小文字にそろえたアドレスに unique）を作り、
MySQL ではこの列を `utf8mb4_bin`（完全一致）にする。DB の一意判定が、監査と 0018 の判定（小文字にした値の完全一致）と同じになる。
一方、登録やメール変更の事前判定（`is_email_in_use`）は `CustomUser` と `EmailAddress` も `__iexact`（DB の照合順序）で見るため、記録の完全一致とは一致しない。
アクセントだけ違うアドレスは、記録では別のアドレスになるが、事前判定では使用中と判定される（安全側）。
`0018_backfill_email_ownership` は主アドレスと、確認済みまたは primary の `EmailAddress` から記録を埋める。
本番での順番（監査 → 0017 / 0018 の適用 → トラフィック切替 → 切替後の監査）と切替の窓の注意は
[deployment.md](deployment.md#メールアドレスの持ち主の表user_account-0017--0018の先行適用) を正本とする。

```bash
# 適用前（読み取り専用。表が無いので addresses と conflicts だけを出す）
python manage.py audit_email_ownership
python manage.py migrate user_account 0018 --plan
python manage.py migrate user_account 0018
# 適用後・切替後（conflicts / missing / stale がすべて 0 なら audit passed）
python manage.py audit_email_ownership
```

0018 が止まった時（0018 は 1 つのトランザクションで巻き戻る。0017 は適用済みで、表は 0018 の前のまま残る）:

- `Email ownership conflict during email ownership migration: addresses=N` で止まる。同じアドレスを 2 人以上が持っている。
  持ち主を推測して直さず、対象のアカウントを確かめて解消してから 0018 を再実行する
- `Database constraint failed during email ownership migration` で止まる。照合順序の違いではなく、表に 0018 の前から記録がある
  （0017 の後に canary の URL などで新revisionが動いた）か、埋め込みの途中でアカウントが消えた。元の DB のエラーはアドレスを含むので出さない。
  新revisionにトラフィックが流れていないことを確かめ、`migrate user_account 0016` で表ごと消してから 0017 / 0018 を当て直す

戻し方:

1. 先にトラフィックを旧revisionへ戻す。旧コードは新しい表を読まないので、表が残っていても動く
2. 表も消す時は `migrate user_account 0016`。0018 の reverse は記録を全部消し、0017 の reverse は表を消す。
   元のアカウントデータは変わらない
3. もう一度新revisionへ切り替える時は、旧revisionが動いていた間の変更で記録がずれている
   - 2 で表を消した時は、切り替える前に 0017 / 0018 を当て直し、監査が `conflicts=0 missing=0 stale=0` で通ることを確かめる（必須）。
     通るまで切り替えない
   - 表を残した時は、切り替える前に `--repair` を流してから監査を通す（書き込みあり。`conflicts` は直さない）
   - どちらも、切替の窓の注意と切替後の監査は初回と同じ

## 危険な migration の見分け方

PR レビュー時点で**「rollback コストが高い」**と判断するためのチェックリスト。

| 種類 | 何が危険か | 検知方法 |
|------|-----------|---------|
| NOT NULL カラム追加（デフォルト値なし） | rollback で `ALTER TABLE` が走るが、forward 適用時に既存行のデフォルト値を埋める必要があり、適用そのものが失敗しやすい | `AddField(..., null=False)` で `default` が無いか確認 |
| カラム rename / drop | rollback でデータ復元不可。アプリ側コードと migration のタイミングがズレるとダウンタイム発生 | `RenameField` / `RemoveField` |
| 大量データ更新（RunPython で全行更新） | rollback 時に再度全行スキャン。本番では数十分単位で DB ロックがかかる | `RunPython` + `.objects.all()` パターン |
| インデックス作成・削除 | MySQL では `ALGORITHM=COPY` でテーブルロックがかかるケースがある | `AddIndex` / `RemoveIndex` |
| 外部キー追加 | 既存データに参照整合性違反があると失敗。rollback も同様 | `AddField` with `ForeignKey` |

該当する migration は、**dev / staging で必ず dry-run** してから本番に出す。

## Rollback 不可能なケース

以下のパターンは「rollback コマンドは通るが、実質的に戻らない」または「そもそも実行不能」になる。

### 1. data migration で reverse_code が `noop`

`migrations.RunPython.noop` を `reverse_code` に渡している migration は、**戻すコマンドは成功するがデータは戻らない**。
具体例: 平文→ハッシュ化のような不可逆変換、ID の振り直し、論理削除フラグの一括更新。

### 2. DROP TABLE / DROP COLUMN を含む migration

`DeleteModel` / `RemoveField` を含む migration は、rollback でテーブル・カラムが再作成されるが、**中身のデータは戻らない**。
DB バックアップから別途復元する必要がある。

### 3. 複数アプリにまたがる依存

A アプリの 0010 が B アプリの 0005 に依存している場合、A だけ戻そうとすると B 側も巻き込まれる。`--plan` で必ず連鎖を確認する。

## ベストプラクティス

- **dry-run を staging で必ず通す**: 大型 migration（NOT NULL 追加 / カラム rename / 大量 RunPython）は staging で forward + rollback の両方を試す
- **本番反映前に DB バックアップ**: Cloud SQL の自動バックアップに加え、`mysqldump` でスナップショットを取ってから流す
- **migration は小さく分ける**: 1 つの migration に複数の責務を詰めない（スキーマ変更とデータ移行は分離）
- **`reverse_code` を書く**: data migration には、可能な限り戻せる reverse_code を書く。書けない場合はその旨をコメントに残す
- **本番反映直後は 10 分監視**: Cloud Run のリクエストエラー率・p95 レイテンシを確認し、異常があれば即 rollback できる体制を保つ
- **コードと migration の前方互換**: アプリコードは「migration 適用前」「適用後」のどちらでも動く状態にしておく。ロールバック時の安全弁になる

## 参考

- 良い `reverse_code` の例: [`app/user_account/migrations/0009_hash_apikeys.py`](../app/user_account/migrations/0009_hash_apikeys.py)（不可逆処理のため `noop` を明示）
- シンプルな `AlterField` の例: [`app/community/migrations/0020_alter_community_notification_webhook_url.py`](../app/community/migrations/0020_alter_community_notification_webhook_url.py)
- Django 公式: <https://docs.djangoproject.com/en/5.2/topics/migrations/>
