"""EventMyList の Vket バナーおよび集会切替クエリパラメータのテスト。"""

from datetime import time, timedelta

from bs4 import BeautifulSoup

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from community.models import CommunityMember
from event.models import Event
from event.views.my_list import EventMyList
from tests.factories import (
    make_community,
    make_community_member,
    make_event,
    make_event_detail,
    make_user,
)
from vket.models import VketCollaboration, VketParticipation


class VketBannerTests(TestCase):
    """EventMyListのVketコラボバナーテスト"""

    def setUp(self):
        self.client = Client()
        self.user = make_user(
            user_name='banner_user',
            email='banner@example.com',
        )
        self.community = make_community(
            name='Banner Test Community',
            owner=self.user,
            organizers='Organizer',
        )

    def _login_and_set_community(self):
        self.client.force_login(self.user)
        session = self.client.session
        session['active_community_id'] = self.community.id
        session.save()

    def _assert_banner_links(self, response, collaboration, expected_url_names):
        self.assertEqual(response.status_code, 200)
        for url_name in ('vket:apply', 'vket:status', 'vket:manage'):
            link = f'href="{reverse(url_name, args=[collaboration.pk])}"'
            if url_name in expected_url_names:
                self.assertContains(response, link, count=1)
            else:
                self.assertNotContains(response, link)
        self.assertContains(
            response,
            'class="btn btn-light fw-bold px-4 vket-banner-btn"',
            count=len(expected_url_names),
        )

    def test_banner_shows_for_entry_open(self):
        """ENTRY_OPENフェーズでバナーが表示される"""
        today = timezone.localdate()
        VketCollaboration.objects.create(
            slug='banner-entry-open',
            name='Vket Entry Open Test',
            period_start=today + timedelta(days=14),
            period_end=today + timedelta(days=21),
            registration_deadline=today + timedelta(days=5),
            lt_deadline=today + timedelta(days=10),
            phase=VketCollaboration.Phase.ENTRY_OPEN,
        )
        self._login_and_set_community()
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.context['vket_banner'])
        self.assertContains(response, '参加申し込み')

    def test_banner_hidden_after_period_end(self):
        """終了日翌日にはLOCKEDフェーズのバナーを表示しない"""
        today = timezone.localdate()
        VketCollaboration.objects.create(
            slug='banner-expired-locked',
            name='Expired Locked Collab',
            period_start=today - timedelta(days=8),
            period_end=today - timedelta(days=1),
            registration_deadline=today - timedelta(days=15),
            lt_deadline=today - timedelta(days=10),
            phase=VketCollaboration.Phase.LOCKED,
        )
        self._login_and_set_community()

        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['vket_banner'])

    def test_banner_hidden_for_archived(self):
        """ARCHIVEDフェーズではバナーが表示されない"""
        today = timezone.localdate()
        VketCollaboration.objects.create(
            slug='banner-archived',
            name='Archived Collab',
            period_start=today - timedelta(days=30),
            period_end=today - timedelta(days=23),
            registration_deadline=today - timedelta(days=35),
            lt_deadline=today - timedelta(days=32),
            phase=VketCollaboration.Phase.ARCHIVED,
        )
        self._login_and_set_community()
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['vket_banner'])

    def test_banner_hidden_for_draft(self):
        """DRAFTフェーズではバナーが表示されない"""
        today = timezone.localdate()
        VketCollaboration.objects.create(
            slug='banner-draft',
            name='Draft Collab',
            period_start=today + timedelta(days=14),
            period_end=today + timedelta(days=21),
            registration_deadline=today + timedelta(days=5),
            lt_deadline=today + timedelta(days=10),
            phase=VketCollaboration.Phase.DRAFT,
        )
        self._login_and_set_community()
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['vket_banner'])

    def test_banner_shows_during_event(self):
        """申し込み済みの集会には終了日当日も「開催中」バナーが表示される"""
        today = timezone.localdate()
        collaboration = VketCollaboration.objects.create(
            slug='banner-during',
            name='During Event',
            period_start=today - timedelta(days=1),
            period_end=today,
            registration_deadline=today - timedelta(days=10),
            lt_deadline=today - timedelta(days=5),
            phase=VketCollaboration.Phase.LOCKED,
        )
        VketParticipation.objects.create(
            collaboration=collaboration, community=self.community,
            progress=VketParticipation.Progress.APPLIED,
        )
        self._login_and_set_community()
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        banner = response.context['vket_banner']
        self.assertIsNotNone(banner)
        self.assertIn('開催中', banner['message'])

    def test_banner_uses_current_collaboration_over_newer_expired_one(self):
        """終了済みコラボより開催中コラボのバナーを優先する"""
        today = timezone.localdate()
        current_collab = VketCollaboration.objects.create(
            slug='banner-current-locked',
            name='Current Locked Collab',
            period_start=today - timedelta(days=5),
            period_end=today,
            registration_deadline=today - timedelta(days=10),
            lt_deadline=today - timedelta(days=5),
            phase=VketCollaboration.Phase.LOCKED,
        )
        VketParticipation.objects.create(
            collaboration=current_collab, community=self.community,
            progress=VketParticipation.Progress.APPLIED,
        )
        VketCollaboration.objects.create(
            slug='banner-newer-expired-entry-open',
            name='Newer Expired Entry Open Collab',
            period_start=today - timedelta(days=2),
            period_end=today - timedelta(days=1),
            registration_deadline=today - timedelta(days=15),
            lt_deadline=today - timedelta(days=10),
            phase=VketCollaboration.Phase.ENTRY_OPEN,
        )
        self._login_and_set_community()

        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        banner = response.context['vket_banner']
        self.assertIsNotNone(banner)
        self.assertEqual(banner['collaboration'], current_collab)
        self.assertIn('開催中', banner['message'])

    def test_banner_entry_open_with_participation_links_to_status(self):
        """ENTRY_OPENで参加済みの場合はstatusページへリンクする"""
        today = timezone.localdate()
        collab = VketCollaboration.objects.create(
            slug='banner-participated',
            name='Participated Collab',
            period_start=today + timedelta(days=14),
            period_end=today + timedelta(days=21),
            registration_deadline=today + timedelta(days=5),
            lt_deadline=today + timedelta(days=10),
            phase=VketCollaboration.Phase.ENTRY_OPEN,
        )
        VketParticipation.objects.create(
            collaboration=collab,
            community=self.community,
        )
        self._login_and_set_community()
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        banner = response.context['vket_banner']
        self.assertIsNotNone(banner)
        self.assertEqual(banner['url_name'], 'vket:status')
        self.assertEqual(banner['button_text'], '参加状況を確認')
        self._assert_banner_links(response, collab, {'vket:status'})

    def test_banner_entry_open_without_participation_links_to_apply(self):
        """ENTRY_OPENで未参加の場合はapplyページへリンクする"""
        today = timezone.localdate()
        VketCollaboration.objects.create(
            slug='banner-not-participated',
            name='Not Participated Collab',
            period_start=today + timedelta(days=14),
            period_end=today + timedelta(days=21),
            registration_deadline=today + timedelta(days=5),
            lt_deadline=today + timedelta(days=10),
            phase=VketCollaboration.Phase.ENTRY_OPEN,
        )
        self._login_and_set_community()
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        banner = response.context['vket_banner']
        self.assertIsNotNone(banner)
        self.assertEqual(banner['url_name'], 'vket:apply')
        self.assertEqual(banner['button_text'], '参加申し込み')
        self._assert_banner_links(response, banner['collaboration'], {'vket:apply'})

    def test_staff_banner_links_to_manage_without_participation(self):
        """集会に所属する未参加スタッフには申込と管理画面の両方を表示する"""
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        today = timezone.localdate()
        VketCollaboration.objects.create(
            slug='banner-staff-manage',
            name='Staff Manage Collab',
            period_start=today + timedelta(days=14),
            period_end=today + timedelta(days=21),
            registration_deadline=today + timedelta(days=5),
            lt_deadline=today + timedelta(days=10),
            phase=VketCollaboration.Phase.ENTRY_OPEN,
        )
        self._login_and_set_community()
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        banner = response.context['vket_banner']
        self.assertIsNotNone(banner)
        self.assertEqual(banner['url_name'], 'vket:apply')
        self.assertEqual(banner['button_text'], '参加申し込み')
        self._assert_banner_links(
            response, banner['collaboration'], {'vket:apply', 'vket:manage'},
        )
        self.assertContains(response, '管理画面を開く')

    def test_admin_banner_with_community_shows_participant_and_manage_links(self):
        """スタッフ・superuserは参加状況とフェーズに応じた参加側リンクも使える"""
        today = timezone.localdate()
        collaboration = VketCollaboration.objects.create(
            slug='banner-admin-both-links',
            name='Vket 管理者リンクテスト',
            period_start=today + timedelta(days=14),
            period_end=today + timedelta(days=21),
            registration_deadline=today + timedelta(days=5),
            lt_deadline=today + timedelta(days=10),
            phase=VketCollaboration.Phase.ENTRY_OPEN,
        )
        for role in ('is_staff', 'is_superuser'):
            self.user.is_staff = role == 'is_staff'
            self.user.is_superuser = role == 'is_superuser'
            self.user.save(update_fields=['is_staff', 'is_superuser'])
            for phase, participated, participant_link in (
                (VketCollaboration.Phase.ENTRY_OPEN, False, 'vket:apply'),
                (VketCollaboration.Phase.ENTRY_OPEN, True, 'vket:status'),
                (VketCollaboration.Phase.SCHEDULING, False, 'vket:status'),
            ):
                with self.subTest(role=role, phase=phase, participated=participated):
                    collaboration.phase = phase
                    collaboration.save(update_fields=['phase'])
                    VketParticipation.objects.filter(collaboration=collaboration).delete()
                    if participated:
                        VketParticipation.objects.create(
                            collaboration=collaboration, community=self.community,
                        )
                    self._login_and_set_community()
                    response = self.client.get(reverse('event:my_list'))
                    self._assert_banner_links(
                        response, collaboration, {participant_link, 'vket:manage'},
                    )
                    self.assertContains(response, '管理画面を開く')
                    self.assertContains(
                        response,
                        '参加申し込み' if participant_link == 'vket:apply' else '参加状況を確認',
                    )

    def test_banner_without_community_hides_participant_link(self):
        """集会に所属しない一般ユーザーには、集会選択が前提の申込リンクを出さない"""
        loner = make_user(user_name='vket_banner_loner', email='vket_banner_loner@example.com')
        today = timezone.localdate()
        collaboration = VketCollaboration.objects.create(
            slug='banner-loner',
            name='Loner Collab',
            period_start=today + timedelta(days=14),
            period_end=today + timedelta(days=21),
            registration_deadline=today + timedelta(days=5),
            lt_deadline=today + timedelta(days=10),
            phase=VketCollaboration.Phase.ENTRY_OPEN,
        )
        self.client.force_login(loner)
        response = self.client.get(reverse('event:my_list'))
        banner = response.context['vket_banner']
        self.assertIsNotNone(banner)
        self._assert_banner_links(response, collaboration, set())

    def test_staff_banner_links_to_manage_without_active_community(self):
        """Hub運営スタッフは集会未選択でもmy_listのバナーから管理画面へ遷移できる"""
        banner_staff = make_user(
            user_name='vket_banner_staff',
            email='vket_banner_staff@example.com',
            is_staff=True,
        )
        today = timezone.localdate()
        VketCollaboration.objects.create(
            slug='banner-staff-no-community',
            name='Staff No Community Collab',
            period_start=today + timedelta(days=14),
            period_end=today + timedelta(days=21),
            registration_deadline=today + timedelta(days=5),
            lt_deadline=today + timedelta(days=10),
            phase=VketCollaboration.Phase.ENTRY_OPEN,
        )
        for role in ('is_staff', 'is_superuser'):
            with self.subTest(role=role):
                banner_staff.is_staff = role == 'is_staff'
                banner_staff.is_superuser = role == 'is_superuser'
                banner_staff.save(update_fields=['is_staff', 'is_superuser'])
                self.client.force_login(banner_staff)
                response = self.client.get(reverse('event:my_list'))
                banner = response.context['vket_banner']
                self.assertIsNotNone(banner)
                self._assert_banner_links(response, banner['collaboration'], {'vket:manage'})
                self.assertContains(response, '管理画面を開く')
                self.assertNotContains(response, '参加状況を確認')

    def test_banner_scheduling_phase_shows_lt_deadline(self):
        """SCHEDULINGフェーズで申し込み済みの集会に発表登録締切が表示される"""
        today = timezone.localdate()
        collaboration = VketCollaboration.objects.create(
            slug='banner-scheduling',
            name='Scheduling Collab',
            period_start=today + timedelta(days=14),
            period_end=today + timedelta(days=21),
            registration_deadline=today - timedelta(days=5),
            lt_deadline=today + timedelta(days=3),
            phase=VketCollaboration.Phase.SCHEDULING,
        )
        VketParticipation.objects.create(
            collaboration=collaboration,
            community=self.community,
            progress=VketParticipation.Progress.APPLIED,
        )
        self._login_and_set_community()
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        banner = response.context['vket_banner']
        self.assertIsNotNone(banner)
        self.assertEqual(banner['message'], '発表者・テーマの登録締切')
        self.assertEqual(banner['days_until'], 3)
        self.assertIn('Scheduling Collab', banner['subtitle'])

    def test_banner_announcement_phase_shows_period(self):
        """ANNOUNCEMENTフェーズで開催期間が表示される"""
        today = timezone.localdate()
        VketCollaboration.objects.create(
            slug='banner-announcement',
            name='Announcement Collab',
            period_start=today + timedelta(days=7),
            period_end=today + timedelta(days=14),
            registration_deadline=today - timedelta(days=10),
            lt_deadline=today - timedelta(days=5),
            phase=VketCollaboration.Phase.ANNOUNCEMENT,
        )
        self._login_and_set_community()
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        banner = response.context['vket_banner']
        self.assertIsNotNone(banner)
        self.assertIn('Announcement Collab', banner['subtitle'])

    def test_banner_none_when_no_collaboration(self):
        """コラボが存在しない場合はバナーがNone"""
        self._login_and_set_community()
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['vket_banner'])

    def test_banner_deadline_today_shows_today_text(self):
        """締切が本日の場合「今日」と締切の名前が表示される"""
        today = timezone.localdate()
        VketCollaboration.objects.create(
            slug='banner-deadline-today',
            name='Deadline Today Collab',
            period_start=today + timedelta(days=14),
            period_end=today + timedelta(days=21),
            registration_deadline=today,
            lt_deadline=today + timedelta(days=10),
            phase=VketCollaboration.Phase.ENTRY_OPEN,
        )
        self._login_and_set_community()
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        banner = response.context['vket_banner']
        self.assertIsNotNone(banner)
        self.assertEqual(banner['days_until'], 0)
        self.assertEqual(banner['message'], '参加表明の締切です')
        self.assertContains(response, '今日')


