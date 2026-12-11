"""ページ解析の集計サービス（権限境界の単一ゲート）。

全ての集計クエリは accessible_community_ids が返す community_ids で必ず絞る。
object_id だけで絞ると他 community のデータが混入するため、community__in を
省略してはならない。
"""
import logging
from datetime import date, timedelta

from django.db import connection
from django.db.models import F, Q, Sum
from django.db.models.functions import Collate
from django.urls import reverse
from django.utils import timezone

from community.models import Community
from event.models import EventDetail

from .models import Campaign, PageAnalytics, PosterClick, SearchConsoleQuery
from .source_category import SOURCE_CATEGORY_LABELS, classify_source

logger = logging.getLogger('analytics')

DEFAULT_DAYS = 30
# ダッシュボード「人気記事ランキング」のデフォルト件数
TOP_EVENT_DETAILS_LIMIT = 50


def _date_range(days=DEFAULT_DAYS) -> tuple[date, date]:
    """集計対象の日付範囲 (since, until) を返す。両端含む。

    GA4 同期は午前1時に前日分までしか取得しない（views.py _parse_target_date）。
    当日(today) のレコードはそもそも存在せず、含めると同期済み日数が1日足りない
    期間になり集計が日々ブレるため、当日は集計に含めない。

    until = today - 1（前日、含む）
    since = today - days（含む）= until - (days - 1)
    範囲は today-days 〜 today-1 のちょうど days 日分。
    """
    today = timezone.localdate()
    until = today - timedelta(days=1)
    since = today - timedelta(days=days)
    return since, until


def accessible_community_ids(user) -> list[int]:
    """ユーザーがアクセス可能な community の id リストを返す。

    superuser は全 Community、それ以外は所属する CommunityMember
    （owner / staff 両方）の community のみ。未ログイン / AnonymousUser は空。

    Args:
        user: リクエストユーザー（CustomUser または AnonymousUser）。

    Returns:
        アクセス可能な community id のリスト。
    """
    if user is None or not getattr(user, 'is_authenticated', False):
        return []

    if user.is_superuser:
        return list(Community.objects.values_list('id', flat=True))

    # owner / staff の区別なく、所属 community すべてにアクセス可
    return list(
        user.community_memberships.values_list('community_id', flat=True)
    )


def _base_queryset(community_ids, *, content_type=None, object_id=None, days=DEFAULT_DAYS):
    """community_ids で必ず絞った PageAnalytics の基底クエリセットを作る。

    日付範囲は _date_range に従い today-days 〜 today-1（当日除外、ちょうど days 日）。
    """
    since, until = _date_range(days)
    # community__in による絞り込みは権限境界。絶対に外さないこと
    queryset = PageAnalytics.objects.filter(
        community_id__in=community_ids,
        date__gte=since,
        date__lte=until,
    )
    if content_type is not None:
        queryset = queryset.filter(content_type=content_type)
    if object_id is not None:
        queryset = queryset.filter(object_id=object_id)
    return queryset


def _search_query_totals(community_ids, days, q=''):
    """権限・期間内の検索語を完全一致でまとめる共通クエリ。"""
    since, until = _date_range(days)
    return (
        SearchConsoleQuery.objects.filter(
            community_id__in=community_ids, date__gte=since, date__lte=until,
            query__icontains=q,
        )
        .exclude(content_type=PageAnalytics.ContentType.GLOBAL)
        # MySQL の既定の照合順序は「ハハ」と「パパ」を同じ値として GROUP BY するため、完全一致でまとめる。
        .annotate(exact_query=Collate('query', _binary_collation()))
        .values('exact_query')
        .annotate(impressions=Sum('impressions'), clicks=Sum('clicks'))
        .order_by()
    )


def get_all_search_queries(community_ids, days, sort='clicks', q=''):
    """検索語の全件クエリセットを返す。ページ単位で取得できるよう評価は呼び出し側に任せる。"""
    ordering = ('-impressions', '-clicks') if sort == 'impressions' else ('-clicks', '-impressions')
    return (
        _search_query_totals(community_ids, days, q)
        .order_by(*ordering, 'exact_query')
        .values('impressions', 'clicks', query=F('exact_query'))
    )


