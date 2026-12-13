"""LT申請一覧・承認/却下エンドポイント・公開フィルタ・モデル既定値のテスト。"""

from datetime import date, time, timedelta
from unittest.mock import patch

from django.test import Client, TestCase
from django.urls import reverse

from event.models import Event, EventDetail
from tests.factories import (
    make_community,
    make_event,
    make_event_detail,
    make_user,
)
from user_account.tests.utils import create_discord_linked_user


class LTApplicationListTest(TestCase):
    """LT申請一覧のテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.client = Client()

        # Discord連携済みの主催者
        self.owner = create_discord_linked_user(
            user_name='Owner',
            email='owner@example.com',
            password='ownerpass123'
        )

        # Discord連携済みの申請者
        self.applicant = create_discord_linked_user(
            user_name='Applicant',
            email='applicant@example.com',
            password='applicantpass123'
        )

        # 集会・イベント作成（accepts_lt_application は元コードと同様デフォルトのまま）
        self.community = make_community(owner=self.owner)
        self.event = make_event(self.community)

        # 各ステータスの申請を作成（時刻は元コード通り）
        self.pending_app = make_event_detail(
            self.event,
            applicant=self.applicant,
            theme='Pending Theme',
            speaker='Speaker 1',
            duration=15,
            status='pending',
            start_time=time(22, 0),
        )
        self.approved_app = make_event_detail(
            self.event,
            applicant=self.applicant,
            theme='Approved Theme',
            speaker='Speaker 2',
            duration=15,
            status='approved',
            start_time=time(22, 15),
        )
        self.rejected_app = make_event_detail(
            self.event,
            applicant=self.applicant,
            theme='Rejected Theme',
            speaker='Speaker 3',
            duration=15,
            status='rejected',
            rejection_reason='Test reason',
            start_time=time(22, 30),
        )

    def test_list_redirects_to_my_list(self):
        """申請一覧URLはマイリストにリダイレクトされる"""
        self.client.force_login(self.owner)
        url = reverse('community:lt_application_list', kwargs={'pk': self.community.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 302)
        self.assertIn('my_list', response.url)


class LTApplicationApproveRejectViewTest(TestCase):
    """LT申請の承認/却下ビュー（新API）のテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.client = Client()

        # Discord連携済みの主催者
        self.owner = create_discord_linked_user(
            user_name='Owner',
            email='owner@example.com',
            password='ownerpass123'
        )

        # Discord連携済みの申請者
        self.applicant = create_discord_linked_user(
            user_name='Applicant',
            email='applicant@example.com',
            password='applicantpass123'
        )

        # 集会作成
        self.community = make_community(owner=self.owner)

        # イベント作成
        self.event = make_event(self.community)

        # 申請（pending状態のEventDetail）
        self.pending_application = make_event_detail(
            self.event,
            theme='Test Theme',
            speaker='Test Speaker',
            duration=15,
            start_time=time(22, 0),
            status='pending',
            applicant=self.applicant,
        )

    @patch('event.notifications.send_mail')
    def test_approve_via_new_endpoint(self, mock_send_mail):
        """新しいエンドポイントで申請を承認できる"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_approve', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url)

        # リダイレクト確認
        self.assertEqual(response.status_code, 302)

        # ステータス更新確認
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'approved')

    @patch('event.notifications.send_mail')
    def test_reject_via_new_endpoint(self, mock_send_mail):
        """新しいエンドポイントで申請を却下できる"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_reject', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, {
            'rejection_reason': 'Test rejection reason',
        })

        # リダイレクト確認
        self.assertEqual(response.status_code, 302)

        # ステータス更新確認
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'rejected')
        self.assertEqual(self.pending_application.rejection_reason, 'Test rejection reason')

    def test_reject_requires_reason(self):
        """却下時は理由が必要"""
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_reject', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, {
            'rejection_reason': '',  # 空
        })

        # リダイレクト（エラーメッセージ付き）
        self.assertEqual(response.status_code, 302)

        # ステータスは変更されていない
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'pending')

    def test_approve_requires_permission(self):
        """承認には管理者権限が必要"""
        self.client.force_login(self.applicant)

        url = reverse('event:lt_application_approve', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url)

        # リダイレクト（権限エラー）
        self.assertEqual(response.status_code, 302)

        # ステータスは変更されていない
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'pending')

    def test_reject_requires_permission(self):
        """却下には管理者権限が必要"""
        self.client.force_login(self.applicant)

        url = reverse('event:lt_application_reject', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, {
            'rejection_reason': 'Test reason',
        })

        # リダイレクト（権限エラー）
        self.assertEqual(response.status_code, 302)

        # ステータスは変更されていない
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'pending')

    def test_approve_already_processed(self):
        """既に処理済みの申請は承認できない"""
        self.pending_application.status = 'approved'
        self.pending_application.save()

        self.client.force_login(self.owner)

        url = reverse('event:lt_application_approve', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url)

        # リダイレクト
        self.assertEqual(response.status_code, 302)

    def test_reject_already_processed(self):
        """既に処理済みの申請は却下できない"""
        self.pending_application.status = 'approved'
        self.pending_application.save()

        self.client.force_login(self.owner)

        url = reverse('event:lt_application_reject', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, {
            'rejection_reason': 'Test reason',
        })

        # リダイレクト
        self.assertEqual(response.status_code, 302)

        # ステータスは変更されていない（approvedのまま）
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'approved')

    @patch('event.notifications.send_mail')
    def test_approve_ajax_response(self, mock_send_mail):
        """AJAX経由での承認時にJSONレスポンスが返る"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_approve', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'status': 'approved'})

        # ステータス更新も確認
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'approved')

    @patch('event.notifications.send_mail')
    def test_reject_ajax_response(self, mock_send_mail):
        """AJAX経由での却下時にJSONレスポンスが返る"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_reject', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(
            url,
            {'rejection_reason': 'Test rejection reason'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'status': 'rejected'})

        # ステータス更新も確認
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'rejected')
        self.assertEqual(self.pending_application.rejection_reason, 'Test rejection reason')

    def test_approve_ajax_permission_error(self):
        """AJAX経由で権限エラー時にステータス403とJSONが返る"""
        self.client.force_login(self.applicant)

        url = reverse('event:lt_application_approve', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

        self.assertEqual(response.status_code, 403)
        response_data = response.json()
        self.assertEqual(response_data['success'], False)
        self.assertIn('error', response_data)

        # ステータスは変更されていない
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'pending')

    def test_reject_ajax_already_processed(self):
        """AJAX経由で既処理申請時にステータス400とJSONが返る"""
        self.pending_application.status = 'approved'
        self.pending_application.save()

        self.client.force_login(self.owner)

        url = reverse('event:lt_application_reject', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(
            url,
            {'rejection_reason': 'Test reason'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest'
        )

        self.assertEqual(response.status_code, 400)
        response_data = response.json()
        self.assertEqual(response_data['success'], False)
        self.assertIn('error', response_data)

        # ステータスは変更されていない（approvedのまま）
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'approved')


class CommunityDetailFilterTest(TestCase):
    """コミュニティ詳細ページでのEventDetailフィルタリングテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.client = Client()

        # ユーザー作成
        self.user = make_user(user_name='TestUser', email='test@example.com')

        # 集会作成
        self.community = make_community()

        # 未来のイベント作成
        self.event = make_event(self.community)

        # 承認済みのEventDetail
        self.approved_detail = make_event_detail(
            self.event,
            theme='Approved Theme',
            speaker='Approved Speaker',
            status='approved',
            duration=15,
            start_time=time(22, 0),
        )

        # 承認待ちのEventDetail
        self.pending_detail = make_event_detail(
            self.event,
            theme='Pending Theme',
            speaker='Pending Speaker',
            status='pending',
            applicant=self.user,
            duration=15,
            start_time=time(22, 15),
        )

    def test_community_detail_only_shows_approved_details(self):
        """コミュニティ詳細ページでは承認済みのEventDetailのみ表示"""
        url = reverse('community:detail', kwargs={'pk': self.community.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Approved Theme')
        self.assertNotContains(response, 'Pending Theme')


class EventModelTest(TestCase):
    """Eventモデルのテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.user = make_user(user_name='TestUser', email='test@example.com')
        self.community = make_community()

    def test_accepts_lt_application_default_true(self):
        """accepts_lt_applicationのデフォルト値はTrue"""
        event = Event.objects.create(
            community=self.community,
            date=date.today() + timedelta(days=7),
            start_time=time(22, 0),
            duration=60,
            weekday='Mon'
        )

        self.assertTrue(event.accepts_lt_application)


class EventDetailModelTest(TestCase):
    """EventDetailモデルのテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.user = make_user(user_name='TestUser', email='test@example.com')
        self.community = make_community()
        self.event = make_event(self.community)

    def test_status_default_approved(self):
        """statusのデフォルト値はapproved"""
        detail = EventDetail.objects.create(
            event=self.event,
            theme='Test Theme',
            speaker='Test Speaker',
            duration=15,
            start_time=time(22, 0),
        )

        self.assertEqual(detail.status, 'approved')

    def test_applicant_can_be_null(self):
        """applicantはnull可"""
        detail = EventDetail.objects.create(
            event=self.event,
            theme='Test Theme',
            speaker='Test Speaker',
            duration=15,
            start_time=time(22, 0),
        )

        self.assertIsNone(detail.applicant)

    def test_additional_info_default_empty(self):
        """additional_infoのデフォルト値は空文字"""
        detail = EventDetail.objects.create(
            event=self.event,
            theme='Test Theme',
            speaker='Test Speaker',
            duration=15,
            start_time=time(22, 0),
        )

        self.assertEqual(detail.additional_info, '')
