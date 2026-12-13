"""コミュニティ関連の権限テスト（セキュリティ）."""

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from community.models import Community


User = get_user_model()


class WaitingListSuperuserOnlyTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(
            user_name="normal_user",
            email="normal@example.com",
            password="testpass123",
        )
        self.superuser = User.objects.create_superuser(
            user_name="admin_user",
            email="admin@example.com",
            password="adminpass123",
        )

    def test_waiting_list_is_forbidden_for_non_superuser(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("community:waiting_list"))
        self.assertEqual(response.status_code, 403)

    def test_waiting_list_is_allowed_for_superuser(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("community:waiting_list"))
        self.assertEqual(response.status_code, 200)


class PendingCommunityDetailPermissionsTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(
            user_name="normal_user2",
            email="normal2@example.com",
            password="testpass123",
        )
        self.superuser = User.objects.create_superuser(
            user_name="admin_user2",
            email="admin2@example.com",
            password="adminpass123",
        )
        self.pending_community = Community.objects.create(
            name="Pending Community",
            status="pending",
            frequency="毎週",
            organizers="Org",
        )

    def test_pending_community_detail_is_hidden_from_regular_user(self):
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("community:detail", kwargs={"pk": self.pending_community.pk})
        )
        self.assertEqual(response.status_code, 404)

    def test_pending_community_detail_is_hidden_from_anonymous_user(self):
        response = self.client.get(reverse('community:detail', args=[self.pending_community.pk]))
        self.assertEqual(response.status_code, 404)

    def test_staff_can_view_without_administrator_controls(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.client.force_login(self.user)
        response = self.client.get(reverse('community:detail', args=[self.pending_community.pk]))
        self.assertEqual(response.status_code, 200)
        for route in ('accept', 'reject', 'admin_cleanup', 'update_community'):
            self.assertNotContains(response, reverse(f'community:{route}', args=[self.pending_community.pk]))
        for text in ('集会主催者の連絡先', '管理者メンテナンス', '集会情報を編集',
                     'title="イベント管理"', f'/admin/community/community/{self.pending_community.pk}/change/'):
            self.assertNotContains(response, text)
        self.assertFalse(response.context.get('show_accept_button', False))
        self.assertFalse(response.context.get('show_reject_button', False))
        self.assertFalse(response.context['can_view_analytics'])

    def test_staff_cannot_approve_or_reject_by_direct_post(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.client.force_login(self.user)
        for route in ('accept', 'reject'):
            with self.subTest(route=route):
                response = self.client.post(reverse(f'community:{route}', args=[self.pending_community.pk]))
                self.assertEqual(response.status_code, 302)
                self.pending_community.refresh_from_db()
                self.assertEqual(self.pending_community.status, 'pending')

    def test_pending_community_detail_is_visible_to_superuser(self):
        self.client.force_login(self.superuser)
        response = self.client.get(
            reverse("community:detail", kwargs={"pk": self.pending_community.pk})
        )
        self.assertEqual(response.status_code, 200)

        self.assertContains(response, reverse('community:accept', args=[self.pending_community.pk]))
        self.assertContains(response, reverse('community:reject', args=[self.pending_community.pk]))
        self.assertTrue(response.context['show_accept_button'])
        self.assertTrue(response.context['show_reject_button'])
