# SocialAccount マージ実行コマンド集

`SKILL.md` の手順 3・5・6 で実行する本番 DB コンテナ向けの Django shell コマンド一式。`<SOURCE_ID>`（移動元ユーザー ID）と `<TARGET_ID>`（移動先ユーザー ID）を実際の値に置き換えて実行する。

## 3. 対象データを確認・表示

```bash
docker compose -f docker-compose-production.yaml exec vrc-ta-hub python manage.py shell -c "
from django.contrib.auth import get_user_model
from allauth.socialaccount.models import SocialAccount

User = get_user_model()

# 移動元ユーザー（IDまたはメールで検索）
source_user = User.objects.get(id=<SOURCE_ID>)  # または email='...'
print('=== 移動元ユーザー ===')
print(f'ID: {source_user.id}')
print(f'Username: {source_user.username}')
print(f'Email: {source_user.email}')
print(f'Date Joined: {source_user.date_joined}')

# 移動先ユーザー
target_user = User.objects.get(id=<TARGET_ID>)  # または username='...'
print('\n=== 移動先ユーザー ===')
print(f'ID: {target_user.id}')
print(f'Username: {target_user.username}')
print(f'Email: {target_user.email}')
print(f'Date Joined: {target_user.date_joined}')

# SocialAccount情報
print('\n=== SocialAccount ===')
for sa in SocialAccount.objects.filter(user=source_user):
    print(f'Provider: {sa.provider}, UID: {sa.uid}, User: {sa.user_id}')
"
```

## 5. マージ実行

※ 必ず `SKILL.md` の「4. ユーザーに確認（必須）」で承認を得た後に実行すること。

```bash
docker compose -f docker-compose-production.yaml exec vrc-ta-hub python manage.py shell -c "
from django.contrib.auth import get_user_model
from allauth.socialaccount.models import SocialAccount

User = get_user_model()

source_user = User.objects.get(id=<SOURCE_ID>)
target_user = User.objects.get(id=<TARGET_ID>)

# SocialAccountの移動
updated = SocialAccount.objects.filter(user=source_user).update(user=target_user)
print(f'SocialAccount {updated}件を移動しました')

# 移動元ユーザーの削除
username = source_user.username
source_user.delete()
print(f'ユーザー {username} を削除しました')
"
```

## 6. 結果を確認

```bash
docker compose -f docker-compose-production.yaml exec vrc-ta-hub python manage.py shell -c "
from django.contrib.auth import get_user_model
from allauth.socialaccount.models import SocialAccount

User = get_user_model()
target_user = User.objects.get(id=<TARGET_ID>)

print('=== 移動先ユーザーの現在の状態 ===')
print(f'ID: {target_user.id}')
print(f'Username: {target_user.username}')
print(f'Email: {target_user.email}')

print('\n=== 紐付いたSocialAccount ===')
for sa in SocialAccount.objects.filter(user=target_user):
    print(f'Provider: {sa.provider}, UID: {sa.uid}')
"
```