class EventMyListCommunityQueryParamTest(TestCase):
    """?community=<id> でアクティブな集会を固定する挙動のテスト。"""

    def setUp(self):
        self.client = Client()
        self.user = make_user(
            user_name='QP User', email='qp_user@example.com', password='qppass123',
        )
        self.other_user = make_user(
            user_name='QP Other', email='qp_other@example.com', password='qppass123',
        )

        self.community_a = make_community(name='QP Community A', owner=self.user, organizers='QP')
        self.community_b = make_community(name='QP Community B', organizers='QP')
        self.foreign_community = make_community(
            name='QP Foreign Community', owner=self.other_user, organizers='QP',
        )
        make_community_member(
            self.community_b, self.user, role=CommunityMember.Role.STAFF,
        )

        past = timezone.now().date() - timedelta(days=7)
        self.event_a = make_event(
            self.community_a, event_date=past, start_time=time(22, 0), weekday='Mon',
        )
        self.event_b = make_event(
            self.community_b, event_date=past, start_time=time(21, 0), weekday='Fri',
        )
        self.foreign_event = make_event(
            self.foreign_community, event_date=past, start_time=time(20, 0), weekday='Wed',
        )

        self.client.force_login(self.user)
        session = self.client.session
        session['active_community_id'] = self.community_a.id
        session.save()

    def test_query_param_switches_to_specified_community(self):
        """所属集会を指定すると、その集会のイベントだけが表示されセッションも更新される"""
        response = self.client.get(
            reverse('event:my_list'), {'community': self.community_b.id}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['active_community'].id, self.community_b.id)
        event_ids = [event.id for event in response.context['events']]
        self.assertEqual(event_ids, [self.event_b.id])
        self.assertEqual(self.client.session['active_community_id'], self.community_b.id)

    def test_foreign_community_is_ignored(self):
        """権限のない集会IDは無視され、セッションも書き換わらない"""
        response = self.client.get(
            reverse('event:my_list'), {'community': self.foreign_community.id}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['active_community'].id, self.community_a.id)
        event_ids = [event.id for event in response.context['events']]
        self.assertNotIn(self.foreign_event.id, event_ids)
        self.assertEqual(self.client.session['active_community_id'], self.community_a.id)

    def test_non_numeric_community_falls_back(self):
        """非数値の集会IDでもエラーにならず既存の表示にフォールバックする"""
        response = self.client.get(reverse('event:my_list'), {'community': 'abc'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['active_community'].id, self.community_a.id)
        self.assertEqual(self.client.session['active_community_id'], self.community_a.id)

    def test_ended_community_is_ignored(self):
        """終了済みの所属集会は指定してもセッションが書き換わらない"""
        self.community_b.end_at = timezone.now().date() - timedelta(days=1)
        self.community_b.save(update_fields=['end_at'])

        response = self.client.get(
            reverse('event:my_list'), {'community': self.community_b.id}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['active_community'].id, self.community_a.id)
        self.assertEqual(self.client.session['active_community_id'], self.community_a.id)

    def test_cross_site_navigation_does_not_switch_community(self):
        """クロスサイト起点の遷移では集会が切り替わらない"""
        response = self.client.get(
            reverse('event:my_list'),
            {'community': self.community_b.id},
            headers={'sec-fetch-site': 'cross-site'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['active_community'].id, self.community_a.id)
        self.assertEqual(self.client.session['active_community_id'], self.community_a.id)

    def test_same_origin_navigation_switches_community(self):
        """同一オリジン起点の遷移では従来どおり集会が切り替わる"""
        response = self.client.get(
            reverse('event:my_list'),
            {'community': self.community_b.id},
            headers={'sec-fetch-site': 'same-origin'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['active_community'].id, self.community_b.id)
        self.assertEqual(self.client.session['active_community_id'], self.community_b.id)

    def test_pagination_keeps_community_param(self):
        """ページ送りしても集会指定が維持される"""
        page_size = EventMyList.paginate_by
        past_base = timezone.now().date() - timedelta(days=30)
        extra_events = [
            Event(
                community=self.community_b,
                date=past_base - timedelta(days=offset),
                start_time=time(21, 0),
                duration=60,
                weekday='Fri',
            )
            for offset in range(page_size)
        ]
        Event.objects.bulk_create(extra_events)

        response = self.client.get(
            reverse('event:my_list'), {'community': self.community_b.id, 'page': 2}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['active_community'].id, self.community_b.id)
        self.assertEqual(response.context['page_obj'].number, 2)
        self.assertEqual(
            response.context['current_query_params'],
            f'community={self.community_b.id}',
        )
        for event in response.context['events']:
            self.assertEqual(event.community_id, self.community_b.id)

    def test_superuser_views_foreign_events_without_switching_session(self):
        """管理者の対象指定は自分の集会の操作先を変更しない。"""
        self.user.is_superuser = True
        self.user.save(update_fields=['is_superuser'])
        today = timezone.localdate()
        future = make_event(self.foreign_community, event_date=today + timedelta(days=1))
        collaboration = VketCollaboration.objects.create(
            slug='foreign-view', name='対象集会のコラボ',
            period_start=today + timedelta(days=14),
            period_end=today + timedelta(days=21),
            registration_deadline=today + timedelta(days=5),
            lt_deadline=today + timedelta(days=10),
            phase=VketCollaboration.Phase.ENTRY_OPEN,
        )
        make_event_detail(future, status='draft')
        VketParticipation.objects.create(
            collaboration=collaboration, community=self.foreign_community, published_event=future,
        )
        response = self.client.get(reverse('event:my_list'), {'community': self.foreign_community.pk})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['is_override_community'])
        self.assertEqual(response.context['community'], self.foreign_community)
        self.assertEqual({event.pk for event in response.context['events']},
                         {self.foreign_event.pk, future.pk})
        self.assertEqual(self.client.session['active_community_id'], self.community_a.pk)
        self.assertContains(response, '管理者として閲覧中')
        soup = BeautifulSoup(response.content, 'html.parser')
        settings_link = soup.find('a', string='集会設定')
        self.assertEqual(settings_link['href'],
                         reverse('community:update_community', args=[self.foreign_community.pk]))
        self.assertIsNone(soup.select_one('form[action="' + reverse('community:switch') + '"]'))
        self.assertIsNone(soup.select_one('a[href="' + reverse('event:calendar_create') + '"]'))
        self.assertNotContains(response, '管理中の集会')
        for route in ('vket:apply', 'vket:status'):
            self.assertIsNone(soup.find('a', href=reverse(route, args=[collaboration.pk])))
        poster_warning = next(w for w in response.context['warnings'] if w['type'] == 'warning')
        self.assertEqual(poster_warning['link'],
                         reverse('community:update_community', args=[self.foreign_community.pk]))

    def test_superuser_foreign_empty_list_has_no_session_dependent_create_link(self):
        self.user.is_superuser = True
        self.user.save(update_fields=['is_superuser'])
        response = self.client.get(reverse('event:my_list'), {'community': self.foreign_community.pk})
        info_warning = next(w for w in response.context['warnings'] if w['type'] == 'info')
        self.assertIsNone(info_warning['link'])
        self.assertNotContains(response, reverse('event:calendar_create'))
        self.assertEqual(self.client.session['active_community_id'], self.community_a.pk)

    def test_staff_cannot_override_foreign_community(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.test_foreign_community_is_ignored()

    def test_superuser_cross_site_foreign_community_is_ignored(self):
        self.user.is_superuser = True
        self.user.save(update_fields=['is_superuser'])
        response = self.client.get(
            reverse('event:my_list'), {'community': self.foreign_community.pk},
            headers={'sec-fetch-site': 'cross-site'},
        )
        self.assertFalse(response.context['is_override_community'])
        self.assertEqual(response.context['active_community'], self.community_a)
        self.assertNotIn(self.foreign_event, response.context['events'])
        self.assertEqual(self.client.session['active_community_id'], self.community_a.pk)

    def test_superuser_ended_membership_does_not_become_override(self):
        self.user.is_superuser = True
        self.user.save(update_fields=['is_superuser'])
        self.test_ended_community_is_ignored()

    def test_superuser_ended_foreign_community_is_ignored(self):
        self.user.is_superuser = True
        self.user.save(update_fields=['is_superuser'])
        self.foreign_community.end_at = timezone.localdate() - timedelta(days=1)
        self.foreign_community.save(update_fields=['end_at'])
        response = self.client.get(reverse('event:my_list'), {'community': self.foreign_community.pk})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['is_override_community'])
        self.assertEqual(response.context['active_community'], self.community_a)
        self.assertNotIn(self.foreign_event, response.context['events'])
        self.assertEqual(self.client.session['active_community_id'], self.community_a.pk)

    def test_superuser_foreign_empty_community_does_not_suggest_hidden_registration(self):
        self.user.is_superuser = True
        self.user.save(update_fields=['is_superuser'])
        self.foreign_event.delete()
        response = self.client.get(reverse('event:my_list'), {'community': self.foreign_community.pk})
        self.assertContains(response, 'イベントがありません。')
        self.assertNotContains(response, '「イベント登録」を行ってください。')
        self.assertNotContains(response, reverse('event:calendar_create'))
