"""内部 API の契約テスト専用。HTTP エンドポイントには登録しない。"""
import json

from drf_spectacular.views import SpectacularAPIView
from rest_framework.test import APIRequestFactory


def get_internal_schema():
    view = SpectacularAPIView.as_view(custom_settings={
        'PREPROCESSING_HOOKS': ['drf_spectacular.hooks.preprocess_exclude_path_format'],
    })
    response = view(APIRequestFactory().get('/api/schema/?format=json'))
    response.render()
    assert response.status_code == 200
    return json.loads(response.content)
