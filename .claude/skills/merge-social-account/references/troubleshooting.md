# トラブルシューティング

SocialAccount マージ時に発生しやすい競合・関連データの確認コマンドと対処手順。

## 移動先ユーザーに既に同じProviderのSocialAccountがある場合

```bash
# 既存のSocialAccountを確認
docker compose -f docker-compose-production.yaml exec vrc-ta-hub python manage.py shell -c "
from allauth.socialaccount.models import SocialAccount
for sa in SocialAccount.objects.filter(user_id=<TARGET_ID>):
    print(f'{sa.provider}: {sa.uid}')
"
```

この場合は移動元のSocialAccountを削除してから移動元ユーザーを削除する。

## ユーザーに関連データがある場合

移動元ユーザーに関連データ（投稿、コメント等）がある場合は、先に確認:

```bash
docker compose -f docker-compose-production.yaml exec vrc-ta-hub python manage.py shell -c "
from django.contrib.auth import get_user_model
User = get_user_model()
user = User.objects.get(id=<SOURCE_ID>)

# 関連オブジェクトを確認
for rel in user._meta.related_objects:
    related_name = rel.get_accessor_name()
    count = getattr(user, related_name).count() if hasattr(getattr(user, related_name), 'count') else 'N/A'
    print(f'{related_name}: {count}')
"
```
