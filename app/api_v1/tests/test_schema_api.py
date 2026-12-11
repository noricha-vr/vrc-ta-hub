import json

from django.test import TestCase, override_settings

from api_v1.schemas import PUBLIC_API_OPERATIONS, filter_public_api_endpoints
from api_v1.tests.schema_helpers import get_internal_schema
from tests.factories import make_user
from django.urls import reverse

from api_v1.serializers import GatheringListSchemaSerializer


class SchemaAPITest(TestCase):
    def test_bot_installation_schema_exposes_lookup_status_and_key_authentication(self):
        payload = get_internal_schema()
        lookup = payload['paths']['/api/v1/bot-installation/']['get']
        update = payload['paths']['/api/v1/bot-installation/status/']['post']
        parameter = next(item for item in lookup['parameters'] if item['name'] == 'guild_id')
        self.assertTrue(parameter['required'])
        self.assertEqual(parameter['in'], 'query')
        self.assertEqual(parameter['schema']['pattern'], '^[0-9]{17,20}$')
        schemas = payload['components']['schemas']
        self.assertEqual(set(schemas['BotInstallation']['properties']), {
            'id', 'community_id', 'status', 'guild_id', 'notification_channel_id',
            'webhook_configured', 'hub_delivery',
        })
        delivery_schema = schemas['BotInstallation']['properties']['hub_delivery']
        delivery_schema = delivery_schema.get('allOf', [delivery_schema])[0]
        if '$ref' in delivery_schema:
            delivery_schema = schemas[delivery_schema['$ref'].rsplit('/', 1)[1]]
        self.assertEqual(set(delivery_schema['enum']), {'bot', 'webhook', 'none'})
        request_schema = schemas['BotInstallationStatusRequest']
        self.assertEqual(set(request_schema['required']), {'installation_id', 'guild_id', 'status'})
        channel_schema = request_schema['properties']['notification_channel_id']
        self.assertEqual(channel_schema['type'], 'string')
        self.assertEqual(channel_schema['maxLength'], 20)
        self.assertIn('[0-9]{17,20}', channel_schema['pattern'])
        status_schema = request_schema['properties']['status']
        if '$ref' in status_schema:
            status_schema = schemas[status_schema['$ref'].rsplit('/', 1)[1]]
        self.assertEqual(set(status_schema['enum']), {'configured', 'removed'})
        self.assertEqual(
            update['requestBody']['content']['application/json']['schema']['$ref'],
            '#/components/schemas/BotInstallationStatusRequest',
        )
        for operation in (lookup, update):
            self.assertEqual(operation['security'], [{'BearerAuth': []}, {'ApiKeyHeaderAuth': []}])
            self.assertEqual(operation['responses']['200']['content']['application/json']['schema']['$ref'],
                             '#/components/schemas/BotInstallation')
            self.assertTrue({'400', '403', '404'}.issubset(operation['responses']))

    def test_community_by_discord_schema_exposes_query_and_response(self):
        payload = get_internal_schema()
        operation = payload['paths']['/api/v1/community-by-discord/']['get']
        parameter = next(item for item in operation['parameters'] if item['name'] == 'discord_id')
        self.assertTrue(parameter['required'])
        self.assertEqual(parameter['in'], 'query')
        self.assertEqual(parameter['schema']['type'], 'string')
        self.assertEqual(parameter['schema']['pattern'], '^[0-9]{17,20}$')
        self.assertEqual(
            operation['responses']['200']['content']['application/json']['schema']['$ref'],
            '#/components/schemas/CommunityByDiscord',
        )
        schemas = payload['components']['schemas']
        self.assertEqual(set(schemas['CommunityByDiscord']['properties']), {'discord_id', 'communities'})
        membership_properties = schemas['DiscordCommunityMembership']['properties']
        self.assertEqual(set(membership_properties), {'id', 'name', 'role', 'recording_allowed'})
        self.assertEqual(membership_properties['recording_allowed']['type'], 'boolean')
        self.assertTrue(operation['security'])
        self.assertNotIn({}, operation['security'])

    def test_gathering_list_schema_serializer_exposes_fields_for_openapi(self):
        serializer = GatheringListSchemaSerializer()

        self.assertIn('ジャンル', serializer.fields)
        self.assertIn('ポスター転載可', serializer.fields)
        self.assertEqual(serializer.fields['ポスター転載可'].__class__.__name__, 'BooleanField')

    def test_schema_endpoint_includes_gathering_list_response_schema(self):
        response = self.client.get(f"{reverse('schema')}?format=json")

        self.assertEqual(response.status_code, 200)

        payload = json.loads(response.content)
        response_schema = payload['paths']['/api/v1/community/gathering-list/']['get']['responses']['200']
        item_schema = response_schema['content']['application/json']['schema']['items']
        self.assertEqual(item_schema['$ref'], '#/components/schemas/GatheringList')

        gathering_list_schema = payload['components']['schemas']['GatheringList']
        properties = gathering_list_schema['properties']

        self.assertEqual(gathering_list_schema['type'], 'object')
        self.assertIn('ジャンル', properties)
        self.assertIn('ポスター転載可', properties)
        self.assertEqual(properties['ポスター転載可']['type'], 'boolean')

    def test_schema_endpoint_returns_valid_openapi_json(self):
        """スキーマエンドポイントが有効な OpenAPI JSON を返すことを確認する。"""
        response = self.client.get(f"{reverse('schema')}?format=json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/vnd.oai.openapi+json')

        payload = json.loads(response.content)
        self.assertEqual(payload['openapi'], '3.0.3')
        self.assertEqual(payload['info']['title'], '技術・学術系イベントHub API')
        self.assertEqual(payload['info']['version'], '1.0.0')

    def test_schema_endpoint_contains_expected_paths(self):
        """スキーマが全 API パスを含んでいることを確認する。"""
        response = self.client.get(f"{reverse('schema')}?format=json")
        payload = json.loads(response.content)
        paths = payload['paths']

        expected_paths = [
            '/api/v1/community/',
            '/api/v1/event/',
            '/api/v1/event_detail/',
        ]
        for expected_path in expected_paths:
            self.assertIn(expected_path, paths, f"{expected_path} がスキーマに含まれていない")

    def test_schema_endpoint_always_accessible(self):
        """スキーマエンドポイントは DEBUG に関係なく常にアクセス可能であることを確認する。

        テスト環境は DEBUG=False で動作するため、これ自体が本番相当の確認になる。
        """
        response = self.client.get(f"{reverse('schema')}?format=json")

        self.assertEqual(response.status_code, 200)



@override_settings(DEBUG=False)
class PublicAPIDocumentationTest(TestCase):
    def schema(self):
        response = self.client.get('/api/schema/?format=json')
        self.assertEqual(response.status_code, 200)
        return json.loads(response.content)

    def test_documentation_pages_are_public_in_production(self):
        for path in ['/api/guide/', '/api/docs/', '/api/redoc/', '/api/schema/']:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    def test_key_page_documentation_links_work_in_production(self):
        from html.parser import HTMLParser

        class LinkParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.links = set()

            def handle_starttag(self, tag, attrs):
                if tag == 'a':
                    href = dict(attrs).get('href', '')
                    if href in {'/api/guide/', '/api/docs/', '/api/redoc/', '/api/schema/?format=json'}:
                        self.links.add(href)

        self.client.force_login(make_user())
        response = self.client.get(reverse('account:api_key_list'))
        self.assertEqual(response.status_code, 200)
        parser = LinkParser()
        parser.feed(response.content.decode())
        self.assertEqual(parser.links, {'/api/guide/', '/api/docs/', '/api/redoc/', '/api/schema/?format=json'})
        for link in parser.links:
            self.assertEqual(self.client.get(link).status_code, 200, link)

    def test_public_schema_is_exact_allowlist_and_has_no_internal_components(self):
        schema = self.schema()
        operations = {(path, method.upper()) for path, item in schema['paths'].items() for method in item}
        self.assertEqual(operations, PUBLIC_API_OPERATIONS)
        self.assertEqual(len(schema['paths']), 10)
        self.assertEqual(len(operations), 14)
        internal = get_internal_schema()
        internal_paths = set(internal['paths']) - set(schema['paths'])
        self.assertEqual(len(internal_paths), 20)
        self.assertIn('/api/v1/event-details/{id}/review/', internal_paths)
        # 公開操作から参照しない内部 component が再帰的に残っていないことを確認する。
        internal_components = set(internal['components']['schemas']) - set(schema['components']['schemas'])
        self.assertTrue({'BotInstallation', 'CommunityByDiscord', 'RecurrenceRule'}.issubset(internal_components))
        self.assertEqual(set(schema['components']['schemas']), {
            'BlankEnum', 'Community', 'DetailTypeEnum', 'Event', 'EventDetail',
            'EventDetailMyEvents', 'EventDetailMyEventsStatusEnum', 'EventDetailWrite',
            'EventDetailWriteRequest', 'EventDetailWriteStatusEnum', 'GatheringList',
            'PatchedEventDetailWriteRequest', 'PlatformEnum', 'RecordingPolicyEnum', 'WeekdayEnum',
        })
        self.assertEqual(schema, self.schema())

    def test_authentication_is_two_alternatives_without_header_parameter(self):
        schema = self.schema()
        schemes = schema['components']['securitySchemes']
        self.assertEqual((schemes['BearerAuth']['type'], schemes['BearerAuth']['scheme']), ('http', 'bearer'))
        self.assertEqual((schemes['ApiKeyHeaderAuth']['type'], schemes['ApiKeyHeaderAuth']['in'], schemes['ApiKeyHeaderAuth']['name']), ('apiKey', 'header', 'X-API-Key'))
        for path, method in PUBLIC_API_OPERATIONS:
            operation = schema['paths'][path][method.lower()]
            self.assertFalse(any(p['name'] == 'Authorization' for p in operation.get('parameters', [])))
            if path in {'/api/v1/event-details/', '/api/v1/event-details/{id}/', '/api/v1/event-details/my_events/'}:
                self.assertEqual(operation['security'], [{'BearerAuth': []}, {'ApiKeyHeaderAuth': []}])
        from drf_spectacular.settings import spectacular_settings
        self.assertFalse(spectacular_settings.SWAGGER_UI_SETTINGS['persistAuthorization'])

    def test_status_enum_and_management_id_types(self):
        schema = self.schema()
        status = schema['components']['schemas']['EventDetailMyEvents']['properties']['status']
        self.assertTrue(status['readOnly'])
        if '$ref' not in status:
            status = status.get('allOf', [status])[0]
        if '$ref' in status:
            status = schema['components']['schemas'][status['$ref'].rsplit('/', 1)[1]]
        self.assertEqual(set(status['enum']), {'pending', 'approved', 'rejected'})
        for operation in schema['paths']['/api/v1/event-details/{id}/'].values():
            parameter = next(p for p in operation['parameters'] if p['name'] == 'id')
            self.assertEqual(parameter['schema']['type'], 'integer')

    def test_internal_helper_does_not_pollute_public_settings(self):
        before = self.schema()
        self.assertIn('/api/v1/recording-ops/snapshot/', get_internal_schema()['paths'])
        self.assertEqual(before, self.schema())

    def test_unknown_paths_methods_and_subpaths_fail_closed(self):
        endpoints = [
            ('/api/v1/event-details/{pk}/', '', 'GET', object()),
            ('/api/v1/event-details/{pk}/review/', '', 'POST', object()),
            ('/api/v1/event-details/my_events/extra/', '', 'GET', object()),
            ('/api/v1/event/', '', 'POST', object()),
            ('/api/v1/new-api/', '', 'GET', object()),
        ]
        self.assertEqual(filter_public_api_endpoints(endpoints), endpoints[:1])

    def test_guide_contains_safe_examples_copy_controls_and_navigation(self):
        response = self.client.get('/api/guide/')
        for text in ['status', 'pending', 'approved', 'forbidden', 'invalid_api_key', 'not_authenticated', 'read_only_api_key', 'vket_locked', 'validation_error', 'Bearer', 'X-API-Key', 'multipart/form-data', '100 リクエスト / 分', 'data-api-copy']:
            self.assertContains(response, text)
        for name in ['swagger-ui', 'redoc', 'schema', 'account:api_key_list']:
            self.assertContains(response, reverse(name))

    def test_docs_and_redoc_pin_cdn_versions_without_latest(self):
        for url_name in ('swagger-ui', 'redoc'):
            response = self.client.get(reverse(url_name))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, '@latest')