def get_search_queries_count(community_ids, days) -> int:
    """期間内・権限内の検索語の総数（ページや日付をまたぐ同じ語は一語）を返す。"""
    return _search_query_totals(community_ids, days).count()


def get_search_queries(community_ids, days, limit=10) -> list:
    """権限内の集会・発表の検索語を、前日までのクリック数順（同数は表示回数順）に返す。"""
    return list(get_all_search_queries(community_ids, days)[:limit])


def get_search_queries_since(days):
    """取り込み済みの最古の日が期間の初日より後なら、その日を返す（期間の途中からしかデータが無い）。"""
    since, _until = _date_range(days)
    first = SearchConsoleQuery.objects.order_by('date').values_list('date', flat=True).first()
    return first if first and first > since else None


def _binary_collation() -> str:
    return 'utf8mb4_bin' if connection.vendor == 'mysql' else 'BINARY'


def get_daily_series(community_ids, *, content_type=None, object_id=None, days=DEFAULT_DAYS) -> list:
    """日付別の pv / users / sessions 合計を昇順で返す。

    Args:
        community_ids: アクセス可能な community id（必須の権限境界）。
        content_type: 絞り込むコンテンツ種別（任意）。
        object_id: 絞り込む対象オブジェクトID（任意）。
        days: 遡る日数。

    Returns:
        {'date', 'pv', 'users', 'sessions'} の dict のリスト（date 昇順）。
    """
    return list(
        _base_queryset(
            community_ids, content_type=content_type, object_id=object_id, days=days
        )
        .values('date')
        .annotate(
            pv=Sum('pv'),
            users=Sum('users'),
            sessions=Sum('sessions'),
        )
        .order_by('date')
    )


def get_weekly_series(community_ids, *, days=DEFAULT_DAYS) -> list:
    """前日までの日次集計を月曜始まりの週別 PV にまとめる。空白週は0で補う。"""
    if not community_ids:
        return []
    daily = get_daily_series(community_ids, days=days)
    if not daily:
        return []

    since, until = _date_range(days)
    week = since - timedelta(days=since.weekday())
    totals = {}
    while week <= until:
        totals[week] = 0
        week += timedelta(days=7)
    for row in daily:
        week = row['date'] - timedelta(days=row['date'].weekday())
        totals[week] += row['pv'] or 0
    return [{'week_start': week, 'pv': pv} for week, pv in totals.items()]


def get_source_breakdown(community_ids, *, content_type=None, object_id=None, days=DEFAULT_DAYS) -> list:
    """参照元/メディア別の pv 合計を降順で返す。

    Args:
        community_ids: アクセス可能な community id（必須の権限境界）。
        content_type: 絞り込むコンテンツ種別（任意）。
        object_id: 絞り込む対象オブジェクトID（任意）。
        days: 遡る日数。

    Returns:
        {'source_medium', 'pv'} の dict のリスト（pv 降順）。
    """
    return list(
        _base_queryset(
            community_ids, content_type=content_type, object_id=object_id, days=days
        )
        .values('source_medium')
        .annotate(pv=Sum('pv'))
        .order_by('-pv')
    )


