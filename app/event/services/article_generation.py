"""記事化 OK の発表の記事を、Cloud Scheduler からの呼び出しごとに少しずつ自動生成する。

生成待ちの印（EventDetail.article_generation_requested_at）は event.signals が付ける。
1 回の呼び出しで処理するのは 1〜2 件だけにし、Cloud Run のタイムアウト内に収める。
"""
from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from functools import partial

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone

from event.material_upload_reminders import get_material_reminder_recipient
from event.models import EventDetail, article_generation_request_values
from event.notifications import (
    article_discord_replaced_by_video_notice,
    get_published_article_for_notification,
    notify_applicant_of_article_published,
    send_discord_notification_for_article,
)
from event.services.content_generation_service import (
    BlogOutput,
    BlogSources,
    collect_blog_sources,
    fetch_transcript,
    generate_blog,
    set_generated_article,
)
from event.services.media_service import ensure_pdf_thumbnail
from website.constants import build_site_url

logger = logging.getLogger(__name__)

NOTIFICATION_BATCH_SIZE = 5
NOTIFICATION_SCAN_LIMIT = 50
NOTIFICATION_TIME_BUDGET_SECONDS = 15

DEFAULT_BATCH_SIZE = 1
MAX_BATCH_SIZE = 2
# 1 件目を終えた時にこれを過ぎていたら 2 件目を始めない。uWSGI の http-timeout（120 秒）内に収める
BATCH_TIME_BUDGET_SECONDS = 30
# 生成に失敗した時に試す回数の上限（これを超えたら諦める）
MAX_ATTEMPTS = 5
# 字幕が付くのを待って見送る回数の上限（約 24 時間分）。失敗とは別に数え、超えたら取れた入力だけで作る
MAX_DEFERRALS = 8
# 失敗・字幕待ちの再試行は 10・20・40・80・160・240... 分後（上限 4 時間）
RETRY_BASE_DELAY = timedelta(minutes=10)
MAX_RETRY_DELAY = timedelta(hours=4)
# 処理中の締切。過ぎても終わっていなければ（プロセスが落ちた等）次の呼び出しで拾い直す
CLAIM_LEASE = timedelta(minutes=15)
CLAIM_SCAN_LIMIT = 50
LAST_ERROR_MAX_LENGTH = 255

GENERATED = 'generated'
DEFERRED = 'deferred'
FAILED = 'failed'
SKIPPED_MANUAL = 'skipped_manual'
SKIPPED = 'skipped'
OUTCOMES = (GENERATED, DEFERRED, FAILED, SKIPPED_MANUAL, SKIPPED)


@dataclass(frozen=True)
class ArticleGenerationResult:
    """1 件の処理結果。応答 JSON とログにそのまま出す。"""

    event_detail_id: int
    outcome: str
    reason: str = ''
    attempts: int = 0
    deferrals: int = 0
    gave_up: bool = False


