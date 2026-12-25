"""Vketコラボに関するビジネスロジック"""

import logging
from dataclasses import dataclass

from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone

from community.constants import weekday_code
from event.models import Event, EventDetail
from ta_hub.index_cache import clear_index_view_cache
from vket.models import VketCollaboration, VketParticipation, VketPresentation
from vket.application_link import (
    _normalized, application_links, application_event_ids, application_participations, extend_event,
    inactive_detail, is_normal_presentation, register_normal_link,
)

logger = logging.getLogger(__name__)

PENDING_DELETIONS_KEY = 'pending_presentation_deletions'


def pending_presentation_deletions(collaboration, participation_id) -> list[int]:
    """次の公開同期で削除する詳細の ID を返す。"""
    settings = collaboration.settings_json
    pending = settings.get(PENDING_DELETIONS_KEY, {}) if isinstance(settings, dict) else {}
    return pending.get(str(participation_id), []) if isinstance(pending, dict) else []


@transaction.atomic
def delete_requested_presentation(presentation: VketPresentation) -> None:
    """連携済みは公開詳細も消し、Vket 単独登録の公開取り下げは次の同期へ回す。"""
    participation = presentation.participation
    collaboration = VketCollaboration.objects.select_for_update().get(pk=participation.collaboration_id)
    participation.collaboration = collaboration
    if presentation.published_event_detail_id and is_normal_presentation(presentation):
        delete_linked_publication(presentation)
    elif presentation.published_event_detail_id:
        settings = collaboration.settings_json if isinstance(collaboration.settings_json, dict) else {}
        pending = settings.get(PENDING_DELETIONS_KEY, {})
        pending = dict(pending) if isinstance(pending, dict) else {}
        ids = pending_presentation_deletions(collaboration, participation.pk)
        pending[str(participation.pk)] = sorted(set(ids + [presentation.published_event_detail_id]))
        collaboration.settings_json = {**settings, PENDING_DELETIONS_KEY: pending}
        collaboration.save(update_fields=['settings_json', 'updated_at'])
    presentation.delete()


@transaction.atomic
def delete_linked_publication(presentation):
    """連携済みの公開詳細を同期と同じロック順で論理削除する。"""
    participation = presentation.participation
    VketCollaboration.objects.select_for_update().get(pk=participation.collaboration_id)
    VketParticipation.objects.select_for_update().get(pk=participation.pk)
    detail = EventDetail.all_objects.filter(pk=presentation.published_event_detail_id).first()
    if detail is None:
        return
    Event.objects.select_for_update().get(pk=detail.event_id)
    detail = EventDetail.all_objects.select_for_update().select_related('event').get(pk=detail.pk)
    if not _detail_belongs_to(participation, detail):
        # 別集会・別の回へ移った詳細は、元の参加の画面から消させない。
        logger.warning('vket_linked_detail_delete_skipped', extra={
            'collaboration_id': participation.collaboration_id, 'participation_id': participation.pk,
            'presentation_id': presentation.pk, 'event_detail_id': detail.pk, 'event_id': detail.event_id,
        })
        return
    if detail.deleted_at is None:
        detail.delete()
        logger.info('vket_linked_detail_deleted', extra={
            'collaboration_id': participation.collaboration_id, 'participation_id': participation.pk,
            'presentation_id': presentation.pk, 'event_detail_id': detail.pk, 'event_id': detail.event_id,
        })


def _detail_belongs_to(participation, detail):
    """詳細の回がこの参加の集会かつこの参加の回か。"""
    from vket.application_link import application_participations
    if detail.event.community_id != participation.community_id:
        return False
    if detail.event_id == participation.published_event_id:
        return True
    return application_participations(detail.event).filter(pk=participation.pk).exists()