def get_overall_stats(community_ids, *, days=DEFAULT_DAYS) -> dict:
    """指定期間の合計 PV/UU/Sessions と、直前同期間との比較率を返す。

    Args:
        community_ids: アクセス可能な community id（必須の権限境界）。
        days: 遡る日数。

    Returns:
        {
            'pv', 'users', 'sessions': 現在期間の合計（int）
            'pv_prev', 'users_prev', 'sessions_prev': 直前同日数の合計（int）
            'pv_change_pct', 'users_change_pct', 'sessions_change_pct': 変化率%（float, 前期間が0なら None）
        }
    """
    # current = today-days 〜 today-1（当日除外、N日）。prev はその直前の同じ N 日。
    # current/prev を同じ期間長にすることで比較率が正しくなる
    since, until = _date_range(days)
    prev_until = since - timedelta(days=1)
    prev_since = prev_until - timedelta(days=days - 1)

    # community_ids が空なら集計しても 0 件。早期 return で DB を叩かない
    if not community_ids:
        return _empty_overall_stats()

    current = (
        PageAnalytics.objects
        .filter(community_id__in=community_ids, date__gte=since, date__lte=until)
        .aggregate(pv=Sum('pv'), users=Sum('users'), sessions=Sum('sessions'))
    )
    prev = (
        PageAnalytics.objects
        .filter(
            community_id__in=community_ids,
            date__gte=prev_since,
            date__lte=prev_until,
        )
        .aggregate(pv=Sum('pv'), users=Sum('users'), sessions=Sum('sessions'))
    )

    def _change(curr, before):
        if before in (None, 0):
            return None
        return round((curr - before) / before * 100, 1)

    pv_curr = current['pv'] or 0
    users_curr = current['users'] or 0
    sessions_curr = current['sessions'] or 0
    pv_prev = prev['pv'] or 0
    users_prev = prev['users'] or 0
    sessions_prev = prev['sessions'] or 0

    return {
        'pv': pv_curr,
        'users': users_curr,
        'sessions': sessions_curr,
        'pv_prev': pv_prev,
        'users_prev': users_prev,
        'sessions_prev': sessions_prev,
        'pv_change_pct': _change(pv_curr, pv_prev),
        'users_change_pct': _change(users_curr, users_prev),
        'sessions_change_pct': _change(sessions_curr, sessions_prev),
    }


def _empty_overall_stats() -> dict:
    """community_ids が空のとき返す ゼロ埋めの統計（テンプレで if 分岐を減らすため）。"""
    return {
        'pv': 0, 'users': 0, 'sessions': 0,
        'pv_prev': 0, 'users_prev': 0, 'sessions_prev': 0,
        'pv_change_pct': None, 'users_change_pct': None, 'sessions_change_pct': None,
    }


def get_community_summary(community_ids, *, days=DEFAULT_DAYS) -> dict:
    """集会ページ・発表記事・キャンペーンの合計 PV と直前同期間比を返す。

    global は含めない。内訳は community_page_pv / article_pv / campaign_pv、前期間が0なら
    change_rate は None。期間は前日までの days 日と、その直前の days 日。
    """
    empty = {
        'pv': 0, 'prev_pv': 0, 'change_rate': None,
        'community_page_pv': 0, 'article_pv': 0, 'campaign_pv': 0,
    }
    if not community_ids:
        return empty

    content_types = (
        PageAnalytics.ContentType.COMMUNITY,
        PageAnalytics.ContentType.EVENT_DETAIL,
        PageAnalytics.ContentType.CAMPAIGN,
    )
    current = (
        _base_queryset(community_ids, days=days)
        .filter(content_type__in=content_types)
        .aggregate(
            total_pv=Sum('pv'),
            community_page_pv=Sum('pv', filter=Q(content_type=PageAnalytics.ContentType.COMMUNITY)),
            article_pv=Sum('pv', filter=Q(content_type=PageAnalytics.ContentType.EVENT_DETAIL)),
            campaign_pv=Sum('pv', filter=Q(content_type=PageAnalytics.ContentType.CAMPAIGN)),
        )
    )
    since, _ = _date_range(days)
    prev_pv = (
        PageAnalytics.objects.filter(
            community_id__in=community_ids,
            content_type__in=content_types,
            date__gte=since - timedelta(days=days),
            date__lt=since,
        )
        .aggregate(pv=Sum('pv'))['pv'] or 0
    )
    pv = current['total_pv'] or 0
    return {
        'pv': pv,
        'prev_pv': prev_pv,
        'change_rate': round((pv - prev_pv) / prev_pv * 100, 1) if prev_pv else None,
        'community_page_pv': current['community_page_pv'] or 0,
        'article_pv': current['article_pv'] or 0,
        'campaign_pv': current['campaign_pv'] or 0,
    }


