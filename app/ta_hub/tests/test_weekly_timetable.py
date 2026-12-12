from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from django.core.cache import cache
from django.db.utils import OperationalError
from django.test import RequestFactory, TestCase
from django.urls import reverse

from event.models import EventDetail
from ta_hub.weekly_timetable import build_weekly_timetable
from tests.factories import make_community, make_event, make_event_detail
from vket.models import VketCollaboration

TOKYO = ZoneInfo('Asia/Tokyo')


class WeeklyTimetableBuilderTests(TestCase):
    def setUp(self):
        self.today = date(2026, 12, 16)  # 水曜（今週: 12/14〜12/20、来週: 12/21〜12/27）
        self.factory = RequestFactory()
        self.request = self.factory.get('/')

    def test_two_weeks_monday_start_and_two_queries_only(self):
        c1 = make_community(name='水曜集会', description='テスト説明')
        c2 = make_community(name='金曜集会')
        e1 = make_event(c1, event_date=date(2026, 12, 16), start_time=time(21, 0), duration=60)
        e2 = make_event(c2, event_date=date(2026, 12, 18), start_time=time(22, 0), duration=90)
        make_event_detail(
            e1,
            detail_type='LT',
            status='approved',
            theme='テーマA',
            h1='公開記事タイトルA',
            article_consent=EventDetail.ArticleConsent.OK,
            speaker='発表者A',
            start_time=time(21, 10),
            duration=20,
        )
        make_event_detail(
            e2,
            detail_type='LT',
            status='approved',
            theme='記事NGテーマ',
            h1='非公開にすべき記事タイトル',
            article_consent=EventDetail.ArticleConsent.NG,
            speaker='発表者B',
            start_time=time(22, 15),
            duration=30,
        )

        # 2 クエリ固定（Event + Community, Prefetch EventDetail）かつ article_consent 遅延ロードなし
        with self.assertNumQueries(2):
            result = build_weekly_timetable(self.today, request=self.request)

        self.assertEqual(len(result['weeks']), 2)
        self.assertEqual(result['weeks'][0]['label'], '今週 12/14〜12/20')
        self.assertEqual(result['weeks'][1]['label'], '来週 12/21〜12/27')
        self.assertTrue(result['weeks'][0]['active'])
        self.assertFalse(result['weeks'][1]['active'])
        self.assertEqual(result['total_event_count'], 2)

        # 記事化 OK は h1、記事化 NG は theme にフォールバックして h1 を露出しない
        p1 = result['events_payload'][str(e1.pk)]
        p2 = result['events_payload'][str(e2.pk)]
        self.assertEqual(p1['details'][0]['title'], '公開記事タイトルA')
        self.assertEqual(p2['details'][0]['title'], '記事NGテーマ')
        self.assertNotIn('非公開にすべき記事タイトル', str(result))

        # Google カレンダー URL に h1 が混ざらず theme が入ること
        self.assertTrue(p1['google_calendar_url'].startswith('https://www.google.com/calendar/render?action=TEMPLATE'))
        self.assertIn(reverse('community:detail', kwargs={'pk': c1.pk}), p1['community_url'])

        # 空時間帯（午前・20時台など）は自動で省かれ、21時台・22時台〜のみ残る
        band_keys = [b['key'] for b in result['weeks'][0]['bands']]
        self.assertEqual(band_keys, ['h21', 'h22'])
        self.assertEqual(result['weeks'][1]['bands'], [])

    def test_filters_approved_and_active_communities_and_keeps_unlisted(self):
        approved = make_community(name='承認済み集会', status='approved')
        unlisted = make_community(name='非掲載集会', status='approved', is_listed=False)
        pending = make_community(name='申請中集会', status='pending')
        ended = make_community(name='終了集会', status='approved', end_at=date(2026, 11, 1))

        for comm in (approved, unlisted, pending, ended):
            make_event(comm, event_date=self.today, start_time=time(21, 0), duration=60)

        # 期間外イベントも除外される
        make_event(approved, event_date=date(2026, 12, 13), start_time=time(21, 0), duration=60)
        make_event(approved, event_date=date(2026, 12, 28), start_time=time(21, 0), duration=60)

        result = build_weekly_timetable(self.today, request=self.request)
        names = [e['community_name'] for e in result['events_payload'].values()]
        self.assertEqual(names, ['承認済み集会', '非掲載集会'])

    def test_detail_filtering_and_overnight_sorting(self):
        comm = make_community(name='深夜またぎ集会')
        event = make_event(comm, event_date=self.today, start_time=time(23, 30), duration=90)
        make_event_detail(event, detail_type='LT', status='approved', theme='後半0時発表', start_time=time(0, 15), duration=20)
        make_event_detail(event, detail_type='SPECIAL', status='approved', theme='前半23時特別企画', start_time=time(23, 40), duration=20)
        make_event_detail(event, detail_type='LT', status='draft', theme='下書き発表', start_time=time(23, 50), duration=10)
        make_event_detail(event, detail_type='LT', status='pending', theme='承認待ち発表', start_time=time(23, 55), duration=10)
        make_event_detail(event, detail_type='BLOG', status='approved', theme='ブログ記事', start_time=time(23, 30), duration=10)

        result = build_weekly_timetable(self.today, request=None)
        ev_data = result['events_payload'][str(event.pk)]
        self.assertIsNone(ev_data['google_calendar_url'])
        self.assertEqual(ev_data['time_label'], '23:30〜01:00')
        self.assertEqual([d['title'] for d in ev_data['details']], ['前半23時特別企画', '後半0時発表'])
        self.assertEqual(ev_data['details'][1]['time_label'], '00:15〜00:35')

    def test_accepts_iso_string_today_and_initial_selection_prefers_upcoming(self):
        comm = make_community(name='週間テスト集会')
        past_ev = make_event(comm, event_date=date(2026, 12, 14), start_time=time(21, 0), duration=60)
        upcoming_ev = make_event(comm, event_date=date(2026, 12, 18), start_time=time(21, 0), duration=60)
        next_week_ev = make_event(comm, event_date=date(2026, 12, 22), start_time=time(21, 0), duration=60)

        # 水曜(12/16)時点で今週の今日以降があればそれを優先する
        result = build_weekly_timetable('2026-12-16', request=self.request)
        self.assertEqual(result['initial_event']['id'], upcoming_ev.pk)

        # 今週の今日以降がなければ、初期表示の今週タブと一致するよう今週先頭を選ぶ
        upcoming_ev.delete()
        result_this_week = build_weekly_timetable(self.today, request=self.request)
        self.assertEqual(result_this_week['initial_event']['id'], past_ev.pk)

        # 今週に1件もなければ来週先頭にフォールバック
        past_ev.delete()
        result_next_week = build_weekly_timetable(self.today, request=self.request)
        self.assertEqual(result_next_week['initial_event']['id'], next_week_ev.pk)


class WeeklyTimetableIndexSwitchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.start = datetime(2026, 12, 1, 20, tzinfo=TOKYO)
        self.end = datetime(2026, 12, 21, tzinfo=TOKYO)
        self.collaboration = VketCollaboration.objects.create(
            slug='winter-switch-test',
            name='冬の技術学術WEEK',
            phase='locked',
            period_start=date(2026, 12, 5),
            period_end=date(2026, 12, 20),
            registration_deadline=date(2026, 11, 1),
            lt_deadline=date(2026, 11, 20),
            settings_json={'top_banner': {'start': self.start.isoformat(), 'end': self.end.isoformat()}},
        )
        comm = make_community(name='通常集会テスト', poster_image='posters/test.png')
        make_event(comm, event_date=date(2026, 12, 22), start_time=time(21, 0), duration=60)

    def test_hides_weekly_timetable_during_vket_and_shows_outside_vket(self):
        # Vket 期間中: Vket タイムテーブル表示、通常週間カレンダー非表示（ビルダー自体も呼ばれない）
        with (
            patch('ta_hub.views.timezone.now', return_value=datetime(2026, 12, 10, 12, tzinfo=TOKYO)),
            patch('ta_hub.views.get_vrchat_today', return_value=date(2026, 12, 10)),
            patch('ta_hub.views.build_weekly_timetable', side_effect=AssertionError('Vket期間中は呼ばれない')),
        ):
            res_during = self.client.get(reverse('ta_hub:index'))

        self.assertEqual(res_during.status_code, 200)
        soup_during = BeautifulSoup(res_during.content, 'html.parser')
        self.assertIsNotNone(soup_during.find(id='vket-timetable'))
        self.assertIsNone(soup_during.find(id='weekly-timetable'))

        # Vket 期間外: Vket タイムテーブル非表示、通常週間カレンダー表示
        with (
            patch('ta_hub.views.timezone.now', return_value=datetime(2026, 12, 22, 12, tzinfo=TOKYO)),
            patch('ta_hub.views.get_vrchat_today', return_value=date(2026, 12, 22)),
        ):
            res_after = self.client.get(reverse('ta_hub:index'))

        self.assertEqual(res_after.status_code, 200)
        soup_after = BeautifulSoup(res_after.content, 'html.parser')
        self.assertIsNone(soup_after.find(id='vket-timetable'))
        weekly = soup_after.find(id='weekly-timetable')
        self.assertIsNotNone(weekly)
        self.assertIn('通常集会テスト', weekly.get_text())
        self.assertIn('今週・来週の週間スケジュール', weekly.get_text())

    def test_degrades_gracefully_on_database_error(self):
        with (
            patch('ta_hub.views.timezone.now', return_value=datetime(2026, 12, 22, 12, tzinfo=TOKYO)),
            patch('ta_hub.views.get_vrchat_today', return_value=date(2026, 12, 22)),
            patch('ta_hub.views.build_weekly_timetable', side_effect=OperationalError('db down')),
        ):
            response = self.client.get(reverse('ta_hub:index'))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['database_degraded'])
        self.assertIsNone(response.context['weekly_timetable'])