@transaction.atomic
def sync_linked_detail_text(
    participation: VketParticipation,
    presentation: VketPresentation,
    *,
    speaker: str,
    theme: str,
) -> bool:
    """申込み画面での発表者・演題変更を、所属確認のうえで公開詳細へ即時反映する。"""
    if not presentation.published_event_detail_id:
        return False
    VketCollaboration.objects.select_for_update().get(pk=participation.collaboration_id)
    VketParticipation.objects.select_for_update().get(pk=participation.pk)
    detail = EventDetail.all_objects.filter(pk=presentation.published_event_detail_id).first()
    if detail is None:
        return False
    Event.objects.select_for_update().get(pk=detail.event_id)
    detail = EventDetail.all_objects.select_for_update().select_related('event').get(pk=detail.pk)
    if detail.deleted_at is not None or detail.status not in ('approved', 'draft'):
        return False
    if not _detail_belongs_to(participation, detail):
        logger.warning('vket_linked_detail_text_sync_skipped', extra={
            'collaboration_id': participation.collaboration_id, 'participation_id': participation.pk,
            'presentation_id': presentation.pk, 'event_detail_id': detail.pk, 'event_id': detail.event_id,
        })
        return False
    dirty_fields = []
    if detail.theme != theme:
        detail.theme = theme
        dirty_fields.append('theme')
    if detail.speaker != speaker:
        detail.speaker = speaker
        dirty_fields.append('speaker')
    if not dirty_fields:
        return False
    detail._vket_publication_sync = True
    try:
        detail.save(update_fields=[*dirty_fields, 'updated_at'])
    finally:
        detail._vket_publication_sync = False
    transaction.on_commit(clear_index_view_cache)
    return True


def matching_publication_detail(event, presentation):
    """別の発表が使っていない同一演題の公開詳細を選ぶ。"""
    key = (_normalized(presentation.speaker), _normalized(presentation.theme))
    candidates = EventDetail.objects.filter(
        event=event, status='approved', detail_type='LT', vket_presentations__isnull=True,
    ).select_for_update(of=('self',)).order_by('pk')
    return next((d for d in candidates if (_normalized(d.speaker), _normalized(d.theme)) == key), None)


def _clear_pending_presentation_deletions(participation: VketParticipation) -> bool:
    """この参加が取り下げた公開発表だけを論理削除し、待機情報を消す。"""
    collaboration = VketCollaboration.objects.select_for_update().get(pk=participation.collaboration_id)
    ids = pending_presentation_deletions(collaboration, participation.pk)
    if not ids:
        return False
    # 他集会の詳細や、再び発表と紐づいた詳細は消さない。
    details = EventDetail.objects.filter(
        pk__in=ids, event__community_id=participation.community_id,
        vket_presentations__isnull=True,
    )
    for detail in details:
        detail.delete()
    settings = dict(collaboration.settings_json)
    pending = dict(settings[PENDING_DELETIONS_KEY])
    pending.pop(str(participation.pk), None)
    if pending:
        settings[PENDING_DELETIONS_KEY] = pending
    else:
        settings.pop(PENDING_DELETIONS_KEY, None)
    collaboration.settings_json = settings
    collaboration.save(update_fields=['settings_json', 'updated_at'])
    participation.collaboration = collaboration
    return True


@transaction.atomic
def apply_pending_presentation_deletions(participation: VketParticipation) -> bool:
    """日程や残りの発表を変更せず、取り下げだけを公開へ反映する。"""
    changed = _clear_pending_presentation_deletions(participation)
    if changed:
        transaction.on_commit(clear_index_view_cache)
    return changed


def _preserve_text_presentation_ids(participation):
    return {p.pk for p in participation.presentations.select_related('published_event_detail')
            if p.published_event_detail_id and not inactive_detail(p)
            and p.published_event_detail.updated_at > p.updated_at
            and (p.theme, p.speaker) != (p.published_event_detail.theme, p.published_event_detail.speaker)}


