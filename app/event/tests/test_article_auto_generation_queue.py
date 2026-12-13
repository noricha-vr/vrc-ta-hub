"""記事の自動生成待ち行列（process_article_generation_queue）のテスト。"""

from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from event.models import EventDetail, article_body_hash
from event.services import article_generation
from event.services.article_generation import MAX_ATTEMPTS, MAX_DEFERRALS, process_article_generation_queue
from tests.factories import make_community, make_event, make_event_detail, make_user

from event.tests._article_auto_generation_base import (
    ArticleConsent,
    ArticleState,
    GENERATED,
    OTHER_VIDEO_URL,
    PDF_TEXT,
    SLIDE_NAME,
    TRANSCRIPT,
    VIDEO_ID,
    VIDEO_URL,
    _fake_transcript,
    _link_vket_presentation,
    _openrouter_client,
    _sent_prompts,
)


@override_settings(GEMINI_MODEL='test-model')
@patch.dict('os.environ', {'OPENROUTER_API_KEY': 'test-key'}, clear=False)
@patch('event.services.article_generation.ensure_pdf_thumbnail', return_value=False)
@patch('event.notifications.send_mail', return_value=1)
@patch('event.services.content_generation_service._copy_uploaded_file_to_temp_path', return_value='/tmp/none.pdf')
@patch('event.services.content_generation_service._extract_pdf_text', return_value=PDF_TEXT)
@patch('event.services.content_generation_service.get_transcript', side_effect=_fake_transcript)
@patch('event.services.content_generation_service.OpenAI')
class ArticleGenerationQueueTest(TestCase):
    """待ち行列の処理（生成・手動編集の保護・再試行）。"""

    def setUp(self):
        self.applicant = make_user(user_name='speaker', email='speaker@example.com')
        self.event = make_event(make_community(name='生成の集会'), event_date=date.today() - timedelta(days=1))

    def _due_detail(self, **extra):
        """記事化 OK で、生成待ちの期限が来ている発表を作る。"""
        defaults = {
            'status': 'approved',
            'applicant': self.applicant,
            'article_consent': ArticleConsent.OK,
            'youtube_url': VIDEO_URL,
            'slide_file': SLIDE_NAME,
        }
        defaults.update(extra)
        detail = make_event_detail(self.event, **defaults)
        self._make_due(detail)
        return detail

    def _make_due(self, detail, minutes_ago=1):
        EventDetail.objects.filter(pk=detail.pk).update(
            article_generation_requested_at=timezone.now() - timedelta(minutes=minutes_ago),
        )

    def test_generates_article_from_video_and_pdf(self, openai_class, *_mocks):
        openai_class.return_value = _openrouter_client()
        send_mail, ensure_thumbnail = _mocks[3], _mocks[4]
        detail = self._due_detail()

        def thumbnail_after_commit(target, save=False):
            # サムネイル（ストレージへの書き込み）は記事の保存が確定した後に作る
            self.assertEqual(EventDetail.objects.get(pk=target.pk).h1, GENERATED['title'])
            self.assertTrue(save)
            return False

        ensure_thumbnail.side_effect = thumbnail_after_commit

        result = process_article_generation_queue()
        ensure_thumbnail.assert_called_once()

        self.assertEqual(result['generated'], 1)
        self.assertEqual(result['processed'], 1)
        self.assertEqual(result['pending'], 0)
        self.assertEqual(result['results'][0]['outcome'], 'generated')
        prompt = _sent_prompts(openai_class)[0]
        self.assertIn(TRANSCRIPT, prompt)
        self.assertIn(PDF_TEXT, prompt)

        detail.refresh_from_db()
        self.assertEqual(detail.h1, GENERATED['title'])
        self.assertEqual(detail.contents, GENERATED['text'])
        self.assertEqual(detail.meta_description, GENERATED['meta_description'])
        self.assertEqual(detail.article_source_video_id, VIDEO_ID)
        self.assertEqual(detail.article_source_slide_name, SLIDE_NAME)
        self.assertEqual(
            detail.article_body_hash, article_body_hash(detail.h1, detail.contents, detail.meta_description),
        )
        self.assertIsNotNone(detail.article_generated_at)
        self.assertIsNone(detail.article_generation_requested_at)
        self.assertEqual(detail.article_state(), ArticleState.AUTO)

        send_mail.assert_called_once()
        self.assertEqual(send_mail.call_args.kwargs['recipient_list'], ['speaker@example.com'])
        self.assertIn('公開しました', send_mail.call_args.kwargs['subject'])
        edit_path = reverse('account:lt_application_edit', kwargs={'pk': detail.pk})
        self.assertIn(edit_path, send_mail.call_args.kwargs['html_message'])
        self.assertIn('確認・修正はこちら', send_mail.call_args.kwargs['html_message'])

    def test_regenerates_with_both_inputs_when_second_input_arrives(self, openai_class, *_mocks):
        """PDF だけで作った後に動画が来たら、字幕と PDF を合わせて作り直す。通知は最初の 1 回だけ。"""
        send_mail = _mocks[3]
        openai_class.return_value = _openrouter_client()
        detail = self._due_detail(youtube_url='')
        process_article_generation_queue()
        first_prompt = _sent_prompts(openai_class)[0]
        self.assertIn(PDF_TEXT, first_prompt)
        self.assertNotIn(TRANSCRIPT, first_prompt)

        detail.refresh_from_db()
        detail.youtube_url = VIDEO_URL
        detail.save()
        self._make_due(detail)
        openai_class.return_value = _openrouter_client({**GENERATED, 'text': '字幕も使って作り直した本文'})
        result = process_article_generation_queue()

        self.assertEqual(result['generated'], 1)
        second_prompt = _sent_prompts(openai_class)[0]
        self.assertIn(TRANSCRIPT, second_prompt)
        self.assertIn(PDF_TEXT, second_prompt)
        detail.refresh_from_db()
        self.assertEqual(detail.contents, '字幕も使って作り直した本文')
        self.assertEqual(detail.article_source_video_id, VIDEO_ID)
        send_mail.assert_called_once()
        self.assertIsNotNone(detail.article_published_notified_at)

    def test_waits_for_transcript_when_video_is_added(self, openai_class, get_transcript, extract_pdf_text,
                                                      copy_to_temp, *_mocks):
        """PDF で作った後に動画が来ても、字幕がまだ無ければ作り直さずに待つ（待つ時は PDF も読まない）。"""
        get_transcript.side_effect = lambda video_id, language='ja': None
        detail = self._due_detail(h1='PDF の記事', contents='PDF から作った本文', youtube_url='')
        fields = detail.record_generated_article(used_sources=('', SLIDE_NAME))
        detail.save(update_fields=fields)
        detail.youtube_url = VIDEO_URL
        detail.save()
        self._make_due(detail)

        result = process_article_generation_queue()

        self.assertEqual(result['deferred'], 1)
        self.assertEqual(result['results'][0]['reason'], 'waiting_for_transcript')
        openai_class.return_value.chat.completions.create.assert_not_called()
        copy_to_temp.assert_not_called()
        extract_pdf_text.assert_not_called()
        detail.refresh_from_db()
        self.assertEqual(detail.contents, 'PDF から作った本文')
        self.assertEqual(detail.article_generation_last_error, 'waiting_for_transcript')
        self.assertGreater(detail.article_generation_requested_at, timezone.now())

    def test_last_attempt_uses_pdf_only_and_does_not_record_video(self, openai_class, get_transcript, *_mocks):
        """字幕を上限まで待っても無ければ PDF だけで作り、字幕を使っていない動画は生成元に記録しない。"""
        get_transcript.side_effect = lambda video_id, language='ja': None
        openai_class.return_value = _openrouter_client()
        detail = self._due_detail()
        EventDetail.objects.filter(pk=detail.pk).update(article_generation_deferrals=MAX_DEFERRALS)

        result = process_article_generation_queue()

        self.assertEqual(result['generated'], 1)
        self.assertNotIn(TRANSCRIPT, _sent_prompts(openai_class)[0])
        detail.refresh_from_db()
        self.assertEqual(detail.article_source_video_id, '')
        self.assertEqual(detail.article_source_slide_name, SLIDE_NAME)

    def test_regenerates_when_transcript_appears_after_pdf_only_article(self, openai_class, get_transcript, *_mocks):
        """字幕なしで作った記事は「作り直し不要」扱いにせず、次の印で字幕も使って作り直す。"""
        openai_class.return_value = _openrouter_client()
        detail = self._due_detail(h1='PDF の記事', contents='PDF から作った本文')
        fields = detail.record_generated_article(used_sources=('', SLIDE_NAME))
        detail.save(update_fields=fields)
        self._make_due(detail)

        result = process_article_generation_queue()

        self.assertEqual(result['generated'], 1)
        self.assertIn(TRANSCRIPT, _sent_prompts(openai_class)[0])
        detail.refresh_from_db()
        self.assertEqual(detail.article_source_video_id, VIDEO_ID)

    def test_does_not_overwrite_manually_edited_article(self, openai_class, *_mocks):
        openai_class.return_value = _openrouter_client()
        detail = self._due_detail(h1='生成した記事', contents='生成した本文')
        fields = detail.record_generated_article()
        detail.save(update_fields=fields)
        detail.contents = '発表者が直した本文'
        detail.save()
        self._make_due(detail)

        result = process_article_generation_queue()

        self.assertEqual(result['skipped_manual'], 1)
        self.assertEqual(result['results'][0]['reason'], 'manual_edit')
        openai_class.return_value.chat.completions.create.assert_not_called()
        detail.refresh_from_db()
        self.assertEqual(detail.contents, '発表者が直した本文')
        self.assertIsNone(detail.article_generation_requested_at)

    def test_does_not_overwrite_summary_edited_by_hand(self, openai_class, *_mocks):
        """管理画面や API で要約だけを直した記事も、次の生成で上書きしない。"""
        openai_class.return_value = _openrouter_client()
        detail = self._due_detail(h1='生成した記事', contents='生成した本文', meta_description='生成した要約')
        detail.save(update_fields=detail.record_generated_article())
        detail.meta_description = '管理画面で直した要約'
        detail.save()
        detail.youtube_url = OTHER_VIDEO_URL
        detail.save()
        self._make_due(detail)

        result = process_article_generation_queue()

        self.assertEqual(result['skipped_manual'], 1)
        openai_class.return_value.chat.completions.create.assert_not_called()
        detail.refresh_from_db()
        self.assertEqual(detail.meta_description, '管理画面で直した要約')
        self.assertEqual(detail.h1, '生成した記事')

    def test_edit_during_generation_is_not_overwritten(self, openai_class, *_mocks):
        """生成中に発表者が本文を書いたら、生成結果で上書きしない。"""
        client = _openrouter_client()
        detail = self._due_detail()
        completion = client.chat.completions.create.return_value

        def edit_then_respond(*args, **kwargs):
            EventDetail.objects.filter(pk=detail.pk).update(contents='生成中に書いた本文')
            return completion

        client.chat.completions.create.side_effect = edit_then_respond
        openai_class.return_value = client

        result = process_article_generation_queue()

        self.assertEqual(result['skipped_manual'], 1)
        detail.refresh_from_db()
        self.assertEqual(detail.contents, '生成中に書いた本文')
        self.assertEqual(detail.h1, '')
        # 書き込まなかった時はサムネイルも作らない（ストレージに孤児を残さない）
        _mocks[4].assert_not_called()
        # 通知も送らない
        _mocks[3].assert_not_called()

    def test_new_input_during_generation_is_processed_next_time(self, openai_class, *_mocks):
        """生成中に新しい入力が来たら書き込まず、新しい印を残す。"""
        client = _openrouter_client()
        detail = self._due_detail(youtube_url='')
        completion = client.chat.completions.create.return_value

        def upload_then_respond(*args, **kwargs):
            current = EventDetail.objects.get(pk=detail.pk)
            current.youtube_url = VIDEO_URL
            current.save()
            return completion

        client.chat.completions.create.side_effect = upload_then_respond
        openai_class.return_value = client

        result = process_article_generation_queue()

        self.assertEqual(result['skipped'], 1)
        self.assertEqual(result['results'][0]['reason'], 'superseded')
        detail.refresh_from_db()
        self.assertEqual(detail.h1, '')
        self.assertIsNotNone(detail.article_generation_requested_at)
        _mocks[4].assert_not_called()

    def test_input_removed_during_generation_is_not_stored(self, openai_class, *_mocks):
        """生成中に PDF が外されたら、外した PDF で作った記事は書かず、生成待ちに戻して残った入力で作り直す。"""
        client = _openrouter_client()
        detail = self._due_detail()
        completion = client.chat.completions.create.return_value

        def remove_slide_then_respond(*args, **kwargs):
            current = EventDetail.objects.get(pk=detail.pk)
            current.slide_file = ''
            current.save()
            return completion

        client.chat.completions.create.side_effect = remove_slide_then_respond
        openai_class.return_value = client

        result = process_article_generation_queue()

        self.assertEqual(result['skipped'], 1)
        self.assertEqual(result['results'][0]['reason'], 'inputs_changed')
        detail.refresh_from_db()
        self.assertEqual(detail.h1, '')
        self.assertIsNotNone(detail.article_generation_requested_at)
        self.assertLessEqual(detail.article_generation_requested_at, timezone.now())
        self.assertEqual(detail.article_generation_attempts, 0)
        _mocks[4].assert_not_called()
        _mocks[3].assert_not_called()

        client.chat.completions.create.side_effect = None
        result = process_article_generation_queue()

        self.assertEqual(result['generated'], 1)
        self.assertNotIn(PDF_TEXT, _sent_prompts(openai_class)[-1])
        detail.refresh_from_db()
        self.assertEqual((detail.article_source_video_id, detail.article_source_slide_name), (VIDEO_ID, ''))

    def test_claimed_then_deleted_before_reload_is_skipped(self, openai_class, *_mocks):
        """取った直後に論理削除されても 500 にせず、対象外としてスキップする。"""
        detail = self._due_detail()
        real_try_claim = article_generation._try_claim

        def claim_then_delete(pk, requested_at, lease_until):
            claimed = real_try_claim(pk, requested_at, lease_until)
            EventDetail.objects.filter(pk=pk).update(deleted_at=timezone.now())
            return claimed

        with patch.object(article_generation, '_try_claim', side_effect=claim_then_delete):
            result = process_article_generation_queue()

        self.assertEqual(result['skipped'], 1)
        self.assertEqual(result['results'][0]['reason'], 'not_eligible')
        openai_class.return_value.chat.completions.create.assert_not_called()
        self.assertIsNone(EventDetail.all_objects.get(pk=detail.pk).article_generation_requested_at)

    def test_deleted_during_generation_is_skipped(self, openai_class, *_mocks):
        """生成中に発表が論理削除されたら書き込まず、印を外して呼び出しを正常に終える。"""
        client = _openrouter_client()
        detail = self._due_detail()
        completion = client.chat.completions.create.return_value

        def delete_then_respond(*args, **kwargs):
            EventDetail.objects.get(pk=detail.pk).soft_delete()
            return completion

        client.chat.completions.create.side_effect = delete_then_respond
        openai_class.return_value = client

        result = process_article_generation_queue()

        self.assertEqual(result['skipped'], 1)
        self.assertEqual(result['results'][0]['reason'], 'not_eligible')
        deleted = EventDetail.all_objects.get(pk=detail.pk)
        self.assertEqual(deleted.h1, '')
        self.assertIsNone(deleted.article_generation_requested_at)

    def test_skips_when_already_generated_from_same_inputs(self, openai_class, *_mocks):
        openai_class.return_value = _openrouter_client()
        detail = self._due_detail(h1='生成した記事', contents='生成した本文')
        fields = detail.record_generated_article()
        detail.save(update_fields=fields)
        self._make_due(detail)

        result = process_article_generation_queue()

        self.assertEqual(result['skipped'], 1)
        self.assertEqual(result['results'][0]['reason'], 'unchanged')
        openai_class.return_value.chat.completions.create.assert_not_called()

    def test_skips_and_clears_when_no_longer_eligible(self, openai_class, *_mocks):
        detail = self._due_detail()
        EventDetail.objects.filter(pk=detail.pk).update(article_consent=ArticleConsent.NG)

        result = process_article_generation_queue()

        self.assertEqual(result['skipped'], 1)
        self.assertEqual(result['results'][0]['reason'], 'not_eligible')
        openai_class.return_value.chat.completions.create.assert_not_called()
        detail.refresh_from_db()
        self.assertIsNone(detail.article_generation_requested_at)

    def test_failure_records_error_and_retries_later(self, openai_class, get_transcript, extract_pdf_text, *_mocks):
        """入力のテキストが取れない時（文字の無い PDF など）は記事を作らず、間を空けて再試行する。"""
        extract_pdf_text.return_value = ''
        detail = self._due_detail(youtube_url='')

        result = process_article_generation_queue()

        self.assertEqual(result['failed'], 1)
        self.assertFalse(result['results'][0]['gave_up'])
        openai_class.return_value.chat.completions.create.assert_not_called()
        detail.refresh_from_db()
        self.assertEqual(detail.article_generation_attempts, 1)
        self.assertEqual(detail.article_generation_last_error, 'no_source_text')
        self.assertGreater(detail.article_generation_requested_at, timezone.now())
        self.assertEqual(process_article_generation_queue()['processed'], 0)

    def test_empty_llm_output_is_a_failure(self, openai_class, *_mocks):
        client = MagicMock()
        client.chat.completions.create.return_value.choices = [
            MagicMock(message=MagicMock(content=None, tool_calls=None))
        ]
        openai_class.return_value = client
        detail = self._due_detail()

        result = process_article_generation_queue()

        self.assertEqual(result['failed'], 1)
        detail.refresh_from_db()
        self.assertEqual(detail.article_generation_last_error, 'empty_output')
        self.assertEqual(detail.h1, '')

    def test_gives_up_after_max_attempts(self, openai_class, get_transcript, *_mocks):
        """字幕を待ちきった後、入力が無いまま失敗が上限に達したら諦めて印を外す。"""
        get_transcript.side_effect = lambda video_id, language='ja': None
        detail = self._due_detail(slide_file='')
        EventDetail.objects.filter(pk=detail.pk).update(
            article_generation_attempts=MAX_ATTEMPTS - 1, article_generation_deferrals=MAX_DEFERRALS,
        )

        result = process_article_generation_queue()

        self.assertTrue(result['results'][0]['gave_up'])
        detail.refresh_from_db()
        self.assertEqual(detail.article_generation_attempts, MAX_ATTEMPTS)
        self.assertEqual(detail.article_generation_last_error, 'no_source_text')
        self.assertIsNone(detail.article_generation_requested_at)

    def test_processes_oldest_first_up_to_limit(self, openai_class, *_mocks):
        openai_class.return_value = _openrouter_client()
        details = [self._due_detail(theme=f'発表{i}') for i in range(3)]
        for minutes_ago, detail in zip((30, 20, 10), details):
            self._make_due(detail, minutes_ago=minutes_ago)

        result = process_article_generation_queue(limit=2)

        self.assertEqual(result['processed'], 2)
        self.assertEqual(result['pending'], 1)
        self.assertEqual(
            [r['event_detail_id'] for r in result['results']],
            [details[0].pk, details[1].pk],
        )

    def test_claimed_item_is_not_picked_by_another_run(self, openai_class, *_mocks):
        """処理中（締切が未来）のものは、重なった別の呼び出しで拾わない。"""
        self._due_detail()

        claimed = article_generation._claim_next(timezone.now())

        self.assertIsNotNone(claimed)
        self.assertIsNone(article_generation._claim_next(timezone.now()))

    def test_long_llm_title_and_summary_are_truncated(self, openai_class, *_mocks):
        """LLM が列より長いタイトル・要約を返しても、切り詰めて保存する（MySQL の DataError を防ぐ）。"""
        openai_class.return_value = _openrouter_client(
            {**GENERATED, 'title': 'タ' * 300, 'meta_description': '要' * 300},
        )
        detail = self._due_detail()

        result = process_article_generation_queue()

        self.assertEqual(result['generated'], 1)
        detail.refresh_from_db()
        self.assertEqual(len(detail.h1), 255)
        self.assertEqual(len(detail.meta_description), 255)
        self.assertEqual(detail.article_state(), ArticleState.AUTO)

    def test_error_in_one_item_does_not_stop_the_batch(self, openai_class, *_mocks):
        """1 件目の保存で DB エラーが出ても失敗として記録し、2 件目へ進む（リースのまま残さない）。"""
        openai_class.return_value = _openrouter_client()
        first = self._due_detail(theme='1 件目')
        second = self._due_detail(theme='2 件目')
        self._make_due(first, minutes_ago=20)
        self._make_due(second, minutes_ago=10)
        real_store = article_generation._store_article

        def fail_first(pk, *args):
            if pk == first.pk:
                raise DatabaseError('boom')
            return real_store(pk, *args)

        with patch.object(article_generation, '_store_article', side_effect=fail_first):
            result = process_article_generation_queue(limit=2)

        self.assertEqual([r['outcome'] for r in result['results']], ['failed', 'generated'])
        self.assertEqual(result['results'][0]['reason'], 'error:DatabaseError')
        first.refresh_from_db()
        self.assertEqual(first.article_generation_last_error, 'error:DatabaseError')
        # 処理中の締切（15 分後）ではなく、再試行の時刻（10 分後）が入っている
        self.assertLess(first.article_generation_requested_at, timezone.now() + timedelta(minutes=12))

    def test_unexpected_error_is_recorded_as_failure(self, openai_class, *_mocks):
        detail = self._due_detail()

        with patch.object(article_generation, '_process_claimed', side_effect=DatabaseError('boom')):
            result = process_article_generation_queue()

        self.assertEqual(result['failed'], 1)
        detail.refresh_from_db()
        self.assertEqual(detail.article_generation_last_error, 'error:DatabaseError')
        self.assertLess(detail.article_generation_requested_at, timezone.now() + timedelta(minutes=12))

    def test_vket_presentation_notifies_applied_by_user(self, openai_class, *_mocks):
        """applicant の無い Vket 由来の発表は、申し込んだ人に知らせる（資料リマインドと同じ宛先）。"""
        send_mail = _mocks[3]
        openai_class.return_value = _openrouter_client()
        organizer = make_user(user_name='vket_owner', email='vket_owner@example.com')
        detail = self._due_detail(applicant=None)
        _link_vket_presentation(detail, organizer)

        process_article_generation_queue()

        self.assertEqual(send_mail.call_args.kwargs['recipient_list'], ['vket_owner@example.com'])
        detail.refresh_from_db()
        self.assertIsNotNone(detail.article_published_notified_at)

    def test_without_recipient_notified_at_stays_empty(self, openai_class, *_mocks):
        """宛先が無い時は送らず、通知日時も入れない（後で宛先ができた時に知らせられる）。"""
        send_mail = _mocks[3]
        openai_class.return_value = _openrouter_client()
        detail = self._due_detail(applicant=None)

        result = process_article_generation_queue()

        self.assertEqual(result['generated'], 1)
        send_mail.assert_not_called()
        detail.refresh_from_db()
        self.assertIsNone(detail.article_published_notified_at)

    def test_second_item_is_not_started_after_time_budget(self, openai_class, *_mocks):
        """1 件目を終えた時点で時間の予算を過ぎていたら、limit=2 でも 2 件目は始めない。"""
        openai_class.return_value = _openrouter_client()
        self._due_detail(theme='1 件目')
        self._due_detail(theme='2 件目')

        with patch.object(article_generation, '_monotonic', side_effect=[0.0, 31.0]):
            result = process_article_generation_queue(limit=2)

        self.assertEqual(result['processed'], 1)
        self.assertEqual(result['pending'], 1)

    def test_second_item_runs_within_time_budget(self, openai_class, *_mocks):
        openai_class.return_value = _openrouter_client()
        self._due_detail(theme='1 件目')
        self._due_detail(theme='2 件目')

        with patch.object(article_generation, '_monotonic', side_effect=[0.0, 10.0]):
            result = process_article_generation_queue(limit=2)

        self.assertEqual(result['processed'], 2)

    def test_deferral_is_not_counted_as_a_failed_attempt(self, openai_class, get_transcript, *_mocks):
        """字幕待ちの見送りは失敗の回数に数えず、見送りの回数として数える。"""
        get_transcript.side_effect = lambda video_id, language='ja': None
        detail = self._due_detail(slide_file='')

        result = process_article_generation_queue()

        self.assertEqual(result['deferred'], 1)
        self.assertEqual(result['results'][0]['deferrals'], 1)
        detail.refresh_from_db()
        self.assertEqual(detail.article_generation_attempts, 0)
        self.assertEqual(detail.article_generation_deferrals, 1)

    def test_failure_after_waiting_for_transcript_is_retried(self, openai_class, get_transcript, *_mocks):
        """字幕を待ちきった後の本当の生成で 1 回失敗しても、すぐには諦めずに再試行する。"""
        get_transcript.side_effect = lambda video_id, language='ja': None
        client = MagicMock()
        client.chat.completions.create.return_value.choices = [
            MagicMock(message=MagicMock(content=None, tool_calls=None))
        ]
        openai_class.return_value = client
        detail = self._due_detail()
        EventDetail.objects.filter(pk=detail.pk).update(article_generation_deferrals=MAX_DEFERRALS)

        result = process_article_generation_queue()

        self.assertEqual(result['failed'], 1)
        self.assertFalse(result['results'][0]['gave_up'])
        detail.refresh_from_db()
        self.assertEqual(detail.article_generation_attempts, 1)
        self.assertGreater(detail.article_generation_requested_at, timezone.now())

    def test_transcript_is_fetched_once_on_the_last_wait(self, openai_class, get_transcript, *_mocks):
        """字幕を待ちきって PDF だけで作る回でも、字幕は 1 回しか取りに行かない。"""
        get_transcript.side_effect = lambda video_id, language='ja': None
        openai_class.return_value = _openrouter_client()
        detail = self._due_detail()
        EventDetail.objects.filter(pk=detail.pk).update(article_generation_deferrals=MAX_DEFERRALS)

        result = process_article_generation_queue()

        self.assertEqual(result['generated'], 1)
        self.assertEqual(get_transcript.call_count, 1)

    def test_failed_email_is_sent_again_next_time(self, openai_class, *_mocks):
        """メールを送れなかったら通知日時を戻し、次に記事を作った時に送り直す。Discord も送れた時だけ。"""
        send_mail = _mocks[3]
        send_mail.return_value = 0
        openai_class.return_value = _openrouter_client()
        detail = self._due_detail(youtube_url='')

        process_article_generation_queue()

        detail.refresh_from_db()
        self.assertIsNone(detail.article_published_notified_at)

        send_mail.return_value = 1
        detail.youtube_url = VIDEO_URL
        detail.save()
        self._make_due(detail)
        process_article_generation_queue()

        self.assertEqual(send_mail.call_count, 2)
        detail.refresh_from_db()
        self.assertIsNotNone(detail.article_published_notified_at)

    def test_does_not_notify_when_no_longer_published_before_sending(self, openai_class, *_mocks):
        """記事を書いた後、知らせる前に NG・却下・論理削除へ変わったら知らせず、通知日時も入れない。"""
        send_mail, thumbnail = _mocks[3], _mocks[4]
        openai_class.return_value = _openrouter_client()
        changes = {
            'ng': {'article_consent': ArticleConsent.NG},
            'rejected': {'status': 'rejected'},
            'deleted': {'deleted_at': timezone.now()},
        }
        for label, change in changes.items():
            with self.subTest(label):
                detail = self._due_detail(theme=label)

                def change_while_making_thumbnail(*args, pk=detail.pk, change=change, **kwargs):
                    EventDetail.all_objects.filter(pk=pk).update(**change)
                    return False

                thumbnail.side_effect = change_while_making_thumbnail

                result = process_article_generation_queue()

                self.assertEqual(result['generated'], 1)
                send_mail.assert_not_called()
                notified_at = EventDetail.all_objects.get(pk=detail.pk).article_published_notified_at
                self.assertIsNone(notified_at)

    def test_notification_uses_row_read_right_before_sending(self, openai_class, *_mocks):
        """宛先は知らせる直前に読み直した行で決める（サムネイルを作る間に変わったメールアドレスへ送る）。"""
        send_mail, thumbnail = _mocks[3], _mocks[4]
        openai_class.return_value = _openrouter_client()
        self._due_detail()

        def change_email_while_making_thumbnail(*args, **kwargs):
            get_user_model().objects.filter(pk=self.applicant.pk).update(email='changed@example.com')
            return False

        thumbnail.side_effect = change_email_while_making_thumbnail

        process_article_generation_queue()

        self.assertEqual(send_mail.call_args.kwargs['recipient_list'], ['changed@example.com'])