def get_page_ranking(community_ids, *, days=DEFAULT_DAYS, limit=None) -> list:
    """集会ページと発表記事を PV 降順・同値は object_id 昇順で返す。

    対象を一括取得し、削除済み・存在しない・未承認の対象は除いてから limit を適用する。
    published_at は発表の開催日（集会ページは None）、url は公開ページのパス。
    """
    if not community_ids:
        return []

    aggregates = list(
        _base_queryset(community_ids, days=days)
        .filter(content_type__in=(
            PageAnalytics.ContentType.COMMUNITY,
            PageAnalytics.ContentType.EVENT_DETAIL,
        ))
        .values('content_type', 'object_id', 'community_id')
        .annotate(pv=Sum('pv'))
        .order_by('-pv', 'object_id', 'content_type')
    )
    if not aggregates:
        return []

    community_map = Community.objects.filter(pk__in=community_ids).in_bulk(
        row['object_id'] for row in aggregates
        if row['content_type'] == PageAnalytics.ContentType.COMMUNITY
    )
    # 承認待ち・却下済みの申請ページは主催者や申請者しか開けないので、公開ページの実績に混ぜない
    detail_map = (
        EventDetail.objects.filter(event__community_id__in=community_ids, status='approved')
        .select_related('event')
        .in_bulk(
            row['object_id'] for row in aggregates
            if row['content_type'] == PageAnalytics.ContentType.EVENT_DETAIL
        )
    )
    results = []
    for row in aggregates:
        pk = row['object_id']
        if row['content_type'] == PageAnalytics.ContentType.COMMUNITY:
            community = community_map.get(pk)
            if community is None or community.pk != row['community_id']:
                continue
            title = community.name
            url = reverse('community:detail', kwargs={'pk': pk})
            published_at = None
        else:
            detail = detail_map.get(pk)
            if detail is None or detail.event.community_id != row['community_id']:
                continue
            title = detail.theme or detail.h1 or '(無題)'
            url = reverse('event:detail', kwargs={'pk': pk})
            published_at = detail.event.date
        results.append({
            'kind': row['content_type'], 'object_id': pk,
            'title': title, 'url': url, 'published_at': published_at,
            'community_id': row['community_id'], 'pv': row['pv'] or 0,
        })
    return results if limit is None else results[:limit]


def get_event_detail_rank(community_ids, event_detail, *, days=DEFAULT_DAYS) -> dict:
    """集会の公開済み発表数と期間内 PV 順位を返す（PV 0 は rank=None）。

    発表の集会が community_ids（閲覧者が見てよい集会）に無ければ集計せず rank=None, total=0 を返す。
    LT 以外（特別企画・ブログ）と削除済み・未承認の発表は母数から除く。PV 同値は object_id 昇順。
    """
    community_id = event_detail.event.community_id
    if community_id not in set(community_ids):
        return {'rank': None, 'total': 0}
    community_ids = [community_id]
    detail_ids = list(
        EventDetail.objects.filter(
            event__community_id__in=community_ids, status='approved', detail_type='LT',
        ).values_list('pk', flat=True)
    )
    total = len(detail_ids)
    if event_detail.pk not in detail_ids:
        return {'rank': None, 'total': total}
    ranking = list(
        _base_queryset(
            community_ids, content_type=PageAnalytics.ContentType.EVENT_DETAIL, days=days,
        )
        .filter(object_id__in=detail_ids)
        .values('object_id')
        .annotate(pv=Sum('pv'))
        .filter(pv__gt=0)
        .order_by('-pv', 'object_id')
    )
    rank = next(
        (index for index, row in enumerate(ranking, 1) if row['object_id'] == event_detail.pk),
        None,
    )
    return {'rank': rank, 'total': total}