@transaction.atomic
def confirm_participation_schedule(
    participation: VketParticipation, *, presentation_times=None, use_requested=False,
) -> bool:
    """運営・自動確定共通の日程確定、発表確定、公開同期。変更があれば True。"""
    participation.collaboration = VketCollaboration.objects.select_for_update().get(pk=participation.collaboration_id)
    preserve_ids = _preserve_text_presentation_ids(participation)
    if use_requested:
        participation.confirmed_date = participation.requested_date
        participation.confirmed_start_time = participation.requested_start_time
        participation.confirmed_duration = participation.requested_duration
    else:
        # 運営の調整を翌日の自動確定で希望の値に戻さないよう、確定値を今の希望として写す。
        # 主催者が後から希望を変えた時だけ、次の自動確定で反映される。
        participation.requested_date = participation.confirmed_date
        participation.requested_start_time = participation.confirmed_start_time
        participation.requested_duration = participation.confirmed_duration
    participation.schedule_adjusted_by_admin = not use_requested
    # 確定でリハーサルへ進めるのは、それより前の進捗の時だけ（先の工程へ進んだ参加は巻き戻さない）
    progress_order = [value for value, _ in VketParticipation.Progress.choices]
    rehearsal = VketParticipation.Progress.REHEARSAL
    if progress_order.index(participation.progress) < progress_order.index(rehearsal):
        participation.progress = rehearsal
    participation.schedule_confirmed_at = timezone.now()
    participation.save(update_fields=[
        'lifecycle', 'confirmed_date', 'confirmed_start_time', 'confirmed_duration',
        'requested_date', 'requested_start_time', 'requested_duration',
        'admin_note', 'schedule_adjusted_by_admin', 'progress', 'schedule_confirmed_at', 'updated_at',
    ])
    for presentation in participation.presentations.select_related('published_event_detail'):
        if inactive_detail(presentation):
            continue
        if (
            presentation.status == VketPresentation.Status.SUBMITTED
            and presentation.published_event_detail_id
            and participation.published_event_id
            and presentation.published_event_detail.event_id != participation.published_event_id
        ):
            # 別イベントへ移動された発表を自動確定で元の回へ戻さない。
            continue
        before = (presentation.confirmed_start_time, presentation.status, presentation.requested_start_time)
        # 運営の入力は、従来どおり確定済みのこの参加の発表だけに適用する。
        new_time = (presentation_times or {}).get(presentation.pk)
        if use_requested:
            presentation.confirmed_start_time = presentation.requested_start_time
        elif new_time is not None and presentation.status == VketPresentation.Status.CONFIRMED:
            presentation.confirmed_start_time = new_time
        if use_requested or presentation.status == VketPresentation.Status.DRAFT:
            presentation.status = VketPresentation.Status.CONFIRMED
        update_fields = ['confirmed_start_time', 'status', 'updated_at']
        if not use_requested and presentation.confirmed_start_time is not None:
            # 発表時刻も同じく、運営の調整を今の希望として写す
            presentation.requested_start_time = presentation.confirmed_start_time
            update_fields.append('requested_start_time')
        if before != (presentation.confirmed_start_time, presentation.status, presentation.requested_start_time):
            if presentation.pk in preserve_ids:
                # 既存乖離の保護を次回同期でも維持するため、updated_at を巻き上げず対象列のみ更新する。
                updates = {
                    field_name: getattr(presentation, field_name)
                    for field_name in update_fields
                    if field_name != 'updated_at'
                }
                VketPresentation.objects.filter(pk=presentation.pk).update(**updates)
            else:
                presentation.save(update_fields=update_fields)
    participation._prefetched_objects_cache = {}
    changed = sync_participation_publication(participation, preserve_text_presentation_ids=preserve_ids).changed_index_data
    if changed:
        transaction.on_commit(clear_index_view_cache)
    return changed


@dataclass(frozen=True)
class VketPublicationSyncResult:
    """Vket公開同期の変更有無を返す。"""

    event: Event
    changed_index_data: bool


def _collab_match(event_id, event_date, start_time, *, extra_date=None):
    dates = Q(confirmed_date=event_date)
    if extra_date is not None:
        dates |= Q(confirmed_date=extra_date)
    return Q(published_event_id=event_id) | (
        Q(published_event__isnull=True, confirmed_start_time=start_time) & dates
    )


def _collab_participations(event_id, community_id, event_date, start_time, *, extra_date=None, exclude_draft=False):
    queryset = VketParticipation.objects.filter(
        _collab_match(event_id, event_date, start_time, extra_date=extra_date),
        community_id=community_id,
        lifecycle=VketParticipation.Lifecycle.ACTIVE,
        collaboration__period_start__lte=extra_date if extra_date is not None else event_date,
        collaboration__period_end__gte=extra_date if extra_date is not None else event_date,
    )
    if exclude_draft:
        queryset = queryset.exclude(collaboration__phase=VketCollaboration.Phase.DRAFT)
    return queryset.order_by('-collaboration__period_start', '-id')


