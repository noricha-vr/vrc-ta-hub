"""Vket の発表を EventDetail に移す（既定は読み取り専用）。"""
import copy
import json
import uuid
from collections import Counter
from contextlib import contextmanager
from unittest.mock import patch

from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models.signals import post_save
from django.utils import timezone

from community.constants import weekday_code
from event.models import Event, EventDetail
from twitter import signals as twitter_signals
from twitter.models import TweetQueue
from vket.application_link import _normalized, is_normal_presentation
from vket.models import VketCollaboration, VketParticipation, VketPresentation
from vket.services import _detail_belongs_to, annotate_vket_collab

KEYS = ('normal_application_links', 'normal_application_event_ids', 'pending_presentation_deletions')


@contextmanager
def suppress_tweet_signals():
    """移行中の EventDetail 保存で意図しない告知キュー作成・生成スレッド起動を起こさない。"""
    receivers = (
        twitter_signals.queue_slide_share_tweet,
        twitter_signals.queue_event_detail_tweet,
    )
    disconnected = []
    for receiver in receivers:
        if post_save.disconnect(receiver, sender=EventDetail):
            disconnected.append(receiver)
    try:
        with patch(
            'twitter.services.tweet_generation.start_tweet_generation',
            side_effect=lambda *args, **kwargs: None,
        ):
            yield
    finally:
        for receiver in disconnected:
            post_save.connect(receiver, sender=EventDetail)


def collab_flags():
    return dict(annotate_vket_collab(
        EventDetail.objects.filter(status='approved'), event_prefix='event__',
    ).values_list('pk', '_vket_collab_slug'))


def active(participation):
    return (participation.lifecycle == VketParticipation.Lifecycle.ACTIVE
            and participation.progress != VketParticipation.Progress.NOT_APPLIED)


def snapshot_settings(collaborations):
    snapshots = {}
    for c in collaborations:
        settings = c.settings_json if isinstance(c.settings_json, dict) else {}
        snapshots[str(c.pk)] = {key: {'present': key in settings, 'value': copy.deepcopy(settings.get(key))}
                                for key in KEYS}
    return snapshots