def get_source_categories(
    community_ids, *, content_type=None, object_id=None, days=DEFAULT_DAYS,
) -> list:
    """流入元を6分類に合算し、PV 降順で整数の割合と日本語ラベルを返す。"""
    if not community_ids:
        return []

    categories = {}
    for row in get_source_breakdown(
        community_ids, content_type=content_type, object_id=object_id, days=days,
    ):
        category = classify_source(row['source_medium'])
        categories[category] = categories.get(category, 0) + (row['pv'] or 0)
    total = sum(categories.values())
    return [
        {
            'category': category, 'label': SOURCE_CATEGORY_LABELS[category],
            'pv': pv, 'percent': round(pv / total * 100) if total else 0,
        }
        for category, pv in sorted(categories.items(), key=lambda item: (-item[1], item[0]))
    ]


def get_event_detail_breakdown(
    community_ids, *, days=DEFAULT_DAYS, limit=TOP_EVENT_DETAILS_LIMIT,
) -> list:
    """記事（EventDetail）別の PV/UU/Sessions 合計と主要流入元を返す。

    EventDetail.id で集計し、テンプレで使うメタ情報（タイトル / 公開日 / URL slug）と
    主要流入元の上位1件を埋め込む。テンプレで `|dictsort` 可能な dict のリストにする。

    Args:
        community_ids: アクセス可能な community id（必須の権限境界）。
        days: 遡る日数。
        limit: 返す件数の上限（PV降順）。

    Returns:
        各要素は {
            'event_detail_id', 'theme', 'published_at', 'community_name',
            'pv', 'users', 'sessions', 'top_source',
        }
    """
    if not community_ids:
        return []

    # まず PV 降順で event_detail 単位に集計。未承認の申請ページは limit の前に外す
    base = _base_queryset(
        community_ids,
        content_type=PageAnalytics.ContentType.EVENT_DETAIL,
        days=days,
    ).filter(object_id__in=EventDetail.objects.filter(
        event__community_id__in=community_ids, status='approved',
    ).values('pk'))
    aggregates = list(
        base.values('object_id')
        .annotate(pv=Sum('pv'), users=Sum('users'), sessions=Sum('sessions'))
        .order_by('-pv')[:limit]
    )

    if not aggregates:
        return []

    event_detail_ids = [row['object_id'] for row in aggregates]

    # EventDetail を bulk fetch（N+1 を避ける）
    event_details = (
        EventDetail.objects
        .select_related('event__community')
        .filter(pk__in=event_detail_ids, event__community_id__in=community_ids, status='approved')
    )
    detail_map = {ed.pk: ed for ed in event_details}

    # 各 event_detail の流入元上位1件
    top_sources = (
        base.filter(object_id__in=event_detail_ids)
        .values('object_id', 'source_medium')
        .annotate(pv=Sum('pv'))
        .order_by('object_id', '-pv')
    )
    top_source_map = {}
    for row in top_sources:
        # 同じ object_id 内で最初に来たものが PV 最大（order_by の優先順）
        top_source_map.setdefault(row['object_id'], row['source_medium'])

    results = []
    for row in aggregates:
        pk = row['object_id']
        ed = detail_map.get(pk)
        if ed is None:
            # 紐付けが切れた（記事削除等）レコードは無視
            continue
        results.append({
            'event_detail_id': pk,
            'theme': ed.theme or ed.h1 or '(無題)',
            'published_at': ed.event.date,
            'community_name': ed.event.community.name,
            'pv': row['pv'] or 0,
            'users': row['users'] or 0,
            'sessions': row['sessions'] or 0,
            'top_source': top_source_map.get(pk, '(不明)'),
        })

    return results


