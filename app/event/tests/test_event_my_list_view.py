"""EventMyList ダッシュボード機能・編集ボタン表示のテスト。"""

from datetime import time, timedelta

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from community.models import CommunityMember
from tests.factories import (
    make_community,
    make_community_member,
    make_event,
    make_event_detail,
    make_test_image,
    make_user,
)
from vket.models import VketCollaboration, VketParticipation


class EventMyListDashboardTest(TestCase):
    """EventMyListダッシュボード機能のテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.client = Client()

        # ユーザー作成
        self.user = make_user(
            user_name='Dashboard User',
            email='dashboard@example.com',
            password='dashboardpass123',
        )

        # 複数の集会を作成
        self.community1 = make_community(
            name='Community One',
            owner=self.user,
            organizers='Organizer 1',
        )

        self.community2 = make_community(
            name='Community Two',
            start_time=time(21, 0),
            duration=90,
            weekdays=['Fri'],
            organizers='Organizer 2',
        )
        make_community_member(
            self.community2,
            self.user,
            role=CommunityMember.Role.STAFF,
        )

    def test_communities_in_context(self):
        """コンテキストに所属集会一覧が含まれる"""
        self.client.force_login(self.user)
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        communities = response.context['communities']
        community_ids = [c.id for c in communities]

        self.assertIn(self.community1.id, community_ids)
        self.assertIn(self.community2.id, community_ids)

    def test_active_community_in_context(self):
        """コンテキストにアクティブな集会が含まれる"""
        self.client.force_login(self.user)
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        active_community = response.context['active_community']
        self.assertIsNotNone(active_community)

    def test_switch_active_community(self):
        """集会切り替えが機能する"""
        self.client.force_login(self.user)

        # community2をアクティブに設定
        response = self.client.post(
            reverse('community:switch'),
            {'community_id': self.community2.id},
            HTTP_REFERER=reverse('event:my_list')
        )

        # マイページにリダイレクトして確認
        response = self.client.get(reverse('event:my_list'))
        active_community = response.context['active_community']

        self.assertEqual(active_community.id, self.community2.id)

    def test_warnings_for_missing_poster(self):
        """ポスター未設定の警告が表示される"""
        self.client.force_login(self.user)
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        warnings = response.context['warnings']

        # ポスター未設定警告を検索
        poster_warning = None
        for w in warnings:
            if 'ポスター画像' in w['message']:
                poster_warning = w
                break

        self.assertIsNotNone(poster_warning)
        self.assertEqual(poster_warning['type'], 'warning')

    def test_warnings_for_no_future_events(self):
        """今後のイベントがない警告が表示される"""
        self.client.force_login(self.user)
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        warnings = response.context['warnings']

        # 今後のイベントなし警告を検索
        event_warning = None
        for w in warnings:
            if '今後のイベント' in w['message']:
                event_warning = w
                break

        self.assertIsNotNone(event_warning)
        self.assertEqual(event_warning['type'], 'info')

    def test_no_event_warning_when_future_events_exist(self):
        """未来のイベントがある場合は警告が表示されない"""
        # 未来のイベントを作成
        make_event(self.community1)

        self.client.force_login(self.user)
        response = self.client.get(reverse('event:my_list'))

        warnings = response.context['warnings']

        # 今後のイベントなし警告がないことを確認
        event_warning = None
        for w in warnings:
            if '今後のイベント' in w['message']:
                event_warning = w
                break

        self.assertIsNone(event_warning)

    def test_no_poster_warning_when_poster_exists(self):
        """ポスター画像がある場合は警告が表示されない"""
        # ポスター画像を設定
        self.community1.poster_image = make_test_image()
        self.community1.save()

        self.client.force_login(self.user)
        response = self.client.get(reverse('event:my_list'))

        warnings = response.context['warnings']

        # ポスター未設定警告がないことを確認
        poster_warning = None
        for w in warnings:
            if 'ポスター画像' in w['message']:
                poster_warning = w
                break

        self.assertIsNone(poster_warning)

    def test_dropdown_shows_when_multiple_communities(self):
        """複数の集会がある場合ドロップダウンが表示される"""
        self.client.force_login(self.user)
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        # ドロップダウンのHTMLが含まれる
        self.assertContains(response, 'dropdown-toggle')
        self.assertContains(response, 'Community One')
        self.assertContains(response, 'Community Two')

    def test_no_dropdown_with_single_community(self):
        """単一の集会の場合ドロップダウンは表示されない"""
        # 新しいユーザーと集会を作成（単一の集会のみ）
        single_user = make_user(
            user_name='Single User',
            email='single@example.com',
            password='singlepass123',
        )
        make_community(
            name='Single Community',
            owner=single_user,
            weekdays=['Wed'],
            organizers='Single Organizer',
        )

        self.client.force_login(single_user)
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        # 単一の集会の場合、コンテキストには1つだけ
        communities = response.context['communities']
        self.assertEqual(len(communities), 1)
        # 集会名は表示されるが、ドロップダウンとしてではない
        self.assertContains(response, 'Single Community')

    def test_quick_action_buttons_displayed(self):
        """クイックアクションボタンが表示される"""
        self.client.force_login(self.user)
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        # クイックアクションボタンのテキストが含まれる
        self.assertContains(response, 'イベント登録')
        self.assertContains(response, '自分の発表申請')
        self.assertContains(response, '発表履歴')
        self.assertContains(response, '集会設定')
        self.assertContains(response, '公開ページ')

    def test_lt_application_link_is_separate_from_community_navigation(self):
        """本人の申請一覧は集会管理のナビとは分けて表示する。"""
        self.client.force_login(self.user)
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(response.content, 'html.parser')
        href = reverse('account:lt_application_list')
        self.assertIsNone(soup.select_one(f'.mylist-nav a[href="{href}"]'))
        link = soup.select_one(f'nav[aria-label="個人用"] a[href="{href}"]')
        self.assertIsNotNone(link)
        self.assertEqual(link.get_text(strip=True), '自分の発表申請')

    def test_lt_application_link_displayed_without_community(self):
        """集会未所属ユーザーでもLT申請一覧リンクに到達できる"""
        participant = make_user(
            user_name='Participant User',
            email='participant@example.com',
            password='participantpass123',
        )

        self.client.force_login(participant)
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '自分の発表申請')
        self.assertContains(response, reverse('account:lt_application_list'))
        # イベント登録ボタン（calendar_createへのリンク）が表示されないこと
        self.assertNotContains(response, reverse('event:calendar_create'))

    def test_pending_lt_shows_approve_reject_buttons(self):
        """承認待ちLT申請に承認・却下ボタンが表示される"""
        event = make_event(self.community1)
        detail = make_event_detail(
            event,
            theme='テスト発表',
            speaker='テスト発表者',
            start_time=time(22, 30),
            applicant=self.user,
            status='pending',
        )

        self.client.force_login(self.user)
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '承認待ち')
        self.assertContains(response, f'approveModal{detail.pk}')
        self.assertContains(response, f'rejectModal{detail.pk}')

    def test_pending_lt_modals_rendered_outside_card(self):
        """承認・却下モーダルがcard要素の外に出力される（CSSトランジション干渉回避）"""
        event = make_event(self.community1)
        detail = make_event_detail(
            event,
            theme='モーダル配置テスト',
            speaker='テスト発表者',
            start_time=time(22, 30),
            applicant=self.user,
            status='pending',
        )

        self.client.force_login(self.user)
        response = self.client.get(reverse('event:my_list'))
        content = response.content.decode()

        # モーダルDOMがcard-body内ではなく、paginationの後に配置されていることを確認
        modal_approve_pos = content.find(f'id="approveModal{detail.pk}"')
        modal_reject_pos = content.find(f'id="rejectModal{detail.pk}"')

        # モーダルが存在することを確認
        self.assertGreater(modal_approve_pos, -1)
        self.assertGreater(modal_reject_pos, -1)

        # モーダルがpaginationの後に出力されていることを確認
        pagination_pos = content.find('pagination')
        self.assertGreater(modal_approve_pos, pagination_pos)
        self.assertGreater(modal_reject_pos, pagination_pos)

    def test_approved_lt_no_modals(self):
        """承認済みLT申請にはモーダルが出力されない"""
        event = make_event(self.community1)
        make_event_detail(
            event,
            theme='承認済み発表',
            speaker='テスト発表者',
            start_time=time(22, 30),
            applicant=self.user,
            status='approved',
        )

        self.client.force_login(self.user)
        response = self.client.get(reverse('event:my_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '承認済み')
        self.assertNotContains(response, 'approveModal')
        self.assertNotContains(response, 'rejectModal')


class EventMyListEditButtonTest(TestCase):
    """my_list テンプレートの開始時刻編集ボタン表示テスト。"""

    def setUp(self):
        self.client = Client()
        self.owner = make_user(user_name='EB Owner', email='eb_owner@example.com')
        self.community = make_community(
            name='EB Community',
            owner=self.owner,
            weekdays=['Sat'],
            organizers='EB',
        )

    def test_pencil_button_shown_for_future_event(self):
        future = timezone.now().date() + timedelta(days=14)
        event = make_event(self.community, event_date=future, weekday='SAT')
        self.client.force_login(self.owner)
        response = self.client.get(reverse('event:my_list'))
        self.assertEqual(response.status_code, 200)
        update_url = reverse('event:update', kwargs={'pk': event.pk})
        self.assertContains(response, update_url)

    def test_pencil_button_hidden_for_past_event(self):
        past = timezone.now().date() - timedelta(days=14)
        event = make_event(self.community, event_date=past, weekday='SAT')
        self.client.force_login(self.owner)
        response = self.client.get(reverse('event:my_list'))
        self.assertEqual(response.status_code, 200)
        update_url = reverse('event:update', kwargs={'pk': event.pk})
        self.assertNotContains(response, update_url)

    def test_pencil_button_disabled_during_vket_lock(self):
        today = timezone.localdate()
        future = today + timedelta(days=2)
        event = make_event(self.community, event_date=future, weekday='SAT')
        collab = VketCollaboration.objects.create(
            slug='eb-vket',
            name='EB Vket',
            phase=VketCollaboration.Phase.LOCKED,
            period_start=future - timedelta(days=1),
            period_end=future + timedelta(days=1),
            registration_deadline=today - timedelta(days=5),
            lt_deadline=today - timedelta(days=3),
        )
        VketParticipation.objects.create(
            collaboration=collab,
            community=self.community,
            lifecycle=VketParticipation.Lifecycle.ACTIVE,
            published_event=event,
        )
        self.client.force_login(self.owner)
        response = self.client.get(reverse('event:my_list'))
        self.assertEqual(response.status_code, 200)
        update_url = reverse('event:update', kwargs={'pk': event.pk})
        # 有効なリンクとしては表示されない（disabled ラップ）
        self.assertNotContains(response, f'href="{update_url}"')
        self.assertContains(response, 'Vketコラボ期間中は編集できません')