def inspect(collaborations):
    ids = [c.pk for c in collaborations]
    parts = list(VketParticipation.objects.filter(collaboration_id__in=ids).select_related(
        'collaboration', 'published_event', 'community',
    ).order_by('pk'))
    presentations = list(VketPresentation.objects.filter(participation_id__in=[p.pk for p in parts]).select_related(
        'participation__collaboration', 'participation__published_event', 'published_event_detail__event',
    ).order_by('pk'))
    event_counts = Counter(VketParticipation.objects.exclude(published_event_id=None).values_list('published_event_id', flat=True))
    detail_counts = Counter(VketPresentation.objects.exclude(published_event_detail_id=None).values_list('published_event_detail_id', flat=True))
    result = {key: [] for key in (
        'theme_too_long', 'blocking', 'linked', 'unresolved_empty_applicants', 'duplicate_candidates',
        'skipped', 'missing_events', 'missing_datetime', 'pending_presentation_deletions',
        'schedule_confirmed_at_missing', 'schedule_backfill_candidates', 'create_details', 'is_vket_collab_changed',
    )}
    blocked_parts = set()
    for p in parts:
        reasons = []
        if p.published_event_id and event_counts[p.published_event_id] > 1:
            reasons.append('multiple_participations')
        if p.published_event_id and p.published_event.community_id != p.community_id:
            reasons.append('event_community_mismatch')
        if reasons:
            result['blocking'].append({'participation_id': p.pk, 'event_id': p.published_event_id, 'reasons': reasons})
            blocked_parts.add(p.pk)
        if p.published_event_id and p.schedule_confirmed_at is None:
            result['schedule_confirmed_at_missing'].append(p.pk)
            result['schedule_backfill_candidates'].append(p.pk)
        if active(p) and not p.published_event_id:
            row = {'participation_id': p.pk, 'can_create': bool(p.effective_date and p.effective_start_time)}
            result['missing_events'].append(row)
            if not row['can_create']:
                result['missing_datetime'].append(p.pk)
    for pres in presentations:
        p, d = pres.participation, pres.published_event_detail
        reasons = []
        if d:
            if detail_counts[d.pk] > 1:
                reasons.append('multiple_presentation_links')
            if p.published_event_id and d.event_id != p.published_event_id:
                reasons.append('event_mismatch')
            if d.event.community_id != p.community_id:
                reasons.append('community_mismatch')
        if reasons:
            result['blocking'].append({'presentation_id': pres.pk, 'detail_id': d.pk, 'reasons': reasons})
            blocked_parts.add(p.pk)
    for pres in presentations:
        p, d = pres.participation, pres.published_event_detail
        if d:
            expected_status = 'approved' if pres.status == VketPresentation.Status.CONFIRMED else 'draft'
            expected = {'speaker': pres.speaker, 'theme': pres.theme,
                        'start_time': pres.confirmed_start_time or pres.requested_start_time or (p.published_event.start_time if p.published_event_id else None),
                        'duration': pres.duration, 'deleted_at': None, 'status': expected_status}
            diff = {k: {'presentation': v, 'detail': getattr(d, k)} for k, v in expected.items() if v != getattr(d, k)}
            result['linked'].append({'presentation_id': pres.pk, 'detail_id': d.pk, 'differences': diff})
            if d.deleted_at is None and d.status in ('approved', 'draft') and d.applicant_id is None and p.applied_by_id is None:
                result['unresolved_empty_applicants'].append({'presentation_id': pres.pk, 'detail_id': d.pk})
            continue
        if p.pk in blocked_parts:
            continue
        reason = None
        day = p.published_event.date if p.published_event_id else p.effective_date
        if not active(p):
            reason = 'inactive'
        elif p.collaboration.phase == VketCollaboration.Phase.ARCHIVED or p.collaboration.period_end < timezone.localdate():
            reason = 'ended_collaboration'
        elif day and day < timezone.localdate():
            reason = 'past_event'
        if reason:
            result['skipped'].append({'presentation_id': pres.pk, 'reason': reason})
            continue
        event = p.published_event
        if not event and p.effective_date and p.effective_start_time:
            event = Event.objects.filter(community_id=p.community_id, date=p.effective_date, start_time=p.effective_start_time).first()
        if not event and not (p.effective_date and p.effective_start_time):
            continue
        candidates = []
        if event:
            key = (_normalized(pres.speaker), _normalized(pres.theme))
            candidates = [d.pk for d in EventDetail.objects.filter(event=event, vket_presentations__isnull=True)
                          if (_normalized(d.speaker), _normalized(d.theme)) == key]
        if candidates:
            result['duplicate_candidates'].append({'presentation_id': pres.pk, 'detail_ids': candidates})
            continue
        if len(pres.theme) > 100:
            result['theme_too_long'].append(pres.pk)
        result['create_details'].append(pres.pk)
        if p.applied_by_id is None:
            result['unresolved_empty_applicants'].append({'presentation_id': pres.pk, 'detail_id': None})
    for c in collaborations:
        settings = c.settings_json if isinstance(c.settings_json, dict) else {}
        pending = settings.get('pending_presentation_deletions', {})
        if not isinstance(pending, dict):
            result['pending_presentation_deletions'].append({'collaboration_id': c.pk, 'invalid': pending})
            continue
        for participation_id, detail_ids in pending.items():
            if not isinstance(detail_ids, list):
                result['pending_presentation_deletions'].append({'collaboration_id': c.pk, 'participation_id': participation_id, 'invalid': detail_ids})
                continue
            for detail_id in detail_ids:
                result['pending_presentation_deletions'].append({'collaboration_id': c.pk, 'participation_id': participation_id, 'detail_id': detail_id})
    return result, parts, presentations, blocked_parts


def ready(result):
    return not any(result[k] for k in ('theme_too_long', 'blocking', 'unresolved_empty_applicants',
                   'duplicate_candidates', 'missing_events', 'missing_datetime',
                   'pending_presentation_deletions', 'schedule_confirmed_at_missing',
                   'create_details', 'is_vket_collab_changed'))


