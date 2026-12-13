"""対象集会の明示指定と、従来のセッション依存経路の保存契約。"""
from datetime import timedelta

from bs4 import BeautifulSoup
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from tests.factories import make_community, make_user


class TargetedCommunityUpdateTests(TestCase):
    def setUp(self):
        self.owner = make_user(email='target-owner@example.com')
        self.admin = make_user(email='target-admin@example.com', is_superuser=True, is_staff=True)
        self.staff = make_user(email='target-staff@example.com', is_staff=True)
        self.community_a = make_community(name='集会 A', owner=self.owner)
        self.community_b = make_community(name='集会 B', owner=self.owner)
        self.community_c = make_community(name='集会 C')
        self.admin_community = make_community(name='管理者の集会', owner=self.admin)
        self.client.force_login(self.owner)
        self.set_active(self.community_a)

    def set_active(self, community):
        session = self.client.session
        session['active_community_id'] = community.pk
        session.save()

    def update_url(self, community):
        return reverse('community:update_community', args=[community.pk])

    def payload(self, community, name='更新した集会'):
        return {
            'name': name, 'start_time': '22:00', 'duration': '60',
            'weekdays': ['Mon'], 'frequency': community.frequency,
            'organizers': community.organizers, 'platform': community.platform,
        }

    def test_detail_actions_target_displayed_community(self):
        for user in (self.owner, self.admin):
            with self.subTest(user=user.pk):
                self.client.force_login(user)
                response = self.client.get(reverse('community:detail', args=[self.community_b.pk]))
                soup = BeautifulSoup(response.content, 'html.parser')
                self.assertEqual(soup.select_one('a[title="集会情報を編集"]')['href'],
                                 self.update_url(self.community_b))
                self.assertEqual(soup.select_one('a[title="イベント管理"]')['href'],
                                 f'{reverse("event:my_list")}?community={self.community_b.pk}')

    def test_owner_saves_only_target_and_activates_it(self):
        url = self.update_url(self.community_b)
        page = self.client.get(url)
        soup = BeautifulSoup(page.content, 'html.parser')
        self.assertEqual(soup.select_one('#community-form')['action'], url)
        self.assertFalse(page.context['is_superuser_only_edit'])
        # 設定画面内のセッション依存導線（カレンダー設定・集会設定）が対象集会と一致するよう GET 時に同期する
        self.assertEqual(self.client.session['active_community_id'], self.community_b.pk)
        response = self.client.post(url, self.payload(self.community_b))
        self.assertRedirects(response, reverse('community:settings'), fetch_redirect_response=False)
        self.community_a.refresh_from_db()
        self.community_b.refresh_from_db()
        self.assertEqual(self.community_a.name, '集会 A')
        self.assertEqual(self.community_b.name, '更新した集会')
        self.assertEqual(self.client.session['active_community_id'], self.community_b.pk)

    def test_owner_cross_site_get_uses_standalone_form_without_switching_session(self):
        url = self.update_url(self.community_b)
        page = self.client.get(url, headers={'sec-fetch-site': 'cross-site'})
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context['is_superuser_only_edit'])
        self.assertEqual(self.client.session['active_community_id'], self.community_a.pk)
        soup = BeautifulSoup(page.content, 'html.parser')
        self.assertEqual(soup.select_one('#community-form')['action'], url)
        self.assertIsNone(soup.select_one('#integrations'))
        self.assertIsNone(soup.select_one('.admin-subnav'))

    def test_superuser_edits_foreign_community_without_changing_session(self):
        self.client.force_login(self.admin)
        self.set_active(self.admin_community)
        url = self.update_url(self.community_c)
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context['is_superuser_only_edit'])
        soup = BeautifulSoup(page.content, 'html.parser')
        self.assertEqual(soup.select_one('#community-form')['action'], url)
        self.assertEqual(len(soup.select('button[form]')), 1)
        self.assertIsNone(soup.select_one('.admin-toc'))
        self.assertIsNone(soup.select_one('.admin-subnav'))
        for section in ('#notification-form', '#lt-form', '#integrations', '#members', '#danger'):
            self.assertIsNone(soup.select_one(section))
        detail_url = reverse('community:detail', args=[self.community_c.pk])
        self.assertEqual(soup.select_one('.breadcrumb a')['href'], detail_url)
        self.assertEqual(soup.select_one('[data-admin-action-bar] a')['href'], detail_url)
        self.assertEqual(self.client.session['active_community_id'], self.admin_community.pk)
        response = self.client.post(url, self.payload(self.community_c))
        self.assertRedirects(response, detail_url, fetch_redirect_response=False)
        self.community_a.refresh_from_db()
        self.admin_community.refresh_from_db()
        self.community_c.refresh_from_db()
        self.assertEqual(self.community_a.name, '集会 A')
        self.assertEqual(self.admin_community.name, '管理者の集会')
        self.assertEqual(self.community_c.name, '更新した集会')
        self.assertEqual(self.client.session['active_community_id'], self.admin_community.pk)

    def test_invalid_superuser_post_keeps_target_and_form_errors(self):
        self.client.force_login(self.admin)
        self.set_active(self.admin_community)
        url = self.update_url(self.community_c)
        response = self.client.post(url, self.payload(self.community_c, name=''))
        self.assertEqual(response.status_code, 200)
        self.assertIn('name', response.context['form'].errors)
        self.assertContains(response, f'action="{url}"')
        self.assertEqual(self.client.session['active_community_id'], self.admin_community.pk)
        self.community_c.refresh_from_db()
        self.assertEqual(self.community_c.name, '集会 C')

    def test_foreign_community_is_forbidden_to_regular_user_and_staff(self):
        for user in (self.owner, self.staff):
            self.client.force_login(user)
            for method in (self.client.get, self.client.post):
                with self.subTest(user=user.pk, method=method.__name__):
                    response = method(self.update_url(self.community_c), self.payload(self.community_c))
                    self.assertEqual(response.status_code, 403)
        self.community_c.refresh_from_db()
        self.assertEqual(self.community_c.name, '集会 C')

    def test_legacy_update_without_membership_stays_forbidden_to_superuser(self):
        admin = make_user(email='no-memberships@example.com', is_superuser=True)
        self.client.force_login(admin)
        self.assertEqual(self.client.get(reverse('community:update')).status_code, 403)

    def test_ended_member_update_returns_to_detail_without_activation(self):
        self.community_b.end_at = timezone.localdate() - timedelta(days=1)
        self.community_b.save(update_fields=['end_at'])
        self.set_active(self.community_b)
        page = self.client.get(self.update_url(self.community_b))
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context['is_superuser_only_edit'])
        soup = BeautifulSoup(page.content, 'html.parser')
        self.assertIsNone(soup.select_one('#integrations'))
        self.assertIsNone(soup.select_one('.admin-subnav'))
        response = self.client.post(self.update_url(self.community_b), self.payload(self.community_b))
        self.assertRedirects(response, reverse('community:detail', args=[self.community_b.pk]),
                             fetch_redirect_response=False)
        self.assertEqual(self.client.session['active_community_id'], self.community_a.pk)