def annotate_vket_collab(queryset, event_prefix=''):
    matches = _collab_participations(
        OuterRef(f'{event_prefix}pk'), OuterRef(f'{event_prefix}community_id'),
        OuterRef(f'{event_prefix}date'), OuterRef(f'{event_prefix}start_time'),
        exclude_draft=True,
    )
    return queryset.annotate(_vket_collab_slug=Subquery(matches.values('collaboration__slug')[:1]))


def get_vket_collaboration_slug(event):
    if not event.pk:
        return None
    return _collab_participations(
        event.pk, event.community_id, event.date, event.start_time,
        exclude_draft=True,
    ).values_list('collaboration__slug', flat=True).first()


def get_published_archive_post(settings_json):
    """Vket コラボの settings_json から公開済みのアーカイブ記事（slug, title）を返す。"""
    archive_slug = settings_json.get('archive_news_slug') if isinstance(settings_json, dict) else None
    if not isinstance(archive_slug, str) or not archive_slug:
        return None
    from news.models import Post
    return Post.objects.filter(slug=archive_slug, is_published=True).only('slug', 'title').first()


def get_vket_archive_post_for_event(event):
    """イベントが Vket コラボ対象かつ公開済みアーカイブ記事があれば返す。"""
    if not event.pk:
        return None
    settings_json = _collab_participations(
        event.pk, event.community_id, event.date, event.start_time,
        exclude_draft=True,
    ).values_list('collaboration__settings_json', flat=True).first()
    return get_published_archive_post(settings_json)


def collab_event_match(event, *, date=None) -> Q:
    """イベントがコラボ本体かを判定する VketParticipation 向け条件を返す。

    published_event 一致が本来の判定だが、本番では publication sync が未実施で
    published_event が全件未設定のため、それだけではロックが一切効かない。
    フォールバックとして confirmed 日時一致も本体とみなす（この一致規則は
    _resolve_publication_event が既存 Event を本体として拾う規則と同じ）。

    Args:
        event: Event インスタンス
        date: 追加で本体とみなす日付。移動先日付を渡すと「期間内へ移動して本体になる」
            操作もロック対象にできる（イベントの現在日との OR で判定する）。
    """
    if not event.pk:
        # pk が None だと published_event_id=None が IS NULL に化けて誤判定するため、
        # 未保存イベントは常に不一致（空集合）にする。
        return Q(pk__in=[])
    return _collab_match(event.pk, event.date, event.start_time, extra_date=date)


def get_vket_lock_info(event, *, date=None) -> tuple[bool, str]:
    """Vketコラボ本体のイベントかどうかを判定し、ロックメッセージを返す。

    そのイベント自身がアクティブな VketParticipation のコラボ本体で、
    かつ判定対象日がそのコラボの開催期間内（period_start〜period_end）であれば
    ロック中と判定する。同じ集会の通常イベントは期間内でもロックしない。
    1クエリで判定とメッセージ取得を行う。

    本体判定は published_event 一致、または confirmed 日時一致（下記フォールバック）。

    Args:
        event: Event インスタンス
        date: 判定対象日。省略時はイベントの現在日

    Returns:
        (ロック中か, メッセージ) のタプル。ロックされていない場合は (False, "")
    """
    if not event.pk:
        return False, ""
    # ロック判定に不要な列まで読むと、列追加直後の古いDBスキーマで 500 になりうるため、
    # メッセージ生成に必要な情報だけを取得する（欠損カラム参照による 500 回避）。
    target_date = date or event.date
    participation = (
        _collab_participations(event.pk, event.community_id, event.date, event.start_time, extra_date=target_date)
        .values_list(
            "collaboration__name",
            "collaboration__period_start",
            "collaboration__period_end",
        )
        .first()
    )
    if not participation:
        return False, ""
    collab_name, period_start, period_end = participation
    message = (
        f"「{collab_name}」期間中（{period_start}〜{period_end}）"
        f"のため、日時の変更は運営のみ可能です。"
    )
    return True, message


