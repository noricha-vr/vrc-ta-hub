"""トップページ常設の週間スケジュール（時間帯横帯マトリクス）ビルダー。

Vket コラボ期間外にトップページへ表示する 2 週間分（今週・来週）のイベントと発表を、
2 クエリ固定で取得して時間帯の横帯（マトリクス）構造にまとめる。
Community 更新の即時反映とキャッシュ肥大化回避のため、意図的にトップページの日付キャッシュ外で実行する。
"""
from __future__ import annotations

from datetime import date, time, timedelta
from typing import Any

from django.db.models import Prefetch
from django.urls import reverse

from event.models import Event, EventDetail
from event_calendar.calendar_utils import build_google_calendar_url
from utils.vrchat_time import get_vrchat_today

WEEKDAY_JP = '月火水木金土日'
DESCRIPTION_MAX_CHARS = 90

# 時間帯の横帯定義（上から順に表示。その週に 1 件も無い帯は自動で省く）
TIME_BANDS: tuple[tuple[str, str, str], ...] = (
    ('late_night', '深夜', '00:00〜'),
    ('morning', '午前', '04:00〜'),
    ('afternoon', '昼〜夕方', '12:00〜'),
    ('evening', '18〜19時台', '18:00〜'),
    ('h20', '20時台', '20:00〜'),
    ('h21', '21時台', '21:00〜'),
    ('h22', '22時台〜', '22:00〜'),
)


def _minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def _format_end_time(start: time, duration: int) -> str:
    end_minutes = (_minutes(start) + max(duration, 0)) % (24 * 60)
    return f'{end_minutes // 60:02d}:{end_minutes % 60:02d}'


def _band_key_for(start: time) -> str:
    hour = start.hour
    if hour < 4:
        return 'late_night'
    if hour < 12:
        return 'morning'
    if hour < 18:
        return 'afternoon'
    if hour < 20:
        return 'evening'
    if hour == 20:
        return 'h20'
    if hour == 21:
        return 'h21'
    return 'h22'


def _detail_sort_offset(event: Event, detail: EventDetail) -> tuple[int, int]:
    """日跨ぎの 0 時以降開始の発表も、集会開始からの経過分順で並べる。"""
    offset = _minutes(detail.start_time) - _minutes(event.start_time)
    if offset < 0 and offset + 24 * 60 < event.duration:
        offset += 24 * 60
    return (offset, detail.pk)


def _truncate(text: str, max_chars: int = DESCRIPTION_MAX_CHARS) -> str:
    cleaned = ' '.join((text or '').split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1] + '…'


def _build_detail_items(event: Event) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """承認済みの発表・特別企画を整形し、Google カレンダー用の (speaker, theme) も返す。"""
    raw_details = sorted(event.weekly_details, key=lambda d: _detail_sort_offset(event, d))
    items: list[dict[str, Any]] = []
    calendar_summaries: list[tuple[str, str]] = []
    for detail in raw_details:
        # 記事化 NG の発表は EventDetail.title 経由で h1 を隠して theme にフォールバックする
        display_title = detail.title or (f'発表者: {detail.speaker}' if detail.speaker else '')
        if not display_title and not detail.speaker:
            continue
        end_str = _format_end_time(detail.start_time, detail.duration or 0)
        items.append({
            'id': detail.pk,
            'detail_type': detail.detail_type,
            'type_label': '特別企画' if detail.detail_type == 'SPECIAL' else '発表',
            'start_time': f'{detail.start_time:%H:%M}',
            'end_time': end_str,
            'time_label': f'{detail.start_time:%H:%M}〜{end_str}',
            'title': display_title,
            'speaker': detail.speaker,
            'detail_url': reverse('event:detail', kwargs={'pk': detail.pk}),
        })
        calendar_summaries.append((detail.speaker, detail.theme))
    return items, calendar_summaries


