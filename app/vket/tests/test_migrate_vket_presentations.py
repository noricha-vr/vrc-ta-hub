import json
import tempfile
from datetime import time, timedelta
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from community.constants import weekday_code
from event.models import Event, EventDetail
from tests.factories import make_community, make_event, make_event_detail, make_user
from twitter.models import TweetQueue
from vket.models import VketCollaboration, VketParticipation, VketPresentation

COMMAND = 'migrate_vket_presentations_to_event_details'


class MigrateVketPresentationsTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.community = make_community(owner=self.user)
        self.today = timezone.localdate()
        self.day = self.today + timedelta(days=3)
        self.collab = VketCollaboration.objects.create(
            slug='test-collab', name='Test', phase='locked', period_start=self.today,
            period_end=self.today + timedelta(days=10), registration_deadline=self.today,
            lt_deadline=self.today,
        )
        self.event = make_event(self.community, event_date=self.day, start_time=time(21))
        self.part = VketParticipation.objects.create(
            collaboration=self.collab, community=self.community, progress='applied', applied_by=self.user,
            published_event=self.event, confirmed_date=self.day, confirmed_start_time=time(21), confirmed_duration=60,
        )

    def presentation(self, **kwargs):
        return VketPresentation.objects.create(participation=self.part, speaker='Speaker', theme='Theme', **kwargs)

    def run_command(self, *args, **kwargs):
        output = StringIO()
        call_command(COMMAND, *args, stdout=output, **kwargs)
        return output.getvalue()

    def manifest(self, output):
        return json.loads(output.split('VKET_MIGRATE_MANIFEST_BEGIN\n')[1].split('\nVKET_MIGRATE_MANIFEST_END')[0])

    def test_dry_run_is_read_only_and_conflicting_options_fail(self):
        pres = self.presentation()
        before = list(EventDetail.all_objects.values())
        output = self.run_command()
        self.assertIn('create_details: count=1', output)
        self.assertIn('ready_for_cutover=', output)
        self.assertEqual(before, list(EventDetail.all_objects.values()))
        pres.refresh_from_db()
        self.part.refresh_from_db()
        self.assertIsNone(pres.published_event_detail_id)
        self.assertIsNone(self.part.schedule_confirmed_at)
        with self.assertRaises(CommandError):
            self.run_command('--dry-run', '--apply')

    def test_long_theme_aborts_before_any_changes(self):
        pres = self.presentation()
        VketPresentation.objects.filter(pk=pres.pk).update(theme='x' * 101)
        with self.assertRaises(CommandError):
            self.run_command('--apply')
        self.part.refresh_from_db()
        self.assertIsNone(self.part.schedule_confirmed_at)
        self.assertFalse(EventDetail.objects.exists())

    def test_creation_manifest_and_second_run_are_idempotent(self):
        pres = self.presentation(requested_start_time=time(21, 15))
        first = self.manifest(self.run_command('--apply'))
        pres.refresh_from_db()
        self.assertEqual(pres.published_event_detail.start_time, time(21, 15))
        self.assertEqual(pres.published_event_detail.status, 'approved')
        self.assertEqual(pres.published_event_detail.source, 'vket')
        self.assertEqual(VketPresentation.objects.count(), 1)
        self.assertEqual(first['created_detail_ids'], [pres.published_event_detail_id])
        self.assertEqual(first['classifications']['schedule_confirmed_at_missing'], [self.part.pk])
        self.assertEqual(first['post_classifications']['is_vket_collab_changed'], [])
        self.assertEqual(self.manifest(self.run_command('--apply'))['change_count'], 0)

    def test_existing_detail_is_authoritative_and_fills_missing_fields(self):
        detail = make_event_detail(self.event, status='draft', theme='Authoritative', speaker='Original')
        pres = self.presentation(published_event_detail=detail)
        data = self.manifest(self.run_command('--apply'))
        detail.refresh_from_db()
        self.assertEqual((detail.theme, detail.speaker), ('Authoritative', 'Original'))
        self.assertEqual(detail.applicant_id, self.user.pk)
        self.assertEqual(detail.source, 'vket')
        self.assertIn('theme', data['classifications']['linked'][0]['differences'])
        self.assertEqual(data['updated_details'][0]['fields']['source'], {'before': '', 'after': 'vket'})
        self.assertEqual(pres.published_event_detail_id, detail.pk)

    def test_normal_source_and_unresolved_applicant(self):
        detail = make_event_detail(self.event, status='draft')
        pres = self.presentation(published_event_detail=detail)
        self.collab.settings_json = {'normal_application_links': {str(pres.pk): detail.pk}}
        self.collab.save(update_fields=['settings_json'])
        self.part.applied_by = None
        self.part.save(update_fields=['applied_by'])
        data = self.manifest(self.run_command('--apply'))
        detail.refresh_from_db()
        self.assertEqual(detail.source, '')
        self.assertFalse(data['ready_for_cutover'])
        self.assertEqual(data['post_classifications']['unresolved_empty_applicants'][0]['detail_id'], detail.pk)

    def test_duplicate_candidate_is_not_created(self):
        detail = make_event_detail(self.event, status='draft', theme='Ｔｈｅｍｅ', speaker='Speaker')
        pres = self.presentation()
        data = self.manifest(self.run_command('--apply'))
        pres.refresh_from_db()
        self.assertIsNone(pres.published_event_detail_id)
        self.assertEqual(data['post_classifications']['duplicate_candidates'][0]['detail_ids'], [detail.pk])
        self.assertFalse(data['ready_for_cutover'])

    def test_blocking_event_and_detail_links(self):
        pres = self.presentation()
        other = VketCollaboration.objects.create(
            slug='other', name='Other', period_start=self.today, period_end=self.day,
            registration_deadline=self.today, lt_deadline=self.today,
        )
        VketParticipation.objects.create(collaboration=other, community=self.community, published_event=self.event)
        detail = make_event_detail(self.event, status='draft')
        VketPresentation.objects.filter(pk=pres.pk).update(published_event_detail=detail)
        VketPresentation.objects.create(participation=self.part, published_event_detail=detail)
        data = self.manifest(self.run_command('--apply'))
        reasons = [reason for row in data['classifications']['blocking'] for reason in row['reasons']]
        self.assertIn('multiple_participations', reasons)
        self.assertIn('multiple_presentation_links', reasons)
        detail.refresh_from_db()
        self.assertEqual(detail.source, '')
        self.assertFalse(data['ready_for_cutover'])

    def test_mismatched_parent_and_community_block(self):
        other_community = make_community(name='Other')
        other_event = make_event(other_community, event_date=self.day)
        detail = make_event_detail(other_event, status='draft')
        self.presentation(published_event_detail=detail)
        data = self.manifest(self.run_command('--apply'))
        reasons = data['classifications']['blocking'][0]['reasons']
        self.assertIn('event_mismatch', reasons)
        self.assertIn('community_mismatch', reasons)

    def test_missing_event_reuse_and_new_weekday(self):
        self.part.published_event = None
        self.part.save(update_fields=['published_event'])
        self.presentation()
        data = self.manifest(self.run_command('--apply', '--create-missing-events'))
        self.part.refresh_from_db()
        self.assertEqual(self.part.published_event_id, self.event.pk)
        self.assertEqual(data['created_event_ids'], [])
        community = make_community(name='New')
        part = VketParticipation.objects.create(
            collaboration=self.collab, community=community, progress='applied', applied_by=self.user,
            requested_date=self.day, requested_start_time=time(20), requested_duration=45,
        )
        self.run_command('--apply', '--create-missing-events')
        part.refresh_from_db()
        self.assertEqual(part.published_event.weekday, weekday_code(self.day))
        self.assertEqual(part.published_event.duration, 45)

    def test_missing_datetime_and_skipped_past_or_inactive(self):
        self.part.published_event = None
        self.part.confirmed_date = self.part.confirmed_start_time = self.part.confirmed_duration = None
        self.part.save(update_fields=['published_event', 'confirmed_date', 'confirmed_start_time', 'confirmed_duration'])
        self.presentation()
        output = self.run_command('--apply', '--create-missing-events')
        self.assertIn('missing_datetime: count=1', output)
        self.assertIn('ready_for_cutover=False', output)
        self.part.published_event = self.event
        self.part.lifecycle = 'withdrawn'
        self.part.save(update_fields=['published_event', 'lifecycle'])
        self.assertIn('inactive', self.run_command())
        self.part.lifecycle = 'active'
        self.part.save(update_fields=['lifecycle'])
        Event.objects.filter(pk=self.event.pk).update(date=self.today - timedelta(days=1))
        self.assertIn('past_event', self.run_command())

    def test_pending_deletion_on_collaboration_without_presentations_and_manifest_file(self):
        detail = make_event_detail(self.event, status='draft')
        self.collab.settings_json = {'pending_presentation_deletions': {str(self.part.pk): [detail.pk]},
                                     'normal_application_event_ids': [self.event.pk], 'other': 'kept'}
        self.collab.save(update_fields=['settings_json'])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'manifest.json'
            self.run_command('--apply', '--apply-pending-deletions', '--manifest-path', str(path))
            data = json.loads(path.read_text())
        detail.refresh_from_db()
        self.collab.refresh_from_db()
        self.assertIsNotNone(detail.deleted_at)
        self.assertEqual(data['soft_deleted_detail_ids'], [detail.pk])
        self.assertEqual(data['settings_snapshot'][str(self.collab.pk)]['pending_presentation_deletions']['value'],
                         {str(self.part.pk): [detail.pk]})
        self.assertEqual(self.collab.settings_json['other'], 'kept')
        self.assertNotIn('pending_presentation_deletions', self.collab.settings_json)

    def test_apply_suppresses_tweet_queue_for_created_approved_detail(self):
        self.presentation()
        data = self.manifest(self.run_command('--apply'))
        self.assertEqual(len(data['created_detail_ids']), 1)
        detail = EventDetail.objects.get(pk=data['created_detail_ids'][0])
        self.assertEqual(detail.status, 'approved')
        self.assertEqual(TweetQueue.objects.filter(event_detail=detail).count(), 0)

    def test_create_missing_events_is_idempotent_with_schedule_confirmed_at(self):
        community = make_community(name='MissingEventCommunity')
        part = VketParticipation.objects.create(
            collaboration=self.collab, community=community, progress='applied', applied_by=self.user,
            requested_date=self.day, requested_start_time=time(20), requested_duration=45,
        )
        first = self.manifest(self.run_command('--apply', '--create-missing-events'))
        part.refresh_from_db()
        self.assertIsNotNone(part.published_event_id)
        self.assertIsNotNone(part.schedule_confirmed_at)
        self.assertTrue(first['ready_for_cutover'])
        second = self.manifest(self.run_command('--apply', '--create-missing-events'))
        self.assertEqual(second['change_count'], 0)
        self.assertTrue(second['ready_for_cutover'])

    def test_pending_deletion_skips_detail_moved_to_another_event(self):
        other_event = make_event(self.community, event_date=self.day + timedelta(days=2), start_time=time(21))
        moved_detail = make_event_detail(other_event, status='approved', theme='別開催回へ移動済みの発表')
        self.collab.settings_json = {'pending_presentation_deletions': {str(self.part.pk): [moved_detail.pk]}}
        self.collab.save(update_fields=['settings_json'])
        data = self.manifest(self.run_command('--apply', '--apply-pending-deletions'))
        moved_detail.refresh_from_db()
        self.assertIsNone(moved_detail.deleted_at)
        self.assertEqual(data['soft_deleted_detail_ids'], [])
        self.collab.refresh_from_db()
        self.assertEqual(
            self.collab.settings_json['pending_presentation_deletions'][str(self.part.pk)],
            [moved_detail.pk],
        )

    def test_pending_deletion_records_queue_snapshot_and_blocks_video_detail(self):
        detail_with_queue = make_event_detail(self.event, status='approved', theme='キュー付き削除対象')
        queue = TweetQueue.objects.create(
            tweet_type='lt',
            community=self.community,
            event=self.event,
            event_detail=detail_with_queue,
            status='ready',
            generated_text='未投稿テキスト',
            scheduled_at=timezone.now() + timedelta(hours=1),
        )
        video_detail = make_event_detail(
            self.event, status='approved', theme='動画付き削除対象',
            youtube_url='https://www.youtube.com/watch?v=abcdefghijk',
        )
        self.collab.settings_json = {
            'pending_presentation_deletions': {str(self.part.pk): [detail_with_queue.pk, video_detail.pk]},
        }
        self.collab.save(update_fields=['settings_json'])
        data = self.manifest(self.run_command('--apply', '--apply-pending-deletions'))
        detail_with_queue.refresh_from_db()
        video_detail.refresh_from_db()
        self.assertIsNotNone(detail_with_queue.deleted_at)
        self.assertIsNone(video_detail.deleted_at)
        self.assertEqual(data['soft_deleted_detail_ids'], [detail_with_queue.pk])
        self.assertEqual(data['soft_deleted_details'][0]['id'], detail_with_queue.pk)
        self.assertIn(
            queue.pk,
            [q['pk'] for q in data['soft_deleted_details'][0]['tweet_queues_before']],
        )
        self.assertEqual(data['blocked_pending_deletions'][0]['detail_id'], video_detail.pk)
        self.collab.refresh_from_db()
        self.assertEqual(
            self.collab.settings_json['pending_presentation_deletions'][str(self.part.pk)],
            [video_detail.pk],
        )

    def test_applicant_backfill_does_not_overwrite_concurrent_speaker_link(self):
        speaker_user = make_user(user_name='concurrent-speaker', email='concurrent-speaker@example.com')
        detail = make_event_detail(self.event, status='approved', applicant=None, theme='同時紐づけテスト')
        self.presentation(published_event_detail=detail)

        from vket.management.commands import migrate_vket_presentations_to_event_details as cmd_mod
        original_inspect = cmd_mod.inspect
        injected = {'done': False}

        def inspect_then_link(collaborations):
            res = original_inspect(collaborations)
            if not injected['done']:
                injected['done'] = True
                EventDetail.all_objects.filter(pk=detail.pk).update(applicant=speaker_user)
            return res

        from unittest.mock import patch
        with patch.object(cmd_mod, 'inspect', side_effect=inspect_then_link):
            self.run_command('--apply')
        detail.refresh_from_db()
        self.assertEqual(detail.applicant_id, speaker_user.pk)