def get_post_publish_series(community_ids, *, days_after=14, top_n=5) -> dict:
    """公開後の経過日数を揃えた PV 推移を、人気上位 N 記事について返す。

    各記事の公開日（event.date）から N 日間のPVを「経過日数: 0,1,2,...」で並べる。
    異なる記事を1つの折れ線チャートに重ねて表示するためのデータ。

    Args:
        community_ids: アクセス可能な community id（必須の権限境界）。
        days_after: 公開日から何日後まで集計するか。
        top_n: 上位何記事を返すか。

    Returns:
        {
            'labels': ['Day 0', 'Day 1', ..., f'Day {days_after}'],
            'datasets': [
                {'label': テーマ, 'data': [pv_day0, pv_day1, ...]},
                ...
            ],
        }
    """
    if not community_ids:
        return {'labels': [], 'datasets': []}

    # 候補選定: 全期間で PV 上位を選ぶ（公開からの経過期間に関係なく、人気記事を網羅）。
    # 直近期間で絞ると古い人気記事が落ち、その後の Day 0〜N PV 取得時に
    # 「窓内にデータなし」で全件 0 になりチャートが空になる不整合が出るため
    top_records = (
        PageAnalytics.objects
        .filter(
            community_id__in=community_ids,
            content_type=PageAnalytics.ContentType.EVENT_DETAIL,
            object_id__in=EventDetail.objects.filter(status='approved', event__community_id__in=community_ids).values('pk'),
        )
        .values('object_id')
        .annotate(pv=Sum('pv'))
        .order_by('-pv')[:top_n]
    )
    event_detail_ids = [row['object_id'] for row in top_records]
    if not event_detail_ids:
        return {'labels': [], 'datasets': []}

    event_details = (
        EventDetail.objects
        .select_related('event')
        .filter(pk__in=event_detail_ids, status='approved')
    )
    detail_map = {ed.pk: ed for ed in event_details}

    labels = [f'Day {i}' for i in range(days_after + 1)]
    datasets = []

    for ed_id in event_detail_ids:
        ed = detail_map.get(ed_id)
        if ed is None:
            continue
        publish_date: date = ed.event.date

        # 公開日基準で日付範囲を絶対指定して PV を取得（権限境界の community_id__in は維持）
        day_pvs = {
            row['date']: row['pv']
            for row in (
                PageAnalytics.objects.filter(
                    community_id__in=community_ids,
                    content_type=PageAnalytics.ContentType.EVENT_DETAIL,
                    object_id=ed_id,
                    date__gte=publish_date,
                    date__lte=publish_date + timedelta(days=days_after),
                )
                .values('date')
                .annotate(pv=Sum('pv'))
            )
        }
        data = [
            day_pvs.get(publish_date + timedelta(days=i), 0) or 0
            for i in range(days_after + 1)
        ]
        # 経過日のうちすべて 0 なら省略（チャートが汚れるため）
        if not any(data):
            continue
        datasets.append({
            'label': (ed.theme or ed.h1 or '(無題)')[:30],
            'data': data,
        })

    return {'labels': labels, 'datasets': datasets}


def get_global_traffic(*, days=DEFAULT_DAYS) -> dict:
    """サイト全体（特定 community に紐付かない）トラフィックの集計。

    superuser 専用。community/event_detail へ紐付けできなかった URL（トップ・
    集会一覧・LP 等）の PV/UU/セッションを返す。呼び出し側で is_superuser を
    必ずチェックすること（services 側は権限チェックを行わない設計）。

    Returns:
        {
            'total': {'pv', 'users', 'sessions'},
            'daily': [{'date', 'pv', 'users', 'sessions'}, ...],
            'top_paths': [{'page_path', 'pv'}, ...]（上位10件）,
        }
    """
    # GLOBAL 集計は community_id 境界を持たないため _base_queryset は使わず日付範囲だけ流用
    since, until = _date_range(days)
    base = PageAnalytics.objects.filter(
        content_type=PageAnalytics.ContentType.GLOBAL,
        date__gte=since,
        date__lte=until,
    )

    total = base.aggregate(pv=Sum('pv'), users=Sum('users'), sessions=Sum('sessions'))
    daily = list(
        base.values('date')
        .annotate(pv=Sum('pv'), users=Sum('users'), sessions=Sum('sessions'))
        .order_by('date')
    )
    top_paths = list(
        base.values('page_path')
        .annotate(pv=Sum('pv'))
        .order_by('-pv')[:10]
    )

    return {
        'total': {
            'pv': total['pv'] or 0,
            'users': total['users'] or 0,
            'sessions': total['sessions'] or 0,
        },
        'daily': daily,
        'top_paths': top_paths,
    }


