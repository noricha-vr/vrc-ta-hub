import re

from django.contrib.messages import get_messages
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from user_account.models import APIKey
from user_account.tests.utils import create_discord_linked_user


RAW_KEY_RE = re.compile(r"^[A-Za-z0-9]{64}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class APIKeyViewsSecurityTests(TestCase):
    """APIキーの作成/表示まわりのセキュリティ要件をテストする。"""

    def setUp(self):
        self.client = Client()
        self.user = create_discord_linked_user(
            user_name="test_user",
            email="test_user@example.com",
            password="testpass123",
        )

        self.list_url = reverse("account:api_key_list")
        self.create_url = reverse("account:api_key_create")

    def test_create_api_key_stores_hash_and_shows_raw_key_only_once(self):
        """作成直後のみ平文キーが表示され、DBにはハッシュのみが保存されること。"""
        self.client.login(username="test_user@example.com", password="testpass123")

        response = self.client.post(
            self.create_url,
            {"name": "My API Key"},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "account/api_key_list.html")

        raw_key = response.context["new_api_key"]
        self.assertIsNotNone(raw_key)
        self.assertTrue(RAW_KEY_RE.match(raw_key))

        # DBには平文ではなくSHA-256(hex)が保存される
        api_key_obj = APIKey.objects.get(user=self.user, is_active=True)
        self.assertTrue(HEX64_RE.match(api_key_obj.key))
        self.assertNotEqual(api_key_obj.key, raw_key)
        self.assertEqual(api_key_obj.key, APIKey.hash_raw_key(raw_key))

        # messages には平文が含まれない（cookie経由の漏洩を防ぐ）
        for msg in get_messages(response.wsgi_request):
            self.assertNotIn(raw_key, str(msg))

        # 2回目以降は表示されない（セッションからpopされる）
        self.assertIsNone(self.client.session.get("new_api_key"))
        response2 = self.client.get(self.list_url)
        self.assertEqual(response2.status_code, 200)
        self.assertIsNone(response2.context["new_api_key"])
        self.assertNotContains(response2, raw_key)


class APIDocumentationNavigationTests(TestCase):
    def setUp(self):
        from tests.factories import make_user
        self.user = make_user()

    def test_key_settings_and_footer_navigation(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('account:api_key_list'))
        self.assertEqual(response.status_code, 200)
        for name in ['api-guide', 'swagger-ui', 'redoc', 'schema']:
            self.assertContains(response, reverse(name))
        self.assertContains(response, 'API使用方法')
        self.assertNotContains(response, 'generate_from_pdf')
        self.assertContains(response, '/api/v1/event-details/my_events/')
        self.assertContains(response, 'id="keyName"')
        settings_page = self.client.get(reverse('account:settings'))
        self.assertEqual(settings_page.status_code, 200)
        self.assertContains(settings_page, reverse('account:api_key_list'))
        self.client.logout()
        self.assertContains(self.client.get('/api/guide/'), reverse('api-guide'))

    def test_new_key_confirmation_links_and_selectors(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse('account:api_key_create'), {'name': '連携用'}, follow=True)
        self.assertEqual(response.status_code, 200)
        for selector in ['new-key-value', 'copy-new-key', 'reveal-new-key', 'keyName']:
            self.assertContains(response, f'id="{selector}"')
        self.assertContains(response, '保管できたら')
        self.assertContains(response, 'confirm-panel')

    @override_settings(DISCORD_AUTH_REQUIRED=True, DEBUG=False)
    def test_unlinked_user_can_only_bypass_discord_gate_for_exact_doc_paths(self):
        from django.test import RequestFactory
        from user_account.middleware import DiscordAuthRequiredMiddleware
        self.client.force_login(self.user)
        for path in ['/api/guide/', '/api/docs/', '/api/redoc/', '/api/schema/']:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)
        self.assertRedirects(self.client.get('/account/api-keys/'), '/account/discord-required/', fetch_redirect_response=False)
        middleware = DiscordAuthRequiredMiddleware(lambda request: None)
        for path in ['/api/guide/extra/', '/api/docs/extra/', '/api/redoc/extra/', '/api/schema/extra/', '/api/v1/event-details/']:
            request = RequestFactory().get(path)
            request.user = self.user
            self.assertTrue(middleware._should_redirect_to_discord(request), path)