class ArticleGenerationError(Exception):
    """再試行の対象になる生成の失敗。reason は記録とログに使う短い識別子。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class ArticleGenerationDeferred(ArticleGenerationError):
    """入力がそろうのを待つ（動画の字幕がまだ無い）。失敗ではないので結果は deferred にする。"""


def _monotonic() -> float:
    """経過時間の計測に使う時計（テストで差し替える）。"""
    return time.monotonic()


def process_article_generation_queue(limit: int = DEFAULT_BATCH_SIZE) -> dict:
    """期限の来た生成待ちを古い順に最大 limit 件処理し、件数と結果を返す。

    1 件目を終えた時点で BATCH_TIME_BUDGET_SECONDS を過ぎていたら、2 件目は始めない。
    """
    results: list[ArticleGenerationResult] = []
    started = _monotonic()
    while len(results) < limit:
        if results and _monotonic() - started > BATCH_TIME_BUDGET_SECONDS:
            break
        claimed = _claim_next(timezone.now())
        if claimed is None:
            break
        results.append(_process_one(*claimed))

    counts = {outcome: sum(1 for r in results if r.outcome == outcome) for outcome in OUTCOMES}
    counts['processed'] = len(results)
    counts['pending'] = EventDetail.objects.filter(article_generation_requested_at__isnull=False).count()
    logger.info('article_generation_run', extra={'event_type': 'article_generation_run', **counts})
    return {**counts, 'results': [asdict(result) for result in results]}


def _due_candidates(now: datetime) -> list[tuple[int, datetime | None]]:
    """期限の来た生成待ち（pk, 印の時刻）を古い順に返す（印は lte で絞るので None にはならない）。"""
    return list(
        EventDetail.objects.filter(article_generation_requested_at__lte=now)
        .order_by('article_generation_requested_at', 'pk')
        .values_list('pk', 'article_generation_requested_at')[:CLAIM_SCAN_LIMIT]
    )


def _try_claim(pk: int, requested_at: datetime | None, lease_until: datetime) -> bool:
    """印が変わっていなければ処理中の締切を入れて取る。他の呼び出しと重ならないようにする。"""
    return bool(
        EventDetail.objects.filter(pk=pk, article_generation_requested_at=requested_at).update(
            article_generation_requested_at=lease_until,
            article_generation_attempts=F('article_generation_attempts') + 1,
        )
    )


def _claim_next(now: datetime) -> tuple[int, datetime] | None:
    """期限の来た生成待ちを 1 件取り、（pk, 処理中の締切）を返す。"""
    lease_until = now + CLAIM_LEASE
    for pk, requested_at in _due_candidates(now):
        if _try_claim(pk, requested_at, lease_until):
            return pk, lease_until
    return None


def _process_one(pk: int, lease_until: datetime) -> ArticleGenerationResult:
    """取った 1 件を処理する。DB エラーなど予期しない例外も失敗として記録し、バッチは続ける。"""
    try:
        # 取った直後に論理削除されることもあるので all_objects で読む（削除済みは対象外としてスキップ）
        detail = EventDetail.all_objects.select_related('event__community', 'applicant').get(pk=pk)
        return _process_claimed(detail, lease_until)
    except Exception as error:
        logger.exception(
            'article_generation_error',
            extra={'event_type': 'article_generation_error', 'event_detail_id': pk},
        )
        return _record_unexpected_failure(pk, lease_until, error)


def _process_claimed(detail: EventDetail, lease_until: datetime) -> ArticleGenerationResult:
    """取った 1 件を生成し、結果を記録する。"""
    attempts = detail.article_generation_attempts
    deferrals = detail.article_generation_deferrals
    skip_reason = _skip_reason(detail)
    if skip_reason:
        _release(detail.pk, lease_until, reset_counts=True)
        outcome = SKIPPED_MANUAL if skip_reason == 'manual_edit' else SKIPPED
        return _log_result(detail.pk, attempts, outcome, skip_reason, deferrals=deferrals)
    if attempts > MAX_ATTEMPTS:
        # 処理中にプロセスが落ち続ける等で、締切切れの拾い直しが上限を超えた
        _release(detail.pk, lease_until, error='max_attempts')
        return _log_result(detail.pk, attempts, FAILED, 'max_attempts', gave_up=True)

    # 生成に使う入力。書き込む時に今の入力と比べる（処理中に外された入力で作った記事を書かないため）
    started_inputs = detail.article_sources()
    try:
        blog_output, sources = _generate(detail)
    except ArticleGenerationDeferred as deferral:
        return _schedule_deferral(detail, lease_until, deferral)
    except ArticleGenerationError as error:
        return _schedule_retry(detail.pk, attempts, lease_until, error)
    except Exception as error:
        logger.exception(
            'article_generation_error',
            extra={'event_type': 'article_generation_error', 'event_detail_id': detail.pk},
        )
        return _schedule_retry(detail.pk, attempts, lease_until, _unexpected(error))

    outcome, reason = _store_article(detail.pk, lease_until, blog_output, sources, started_inputs)
    if outcome == GENERATED:
        _after_generated(detail.pk)
    return _log_result(detail.pk, attempts, outcome, reason, deferrals=deferrals)


def _skip_reason(detail: EventDetail) -> str:
    """生成しない理由。生成してよければ空文字。"""
    if not detail.can_generate_in_queue:
        return 'not_eligible'
    state = detail.article_state()
    if state == EventDetail.ArticleState.MANUAL and not detail.slide_generate_requested:
        return 'manual_edit'
    recorded_sources = (detail.article_source_video_id, detail.article_source_slide_name)
    if state == EventDetail.ArticleState.AUTO and detail.article_sources() == recorded_sources:
        # 今ある入力はすべて使って作ってある
        return 'unchanged'
    return ''


def _generate(detail: EventDetail) -> tuple[BlogOutput, BlogSources]:
    """その時点で揃っている字幕と PDF をすべて使って記事を作る。

    字幕を先に取り、動画があるのに字幕がまだ無い時は、PDF を読まずに MAX_DEFERRALS 回まで待つ
    （それを過ぎたら取れた入力だけで作る）。取った字幕は渡して、取り直さない。
    """
    from event.services.youtube_service import TranscriptFetchError

    try:
        transcript = fetch_transcript(detail)
    except TranscriptFetchError as err:
        raise ArticleGenerationError(f'transcript_api_error:{err}') from err
    if detail.video_id and not transcript and detail.article_generation_deferrals < MAX_DEFERRALS:
        raise ArticleGenerationDeferred('waiting_for_transcript')
    sources = collect_blog_sources(detail, transcript)
    if not sources.has_text:
        # 文字の無い PDF など。入力無しでは記事を作らない
        raise ArticleGenerationError('no_source_text')
    blog_output = generate_blog(detail, model=settings.GEMINI_MODEL, sources=sources)
    if not blog_output.title:
        raise ArticleGenerationError('empty_output')
    return blog_output, sources


def _store_article(pk: int, lease_until: datetime, blog_output: BlogOutput,
                   sources: BlogSources, started_inputs: tuple[str, str]) -> tuple[str, str]:
    """生成した記事を書き込む。処理中に編集・同意の変更・入力の変更・論理削除があれば書かない。

    入力を外しただけの保存では印が付き直らないので、生成に使った入力（started_inputs）と今の入力も比べる。
    違えば書かずに生成待ちへ戻し、次の呼び出しで今の入力で作り直す。
    """
    with transaction.atomic():
        current = EventDetail.all_objects.select_for_update().get(pk=pk)
        if current.article_generation_requested_at != lease_until:
            # 処理中に新しい入力が来た（次の呼び出しで作り直す）か、手動の生成で印が外れた
            return SKIPPED, 'superseded'
        if not current.can_generate_in_queue:
            _release(pk, lease_until, reset_counts=True)
            return SKIPPED, 'not_eligible'
        if current.article_state() == EventDetail.ArticleState.MANUAL and not current.slide_generate_requested:
            _release(pk, lease_until, reset_counts=True)
            return SKIPPED_MANUAL, 'manual_edit'
        if current.article_sources() != started_inputs:
            _requeue(pk, lease_until)
            return SKIPPED, 'inputs_changed'
        current.slide_generate_article_hash = ''
        update_fields = set_generated_article(current, blog_output, sources.used_sources)
        current.save(update_fields=[*update_fields, 'slide_generate_article_hash'])
    return GENERATED, ''


def _after_generated(pk: int) -> None:
    """書き込みが確定した後に、PDF のサムネイルを作り、最初の 1 回だけ発表者に知らせる。

    サムネイルはストレージに書くので、結果がスキップになった時に孤児にならないようここで作る。
    ここでの失敗は記事の保存を覆さない（ログに残して続ける）。
    """
    try:
        detail = EventDetail.all_objects.select_related('event__community', 'applicant').get(pk=pk)
    except Exception:
        logger.exception(
            'article_after_generation_failed',
            extra={'event_type': 'article_after_generation_failed', 'event_detail_id': pk},
        )
        return
    try:
        if not detail.thumbnail_image:
            ensure_pdf_thumbnail(detail, save=True)
    except Exception:
        logger.exception(
            'article_thumbnail_failed',
            extra={'event_type': 'article_thumbnail_failed', 'event_detail_id': pk},
        )
    _notify_first_time(pk)


def schedule_article_notification_on_approval(detail: EventDetail) -> None:
    """承認前の行ロック中に、発表終了前なら待機し、終了後ならコミット後の通知担当を決める。

    pending を確認した承認トランザクション内で、status を変える前に呼ぶ。
    通知日時があれば承認前の作成メールなので Discord だけ、なければ公開メールも送る。
    どちらも日時を入れ直して担当を引き取り、生成側のメール失敗で通知済みの印が消えないようにする。
    生成側の通知日時の取得も同じ行ロックで待つ。
    """
    if detail.status != 'pending' or detail.article_state() == EventDetail.ArticleState.NONE:
        return
    if not EventDetail.all_objects.filter(EventDetail.article_notifiable_q(), pk=detail.pk).exists():
        return
    claimed_at = timezone.now()
    if not detail.is_presentation_ended(claimed_at):
        EventDetail.all_objects.filter(pk=detail.pk).update(article_notification_pending_since=claimed_at)
        detail.article_notification_pending_since = claimed_at
        return
    previous_notified_at = detail.article_published_notified_at
    send_email = previous_notified_at is None
    EventDetail.all_objects.filter(pk=detail.pk).update(
        article_published_notified_at=claimed_at, article_notification_pending_since=None,
    )
    detail.article_notification_pending_since = None
    detail.article_published_notified_at = claimed_at
    transaction.on_commit(
        partial(_send_article_approval_notification, detail.pk, claimed_at, send_email, previous_notified_at)
    )


def process_scheduled_article_notifications(limit: int = NOTIFICATION_BATCH_SIZE) -> dict:
    """発表が終了した通知待ちを取得し、送信の担当を確定してから知らせる。"""
    counts = {'sent': 0, 'skipped': 0, 'waiting': 0, 'failed': 0, 'processed': 0}
    now = timezone.now()
    started = _monotonic()
    last_pending_since = None
    last_pk = None
    scanned = 0
    while counts['processed'] < limit:
        if scanned and _monotonic() - started >= NOTIFICATION_TIME_BUDGET_SECONDS:
            break
        queryset = (
            EventDetail.all_objects.filter(
                article_notification_pending_since__isnull=False,
                event__date__lte=timezone.localdate(now),
            )
            .select_related('event__community', 'applicant')
            .order_by('article_notification_pending_since', 'pk')
        )
        if last_pending_since is not None:
            queryset = queryset.filter(
                Q(article_notification_pending_since__gt=last_pending_since)
                | Q(article_notification_pending_since=last_pending_since, pk__gt=last_pk)
            )
        candidates = list(queryset[:NOTIFICATION_SCAN_LIMIT])
        if not candidates:
            break
        for detail in candidates:
            if counts['processed'] >= limit:
                break
            if scanned and _monotonic() - started >= NOTIFICATION_TIME_BUDGET_SECONDS:
                break
            scanned += 1
            last_pending_since = detail.article_notification_pending_since
            last_pk = detail.pk
            if not detail.is_presentation_ended(now):
                counts['waiting'] += 1
                continue
            pk = detail.pk
            claimed_at = None
            try:
                with transaction.atomic():
                    locked = (
                        EventDetail.all_objects.select_for_update(of=('self',))
                        .select_related('event__community', 'applicant').get(pk=pk)
                    )
                    if locked.article_notification_pending_since is None:
                        continue
                    if (
                        not EventDetail.all_objects.filter(
                            EventDetail.article_notifiable_q(), pk=pk, status='approved',
                        ).exists()
                        or locked.article_state() == EventDetail.ArticleState.NONE
                    ):
                        EventDetail.all_objects.filter(pk=pk).update(article_notification_pending_since=None)
                        counts['skipped'] += 1
                        counts['processed'] += 1
                        continue
                    if not locked.is_presentation_ended(now):
                        counts['waiting'] += 1
                        continue
                    previous_notified_at = locked.article_published_notified_at
                    pending_since = locked.article_notification_pending_since
                    send_email = previous_notified_at is None
                    claimed_at = timezone.now()
                    EventDetail.all_objects.filter(pk=pk).update(
                        article_notification_pending_since=None, article_published_notified_at=claimed_at,
                    )
                    recipient = get_material_reminder_recipient(locked) if send_email else None
                published_detail = get_published_article_for_notification(pk)
                if published_detail is None:
                    _release_claim(pk, claimed_at)
                    counts['skipped'] += 1
                elif not published_detail.is_presentation_ended():
                    _defer_claim(
                        pk, claimed_at,
                        restore_notified_at=previous_notified_at, pending_since=pending_since,
                    )
                    counts['waiting'] += 1
                    continue
                else:
                    sent = True
                    if send_email:
                        sent = _send_published_notification(published_detail, recipient)
                    elif not article_discord_replaced_by_video_notice(published_detail):
                        edit_url = build_site_url(reverse('account:lt_application_edit', kwargs={'pk': pk}))
                        article_url = build_site_url(reverse('event:detail', kwargs={'pk': pk}))
                        sent = send_discord_notification_for_article(published_detail, edit_url, article_url)
                    if sent:
                        counts['sent'] += 1
                    else:
                        _release_claim(pk, claimed_at)
                        counts['failed'] += 1
            except Exception:
                logger.exception('article_scheduled_notification_failed', extra={
                    'event_type': 'article_scheduled_notification_failed', 'event_detail_id': pk,
                })
                if claimed_at is not None:
                    _release_claim(pk, claimed_at)
                counts['failed'] += 1
            counts['processed'] += 1
        if len(candidates) < NOTIFICATION_SCAN_LIMIT:
            break
    counts['pending'] = EventDetail.all_objects.filter(article_notification_pending_since__isnull=False).count()
    logger.info('article_scheduled_notifications_run', extra={
        'event_type': 'article_scheduled_notifications_run', **counts,
    })
    return counts


def _release_claim(pk: int, claimed_at: datetime) -> None:
    """自分が入れた通知日時の時だけ戻し、後で記事を作り直した時に知らせられるようにする。"""
    EventDetail.all_objects.filter(
        pk=pk, article_published_notified_at=claimed_at,
    ).update(article_published_notified_at=None)


def _defer_claim(
    pk: int,
    claimed_at: datetime,
    *,
    restore_notified_at: datetime | None = None,
    pending_since: datetime | None = None,
) -> None:
    """送信直前に延期を検知した時、自分が入れた通知日時だけ戻して通知待ちへ戻す。"""
    EventDetail.all_objects.filter(
        pk=pk, article_published_notified_at=claimed_at,
    ).update(
        article_published_notified_at=restore_notified_at,
        article_notification_pending_since=pending_since or timezone.now(),
    )


def _send_article_approval_notification(
    pk: int,
    claimed_at: datetime,
    send_email: bool,
    previous_notified_at: datetime | None = None,
) -> None:
    """承認時に決めた担当で送る。送る直前の同意・公開状態と記事本文を読み直す。

    送る条件を満たさず見送った時は、承認時に取った担当を戻す（作成メール済みの記事も、
    後で記事を作り直した時に公開のメールと Discord で知らせられるように）。
    """
    try:
        detail = get_published_article_for_notification(pk)
        if detail is None:
            _release_claim(pk, claimed_at)
            return
        if not detail.is_presentation_ended():
            _defer_claim(pk, claimed_at, restore_notified_at=previous_notified_at)
            return
        if send_email:
            recipient = get_material_reminder_recipient(detail)
            # 宛先の取得の間に変わることがあるので、メールを送る直前にも読み直す。
            detail = get_published_article_for_notification(pk)
            if detail is None:
                _release_claim(pk, claimed_at)
                return
            if not detail.is_presentation_ended():
                _defer_claim(pk, claimed_at, restore_notified_at=previous_notified_at)
                return
            if not _send_published_notification(detail, recipient):
                _release_claim(pk, claimed_at)
        elif not article_discord_replaced_by_video_notice(detail):
            edit_url = build_site_url(reverse('account:lt_application_edit', kwargs={'pk': pk}))
            article_url = build_site_url(reverse('event:detail', kwargs={'pk': pk}))
            if not send_discord_notification_for_article(detail, edit_url, article_url):
                # 送れなかった時は担当を戻し、後で記事を作り直した時に公開を知らせられるようにする
                _release_claim(pk, claimed_at)
    except Exception:
        logger.exception(
            'article_approval_notification_failed',
            extra={'event_type': 'article_approval_notification_failed', 'event_detail_id': pk},
        )


def _notify_first_time(pk: int) -> None:
    """発表者（Vket 由来の発表は申し込んだ人）に、最初の 1 回だけ記事の公開を知らせる。

    サムネイルを作る間に NG・却下・論理削除へ変わることがあるので、送る直前に読み直した行で
    宛先と本文を決め、通知日時を入れる UPDATE も今の公開の条件（記事化 OK・却下でない・削除されていない）
    を満たす時だけ通す。宛先が無い時は通知日時を入れない（後で宛先ができた時に知らせられるように）。
    先に通知日時を入れた 1 件だけが送る（作り直しや重なった呼び出しでは送らない）。
    取得後に通知対象でなくなった時やメールを送れなかった時は、自分の通知日時だけを戻す。
    承認側が引き継いだ通知日時は消さず、作り直した時の重複通知を防ぐ。
    """
    try:
        detail = EventDetail.all_objects.filter(
            EventDetail.article_notifiable_q(), pk=pk,
        ).select_related('event__community', 'applicant').first()
        if detail is None or detail.article_state() == EventDetail.ArticleState.NONE:
            return
        recipient = get_material_reminder_recipient(detail)
        has_email = bool(recipient and recipient.email)
        if not has_email and detail.status != 'approved':
            logger.warning(
                'article_published_notification_skipped',
                extra={'event_type': 'article_published_notification_skipped', 'event_detail_id': pk},
            )
            return
        notified_at = timezone.now()
        if detail.status == 'approved' and not detail.is_presentation_ended(notified_at):
            with transaction.atomic():
                EventDetail.all_objects.filter(
                    EventDetail.article_notifiable_q(), pk=pk, status='approved',
                    article_published_notified_at__isnull=True,
                ).update(article_notification_pending_since=notified_at)
            logger.info('article_published_notification_deferred', extra={
                'event_type': 'article_published_notification_deferred', 'event_detail_id': pk,
            })
            return
        with transaction.atomic():
            first_time = EventDetail.all_objects.filter(
                EventDetail.article_notifiable_q(), pk=pk, article_published_notified_at__isnull=True,
            ).update(article_published_notified_at=notified_at, article_notification_pending_since=None)
            if not first_time:
                return
            # UPDATE が取った行ロック中に読み直す。承認前の取得なら作成メールだけを送り、
            # 承認後の取得なら公開メールと Discord を送る（取得前の status は使わない）。
            detail = EventDetail.all_objects.filter(
                EventDetail.article_notifiable_q(), pk=pk,
            ).select_related('event__community', 'applicant').first()
            if detail is None or detail.article_state() == EventDetail.ArticleState.NONE:
                EventDetail.all_objects.filter(
                    pk=pk, article_published_notified_at=notified_at,
                ).update(article_published_notified_at=None)
                return
            if detail.status == 'approved' and not detail.is_presentation_ended(notified_at):
                EventDetail.all_objects.filter(pk=pk, article_published_notified_at=notified_at).update(
                    article_published_notified_at=None, article_notification_pending_since=notified_at,
                )
                return
            recipient = get_material_reminder_recipient(detail)
            claimed_status = detail.status
        try:
            detail = EventDetail.all_objects.filter(
                EventDetail.article_notifiable_q(), pk=pk,
            ).select_related('event__community', 'applicant').first()
            if (
                detail is None
                or detail.article_state() == EventDetail.ArticleState.NONE
                or detail.status != claimed_status
            ):
                _release_claim(pk, notified_at)
                return
            if detail.status == 'approved' and not detail.is_presentation_ended():
                _defer_claim(pk, notified_at)
                return
            if not _send_published_notification(detail, recipient):
                _release_claim(pk, notified_at)
        except Exception:
            _release_claim(pk, notified_at)
            raise
    except Exception:
        logger.exception(
            'article_published_notification_failed',
            extra={'event_type': 'article_published_notification_failed', 'event_detail_id': pk},
        )


def _send_published_notification(detail: EventDetail, recipient) -> bool:
    """記事の公開を知らせる。メールを送れた時だけ True（SMTP の一時的な失敗などは False）。"""
    try:
        return notify_applicant_of_article_published(detail, recipient)
    except Exception:
        logger.exception(
            'article_published_notification_failed',
            extra={'event_type': 'article_published_notification_failed', 'event_detail_id': detail.pk},
        )
        return False


def _unexpected(error: Exception) -> ArticleGenerationError:
    """予期しない例外を、記録用の短い識別子を持つ失敗に変える（メッセージは記録しない）。"""
    return ArticleGenerationError(f'error:{type(error).__name__}')


def _record_unexpected_failure(pk: int, lease_until: datetime, error: Exception) -> ArticleGenerationResult:
    """処理の途中で例外が出た 1 件を失敗として記録する。DB 自体が使えない時は締切切れで拾い直される。"""
    try:
        attempts = (
            EventDetail.all_objects.filter(pk=pk)
            .values_list('article_generation_attempts', flat=True)
            .first()
        ) or 0
        return _schedule_retry(pk, attempts, lease_until, _unexpected(error))
    except Exception:
        logger.exception(
            'article_generation_failure_not_recorded',
            extra={'event_type': 'article_generation_failure_not_recorded', 'event_detail_id': pk},
        )
        return _log_result(pk, 0, FAILED, _unexpected(error).reason)


def _retry_at(count: int) -> datetime:
    """count 回目（1 始まり）の後の再試行の時刻。10・20・40・80... 分（上限 4 時間）。"""
    delay: timedelta = min(RETRY_BASE_DELAY * (2 ** max(count - 1, 0)), MAX_RETRY_DELAY)
    return timezone.now() + delay


def _schedule_retry(pk: int, attempts: int, lease_until: datetime,
                    error: ArticleGenerationError) -> ArticleGenerationResult:
    """失敗を記録し、上限までは間を空けて再試行する。上限に達したら印を外す。"""
    gave_up = attempts >= MAX_ATTEMPTS
    EventDetail.all_objects.filter(pk=pk, article_generation_requested_at=lease_until).update(
        article_generation_requested_at=None if gave_up else _retry_at(attempts),
        article_generation_last_error=error.reason[:LAST_ERROR_MAX_LENGTH],
    )
    return _log_result(pk, attempts, FAILED, error.reason, gave_up=gave_up)


def _schedule_deferral(detail: EventDetail, lease_until: datetime,
                       deferral: ArticleGenerationDeferred) -> ArticleGenerationResult:
    """字幕待ちを記録し、間を空けて試し直す。

    見送りは失敗に数えない（取った時に足した試行回数を戻し、見送りの回数を足す）。
    失敗とは別に数えるので、字幕を待った後の本当の生成で失敗しても、すぐには諦めない。
    """
    deferrals = detail.article_generation_deferrals + 1
    EventDetail.all_objects.filter(pk=detail.pk, article_generation_requested_at=lease_until).update(
        article_generation_requested_at=_retry_at(deferrals),
        article_generation_attempts=F('article_generation_attempts') - 1,
        article_generation_deferrals=F('article_generation_deferrals') + 1,
        article_generation_last_error=deferral.reason[:LAST_ERROR_MAX_LENGTH],
    )
    attempts = detail.article_generation_attempts - 1
    return _log_result(detail.pk, attempts, DEFERRED, deferral.reason, deferrals=deferrals)


def _requeue(pk: int, lease_until: datetime) -> None:
    """生成待ちに戻す（次の呼び出しですぐ拾う）。処理中の締切が自分の入れたものの時だけ。

    入力が変わったための作り直しなので、新しく印を付けた時と同じく試行・見送りの回数は数え直す。
    """
    EventDetail.all_objects.filter(pk=pk, article_generation_requested_at=lease_until).update(
        **article_generation_request_values(),
    )


def _release(pk: int, lease_until: datetime, *, error: str = '', reset_counts: bool = False) -> None:
    """生成待ちの印を外す。処理中の締切が自分の入れたものの時だけ（新しい印は残す）。"""
    fields: dict = {'article_generation_requested_at': None}
    if error:
        fields['article_generation_last_error'] = error
    if reset_counts:
        fields['article_generation_attempts'] = 0
        fields['article_generation_deferrals'] = 0
    EventDetail.all_objects.filter(pk=pk, article_generation_requested_at=lease_until).update(**fields)


def _log_result(pk: int, attempts: int, outcome: str, reason: str = '', *,
                deferrals: int = 0, gave_up: bool = False) -> ArticleGenerationResult:
    """1 件の結果を構造化ログに出して返す。"""
    result = ArticleGenerationResult(
        event_detail_id=pk,
        outcome=outcome,
        reason=reason,
        attempts=attempts,
        deferrals=deferrals,
        gave_up=gave_up,
    )
    log = logger.warning if outcome == FAILED else logger.info
    log('article_generation_result', extra={'event_type': 'article_generation_result', **asdict(result)})
    return result
