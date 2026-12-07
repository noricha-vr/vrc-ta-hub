---
name: "merge-social-account"
description: "Discord認証で重複したアカウントのSocialAccountを既存ユーザーに移動し、不要ユーザーを削除する"
---

# SocialAccount マージスキル

<trigger_conditions>

## 使用するタイミング

- Discord認証でアカウントが重複した場合
- 「アカウントをマージしたい」「重複ユーザーを整理」などの依頼
- SocialAccountを別ユーザーに移動したい場合

</trigger_conditions>

<instructions>

## 1. 本番DBコンテナを起動

```bash
docker compose -f docker-compose-production.yaml up -d
```

## 2. ユーザーに必要情報を質問

AskUserQuestion で以下を確認:

- **移動元ユーザー**（新しく作成された不要なユーザー）のID または メールアドレス
- **移動先ユーザー**（SocialAccountを紐付けたい既存ユーザー）のID または ユーザー名

## 3. 対象データを確認・表示

移動元ユーザー（ID / Username / Email / Date Joined）、移動先ユーザー、移動元の `SocialAccount`（Provider / UID / User）を取得して表示する。

実行コマンドは [references/commands.md](references/commands.md) の「3. 対象データを確認・表示」を参照して実行する。

## 4. ユーザーに確認（必須）

以下の内容を表示して確認を取る:

```
以下の操作を実行してよいですか？

1. SocialAccount（Discord）を ID:XX から ID:YY に移動
2. 移動元ユーザー（ID:XX, username: ...）を削除

[はい] [いいえ]
```

**確認なしに実行しないこと**

## 5. マージ実行

ユーザーの確認後、`SocialAccount` の `user` を移動先ユーザーへ更新し、移動元ユーザーを削除する。

実行コマンドは [references/commands.md](references/commands.md) の「5. マージ実行」を参照して実行する。

## 6. 結果を確認

移動先ユーザーの現在状態（ID / Username / Email）と紐付いた `SocialAccount`（Provider / UID）を確認する。

実行コマンドは [references/commands.md](references/commands.md) の「6. 結果を確認」を参照して実行する。

## 7. 結果を報告

- 移動したSocialAccountの数
- 削除したユーザー情報
- 移動先ユーザーの現在の状態

</instructions>

## トラブルシューティング

以下のケースでは実行前に追加確認・個別対処を行う。具体的な確認コマンドと手順は [references/troubleshooting.md](references/troubleshooting.md) を参照:

- **移動先ユーザーに既に同じProviderのSocialAccountがある場合**: 移動先アカウントの既存 SocialAccount を確認し、移動元の SocialAccount を削除してから移動元ユーザーを削除する
- **移動元ユーザーに関連データ（投稿、コメント等）がある場合**: 削除前に `user._meta.related_objects` で関連オブジェクト件数を確認する

## チェックリスト

- [ ] 本番DBコンテナが起動している
- [ ] 移動元・移動先ユーザーを正しく特定した
- [ ] ユーザーに確認を取った（必須）
- [ ] マージ実行後に結果を確認した
- [ ] 結果をユーザーに報告した