class APIKeyGuideContractTests(TestCase):
    """ブラウザ Cookie に依存せず、ガイドの認証と権限エラー例を検証する。"""

    def setUp(self):
        from rest_framework.test import APIClient
        from tests.factories import make_community, make_event, make_event_detail, make_user
        self.api = APIClient()
        self.user = make_user()
        self.community = make_community(owner=self.user)
        self.event = make_event(self.community)
        self.detail = make_event_detail(self.event)
        other_event = make_event(make_community(name='別集会'))
        self.other_event = other_event
        self.other_detail = make_event_detail(other_event)
        self.raw_key = APIKey.generate_key()
        self.key = APIKey.objects.create(user=self.user, key=APIKey.hash_raw_key(self.raw_key))
        self.url = '/api/v1/event-details/my_events/'

    def test_auth_headers_and_error_codes_without_cookie(self):
        for header, expected_status, code in [
            ({}, 403, 'not_authenticated'),
            ({'HTTP_AUTHORIZATION': f'bearer {self.raw_key}'}, 403, 'not_authenticated'),
            ({'HTTP_AUTHORIZATION': f'Token {self.raw_key}'}, 403, 'not_authenticated'),
            ({'HTTP_AUTHORIZATION': self.raw_key}, 403, 'not_authenticated'),
            ({'HTTP_AUTHORIZATION': 'Bearer invalid-key'}, 403, 'invalid_api_key'),
            ({'HTTP_AUTHORIZATION': f'Bearer {self.raw_key}'}, 200, None),
            ({'HTTP_X_API_KEY': self.raw_key}, 200, None),
        ]:
            with self.subTest(status=expected_status, code=code, header_type=next(iter(header), 'none')):
                response = self.api.get(self.url, **header)
                self.assertEqual(response.status_code, expected_status)
                if code:
                    self.assertEqual(response.json()['code'], code)
                else:
                    self.assertEqual(response.json()[0]['event'], self.event.pk)

    def test_other_community_detail_and_event_errors(self):
        self.api.credentials(HTTP_AUTHORIZATION=f'Bearer {self.raw_key}')
        url = f'/api/v1/event-details/{self.other_detail.pk}/'
        for method in ['get', 'patch', 'delete']:
            response = getattr(self.api, method)(url)
            self.assertEqual((response.status_code, response.json()['code']), (404, 'not_found'))
        payload = {'event': self.other_event.pk, 'detail_type': 'LT', 'speaker': '発表者', 'theme': 'テーマ', 'status': 'pending'}
        response = self.api.post('/api/v1/event-details/', payload, format='json')
        self.assertEqual((response.status_code, response.json()['code']), (400, 'validation_error'))
        response = self.api.patch(f'/api/v1/event-details/{self.detail.pk}/', {'event': self.other_event.pk}, format='json')
        self.assertEqual((response.status_code, response.json()['code']), (400, 'validation_error'))

    def test_documented_creation_defaults_and_non_numeric_id_are_unchanged(self):
        self.api.credentials(HTTP_X_API_KEY=self.raw_key)
        response = self.api.post('/api/v1/event-details/', {'event': self.event.pk, 'speaker': '発表者', 'theme': 'テーマ'}, format='json')
        self.assertEqual(response.status_code, 201)
        from event.models import EventDetail
        detail = EventDetail.objects.get(pk=response.json()['id'])
        self.assertEqual((detail.status, detail.recording_policy), ('approved', 'forbidden'))
        response = self.api.get('/api/v1/event-details/abc/')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()['code'], 'not_found')
