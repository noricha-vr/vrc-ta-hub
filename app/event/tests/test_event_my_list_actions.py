"""EventMyList の今後の予定表示およびアクション優先ダッシュボードのテスト。"""

from datetime import time, timedelta

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from event.models import Event
from event.views.my_list import EventMyList
from tests.factories import (
    make_community,
    make_event,
    make_event_detail,
    make_user,
)
from utils.vrchat_time import get_vrchat_today


class EventMyListFutureEventsTest(TestCase):
    """未来イベントの表示（直近2件は常に表示・それより先は「もっと見る」で開く）のテスト。"""

    def setUp(self):
        self.client = Client()
        self.owner = make_user(user_name='FE Owner', email='fe_owner@example.com')
        self.community = make_community(name='FE Community', owner=self.owner)
        today = timezone.localdate()
        # 定期イベント（親 + 子インスタンス）を2週間おきに5回分
        self.master = make_event(
            self.community, event_date=today + timedelta(days=3), is_recurring_master=True,
        )
        self.instances = [
            make_event(
                self.community, event_date=today + timedelta(days=3 + 14 * i),
                recurring_master=self.master,
            )
            for i in range(1, 5)
        ]
        self.future_ids = [self.master.id] + [e.id for e in self.instances]

    def _get(self, params=None):
        self.client.force_login(self.owner)
        response = self.client.get(reverse('event:my_list'), params or {})
        self.assertEqual(response.status_code, 200)
        return response

    def _future_events(self, response):
        today = timezone.localdate()
        return [e for e in response.context['events'] if e.date >= today]

    def test_all_future_events_are_listed_in_date_order(self):
        response = self._get()
        self.assertEqual([e.id for e in self._future_events(response)], self.future_ids)

    def test_events_after_nearest_two_are_collapsed(self):
        response = self._get()
        collapsed = [e.is_collapsed for e in self._future_events(response)]
        self.assertEqual(collapsed, [False, False, True, True, True])
        self.assertFalse(response.context['open_more_future_events'])
        self.assertContains(response, 'id="more-future-events-toggle"')
        self.assertContains(response, '残り 3 件を表示')
        self.assertContains(response, self.instances[1].date.strftime('%-m/%-d') + '〜' + self.instances[-1].date.strftime('%-m/%-d'))
        self.assertContains(response, 'js-more-future-event d-none', count=3)

    def test_no_toggle_when_two_or_fewer_future_events(self):
        Event.objects.filter(id__in=self.future_ids[2:]).delete()
        response = self._get()
        self.assertNotContains(response, 'id="more-future-events-toggle"')
        self.assertNotContains(response, 'row js-more-future-event')

    def test_created_collapsed_event_opens_more(self):
        manual = make_event(
            self.community, event_date=timezone.localdate() + timedelta(days=24),
        )
        response = self._get({'created': manual.id})
        self.assertTrue(response.context['open_more_future_events'])
        self.assertContains(response, '▲ 閉じる')
        self.assertNotContains(response, 'js-more-future-event d-none')

    def test_created_visible_event_keeps_closed(self):
        response = self._get({'created': self.master.id})
        self.assertFalse(response.context['open_more_future_events'])

    def test_invalid_created_param_is_ignored(self):
        for value in ('abc', '²', '-1', ''):
            with self.subTest(value=value):
                response = self._get({'created': value})
                self.assertFalse(response.context['open_more_future_events'])

    def test_created_param_is_not_kept_in_pagination(self):
        response = self._get({'created': self.master.id})
        self.assertEqual(response.context['current_query_params'], '')

    def test_future_events_only_on_first_page(self):
        past_base = get_vrchat_today() - timedelta(days=1)
        Event.objects.bulk_create([
            Event(
                community=self.community, date=past_base - timedelta(days=offset),
                start_time=time(21, 0), duration=60, weekday='Mon',
            )
            for offset in range(EventMyList.paginate_by + 1)
        ])
        first = self._get()
        self.assertEqual(len(self._future_events(first)), len(self.future_ids))
        # 過去のイベントはページ送りの件数どおり（未来のイベントに枠を取られない）
        self.assertEqual(
            len(first.context['events']) - len(self.future_ids), EventMyList.paginate_by,
        )
        second = self._get({'page': 2})
        self.assertEqual(self._future_events(second), [])

    def test_other_community_events_are_not_shown(self):
        other = make_community(name='FE Other Community')
        other_event = make_event(other, event_date=timezone.localdate() + timedelta(days=24))
        response = self._get()
        self.assertNotIn(other_event.id, [e.id for e in response.context['events']])

    def test_query_count_does_not_grow_with_future_events(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def count_queries():
            self.client.force_login(self.owner)
            self.client.get(reverse('event:my_list'))  # セッション・キャッシュを温める
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(reverse('event:my_list'))
            return len(ctx.captured_queries)

        base = count_queries()
        today = timezone.localdate()
        for i in range(5, 10):
            make_event(
                self.community, event_date=today + timedelta(days=3 + 14 * i),
                recurring_master=self.master,
            )
        self.assertEqual(count_queries(), base)


class EventMyListActionFirstTest(TestCase):
    """要対応の集約と未設定時の導線、画面内の削除確認を検証する。"""

    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user(user_name='action_owner', email='action@example.com')
        cls.community = make_community(name='要対応テスト集会', owner=cls.owner)
        cls.event = make_event(cls.community, event_date=get_vrchat_today() + timedelta(days=7))

    def setUp(self):
        self.client.force_login(self.owner)

    def _get(self, params=None):
        response = self.client.get(reverse('event:my_list'), params or {})
        self.assertEqual(response.status_code, 200)
        return response

    def _soup(self, response):
        from bs4 import BeautifulSoup
        return BeautifulSoup(response.content, 'html.parser')

    def test_no_twitter_template_links_directly_to_creation(self):
        response = self._get()
        link = self._soup(response).find('a', string='X の告知文を作成')
        self.assertIsNotNone(link)
        self.assertEqual(link['href'], reverse('twitter:template_create') + f'?community={self.community.pk}')
        self.assertEqual(link['data-mylist-setup'], 'twitter_template')

    def test_missing_calendar_entry_links_to_settings(self):
        from event_calendar.models import CalendarEntry
        CalendarEntry.objects.filter(community=self.community).delete()
        response = self._get()
        button = self._soup(response).find('button', string='VRCイベントカレンダーの設定をする')
        self.assertIsNotNone(button)
        self.assertEqual(button['data-mylist-setup'], 'calendar')
        form = button.find_parent('form')
        self.assertEqual(form['action'], reverse('community:switch'))
        self.assertEqual(form.find('input', attrs={'name': 'community_id'})['value'], str(self.community.pk))
        redirect_to = form.find('input', attrs={'name': 'redirect_to'})['value']
        self.assertEqual(redirect_to, reverse('community:calendar_update'))
        self.assertNotContains(response, '>VRCイベントカレンダーに投稿</a>')

        # 集会を切り替えていないセッションからでも、設定画面まで 404 にならずに届く
        session = self.client.session
        session.pop('active_community_id', None)
        session.save()
        self.assertEqual(self.client.get(redirect_to).status_code, 404)
        followed = self.client.post(
            form['action'], {'community_id': self.community.pk, 'redirect_to': redirect_to}, follow=True,
        )
        self.assertEqual(followed.redirect_chain[-1][0], redirect_to)
        self.assertEqual(followed.status_code, 200)

    def test_review_link_only_for_applications(self):
        manual = make_event_detail(event=self.event, theme='手入力の発表', status='approved')
        from_bot = make_event_detail(
            event=self.event, theme='Discord の発表', status='approved', source='discord_bot',
        )
        response = self._get()
        self.assertNotContains(response, reverse('event:lt_application_review', args=[manual.pk]))
        self.assertContains(response, reverse('event:lt_application_review', args=[from_bot.pk]))

    def test_no_future_events_notice_is_not_counted_as_action(self):
        self.event.delete()
        response = self._get()
        warnings = response.context['warnings']
        self.assertIn('info', [warning['type'] for warning in warnings])
        self.assertEqual(
            response.context['action_required_count'],
            sum(warning['type'] != 'info' for warning in warnings),
        )
        self.assertContains(response, '今後のイベントが登録されていません。')

    def test_calendar_configuration_switches_setup_and_posting(self):
        from event_calendar.models import CalendarEntry
        for event_detail, how_to_join in (('', ''), (' \n\t', '　 ')):
            with self.subTest(event_detail=event_detail, how_to_join=how_to_join):
                CalendarEntry.objects.update_or_create(community=self.community, defaults={
                    'event_detail': event_detail, 'how_to_join': how_to_join,
                })
                self.assertContains(self._get(), 'VRCイベントカレンダーの設定をする')

        for event_detail, how_to_join in (('詳細', ''), ('', '参加方法')):
            with self.subTest(event_detail=event_detail):
                CalendarEntry.objects.update_or_create(community=self.community, defaults={
                    'event_detail': event_detail, 'how_to_join': how_to_join,
                })
                response = self._get()
                self.assertContains(response, 'VRCイベントカレンダーに投稿')
                self.assertNotContains(response, 'VRCイベントカレンダーの設定をする')

    def test_pending_details_appear_in_action_box_with_modal_buttons(self):
        detail = make_event_detail(event=self.event, theme='要対応の発表', status='pending')
        make_event_detail(event=self.event, theme='承認済みの発表', status='approved')
        response = self._get()
        box = self._soup(response).select_one('#action-required')
        self.assertIsNotNone(box)
        self.assertIn(detail.theme, box.get_text())
        self.assertNotIn('承認済みの発表', box.get_text())
        self.assertIsNotNone(box.select_one(f'[data-bs-target="#approveModal{detail.pk}"]'))
        self.assertIsNotNone(box.select_one(f'[data-bs-target="#rejectModal{detail.pk}"]'))
        self.assertEqual(response.context['action_required_count'], len(response.context['warnings']) + 1)

    def test_action_box_only_contains_details_from_current_page(self):
        older = []
        for offset in range(21):
            event = make_event(self.community, event_date=get_vrchat_today() - timedelta(days=offset + 1))
            older.append(make_event_detail(event=event, theme=f'過去{offset}', status='pending'))
        future = make_event_detail(event=self.event, theme='未来', status='pending')
        response = self._get({'page': 2})
        pending_ids = [detail.pk for detail in response.context['pending_details']]
        self.assertEqual(pending_ids, [older[-1].pk])
        self.assertNotIn(future.pk, pending_ids)

    def test_delete_confirmation_is_inline_for_events_and_details(self):
        detail = make_event_detail(event=self.event, theme='削除確認', status='approved')
        response = self._get()
        self.assertNotContains(response, 'confirm(')
        soup = self._soup(response)
        for panel_id, url in (
            (f'event-delete-{self.event.pk}', reverse('event:delete', args=[self.event.pk])),
            (f'detail-delete-{detail.pk}', reverse('event:detail_delete', args=[detail.pk])),
        ):
            panel = soup.select_one(f'#{panel_id}')
            self.assertIsNotNone(panel)
            self.assertTrue(panel.has_attr('hidden'))
            self.assertEqual(panel.find('form')['action'], url)
            self.assertIsNotNone(panel.select_one('[name="csrfmiddlewaretoken"]'))
            self.assertIsNotNone(soup.select_one(f'[data-confirm-panel="{panel_id}"]'))
        self.assertIsNotNone(soup.select_one(f'#event-delete-{self.event.pk} [name="delete_subsequent"]'))

    def test_past_event_has_no_subsequent_deletion_option(self):
        past = make_event(self.community, event_date=get_vrchat_today() - timedelta(days=1))
        soup = self._soup(self._get())
        panel = soup.select_one(f'#event-delete-{past.pk}')
        self.assertIsNotNone(panel)
        self.assertIsNone(panel.select_one('[name="delete_subsequent"]'))

    def test_applicant_only_shown_when_different_from_speaker(self):
        detail = make_event_detail(event=self.event, theme='本人の発表', speaker=self.owner.display_label,
                                           applicant=self.owner, status='approved')
        row = self._soup(self._get()).select_one(f'#presentation-{detail.pk}')
        self.assertIsNotNone(row)
        self.assertNotIn('申請者:', row.get_text())
        detail.speaker = '別の発表者'
        detail.save(update_fields=['speaker'])
        row = self._soup(self._get()).select_one(f'#presentation-{detail.pk}')
        self.assertIn('申請者:', row.get_text())

    def test_pending_applicants_do_not_add_queries_per_detail(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        make_event_detail(event=self.event, theme='申請1', applicant=self.owner, status='pending')
        self._get()
        with CaptureQueriesContext(connection) as before:
            self._get()
        for i in range(4):
            applicant = make_user(user_name=f'applicant_{i}', email=f'applicant{i}@example.com')
            make_event_detail(event=self.event, theme=f'追加申請{i}', applicant=applicant, status='pending')
        with CaptureQueriesContext(connection) as after:
            self._get()
        self.assertEqual(len(after), len(before))

    def test_twitter_templates_are_menu_items_with_same_display_period(self):
        from twitter.models import TwitterTemplate
        template = TwitterTemplate.objects.create(community=self.community, name='開催案内', template='{date}')
        recent = make_event(self.community, event_date=get_vrchat_today() - timedelta(days=7))
        expired = make_event(self.community, event_date=get_vrchat_today() - timedelta(days=8))
        response = self._get()
        soup = self._soup(response)
        for event in (self.event, recent):
            link = soup.select_one(f'a[href="{reverse("twitter:tweet_event_with_template", args=[event.pk, template.pk])}"]')
            self.assertIsNotNone(link)
            self.assertIn('dropdown-item', link['class'])
        self.assertNotContains(response, reverse('twitter:tweet_event_with_template', args=[expired.pk, template.pk]))
        self.assertNotContains(response, 'X の告知文を作成')

    def test_presentation_actions_and_chips_keep_existing_conditions(self):
        details = []
        for status in ('pending', 'approved', 'rejected'):
            details.append(make_event_detail(
                event=self.event, theme=status, speaker='発表者', status=status,
                source='discord_bot', source_url='https://example.com/source',
                youtube_url='https://www.youtube.com/watch?v=abcdefghijk',
                slide_url='https://example.com/slides',
            ))
        response = self._get()
        soup = self._soup(response)
        for detail in details:
            row = soup.select_one(f'#presentation-{detail.pk}')
            self.assertIsNotNone(row)
            self.assertIsNotNone(row.select_one(f'a[href="{reverse("event:lt_application_review", args=[detail.pk])}"]'))
            for url_name in ('event:detail', 'event:detail_update'):
                self.assertIsNotNone(row.select_one(f'a[href="{reverse(url_name, args=[detail.pk])}"]'))
            source = row.select_one('a[href="https://example.com/source"]')
            self.assertEqual(source['target'], '_blank')
            for label in ('動画', 'スライドURL', 'Discord から自動で登録'):
                self.assertIn(label, row.get_text())
            self.assertIsNotNone(row.select_one('.generate-button'))
        details[-1].contents = '記事あり'
        details[-1].save(update_fields=['contents'])
        row = self._soup(self._get()).select_one(f'#presentation-{details[-1].pk}')
        self.assertIsNone(row.select_one('.generate-button'))
        self.assertIn('記事あり', row.get_text())
