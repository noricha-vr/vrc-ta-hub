"""content_generation_service の純粋ヘルパー・4 段 JSON 修復・2 層構造化ログの単体テスト。"""
from __future__ import annotations

import json
from datetime import date
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase

from event.services.content_generation_service import (
    BlogOutput,
    BlogSources,
    _extract_json_block,
    _parse_json_with_fallbacks,
    generate_blog,
)
from tests.factories import make_community, make_event, make_event_detail


class ExtractJsonBlockTest(SimpleTestCase):
    def test_extracts_json_from_markdown_fence(self):
        raw = '解説です\n```json\n{"title": "T", "meta_description": "M", "text": "B"}\n```\n以上'
        self.assertEqual(
            _extract_json_block(raw),
            '{"title": "T", "meta_description": "M", "text": "B"}',
        )

    def test_returns_trimmed_response_when_fence_missing(self):
        raw = '  {"title": "T"}  '
        self.assertEqual(_extract_json_block(raw), '{"title": "T"}')


class ParseJsonWithFallbacksTest(SimpleTestCase):
    def test_stage1_normalizes_invalid_escape_sequences(self):
        # `\s` は JSON で不正だが正規化で `\\s` として解釈できる
        raw = r'{"title": "A\sB", "meta_description": "M", "text": "T"}'
        parsed = _parse_json_with_fallbacks(raw)
        self.assertEqual(parsed["title"], r"A\sB")

    def test_stage3_removes_control_characters(self):
        # 生の制御文字 (\x01) は正規化・クリーニングでは通らず、第 3 段で除去されて通る
        raw = '{"title": "T\x01A", "meta_description": "M", "text": "B"}'
        parsed = _parse_json_with_fallbacks(raw)
        self.assertEqual(parsed["title"], "TA")

    def test_stage4_aggressive_clean_strips_backslashes_and_control_chars(self):
        # 制御文字 + 不正エスケープの組み合わせは第 4 段の積極的クリーニングで通る
        raw = '{"title": "T\x01\\qA", "meta_description": "M", "text": "B"}'
        parsed = _parse_json_with_fallbacks(raw)
        self.assertEqual(parsed["title"], "TqA")

    def test_raises_value_error_when_json_decodes_to_none(self):
        with self.assertRaises(ValueError):
            _parse_json_with_fallbacks("null")

    def test_raises_json_decode_error_when_all_stages_fail(self):
        with self.assertRaises(json.JSONDecodeError) as ctx:
            _parse_json_with_fallbacks("{not valid json")
        self.assertIn("Unable to parse JSON after multiple attempts", str(ctx.exception))


class GenerateBlogStructuredLoggingContractTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.community = make_community(name="構造化ログ集会")
        cls.event = make_event(cls.community, event_date=date(2026, 6, 1))

    def _detail(self):
        return make_event_detail(
            self.event,
            theme="テーマ",
            speaker="発表者",
            youtube_url="https://www.youtube.com/watch?v=abcdefghijk",
            status="approved",
        )

    @patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"}, clear=False)
    @patch("event.services.content_generation_service.OpenAI")
    def test_response_processing_failure_emits_structured_silent_failure_log(self, mock_openai_cls):
        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value.choices = [
            MagicMock(message=MagicMock(tool_calls=None, content="{broken"))
        ]
        mock_openai_cls.return_value = mock_client
        detail = self._detail()

        with self.assertLogs("event.services.content_generation_service", level="ERROR") as ctx:
            result = generate_blog(
                detail,
                model="test-model",
                sources=BlogSources(transcript="字幕", pdf_content="", pdf_url=""),
            )

        self.assertEqual(result, BlogOutput(title="", meta_description="", text=""))
        silent_records = [r for r in ctx.records if r.getMessage() == "silent_failure"]
        self.assertEqual(len(silent_records), 1)
        self.assertEqual(
            getattr(silent_records[0], "event_type", ""),
            "blog_generation_response_processing_failed",
        )
        self.assertEqual(getattr(silent_records[0], "event_detail_id", None), detail.pk)
        self.assertTrue(getattr(silent_records[0], "is_silent", False))

    @patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"}, clear=False)
    @patch("event.services.content_generation_service.OpenAI")
    def test_openrouter_call_failure_emits_structured_silent_failure_and_api_key_hint(self, mock_openai_cls):
        mock_client = MagicMock()
        mock_client.chat.completions.create.side_effect = RuntimeError("Invalid API key provided")
        mock_openai_cls.return_value = mock_client
        detail = self._detail()

        with self.assertLogs("event.services.content_generation_service", level="ERROR") as ctx:
            result = generate_blog(
                detail,
                model="test-model",
                sources=BlogSources(transcript="字幕", pdf_content="", pdf_url=""),
            )

        self.assertEqual(result, BlogOutput(title="", meta_description="", text=""))
        self.assertTrue(
            any("OPENROUTER_API_KEY environment variable might be missing or invalid." in line for line in ctx.output)
        )
        silent_records = [r for r in ctx.records if r.getMessage() == "silent_failure"]
        self.assertEqual(len(silent_records), 1)
        self.assertEqual(
            getattr(silent_records[0], "event_type", ""),
            "blog_generation_openrouter_call_failed",
        )
        self.assertEqual(getattr(silent_records[0], "event_detail_id", None), detail.pk)
        self.assertTrue(getattr(silent_records[0], "is_silent", False))