def build_weekly_timetable(
    today: date | str | None = None,
    request=None,
    num_weeks: int = 2,
) -> dict[str, Any]:
    """今週・来週の週間スケジュール（時間帯横帯マトリクス）を 2 クエリで構築する。"""
    if today is None:
        today_date = get_vrchat_today()
    elif isinstance(today, str):
        today_date = date.fromisoformat(today)
    else:
        today_date = today

    first_monday = today_date - timedelta(days=today_date.weekday())
    last_sunday = first_monday + timedelta(days=7 * num_weeks - 1)

    # Community.notification_webhook_url (EncryptedTextField) の毎リクエスト Fernet 復号を防ぐため列を絞る
    events = (
        Event.objects.filter(
            date__gte=first_monday,
            date__lte=last_sunday,
            community__status='approved',
            community__end_at__isnull=True,
            duration__gt=0,
        )
        .select_related('community')
        .only(
            'id',
            'date',
            'start_time',
            'duration',
            'community__id',
            'community__name',
            'community__description',
        )
        .prefetch_related(
            Prefetch(
                'details',
                queryset=EventDetail.objects.filter(
                    detail_type__in=('LT', 'SPECIAL'),
                    status='approved',
                )
                .only(
                    'id',
                    'event_id',
                    'detail_type',
                    'speaker',
                    'theme',
                    'h1',
                    'article_consent',
                    'start_time',
                    'duration',
                )
                .order_by('start_time', 'pk'),
                to_attr='weekly_details',
            )
        )
        .order_by('date', 'start_time', 'pk')
    )

    events_by_date: dict[date, list[dict[str, Any]]] = {}
    events_payload: dict[str, dict[str, Any]] = {}
    all_events: list[dict[str, Any]] = []

    for event in events:
        detail_items, calendar_summaries = _build_detail_items(event)
        end_str = _format_end_time(event.start_time, event.duration)
        date_label = f'{event.date.month}/{event.date.day}({WEEKDAY_JP[event.date.weekday()]})'
        community_url = reverse('community:detail', kwargs={'pk': event.community_id})
        gcal_url = (
            build_google_calendar_url(request, event, details=calendar_summaries)
            if request is not None
            else None
        )
        item: dict[str, Any] = {
            'id': event.pk,
            'date': event.date,
            'date_iso': event.date.isoformat(),
            'date_label': date_label,
            'start_time': f'{event.start_time:%H:%M}',
            'end_time': end_str,
            'time_label': f'{event.start_time:%H:%M}〜{end_str}',
            'band_key': _band_key_for(event.start_time),
            'community_id': event.community_id,
            'community_name': event.community.name,
            'community_url': community_url,
            'description': _truncate(event.community.description),
            'has_lt': bool(detail_items),
            'lt_count': len(detail_items),
            'first_title': detail_items[0]['title'] if detail_items else '',
            'details': detail_items,
            'google_calendar_url': gcal_url,
        }
        events_by_date.setdefault(event.date, []).append(item)
        all_events.append(item)
        events_payload[str(event.pk)] = {
            'id': event.pk,
            'date_label': date_label,
            'time_label': item['time_label'],
            'community_name': item['community_name'],
            'community_url': community_url,
            'description': item['description'],
            'has_lt': item['has_lt'],
            'lt_count': item['lt_count'],
            'details': detail_items,
            'google_calendar_url': gcal_url,
        }

    # 初期選択: 今週の今日以降先頭 → 今週先頭 → 来週先頭 → None（初期表示の今週タブと一致させる）
    first_week_end = first_monday + timedelta(days=6)
    initial_event = (
        next((e for e in all_events if today_date <= e['date'] <= first_week_end), None)
        or next((e for e in all_events if e['date'] <= first_week_end), None)
        or (all_events[0] if all_events else None)
    )

    week_prefixes = ('今週', '来週')
    weeks: list[dict[str, Any]] = []
    for week_index in range(num_weeks):
        monday = first_monday + timedelta(days=7 * week_index)
        sunday = monday + timedelta(days=6)
        prefix = week_prefixes[week_index] if week_index < len(week_prefixes) else f'第{week_index + 1}週'
        week_days = [monday + timedelta(days=i) for i in range(7)]

        week_events = [e for d in week_days for e in events_by_date.get(d, [])]
        used_bands = {e['band_key'] for e in week_events}

        bands = []
        for band_key, band_label, band_sub in TIME_BANDS:
            if band_key not in used_bands:
                continue
            cells = []
            for d in week_days:
                cell_events = [e for e in events_by_date.get(d, []) if e['band_key'] == band_key]
                cells.append({
                    'date_iso': d.isoformat(),
                    'is_today': d == today_date,
                    'events': cell_events,
                    'has_lt': any(e['has_lt'] for e in cell_events),
                })
            bands.append({
                'key': band_key,
                'label': band_label,
                'sub': band_sub,
                'has_lt': any(c['has_lt'] for c in cells),
                'cells': cells,
            })

        default_mobile_date = (
            today_date.isoformat()
            if monday <= today_date <= sunday
            else next((d.isoformat() for d in week_days if events_by_date.get(d)), monday.isoformat())
        )

        days_info = [
            {
                'date': d,
                'date_iso': d.isoformat(),
                'md': f'{d.month}/{d.day}',
                'weekday': WEEKDAY_JP[d.weekday()],
                'is_today': d == today_date,
                'event_count': len(events_by_date.get(d, [])),
                'lt_count': sum(1 for e in events_by_date.get(d, []) if e['has_lt']),
                'is_mobile_default': d.isoformat() == default_mobile_date,
            }
            for d in week_days
        ]

        weeks.append({
            'number': week_index + 1,
            'label': f'{prefix} {monday.month}/{monday.day}〜{sunday.month}/{sunday.day}',
            'active': week_index == 0,
            'event_count': len(week_events),
            'lt_event_count': sum(1 for e in week_events if e['has_lt']),
            'default_mobile_date': default_mobile_date,
            'days': days_info,
            'bands': bands,
        })

    return {
        'weeks': weeks,
        'total_event_count': len(all_events),
        'initial_event': initial_event,
        'events_payload': events_payload,
    }