def is_event_locked_by_vket(event) -> bool:
    """Vketコラボ期間中のイベントかどうかを判定する。

    Args:
        event: Event インスタンス

    Returns:
        True の場合、集会管理者からの日時変更・削除をブロックすべき
    """
    locked, _ = get_vket_lock_info(event)
    return locked


def get_vket_lock_message(event) -> str:
    """ロック中のイベントに対する表示メッセージを返す。

    Args:
        event: Event インスタンス

    Returns:
        ロックメッセージ文字列。ロックされていない場合は空文字列
    """
    _, message = get_vket_lock_info(event)
    return message


def _resolve_publication_event(participation: VketParticipation) -> tuple[Event, bool]:
    existing_event = Event.objects.filter(
        community=participation.community,
        date=participation.confirmed_date,
        start_time=participation.confirmed_start_time,
    ).first()
    if existing_event:
        duration_changed = (
            existing_event.duration != participation.confirmed_duration
        )
        if duration_changed:
            existing_event.duration = participation.confirmed_duration
            existing_event.save(update_fields=["duration"])

        published_event_changed = (
            participation.published_event_id != existing_event.pk
        )
        if published_event_changed:
            participation.published_event = existing_event
            participation.save(update_fields=["published_event", "updated_at"])
        return existing_event, duration_changed or published_event_changed

    weekday = weekday_code(participation.confirmed_date)
    if participation.published_event_id:
        event = participation.published_event
        changed = (
            event.date != participation.confirmed_date
            or event.start_time != participation.confirmed_start_time
            or event.duration != participation.confirmed_duration
            or event.weekday != weekday
        )
        if changed:
            # Vket運営同期はユーザーの例外指定ではないため tombstone を作らない。
            event.date = participation.confirmed_date
            event.start_time = participation.confirmed_start_time
            event.duration = participation.confirmed_duration
            event.weekday = weekday
            event.save(update_fields=["date", "start_time", "duration", "weekday"])
        return event, changed

    # Vket運営同期での新規作成は recurrence の例外指定ではない。
    event = Event.objects.create(
        community=participation.community,
        date=participation.confirmed_date,
        start_time=participation.confirmed_start_time,
        duration=participation.confirmed_duration,
        weekday=weekday,
    )
    participation.published_event = event
    participation.save(update_fields=["published_event", "updated_at"])
    return event, True


