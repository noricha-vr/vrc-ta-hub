from datetime import time, timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from analytics.models import PageAnalytics
from analytics.path_resolver import resolve_page_path
from analytics.services import get_post_publish_series
from api_v1.serializers import EventDetailWriteSerializer
from event import notifications
from event.material_upload_reminders import iter_material_upload_reminder_targets
from event.models import EventDetail
from event.services.content_generation_service import generate_blog
from event.services.lt_schedule import next_lt_start_time
from event.services.recording_ops.article_status import resolve_machine_article_status
from event.services.recording_ops.locks import is_recording_consent_valid
from event.services.slide_source import _eligible, process_slide_fetch_queue
from tests.factories import (
    make_community,
    make_community_member,
    make_discord_linked_user,
    make_event,
    make_event_detail,
    make_user,
)
from twitter.models import TweetQueue
from user_account.models import APIKey
from vket.application_link import application_warnings
from vket.models import VketCollaboration, VketParticipation, VketPresentation


@override_settings(DISCORD_AUTH_REQUIRED=False)
class DraftVisibilityTest(TestCase):
    def setUp(self):
        self.owner = make_user(user_name='draft-owner', email='draft-owner@example.com')
        self.other = make_user(user_name='draft-other', email='draft-other@example.com')
        self.community = make_community(
            owner=self.owner,
            recording_allowed=True,
            webhook_url='https://discord.com/api/webhooks/synthetic/test',
        )
        self.event = make_event(self.community, event_date=timezone.localdate() + timedelta(days=3))
        self.draft = make_event_detail(
            self.event, status='draft', applicant=self.owner, theme='秘密の発表DRAFT999',
            speaker='非公開の発表者DRAFT', start_time=time(22, 0), duration=30,
            article_consent=EventDetail.ArticleConsent.OK,
            youtube_url='https://www.youtube.com/watch?v=abcdefghijk',
            slide_url='https://speakerdeck.com/test/draft-slide',
            slide_fetch_url='https://speakerdeck.com/test/draft-slide',
            slide_fetch_status='pending', article_generation_requested_at=timezone.now(),
        )

    def test_public_pages_and_sitemap_do_not_expose_draft(self):
        self.assertNotIn(self.draft, EventDetail.objects.published())
        self.assertEqual(self.client.get(reverse('event:detail', args=[self.draft.pk])).status_code, 404)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse('event:detail', args=[self.draft.pk])).status_code, 404)
        self.client.logout()

        for url in (
            reverse('ta_hub:index'),
            reverse('event:list'),
            reverse('sitemap:sitemap'),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
            self.assertNotContains(response, self.draft.theme)
            self.assertNotContains(response, reverse('event:detail', args=[self.draft.pk]))

    def test_public_and_authenticated_apis_exclude_draft(self):
        api_client = APIClient()
        public_list = api_client.get(reverse('eventdetail-list'))
        self.assertEqual(public_list.status_code, 200)
        self.assertNotIn(self.draft.theme, public_list.content.decode('utf-8'))
        self.assertEqual(api_client.get(reverse('eventdetail-detail', args=[self.draft.pk])).status_code, 404)

        api_client.force_authenticate(user=self.owner)
        auth_list = api_client.get(reverse('event-detail-api-list'))
        self.assertEqual(auth_list.status_code, 200)
        self.assertNotIn(self.draft.theme, auth_list.content.decode('utf-8'))
        self.assertEqual(api_client.get(reverse('event-detail-api-detail', args=[self.draft.pk])).status_code, 404)

        admin = make_user(
            user_name='draft-review-admin', email='draft-admin@example.com', is_superuser=True, is_staff=True,
        )
        discord_owner = make_discord_linked_user(
            user_name='draft-discord-owner', email='draft-discord@example.com', discord_uid='123456789012345678',
        )
        make_community_member(self.community, discord_owner, role='owner')
        _, raw_key = APIKey.create_with_raw_key(user=admin, name='審査テスト')
        review_client = APIClient()
        review_client.credentials(HTTP_X_API_KEY=raw_key)
        review_resp = review_client.post(
            reverse('event-detail-api-review', args=[self.draft.pk]),
            {'decision': 'approved', 'discord_id': '123456789012345678'},
            format='json',
        )
        self.assertEqual(review_resp.status_code, 404)

        article_status_resp = review_client.get(
            reverse('recording-ops-article-status'),
            {'ids': str(self.draft.pk)},
        )
        self.assertEqual(article_status_resp.status_code, 200)
        self.assertEqual(article_status_resp.json(), {'items': {}})

    def test_owner_sees_draft_without_normal_actions_and_with_vket_link(self):
        collab = VketCollaboration.objects.create(
            slug='2026-draft-test',
            name='テストコラボ',
            phase=VketCollaboration.Phase.LT_COLLECTION,
            period_start=self.event.date - timedelta(days=1),
            period_end=self.event.date + timedelta(days=1),
            registration_deadline=self.event.date - timedelta(days=1),
            lt_deadline=self.event.date,
        )
        participation = VketParticipation.objects.create(
            collaboration=collab,
            community=self.community,
            applied_by=self.owner,
            published_event=self.event,
        )
        VketPresentation.objects.create(
            participation=participation,
            speaker=self.draft.speaker,
            theme=self.draft.theme,
            published_event_detail=self.draft,
        )
        self.client.force_login(self.owner)
        response = self.client.get(reverse('event:my_list'))
        self.assertContains(response, '公開前')
        vket_apply_url = reverse('vket:apply', args=[collab.pk])
        self.assertContains(response, vket_apply_url)
        vket_apply_resp = self.client.get(vket_apply_url)
        self.assertEqual(vket_apply_resp.status_code, 200)
        self.assertContains(vket_apply_resp, self.draft.theme)

        vket_status_resp = self.client.get(reverse('vket:status', args=[collab.pk]))
        self.assertEqual(vket_status_resp.status_code, 200)
        self.assertContains(vket_status_resp, vket_apply_url)
        self.assertNotContains(vket_status_resp, reverse('event:detail_update', args=[self.draft.pk]))
        self.assertNotContains(response, reverse('event:detail_update', args=[self.draft.pk]))
        self.assertNotContains(response, reverse('event:detail_delete', args=[self.draft.pk]))
        self.assertNotContains(response, reverse('event:generate_blog', args=[self.draft.pk]))
        self.assertEqual(self.client.get(reverse('event:detail_update', args=[self.draft.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('event:detail_delete', args=[self.draft.pk])).status_code, 404)

        detail = self.client.get(reverse('event:detail', args=[self.draft.pk]))
        self.assertContains(detail, 'この発表は公開前です。')
        self.assertNotContains(detail, reverse('event:detail_update', args=[self.draft.pk]))
        self.assertContains(detail, reverse('community:detail', args=[self.community.pk]))
        self.assertFalse(detail.context['can_tweet_event'])
        self.assertFalse(detail.context['can_generate_article'])

        applications = self.client.get(reverse('account:lt_application_list'))
        self.assertNotContains(applications, self.draft.theme)
        self.assertEqual(self.client.get(reverse('account:lt_application_edit', args=[self.draft.pk])).status_code, 404)

    def test_analytics_ranking_and_path_resolver_exclude_draft(self):
        self.assertIsNone(resolve_page_path(f'/event/detail/{self.draft.pk}/'))
        published = make_event_detail(self.event, status='approved', theme='公開済み')
        self.assertIsNotNone(resolve_page_path(f'/event/detail/{published.pk}/'))
        for detail, views in ((self.draft, 100), (published, 1)):
            PageAnalytics.objects.create(
                community=self.community, content_type=PageAnalytics.ContentType.EVENT_DETAIL,
                object_id=detail.pk, page_path=f'/event/detail/{detail.pk}/',
                date=self.event.date, pv=views, source_medium='test', campaign='test',
            )
        data = get_post_publish_series([self.community.pk], top_n=1)
        self.assertEqual(len(data['datasets']), 1)
        self.assertIn('公開済み', data['datasets'][0]['label'])

    def test_generation_slide_fetch_reminders_notifications_recording_and_queue_reject_draft(self):
        self.assertFalse(self.draft.can_auto_generate_article)
        self.assertFalse(EventDetail.all_objects.filter(EventDetail.article_notifiable_q(), pk=self.draft.pk).exists())
        self.assertFalse(is_recording_consent_valid(self.draft))
        self.assertFalse(_eligible(self.draft))
        self.assertEqual(resolve_machine_article_status(self.draft)['state'], 'not_applicable')

        # スライド取得キューは fetch を実行せず pending をリセットする
        with patch('event.services.slide_source.fetch_slide_pdf') as fetch_pdf:
            process_slide_fetch_queue()
            fetch_pdf.assert_not_called()
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.slide_fetch_status, '')

        # 資料アップロードリマインド対象から除外される
        draft_no_slide = make_event_detail(self.event, status='draft', theme='資料なしドラフト')
        reminder_ids = list(iter_material_upload_reminder_targets(self.event.date).values_list('pk', flat=True))
        self.assertNotIn(draft_no_slide.pk, reminder_ids)

        # 記事生成・通知・X キューが発火しない
        with patch('event.services.content_generation_service.collect_blog_sources') as collect:
            self.assertFalse(generate_blog(self.draft).title)
            collect.assert_not_called()
        with patch('event.notifications.post_discord_webhook') as post_webhook:
            self.assertFalse(notifications.send_discord_notification_for_article(self.draft, 'https://example.com/e', 'https://example.com/a'))
            self.assertFalse(notifications.notify_video_article_published(self.draft))
            notifications.notify_slide_material_published(self.draft)
            notifications.notify_owners_of_new_application(self.draft)
            notifications.notify_applicant_of_result(self.draft)
            notifications.notify_speaker_account_linked(self.draft, self.owner)
            post_webhook.assert_not_called()

        self.draft.theme = '更新された非公開発表'
        self.draft.save()
        self.assertFalse(TweetQueue.objects.filter(event_detail=self.draft).exists())

    def test_api_write_values_are_rejected_even_on_update(self):
        for values in (
            {'status': 'draft'},
            {'status': ' draft '},
            {'source': 'vket'},
            {'source': ' vket\n'},
        ):
            serializer = EventDetailWriteSerializer(instance=self.draft, data=values, partial=True)
            self.assertFalse(serializer.is_valid())
            self.assertIn(next(iter(values)), serializer.errors)

    def test_draft_occupies_schedule_without_disclosing_theme(self):
        self.assertEqual(next_lt_start_time(self.event), time(22, 30))
        other = make_event_detail(self.event, status='pending', start_time=time(22, 15), theme='別の発表')
        warnings = application_warnings(other)
        self.assertTrue(any('時間が重な' in warning for warning in warnings))
        self.assertNotIn(self.draft.theme, ' '.join(warnings))
