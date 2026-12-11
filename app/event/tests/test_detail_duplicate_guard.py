"""主催者による重複作成と、本文のある発表の誤削除を防ぐ確認。"""

import logging
from datetime import time, timedelta
from unittest.mock import patch

from bs4 import BeautifulSoup
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from event.models import EventDetail
from tests.factories import (
    make_community,
    make_discord_linked_user,
    make_event,
    make_event_detail,
)
from utils.vrchat_time import get_vrchat_today


LOGGER = 'event.views.crud_event_detail'
ARTICLE_WARNING = 'この発表には記事の本文があります'


class DetailDuplicateGuardTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_discord_linked_user()
        cls.community = make_community(owner=cls.owner)
        cls.event = make_event(
            cls.community, event_date=get_vrchat_today() - timedelta(days=2),
        )

    def setUp(self):
        self.client.force_login(self.owner)
        for target in (
            'event.services.content_generation_service.generate_blog',
            f'{LOGGER}._save_and_report',
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.create_url = reverse('event:detail_create', args=[self.event.pk])
        self.data = {
            'detail_type': 'LT',
            'theme': 'サンプル 発表',
            'speaker': 'サンプル発表者',
            'start_time': '20:00',
            'duration': '30',
            'article_consent': EventDetail.ArticleConsent.OK,
            'h1': '入力した見出し',
            'contents': '入力した本文',
            'youtube_url': 'https://www.youtube.com/watch?v=abcdefghijk',
            'generate_blog_article': 'on',
        }

    def make_detail(self, theme='サンプル 発表', **kwargs):
        return make_event_detail(
            self.event, status='approved', theme=theme, **kwargs,
        )

    def delete_url(self, detail):
        return reverse('event:detail_delete', args=[detail.pk])

    def panel(self, response, detail):
        return BeautifulSoup(response.content, 'html.parser').find(
            id=f'detail-delete-{detail.pk}',
        ).get_text(' ', strip=True)

    @patch('event.services.content_generation_service.generate_blog')
    def test_duplicate_post_warns_without_saving_or_generating(self, generate):
        existing = self.make_detail(contents='既存の本文', speaker='既存の発表者')
        empty = self.make_detail(start_time=time(19, 0))
        count = EventDetail.objects.count()

        response = self.client.post(self.create_url, self.data)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(EventDetail.objects.count(), count)
        generate.assert_not_called()
        self.assertContains(response, 'この回には同じテーマの発表がもうあります')
        self.assertContains(response, 'それでも新しく作成する')
        self.assertContains(response, '既存の発表者')
        self.assertContains(response, '22:00')
        self.assertContains(response, '19:00')
        self.assertContains(response, '本文あり')
        self.assertContains(response, '本文なし')
        for detail in (existing, empty):
            self.assertContains(response, reverse('event:detail_update', args=[detail.pk]))
        for field, value in self.data.items():
            if field != 'generate_blog_article':
                self.assertEqual(response.context['form'][field].value(), value)
        self.assertContains(response, 'name="confirm_duplicate" value="1"')

    def test_whitespace_only_theme_differences_warn(self):
        existing = self.make_detail()
        for theme in (' サンプル 発表 ', '\u3000サンプル\u3000\u3000発表\u3000', 'サンプル \t 発表'):
            with self.subTest(theme=theme):
                response = self.client.post(self.create_url, {**self.data, 'theme': theme})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(EventDetail.objects.count(), 1)
                self.assertContains(response, reverse('event:detail_update', args=[existing.pk]))

    @patch('event.views.crud_event_detail._save_and_report')
    @patch('event.services.content_generation_service.generate_blog')
    def test_confirmed_duplicate_saves_and_generates_as_before(self, generate, report):
        existing = self.make_detail()

        response = self.client.post(self.create_url, {**self.data, 'confirm_duplicate': '1'})

        self.assertEqual(response.status_code, 302)
        created = EventDetail.objects.exclude(pk=existing.pk).get()
        self.assertEqual(EventDetail.objects.count(), 2)
        self.assertEqual(created.contents, self.data['contents'])
        self.assertEqual(created.theme, self.data['theme'])
        generate.assert_called_once()
        self.assertEqual(generate.call_args.args[0].pk, created.pk)
        report.assert_called_once()

    def test_other_confirmation_values_do_not_bypass_warning(self):
        self.make_detail()
        for marker in ('0', 'true', ''):
            with self.subTest(marker=marker):
                response = self.client.post(self.create_url, {**self.data, 'confirm_duplicate': marker})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(EventDetail.objects.count(), 1)

    @patch('event.services.content_generation_service.generate_blog')
    @patch('event.views.crud_event_detail._save_and_report')
    def test_no_duplicate_saves_in_one_post(self, report, generate):
        response = self.client.post(self.create_url, self.data)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(EventDetail.objects.count(), 1)
        generate.assert_called_once()
        report.assert_called_once()

    def assert_saves_without_warning(self):
        count = EventDetail.objects.count()
        with patch(f'{LOGGER}._should_generate_on_save', return_value=False):
            response = self.client.post(self.create_url, self.data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(EventDetail.objects.count(), count + 1)

    def test_soft_deleted_duplicate_does_not_warn(self):
        detail = self.make_detail()
        detail.delete()
        self.assert_saves_without_warning()

    def test_same_theme_in_other_event_does_not_warn(self):
        other_event = make_event(self.community)
        make_event_detail(other_event, theme=self.data['theme'])
        self.assert_saves_without_warning()

    def test_different_theme_does_not_warn(self):
        self.make_detail(theme='別のテーマ')
        self.assert_saves_without_warning()

    def test_delete_warning_uses_has_article_on_both_surfaces(self):
        detail = self.make_detail()
        for contents, consent, warned in (
            ('', EventDetail.ArticleConsent.UNANSWERED, False),
            ('記事の本文', EventDetail.ArticleConsent.UNANSWERED, True),
            ('記事化を断った本文', EventDetail.ArticleConsent.NG, False),
        ):
            with self.subTest(contents=contents, consent=consent):
                EventDetail.objects.filter(pk=detail.pk).update(contents=contents, article_consent=consent)
                response = self.client.get(self.delete_url(detail))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(ARTICLE_WARNING in response.content.decode(), warned)
                response = self.client.get(reverse('event:my_list'))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(ARTICLE_WARNING in self.panel(response, detail), warned)

    def test_delete_lists_only_live_same_event_same_theme_peers(self):
        target = self.make_detail(start_time=time(18, 0))
        self.make_detail(start_time=time(19, 0))
        article = self.make_detail(start_time=time(20, 0), contents='残す本文')
        EventDetail.objects.filter(pk=article.pk).update(theme='\u3000サンプル\u3000 発表 ')
        deleted = self.make_detail(start_time=time(17, 0))
        deleted.delete()
        self.make_detail(theme='別テーマ', start_time=time(16, 0))
        other_event = make_event(self.community)
        make_event_detail(other_event, theme=self.data['theme'], start_time=time(15, 0))

        response = self.client.get(self.delete_url(target))
        self.assertEqual(response.status_code, 200)
        text = BeautifulSoup(response.content, 'html.parser').find(id='delete-presentation').get_text(' ', strip=True)
        listing = self.client.get(reverse('event:my_list'))
        for text in (text, self.panel(listing, target)):
            self.assertIn('同じテーマの発表がほかに 2 件あります', text)
            self.assertIn('19:00 開始・本文なし', text)
            self.assertIn('20:00 開始・本文あり', text)
            for excluded in ('18:00 開始', '17:00 開始', '16:00 開始', '15:00 開始'):
                self.assertNotIn(excluded, text)

    def test_draft_is_a_duplicate_without_a_broken_edit_or_delete_link(self):
        draft = make_event_detail(
            self.event, status='draft', theme=self.data['theme'],
            start_time=time(19, 0), contents='公開前の本文',
        )
        target = self.make_detail(start_time=time(20, 0))

        response = self.client.post(self.create_url, self.data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '19:00 開始・本文あり・公開前')
        self.assertNotContains(response, reverse('event:detail_update', args=[draft.pk]))
        response = self.client.get(self.delete_url(target))
        self.assertContains(response, '19:00 開始・本文あり・公開前')
        listing = self.client.get(reverse('event:my_list'))
        self.assertIn('19:00 開始・本文あり・公開前', self.panel(listing, target))
        self.assertNotContains(listing, f'id="detail-delete-{draft.pk}"')
        self.assertEqual(self.client.get(self.delete_url(draft)).status_code, 404)

    def test_delete_does_not_list_itself_as_duplicate(self):
        detail = self.make_detail()
        response = self.client.get(self.delete_url(detail))
        self.assertNotContains(response, '同じテーマの発表がほかに')
        listing = self.client.get(reverse('event:my_list'))
        self.assertNotIn('同じテーマの発表がほかに', self.panel(listing, detail))

    def test_my_list_query_count_does_not_grow_with_duplicates(self):
        self.make_detail()
        url = reverse('event:my_list')
        self.client.get(url)  # テンプレート等の初回ロードを済ませる。
        with CaptureQueriesContext(connection) as baseline:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        # 実装前に同じデータで測った一覧のクエリ数を固定する。
        self.assertEqual(len(baseline), 16)
        for index in range(5):
            self.make_detail(start_time=time(19, index))
        with self.assertNumQueries(len(baseline)):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_warning_and_confirmation_logs_contain_only_ids(self):
        existing = self.make_detail()
        with self.assertLogs(LOGGER, level='INFO') as captured:
            self.client.post(self.create_url, self.data)
            with patch(f'{LOGGER}._should_generate_on_save', return_value=False):
                self.client.post(self.create_url, {**self.data, 'confirm_duplicate': '1'})

        self.assertEqual(len(captured.records), 2)
        standard_keys = set(logging.makeLogRecord({}).__dict__) | {'message'}
        for record, event_type in zip(captured.records, (
            'detail_duplicate_warning_shown', 'detail_duplicate_confirmed',
        )):
            self.assertEqual(record.event_type, event_type)
            self.assertEqual(record.event_id, self.event.pk)
            self.assertEqual(record.existing_event_detail_ids, [existing.pk])
            self.assertEqual(
                set(record.__dict__) - standard_keys,
                {'event_type', 'event_id', 'existing_event_detail_ids'},
            )
            for value in ('サンプル', self.data['speaker'], self.data['contents']):
                self.assertNotIn(value, record.getMessage())