# GA4 が utm_campaign 未指定セッションに付ける標準ラベル。集計時はデフォルト除外する
CAMPAIGN_NOT_SET = '(not set)'
# GA4 の (organic) / (direct) 等の既定名はすべて括弧形式。
# 配布リンクの utm_campaign は SlugField で括弧を含められないため、形式で除外できる。
GA4_DEFAULT_CAMPAIGN_FILTER = {'campaign__startswith': '(', 'campaign__endswith': ')'}
# キャンペーン日次グラフのデフォルト表示本数。多すぎると線が重なって読めなくなる
DEFAULT_CAMPAIGN_TOP_N = 5


def get_campaign_breakdown(
    community_ids, *, days=DEFAULT_DAYS, exclude_default=True,
) -> list:
    """キャンペーン別の PV/UU/セッション集計を返す。

    Args:
        community_ids: アクセス可能な community id（必須の権限境界）。
        days: 遡る日数。
        exclude_default: True なら '(not set)' を含む括弧形式の GA4 既定名を除外する。

    Returns:
        各要素は {
            'campaign', 'community_id', 'community_name', 'pv', 'users', 'sessions',
            'meta': {'id', 'name', 'community_id', 'community_name', 'distributed_at'} or None,
        }（pv 降順）。meta は Campaign モデルが存在する場合のみ付く。
        異なる集会が同じ utm_campaign を使った場合は community_id ごとに別行で返す
        （Campaign の UniqueConstraint は (community, utm_campaign) のため）。
    """
    if not community_ids:
        return []

    queryset = _base_queryset(community_ids, days=days)
    if exclude_default:
        queryset = queryset.exclude(**GA4_DEFAULT_CAMPAIGN_FILTER)

    # community_id を group key に含めて、同 utm_campaign を別集会が使ったケースを別行にする
    rows = list(
        queryset
        .values('campaign', 'community_id')
        .annotate(
            pv=Sum('pv'),
            users=Sum('users'),
            sessions=Sum('sessions'),
        )
        .order_by('-pv')
    )

    if not rows:
        return []

    # Campaign メタを (community_id, utm_campaign) の組をキーに bulk fetch
    utm_keys = {row['campaign'] for row in rows}
    campaign_map = {
        (c.community_id, c.utm_campaign): c
        for c in Campaign.objects
        .select_related('community')
        .filter(community_id__in=community_ids, utm_campaign__in=utm_keys)
    }

    # 未登録の識別子でも、どの集会のページに着地したかで行を見分けられるよう集会名を付ける
    community_names = dict(
        Community.objects
        .filter(pk__in={row['community_id'] for row in rows})
        .values_list('pk', 'name')
    )
    for row in rows:
        row['community_name'] = community_names.get(row['community_id'])
        c = campaign_map.get((row['community_id'], row['campaign']))
        if c is None:
            row['meta'] = None
        else:
            row['meta'] = {
                'id': c.pk,
                'name': c.name,
                'community_id': c.community_id,
                'community_name': c.community.name,
                'distributed_at': c.distributed_at,
            }

    return rows


