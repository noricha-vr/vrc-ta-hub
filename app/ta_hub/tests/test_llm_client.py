"""ta_hub.llm_client 共通ヘルパーの単体テスト。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from django.test import SimpleTestCase

from ta_hub.llm_client import (
    build_openai_compatible_client,
    close_db_connections_if_safe,
    normalize_llm_model_name,
)


class NormalizeLlmModelNameTest(SimpleTestCase):
    def test_strips_colon_suffix(self):
        self.assertEqual(
            normalize_llm_model_name("google/gemini-2.5-flash-lite-preview-06-17:free"),
            "google/gemini-2.5-flash-lite-preview-06-17",
        )

    def test_strips_only_after_first_colon(self):
        self.assertEqual(normalize_llm_model_name("provider/model:free:beta"), "provider/model")

    def test_keeps_plain_model_name(self):
        self.assertEqual(normalize_llm_model_name("google/gemini-3-flash-preview"), "google/gemini-3-flash-preview")


class BuildOpenAICompatibleClientTest(SimpleTestCase):
    def test_omits_base_url_and_default_headers_when_not_specified(self):
        client_cls = MagicMock(return_value="client-instance")

        client = build_openai_compatible_client(
            api_key="dummy-key",
            client_cls=client_cls,
        )

        self.assertEqual(client, "client-instance")
        client_cls.assert_called_once_with(api_key="dummy-key")

    def test_passes_base_url_extra_headers_and_extra_kwargs(self):
        client_cls = MagicMock(return_value="client-instance")

        client = build_openai_compatible_client(
            api_key="dummy-key",
            base_url="https://openrouter.ai/api/v1",
            extra_headers={"HTTP-Referer": "https://vrc-ta-hub.com/"},
            client_cls=client_cls,
            max_retries=0,
        )

        self.assertEqual(client, "client-instance")
        client_cls.assert_called_once_with(
            api_key="dummy-key",
            base_url="https://openrouter.ai/api/v1",
            default_headers={"HTTP-Referer": "https://vrc-ta-hub.com/"},
            max_retries=0,
        )


class CloseDbConnectionsIfSafeTest(SimpleTestCase):
    def test_closes_connections_when_not_in_atomic_block(self):
        close_all = MagicMock()
        handler = SimpleNamespace(
            all=lambda: [SimpleNamespace(in_atomic_block=False)],
            close_all=MagicMock(),
        )

        closed = close_db_connections_if_safe(
            close_connections=close_all,
            connections_handler=handler,
        )

        self.assertTrue(closed)
        close_all.assert_called_once_with()
        handler.close_all.assert_not_called()

    def test_skips_closing_when_any_connection_is_in_atomic_block(self):
        close_all = MagicMock()
        handler = SimpleNamespace(
            all=lambda: [
                SimpleNamespace(in_atomic_block=False),
                SimpleNamespace(in_atomic_block=True),
            ],
            close_all=MagicMock(),
        )

        closed = close_db_connections_if_safe(
            close_connections=close_all,
            connections_handler=handler,
        )

        self.assertFalse(closed)
        close_all.assert_not_called()
        handler.close_all.assert_not_called()

    def test_uses_handler_close_all_when_close_connections_omitted(self):
        handler = SimpleNamespace(
            all=lambda: [SimpleNamespace(in_atomic_block=False)],
            close_all=MagicMock(),
        )

        closed = close_db_connections_if_safe(connections_handler=handler)

        self.assertTrue(closed)
        handler.close_all.assert_called_once_with()