class Command(BaseCommand):
    help = 'Vket 発表の移行を検査し、明示指定された場合に適用します。'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--create-missing-events', action='store_true')
        parser.add_argument('--apply-pending-deletions', action='store_true')
        parser.add_argument('--manifest-path')
        parser.add_argument('--collaboration-slug')

    def handle(self, *args, **options):
        if options['dry_run'] and options['apply']:
            raise CommandError('--dry-run と --apply は同時に指定できません')
        apply = options['apply']
        with transaction.atomic():
            query = VketCollaboration.objects.order_by('pk')
            if options['collaboration_slug']:
                query = query.filter(slug=options['collaboration_slug'])
            if apply:
                query = query.select_for_update()
            collaborations = list(query)
            if options['collaboration_slug'] and not collaborations:
                raise CommandError('指定されたコラボが見つかりません')
            before_flags = collab_flags()
            result, parts, presentations, blocked = inspect(collaborations)
            manifest = {'run_id': str(uuid.uuid4()), 'mode': 'apply' if apply else 'dry-run',
                        'executed_at': timezone.now(), 'settings_snapshot': snapshot_settings(collaborations),
                        'created_event_ids': [], 'created_detail_ids': [], 'updated_details': [],
                        'updated_participations': [], 'updated_presentations': [], 'updated_collaborations': [],
                        'soft_deleted_detail_ids': [], 'soft_deleted_details': [], 'blocked_pending_deletions': []}
            if apply and result['theme_too_long']:
                raise CommandError(f"theme_too_long={result['theme_too_long']}; 変更はありません")
            if apply:
                with suppress_tweet_signals():
                    self.apply_changes(options, collaborations, result, parts, presentations, blocked, manifest)
                after, _, _, _ = inspect(collaborations)
                flags = collab_flags()
                after['is_vket_collab_changed'] = [pk for pk in before_flags.keys() & flags.keys()
                                                   if before_flags[pk] != flags[pk]]
                result_after = after
            else:
                result_after = result
            manifest['classifications'] = result
            manifest['post_classifications'] = result_after
            manifest['ready_for_cutover'] = ready(result_after)
            manifest['change_count'] = sum(len(manifest[k]) for k in ('created_event_ids', 'created_detail_ids',
                'updated_details', 'updated_participations', 'updated_presentations', 'updated_collaborations', 'soft_deleted_detail_ids'))
            data = json.dumps(manifest, ensure_ascii=False, indent=2, cls=DjangoJSONEncoder)
            for name, rows in result.items():
                self.stdout.write(f'{name}: count={len(rows)} {json.dumps(rows, ensure_ascii=False, cls=DjangoJSONEncoder)}')
            self.stdout.write(f"is_vket_collab_changed_after={result_after['is_vket_collab_changed']}")
            self.stdout.write(f"ready_for_cutover={manifest['ready_for_cutover']} change_count={manifest['change_count']}")
            if options['manifest_path']:
                try:
                    with open(options['manifest_path'], 'x', encoding='utf-8') as output:
                        output.write(data + '\n')
                except OSError as exc:
                    raise CommandError(f'マニフェストを保存できません: {exc}') from exc
            elif apply:
                self.stdout.write(f'VKET_MIGRATE_MANIFEST_BEGIN\n{data}\nVKET_MIGRATE_MANIFEST_END')

    def apply_changes(self, options, collaborations, result, parts, presentations, blocked, manifest):
        confirmed_before = {p.pk: p.is_schedule_confirmed for p in parts}
        for p in parts:
            if p.pk in blocked:
                continue
            changes = {}
            if (not p.published_event_id and active(p) and options['create_missing_events']
                    and p.effective_date and p.effective_start_time):
                event, created = Event.objects.get_or_create(community_id=p.community_id, date=p.effective_date,
                    start_time=p.effective_start_time, defaults={'weekday': weekday_code(p.effective_date),
                    'duration': p.effective_duration or 60})
                if created:
                    manifest['created_event_ids'].append(event.pk)
                if VketParticipation.objects.filter(published_event=event).exclude(pk=p.pk).exists():
                    if created:
                        raise CommandError('新規開催回に別の参加が紐づきました')
                    continue
                changes['published_event_id'] = {'before': None, 'after': event.pk}
                p.published_event = event
            if p.published_event_id and p.schedule_confirmed_at is None:
                changes['schedule_confirmed_at'] = {'before': None, 'after': timezone.now()}
                p.schedule_confirmed_at = changes['schedule_confirmed_at']['after']
            if changes:
                p.save(update_fields=[key.removesuffix('_id') for key in changes] + ['updated_at'])
                manifest['updated_participations'].append({'id': p.pk, 'fields': changes})
        # 開催回を補完した後、重複候補とブロッキングを再判定する。
        current, _, current_presentations, blocked = inspect(collaborations)
        create_ids = set(current['create_details'])
        for pres in current_presentations:
            p, d = pres.participation, pres.published_event_detail
            if p.pk in blocked:
                continue
            if d and d.deleted_at is None and d.status in ('approved', 'draft'):
                locked_detail = EventDetail.all_objects.select_for_update().get(pk=d.pk)
                if locked_detail.deleted_at is not None or locked_detail.status not in ('approved', 'draft'):
                    continue
                changes = {}
                if locked_detail.applicant_id is None and p.applied_by_id is not None:
                    changes['applicant_id'] = {'before': None, 'after': p.applied_by_id}
                    locked_detail.applicant_id = p.applied_by_id
                if locked_detail.source == '' and not is_normal_presentation(pres):
                    changes['source'] = {'before': '', 'after': 'vket'}
                    locked_detail.source = 'vket'
                if changes:
                    locked_detail._vket_publication_sync = True
                    locked_detail.save(update_fields=[key.removesuffix('_id') for key in changes] + ['updated_at'])
                    manifest['updated_details'].append({'id': locked_detail.pk, 'fields': changes})
            elif not d and pres.pk in create_ids and p.published_event_id:
                detail = EventDetail(event=p.published_event, speaker=pres.speaker, theme=pres.theme,
                    start_time=pres.confirmed_start_time or pres.requested_start_time or p.published_event.start_time,
                    duration=pres.duration, source='vket', applicant_id=p.applied_by_id,
                    status='approved' if confirmed_before[p.pk] and p.collaboration.phase != VketCollaboration.Phase.DRAFT else 'draft')
                detail._vket_publication_sync = True
                detail.save()
                pres.published_event_detail = detail
                pres.save(update_fields=['published_event_detail', 'updated_at'])
                manifest['created_detail_ids'].append(detail.pk)
                manifest['updated_presentations'].append({'id': pres.pk, 'fields': {'published_event_detail_id': {'before': None, 'after': detail.pk}}})
        if options['apply_pending_deletions']:
            for c in collaborations:
                settings = copy.deepcopy(c.settings_json) if isinstance(c.settings_json, dict) else {}
                pending = settings.get('pending_presentation_deletions')
                if not isinstance(pending, dict):
                    continue
                remaining = copy.deepcopy(pending)
                for part_id, ids in pending.items():
                    if not str(part_id).isascii() or not str(part_id).isdigit() or not isinstance(ids, list):
                        continue
                    part = VketParticipation.objects.filter(pk=int(part_id), collaboration=c).first()
                    if not part or part.pk in blocked:
                        continue
                    kept = []
                    for detail_id in ids:
                        if not isinstance(detail_id, int) or isinstance(detail_id, bool) or detail_id <= 0:
                            kept.append(detail_id)
                            continue
                        detail = (
                            EventDetail.all_objects.select_for_update()
                            .select_related('event')
                            .filter(pk=detail_id)
                            .first()
                        )
                        if detail is None:
                            continue
                        if not _detail_belongs_to(part, detail) or detail.vket_presentations.exists():
                            kept.append(detail_id)
                            continue
                        if detail.deleted_at is None:
                            has_recording_review = hasattr(detail, 'recording_review_item')
                            if detail.youtube_url or has_recording_review:
                                kept.append(detail_id)
                                manifest['blocked_pending_deletions'].append({
                                    'detail_id': detail.pk,
                                    'reason': 'has_recording_or_video',
                                    'has_youtube_url': bool(detail.youtube_url),
                                    'has_recording_review': has_recording_review,
                                })
                                continue
                            queues_before = list(
                                TweetQueue.objects.filter(event_detail=detail).values(
                                    'pk', 'tweet_type', 'status', 'scheduled_at', 'generated_text',
                                ).order_by('pk')
                            )
                            detail_before = {
                                'id': detail.pk,
                                'event_id': detail.event_id,
                                'speaker': detail.speaker,
                                'theme': detail.theme,
                                'status': detail.status,
                                'youtube_url': detail.youtube_url,
                                'tweet_queues_before': queues_before,
                            }
                            detail._vket_publication_sync = True
                            detail.soft_delete()
                            manifest['soft_deleted_detail_ids'].append(detail.pk)
                            manifest['soft_deleted_details'].append(detail_before)
                    if kept:
                        remaining[part_id] = kept
                    else:
                        remaining.pop(part_id, None)
                if remaining != pending:
                    if remaining:
                        settings['pending_presentation_deletions'] = remaining
                    else:
                        settings.pop('pending_presentation_deletions', None)
                    c.settings_json = settings
                    c.save(update_fields=['settings_json', 'updated_at'])
                    manifest['updated_collaborations'].append(c.pk)