def get_campaign_daily_series(
    community_ids, *, days=DEFAULT_DAYS, top_n=DEFAULT_CAMPAIGN_TOP_N,
    exclude_default=True,
) -> dict:
    """上位 N キャンペーンの日次 PV 推移を Chart.js datasets 形式で返す。

    Args:
        community_ids: アクセス可能な community id（必須の権限境界）。
        days: 遡る日数。
        top_n: 上位何キャンペーンを返すか。
        exclude_default: True なら '(not set)' を含む括弧形式の GA4 既定名を除外。

    Returns:
        {
            'labels': ['MM/DD', ...] （対象期間の日付昇順）,
            'datasets': [{'label': キャンペーン表示名, 'data': [pv_day0, ...]}, ...]
        }
    """
    if not community_ids:
        return {'labels': [], 'datasets': []}

    queryset = _base_queryset(community_ids, days=days)
    if exclude_default:
        queryset = queryset.exclude(**GA4_DEFAULT_CAMPAIGN_FILTER)

    # 上位 N キャンペーン（PV 合計で）を選ぶ
    top_campaigns = list(
        queryset
        .values('campaign')
        .annotate(pv=Sum('pv'))
        .order_by('-pv')[:top_n]
    )
    if not top_campaigns:
        return {'labels': [], 'datasets': []}

    top_keys = [row['campaign'] for row in top_campaigns]

    # 日付ラベル: today-days 〜 today-1 のちょうど days 日分（当日除外、_date_range と一致）
    since, _until = _date_range(days)
    label_dates = [since + timedelta(days=i) for i in range(days)]
    labels = [d.strftime('%m/%d') for d in label_dates]

    # 一括取得して dict 化（N+1 防止）
    daily_rows = (
        queryset
        .filter(campaign__in=top_keys)
        .values('campaign', 'date')
        .annotate(pv=Sum('pv'))
    )
    # {campaign: {date: pv}}
    by_campaign: dict[str, dict] = {key: {} for key in top_keys}
    for row in daily_rows:
        by_campaign.setdefault(row['campaign'], {})[row['date']] = row['pv']

    # 人間可読名（Campaign.name）を引く
    name_map = {
        c.utm_campaign: c.name
        for c in Campaign.objects.filter(
            community_id__in=community_ids, utm_campaign__in=top_keys,
        )
    }

    datasets = []
    for key in top_keys:
        data = [by_campaign.get(key, {}).get(d, 0) or 0 for d in label_dates]
        display = name_map.get(key, key)[:30]
        datasets.append({'label': display, 'data': data})

    return {'labels': labels, 'datasets': datasets}


def get_poster_click_stats(community_ids, *, days=DEFAULT_DAYS) -> dict:
    """集会ポスター画像のクリック数集計（GA4 カスタムイベント由来）。

    Args:
        community_ids: アクセス可能な community id（必須の権限境界）。
        days: 遡る日数。

    Returns:
        {
            'total': {'clicks', 'users'},
            'daily': [{'date', 'clicks', 'users'}, ...],
            'per_community': [{'community_id', 'name', 'clicks', 'users'}, ...]（クリック降順）,
        }
    """
    if not community_ids:
        return {
            'total': {'clicks': 0, 'users': 0},
            'daily': [],
            'per_community': [],
        }

    # PosterClick は _base_queryset(PageAnalytics 用) と別モデルなので日付範囲だけ流用
    since, until = _date_range(days)
    base = PosterClick.objects.filter(
        community_id__in=community_ids,
        date__gte=since,
        date__lte=until,
    )

    total = base.aggregate(clicks=Sum('clicks'), users=Sum('users'))
    daily = list(
        base.values('date')
        .annotate(clicks=Sum('clicks'), users=Sum('users'))
        .order_by('date')
    )
    per_community_agg = list(
        base.values('community_id')
        .annotate(clicks=Sum('clicks'), users=Sum('users'))
        .order_by('-clicks')
    )
    # name を付加（少数件想定なので bulk lookup）
    community_map = {
        c.pk: c.name
        for c in Community.objects.filter(
            pk__in=[r['community_id'] for r in per_community_agg]
        )
    }
    per_community = [
        {
            'community_id': r['community_id'],
            'name': community_map.get(r['community_id'], '(削除済み)'),
            'clicks': r['clicks'] or 0,
            'users': r['users'] or 0,
        }
        for r in per_community_agg
    ]

    return {
        'total': {
            'clicks': total['clicks'] or 0,
            'users': total['users'] or 0,
        },
        'daily': daily,
        'per_community': per_community,
    }
