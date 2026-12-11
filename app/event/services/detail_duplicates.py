"""同じ開催回・同じテーマの発表を、作成と削除の確認で共通に判定する。"""

from collections.abc import Iterable

from event.models import EventDetail


def normalize_theme(theme: str) -> str:
    """前後の空白を除き、全角を含む連続した空白を一つにまとめる。"""
    return ' '.join(theme.split())


def find_same_theme_details(
    detail: EventDetail, *, candidates: Iterable[EventDetail] | None = None,
) -> list[EventDetail]:
    """自分以外の、生存している同じ回・同じテーマの発表を返す。

    一覧では一括取得済みの candidates を渡し、追加クエリを発行しない。
    テーマの比較は DB の照合順序に依存させず、常に Python 側で行う。
    """
    if candidates is None:
        candidates = EventDetail.objects.filter(event_id=detail.event_id).order_by('created_at', 'pk')
    theme = normalize_theme(detail.theme)
    return [
        candidate for candidate in candidates
        if candidate.pk != detail.pk
        and candidate.event_id == detail.event_id
        and candidate.deleted_at is None
        and normalize_theme(candidate.theme) == theme
    ]
