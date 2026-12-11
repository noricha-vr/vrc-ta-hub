"""発表終了までの記事公開通知の待機と、通知担当の競合を検証する。"""
from datetime import datetime, time, timedelta
from unittest.mock import patch

from django.db import connection, transaction
from django.db.models import QuerySet
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from event.models import Event, EventDetail
from event import notifications
from event.notifications import notify_applicant_of_result
from event.services import article_generation as service
from event.services.content_generation_service import BlogOutput, BlogSources, _with_sources
from tests.factories import make_community, make_event, make_event_detail, make_user


@override_settings(TIME_ZONE='Asia/Tokyo', REQUEST_TOKEN='test-token')
class ArticleNotificationDelayTest(TestCase):
    def setUp(self):
        self.mail = self.enterContext(patch('event.notifications.send_mail', return_value=1))
        self.discord = self.enterContext(patch('event.notifications.post_discord_webhook'))
        self.applicant = make_user()
        self.event = make_event(
            make_community(webhook_url='https://discord.invalid/offline-test'),
            event_date=timezone.localdate(),
        )
        self.detail = make_event_detail(
            self.event, status='approved', applicant=self.applicant,
            article_consent=EventDetail.ArticleConsent.OK,
            h1='発表の記事', contents='記事の本文', start_time=time(22), duration=30,
        )
        self.before = self.detail.end_at - timedelta(minutes=1)
        self.ended = self.detail.end_at

    def _generate_notification(self, now=None):
        with patch.object(service.timezone, 'now', return_value=now or self.before):
            service._notify_first_time(self.detail.pk)
        self.detail.refresh_from_db()

    def _run(self, now=None, **kwargs):
        with patch.object(service.timezone, 'now', return_value=now or self.ended):
            return service.process_scheduled_article_notifications(**kwargs)

    def _approve(self, *, emailed=False):
        EventDetail.all_objects.filter(pk=self.detail.pk).update(
            status='pending', article_published_notified_at=self.before if emailed else None,
        )
        self.detail.refresh_from_db()
        with patch.object(service.timezone, 'now', return_value=self.before):
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    service.schedule_article_notification_on_approval(self.detail)
                    self.detail.status = 'approved'
                    self.detail.save(update_fields=['status'])
            notify_applicant_of_result(self.detail)
        self.detail.refresh_from_db()

    def test_generation_defers_then_sends_email_and_discord_exactly_once(self):
        self._generate_notification()
        self.assertEqual(self.detail.article_notification_pending_since, self.before)
        self.assertIsNone(self.detail.article_published_notified_at)
        self.mail.assert_not_called()
        self.discord.assert_not_called()
        self.assertEqual(self._run(self.before)['waiting'], 1)
        self.assertEqual(self._run()['sent'], 1)
        self.assertEqual(self._run()['processed'], 0)
        self.mail.assert_called_once()
        self.discord.assert_called_once()
        self.detail.refresh_from_db()
        self.assertIsNone(self.detail.article_notification_pending_since)
        self.assertEqual(self.detail.article_published_notified_at, self.ended)

    def test_generation_queue_stores_article_and_defers_notification(self):
        EventDetail.all_objects.filter(pk=self.detail.pk).update(
            h1='', contents='', slide_file='slide/presentation.pdf',
            article_generation_requested_at=self.before - timedelta(minutes=1),
        )
        sources = BlogSources(transcript='', pdf_content='資料の文章', pdf_url='', slide_name='slide/presentation.pdf')
        output = _with_sources(BlogOutput(title='記事', text='生成された本文', meta_description='要約'), sources)
        with (
            patch.object(service, '_generate', return_value=(output, sources)),
            patch.object(service, 'ensure_pdf_thumbnail', return_value=False),
            patch.object(service.timezone, 'now', return_value=self.before),
        ):
            self.assertEqual(service.process_article_generation_queue()['generated'], 1)
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.h1, '記事')
        self.assertIsNotNone(self.detail.article_notification_pending_since)
        self.assertIsNone(self.detail.article_published_notified_at)
        self.mail.assert_not_called()
        self.discord.assert_not_called()

    def test_no_email_still_defers_and_sends_discord(self):
        EventDetail.all_objects.filter(pk=self.detail.pk).update(applicant=None)
        self._generate_notification()
        self.assertIsNotNone(self.detail.article_notification_pending_since)
        self.discord.assert_not_called()
        self.assertEqual(self._run()['sent'], 1)
        self.mail.assert_not_called()
        self.discord.assert_called_once()

    def test_approval_defers_and_omits_publication_block_with_or_without_creation_email(self):
        for emailed in (False, True):
            with self.subTest(emailed=emailed):
                self.mail.reset_mock()
                self.discord.reset_mock()
                self._approve(emailed=emailed)
                self.assertEqual(self.detail.article_notification_pending_since, self.before)
                self.assertEqual(self.detail.article_published_notified_at, self.before if emailed else None)
                self.mail.assert_called_once()
                self.assertIn('承認されました', self.mail.call_args.kwargs['subject'])
                self.assertNotIn('記事も公開しました', self.mail.call_args.kwargs['html_message'])
                self.discord.assert_called_once()
                self.assertIn('発表申請が承認されました', self.discord.call_args.args[1]['embeds'][0]['title'])
                self.mail.reset_mock()
                self.discord.reset_mock()
                self.assertEqual(self._run()['sent'], 1)
                self.assertEqual(self._run()['sent'], 0)
                self.assertEqual(self.mail.call_count, 0 if emailed else 1)
                self.discord.assert_called_once()

    def test_pending_creation_email_still_sends_immediately(self):
        EventDetail.all_objects.filter(pk=self.detail.pk).update(status='pending')
        self._generate_notification()
        self.mail.assert_called_once()
        self.assertIn('作成しました', self.mail.call_args.kwargs['subject'])
        self.discord.assert_not_called()
        self.assertIsNone(self.detail.article_notification_pending_since)
        self.assertEqual(self.detail.article_published_notified_at, self.before)

    def test_midnight_boundary(self):
        self.detail.start_time = time(23, 45)
        self.detail.duration = 30
        self.detail.save(update_fields=['start_time', 'duration'])
        expected = timezone.make_aware(datetime.combine(self.event.date + timedelta(days=1), time(0, 15)))
        self.assertEqual(self.detail.end_at, expected)
        self.assertFalse(self.detail.is_presentation_ended(expected - timedelta(minutes=1)))
        self.assertTrue(self.detail.is_presentation_ended(expected))
        self._generate_notification(self.before)
        self.assertEqual(self._run(expected - timedelta(minutes=1))['waiting'], 1)
        self.assertEqual(self._run(expected)['sent'], 1)

    def test_bulk_schedule_changes_are_followed_without_signals(self):
        self._generate_notification()
        EventDetail.all_objects.filter(pk=self.detail.pk).update(duration=60)
        self.assertEqual(self._run()['waiting'], 1)
        Event.objects.filter(pk=self.event.pk).update(date=self.event.date + timedelta(days=1))
        self.assertEqual(self._run()['processed'], 0)
        Event.objects.filter(pk=self.event.pk).update(date=self.event.date - timedelta(days=1))
        self.assertEqual(self._run()['sent'], 1)
        self.discord.assert_called_once()

    def test_no_longer_eligible_is_cleared_without_sending(self):
        for changes in (
            {'article_consent': EventDetail.ArticleConsent.NG}, {'status': 'rejected'},
            {'deleted_at': self.before}, {'h1': '', 'contents': ''},
        ):
            with self.subTest(changes=changes):
                EventDetail.all_objects.filter(pk=self.detail.pk).update(
                    article_consent=EventDetail.ArticleConsent.OK, status='approved', deleted_at=None,
                    h1='記事', contents='本文', article_notification_pending_since=self.before,
                )
                EventDetail.all_objects.filter(pk=self.detail.pk).update(**changes)
                self.assertEqual(self._run()['skipped'], 1)
                self.detail.refresh_from_db()
                self.assertIsNone(self.detail.article_notification_pending_since)
        self.mail.assert_not_called()
        self.discord.assert_not_called()

    def test_old_article_without_pending_marker_is_not_picked_up(self):
        Event.objects.filter(pk=self.event.pk).update(date=self.event.date - timedelta(days=30))
        self.assertEqual(self._run()['pending'], 0)
        self.assertEqual(self._run()['processed'], 0)
        self.mail.assert_not_called()
        self.discord.assert_not_called()

    def test_stale_full_save_does_not_restore_cleared_marker(self):
        self._generate_notification()
        stale = EventDetail.all_objects.get(pk=self.detail.pk)
        self.assertEqual(self._run()['sent'], 1)
        stale.additional_info = '補足'
        stale.save()
        stale.refresh_from_db()
        self.assertIsNone(stale.article_notification_pending_since)
        self.assertEqual(stale.article_published_notified_at, self.ended)
        self.assertEqual(self._run()['processed'], 0)
        self.discord.assert_called_once()

    def test_regeneration_claim_between_scan_and_lock_sends_only_once(self):
        self._generate_notification()
        original = QuerySet.select_for_update

        def regenerate(queryset, *args, **kwargs):
            self.assertTrue(connection.in_atomic_block)
            self.assertEqual(kwargs, {'of': ('self',)})
            service._notify_first_time(self.detail.pk)
            return original(queryset, *args, **kwargs)

        with patch.object(QuerySet, 'select_for_update', autospec=True, side_effect=regenerate):
            self.assertEqual(self._run()['sent'], 0)
        self.mail.assert_called_once()
        self.discord.assert_called_once()
        self.detail.refresh_from_db()
        self.assertIsNone(self.detail.article_notification_pending_since)

    def test_regeneration_after_scheduler_claim_sends_only_once(self):
        self._generate_notification()
        original = service.get_published_article_for_notification

        def regenerate(pk):
            service._notify_first_time(pk)
            return original(pk)

        with patch.object(service, 'get_published_article_for_notification', side_effect=regenerate):
            self.assertEqual(self._run()['sent'], 1)
        self.discord.assert_called_once()
        self.mail.assert_called_once()

    def test_concurrent_worker_that_cleared_marker_is_not_reclaimed(self):
        self._generate_notification()
        original = QuerySet.select_for_update

        def process_first(queryset, *args, **kwargs):
            with patch.object(QuerySet, 'select_for_update', original):
                self.assertEqual(service.process_scheduled_article_notifications()['sent'], 1)
            return original(queryset, *args, **kwargs)

        with patch.object(QuerySet, 'select_for_update', autospec=True, side_effect=process_first):
            self.assertEqual(self._run()['sent'], 0)
        self.discord.assert_called_once()

    def test_schedule_moved_later_before_lock_keeps_pending(self):
        self._generate_notification()
        original = QuerySet.select_for_update

        def postpone(queryset, *args, **kwargs):
            EventDetail.all_objects.filter(pk=self.detail.pk).update(duration=60)
            return original(queryset, *args, **kwargs)

        with patch.object(QuerySet, 'select_for_update', autospec=True, side_effect=postpone):
            self.assertEqual(self._run()['waiting'], 1)
        self.detail.refresh_from_db()
        self.assertIsNotNone(self.detail.article_notification_pending_since)
        self.discord.assert_not_called()

    def test_immediate_approval_clears_pending_marker_in_instance_and_database(self):
        EventDetail.all_objects.filter(pk=self.detail.pk).update(
            status='pending', article_notification_pending_since=self.before,
        )
        self.detail.refresh_from_db()
        with patch.object(service.timezone, 'now', return_value=self.ended):
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                service.schedule_article_notification_on_approval(self.detail)
        self.assertEqual(len(callbacks), 1)
        self.assertIsNone(self.detail.article_notification_pending_since)
        self.detail.refresh_from_db()
        self.assertIsNone(self.detail.article_notification_pending_since)
        self.assertEqual(self.detail.article_published_notified_at, self.ended)

    def test_failure_releases_own_claim_and_continues(self):
        self._generate_notification()
        other = make_event_detail(
            self.event, status='approved', applicant=self.applicant,
            article_consent=EventDetail.ArticleConsent.OK, h1='記事', contents='本文',
            start_time=time(22), article_notification_pending_since=self.before + timedelta(seconds=1),
        )
        with patch.object(service, '_send_published_notification', side_effect=[False, True]):
            result = self._run()
        self.assertEqual((result['failed'], result['sent'], result['processed']), (1, 1, 2))
        self.detail.refresh_from_db()
        other.refresh_from_db()
        self.assertIsNone(self.detail.article_published_notified_at)
        self.assertIsNotNone(other.article_published_notified_at)

    def test_recheck_before_sending_releases_claim_without_sending(self):
        self._generate_notification()
        with patch.object(service, 'get_published_article_for_notification', return_value=None):
            self.assertEqual(self._run()['skipped'], 1)
        self.detail.refresh_from_db()
        self.assertIsNone(self.detail.article_published_notified_at)
        self.mail.assert_not_called()
        self.discord.assert_not_called()

    def test_discord_only_failure_and_exception_release_claim(self):
        for side_effect in (None, RuntimeError('offline failure')):
            with self.subTest(side_effect=side_effect):
                EventDetail.all_objects.filter(pk=self.detail.pk).update(
                    article_notification_pending_since=self.before,
                    article_published_notified_at=self.before,
                )
                with patch.object(
                    service, 'send_discord_notification_for_article', return_value=False, side_effect=side_effect,
                ):
                    self.assertEqual(self._run()['failed'], 1)
                self.detail.refresh_from_db()
                self.assertIsNone(self.detail.article_published_notified_at)
        self.mail.assert_not_called()

    def test_video_notice_replaces_discord_only_notification(self):
        EventDetail.all_objects.filter(pk=self.detail.pk).update(
            article_notification_pending_since=self.before, article_published_notified_at=self.before,
        )
        with patch.object(service, 'article_discord_replaced_by_video_notice', return_value=True):
            self.assertEqual(self._run()['sent'], 1)
        self.discord.assert_not_called()
        self.mail.assert_not_called()

    def test_waiting_candidates_do_not_consume_batch_limit_or_write(self):
        self._generate_notification()
        EventDetail.all_objects.filter(pk=self.detail.pk).update(start_time=time(21), duration=120)
        make_event_detail(
            self.event, status='approved', applicant=self.applicant,
            article_consent=EventDetail.ArticleConsent.OK, h1='記事', contents='本文',
            start_time=time(21, 30), article_notification_pending_since=self.before + timedelta(seconds=1),
        )
        result = self._run(limit=1)
        self.assertEqual((result['waiting'], result['sent'], result['processed']), (1, 1, 1))
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.article_notification_pending_since, self.before)
        self.assertIsNone(self.detail.article_published_notified_at)

    def test_postponed_after_claim_in_scheduled_notification_defers_without_sending(self):
        self._generate_notification()
        original = service.get_published_article_for_notification

        def postpone_on_recheck(pk):
            EventDetail.all_objects.filter(pk=pk).update(duration=60)
            return original(pk)

        with patch.object(service, 'get_published_article_for_notification', side_effect=postpone_on_recheck):
            result = self._run()
        self.assertEqual((result['waiting'], result['sent'], result['processed']), (1, 0, 0))
        self.detail.refresh_from_db()
        self.assertIsNone(self.detail.article_published_notified_at)
        self.assertEqual(self.detail.article_notification_pending_since, self.before)
        self.mail.assert_not_called()
        self.discord.assert_not_called()

    def test_postponed_after_approval_claim_restores_previous_notified_at_and_defers(self):
        EventDetail.all_objects.filter(pk=self.detail.pk).update(
            status='approved', article_published_notified_at=self.ended,
        )
        EventDetail.all_objects.filter(pk=self.detail.pk).update(duration=60)
        with patch.object(service.timezone, 'now', return_value=self.ended):
            service._send_article_approval_notification(
                self.detail.pk, self.ended, send_email=False, previous_notified_at=self.before,
            )
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.article_published_notified_at, self.before)
        self.assertEqual(self.detail.article_notification_pending_since, self.ended)
        self.mail.assert_not_called()
        self.discord.assert_not_called()

    def test_postponed_during_email_send_defers_discord_notification(self):
        self.detail.refresh_from_db()
        original = notifications.get_published_article_for_notification

        def postpone_before_discord(pk):
            EventDetail.all_objects.filter(pk=pk).update(duration=60)
            return original(pk)

        with (
            patch.object(notifications, 'get_published_article_for_notification', side_effect=postpone_before_discord),
            patch.object(notifications.timezone, 'now', return_value=self.ended),
            patch.object(service.timezone, 'now', return_value=self.ended),
        ):
            sent = notifications.notify_applicant_of_article_published(self.detail, self.applicant)
        self.assertTrue(sent)
        self.mail.assert_called_once()
        self.discord.assert_not_called()
        self.detail.refresh_from_db()
        self.assertIsNotNone(self.detail.article_notification_pending_since)

    def test_midnight_rollover_start_time_counts_as_next_day(self):
        late_event = make_event(self.event.community, event_date=self.event.date, start_time=time(23, 50), duration=90)
        detail = make_event_detail(
            late_event, status='approved', applicant=self.applicant,
            article_consent=EventDetail.ArticleConsent.OK, h1='記事', contents='本文',
            start_time=time(0, 20), duration=30,
        )
        tz = timezone.get_default_timezone()
        next_day = self.event.date + timedelta(days=1)
        self.assertEqual(detail.end_at, timezone.make_aware(datetime.combine(next_day, time(0, 50)), tz))
        self.assertFalse(detail.is_presentation_ended(timezone.make_aware(datetime.combine(self.event.date, time(23, 55)), tz)))
        self.assertFalse(detail.is_presentation_ended(timezone.make_aware(datetime.combine(next_day, time(0, 49)), tz)))
        self.assertTrue(detail.is_presentation_ended(timezone.make_aware(datetime.combine(next_day, time(0, 50)), tz)))

    def test_keyset_pagination_reaches_ended_candidate_beyond_scan_limit(self):
        EventDetail.all_objects.bulk_create([
            EventDetail(
                event=self.event, start_time=time(23, 45), article_notification_pending_since=self.before,
            ) for _ in range(service.NOTIFICATION_SCAN_LIMIT)
        ])
        EventDetail.all_objects.filter(pk=self.detail.pk).update(
            article_notification_pending_since=self.before + timedelta(minutes=1),
        )
        result = self._run(limit=1)
        self.assertEqual(result['waiting'], service.NOTIFICATION_SCAN_LIMIT)
        self.assertEqual(result['sent'], 1)
        self.assertEqual(result['processed'], 1)
        self.assertEqual(result['pending'], service.NOTIFICATION_SCAN_LIMIT)
        self.detail.refresh_from_db()
        self.assertIsNone(self.detail.article_notification_pending_since)
        self.discord.assert_called_once()

    def test_batch_limit_and_time_budget(self):
        self._generate_notification()
        make_event_detail(
            self.event, status='approved', applicant=self.applicant,
            article_consent=EventDetail.ArticleConsent.OK, h1='記事', contents='本文',
            start_time=time(21), article_notification_pending_since=self.before,
        )
        with patch.object(service, '_monotonic', side_effect=[0, 15]):
            result = self._run()
        self.assertEqual((result['processed'], result['pending']), (1, 1))
        self.assertEqual(self._run(limit=0)['processed'], 0)
        self.assertEqual(self._run(limit=1)['processed'], 1)

    def test_scheduler_endpoint_processes_notification_once(self):
        self._generate_notification()
        with (
            patch('event.views.article_generation.process_article_generation_queue', return_value={'processed': 0}),
            patch('event.views.article_generation.process_slide_fetch_queue', return_value={'processed': 0}),
            patch.object(service.timezone, 'now', return_value=self.ended),
        ):
            for sent in (1, 0):
                response = self.client.get(reverse('event:run_article_generation'), HTTP_REQUEST_TOKEN='test-token')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['article_notifications']['sent'], sent)
        self.discord.assert_called_once()

    def test_scheduler_endpoint_notification_error_keeps_queue_results(self):
        with (
            patch('event.views.article_generation.process_article_generation_queue', return_value={'generated': 1}),
            patch('event.views.article_generation.process_slide_fetch_queue', return_value={'processed': 1}),
            patch('event.views.article_generation.process_scheduled_article_notifications', side_effect=RuntimeError),
        ):
            response = self.client.get(reverse('event:run_article_generation'), HTTP_REQUEST_TOKEN='test-token')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['generated'], 1)
        self.assertEqual(response.json()['slide_fetch'], {'processed': 1})
        self.assertEqual(response.json()['article_notifications'], {'processed': 0, 'error': 'internal'})
