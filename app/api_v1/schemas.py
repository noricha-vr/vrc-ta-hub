from drf_spectacular.extensions import OpenApiAuthenticationExtension


PUBLIC_API_OPERATIONS = frozenset({
    ('/api/v1/community/', 'GET'),
    ('/api/v1/community/{id}/', 'GET'),
    ('/api/v1/community/gathering-list/', 'GET'),
    ('/api/v1/event/', 'GET'),
    ('/api/v1/event/{id}/', 'GET'),
    ('/api/v1/event_detail/', 'GET'),
    ('/api/v1/event_detail/{id}/', 'GET'),
    ('/api/v1/event-details/', 'GET'),
    ('/api/v1/event-details/', 'POST'),
    ('/api/v1/event-details/{id}/', 'GET'),
    ('/api/v1/event-details/{id}/', 'PUT'),
    ('/api/v1/event-details/{id}/', 'PATCH'),
    ('/api/v1/event-details/{id}/', 'DELETE'),
    ('/api/v1/event-details/my_events/', 'GET'),
})

# 前処理時点では DRF の {pk} → {id} 変換前なので、既知の4ルートだけ対応付ける。
_SCHEMA_PATH_ALIASES = {
    '/api/v1/community/{pk}/': '/api/v1/community/{id}/',
    '/api/v1/event/{pk}/': '/api/v1/event/{id}/',
    '/api/v1/event_detail/{pk}/': '/api/v1/event_detail/{id}/',
    '/api/v1/event-details/{pk}/': '/api/v1/event-details/{id}/',
}


def filter_public_api_endpoints(endpoints):
    return [
        endpoint for endpoint in endpoints
        if (_SCHEMA_PATH_ALIASES.get(endpoint[0], endpoint[0]), endpoint[2])
        in PUBLIC_API_OPERATIONS
    ]


class APIKeyAuthenticationScheme(OpenApiAuthenticationExtension):
    target_class = 'api_v1.authentication.APIKeyAuthentication'
    name = ['BearerAuth', 'ApiKeyHeaderAuth']

    def get_security_requirement(self, auto_schema):
        return [{'BearerAuth': []}, {'ApiKeyHeaderAuth': []}]

    def get_security_definition(self, auto_schema):
        return [
            {
                'type': 'http',
                'scheme': 'bearer',
                'description': 'APIキーのみ入力してください（自動で Authorization: Bearer <KEY> ヘッダーが付与されます）',
            },
            {
                'type': 'apiKey',
                'in': 'header',
                'name': 'X-API-Key',
                'description': 'X-API-Key ヘッダーで API キーを送信します',
            },
        ]