@transaction.atomic
def sync_participation_publication(
    participation: VketParticipation, *, preserve_text_presentation_ids=None,
) -> VketPublicationSyncResult:
    """確定済みVket参加を公開用Event/EventDetailへ同期する。"""
    if (
        not participation.confirmed_date
        or not participation.confirmed_start_time
        or not participation.confirmed_duration
    ):
        raise ValueError("confirmed schedule is required for Vket publication sync")

    collaboration = VketCollaboration.objects.select_for_update().get(pk=participation.collaboration_id)
    VketParticipation.objects.select_for_update().get(pk=participation.pk)
    participation.refresh_from_db()
    participation.collaboration = collaboration
    preserve_ids = (_preserve_text_presentation_ids(participation) if preserve_text_presentation_ids is None
                    else preserve_text_presentation_ids)
    deleted_details = _clear_pending_presentation_deletions(participation)
    event, changed_index_data = _resolve_publication_event(participation)
    Event.objects.select_for_update().get(pk=event.pk)
    changed_index_data |= deleted_details

    for presentation in participation.presentations.filter(
        status=VketPresentation.Status.CONFIRMED
    ).select_related("published_event_detail"):
        if inactive_detail(presentation):
            continue
        if is_normal_presentation(presentation) and (
            presentation.published_event_detail_id is None
            or presentation.published_event_detail.event_id != event.pk
        ):
            continue
        detail_defaults = {
            "event": event,
            "applicant": participation.applied_by,
            "theme": presentation.theme,
            "speaker": presentation.speaker,
            "start_time": (
                presentation.confirmed_start_time
                or presentation.requested_start_time
                or participation.confirmed_start_time
            ),
            "duration": presentation.duration,
            "detail_type": "LT",
            "status": "approved",
            "deleted_at": None,
        }

        if presentation.pk in preserve_ids:
            detail_defaults.pop('theme')
            detail_defaults.pop('speaker')
            logger.warning('vket_publication_text_overwrite_preserved', extra={
                'collaboration_id': collaboration.pk, 'participation_id': participation.pk,
                'presentation_id': presentation.pk, 'event_detail_id': presentation.published_event_detail_id,
            })

        # 同じ回が複数コラボに一致する時は、取り込みと同じく既存の詳細を自動で採用しない。
        if not presentation.published_event_detail_id and list(
            application_participations(event).values_list('pk', flat=True)
        ) == [participation.pk]:
            detail = matching_publication_detail(event, presentation)
            if detail is not None:
                presentation.published_event_detail = detail
                presentation.save(update_fields=['published_event_detail', 'updated_at'])
                register_normal_link(participation, presentation, detail)
                changed_index_data = True
                logger.info('vket_publication_detail_linked', extra={
                    'collaboration_id': collaboration.pk, 'participation_id': participation.pk,
                    'presentation_id': presentation.pk, 'event_detail_id': detail.pk, 'event_id': event.pk,
                })

        if presentation.published_event_detail_id:
            detail = presentation.published_event_detail
            dirty_fields = []
            for field_name, value in detail_defaults.items():
                if field_name in {"status", "deleted_at"}:
                    continue
                # applied_by の解除（None化）では既存 applicant を保持する。
                # 担当者が外れても登壇者本人の編集導線を失わせないため。非Noneなら Vket 側を正として上書きする。
                if field_name == "applicant" and (value is None or is_normal_presentation(presentation)):
                    continue
                if field_name in {"event", "applicant"}:
                    current_value = getattr(detail, f"{field_name}_id")
                    expected_value = value.pk if value else None
                else:
                    current_value = getattr(detail, field_name)
                    expected_value = value
                if current_value != expected_value:
                    setattr(detail, field_name, value)
                    dirty_fields.append(field_name)
            if dirty_fields:
                text_fields = [f for f in dirty_fields if f in ('theme', 'speaker')]
                if text_fields:
                    logger.info('vket_publication_text_overwritten', extra={
                        'collaboration_id': collaboration.pk, 'participation_id': participation.pk,
                        'presentation_id': presentation.pk, 'event_detail_id': detail.pk,
                        'changed_fields': text_fields,
                    })
                detail._vket_publication_sync = True
                detail.save(update_fields=[*dirty_fields, "updated_at"])
                detail._vket_publication_sync = False
                changed_index_data = True
        else:
            detail = EventDetail(**detail_defaults)
            detail._vket_publication_sync = True
            detail.save()
            detail._vket_publication_sync = False
            presentation.published_event_detail = detail
            presentation.save(update_fields=["published_event_detail", "updated_at"])
            changed_index_data = True

    previous_duration = event.duration
    if event.pk in application_event_ids(participation.collaboration) or EventDetail.objects.filter(
        pk__in=application_links(participation.collaboration).values(), event=event, status='approved',
    ).exists():
        extend_event(event, participation)
    changed_index_data |= previous_duration != event.duration
    return VketPublicationSyncResult(event=event, changed_index_data=changed_index_data)


@transaction.atomic
def clear_participation_publication(participation: VketParticipation) -> bool:
    """参加の公開EventDetail連携を解除する。Event自体は保持する。"""
    changed = _clear_pending_presentation_deletions(participation)
    changed |= participation.published_event_id is not None
    collaboration = VketCollaboration.objects.select_for_update().get(pk=participation.collaboration_id)
    normal_ids = list(application_links(collaboration).values())
    detail_ids = list(
        participation.presentations.exclude(published_event_detail_id__in=normal_ids).filter(
            published_event_detail__isnull=False,
        ).values_list("published_event_detail_id", flat=True)
    )
    if detail_ids:
        participation.presentations.exclude(published_event_detail_id__in=normal_ids).filter(
            published_event_detail__isnull=False,
        ).update(published_event_detail=None)
        EventDetail.objects.filter(pk__in=detail_ids).delete()
        changed = True

    if participation.published_event_id:
        participation.published_event = None
        participation.save(update_fields=["published_event", "updated_at"])

    return changed
