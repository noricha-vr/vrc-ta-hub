"""記事自動生成の保存競合・サムネイル・通知・実行エンドポイントのテスト。"""

from datetime import date, timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from event.forms import LTApplicationEditForm
from event.models import EventDetail, article_body_hash
from event.services import article_generation
from event.services.content_generation_service import (
    ARTICLE_EDITED_MESSAGE,
    EDITED,
    REFUSED,
    SAVED,
    BlogOutput,
    BlogSources,
    _with_sources,
    generate_blog,
    save_generated_article,
)
from event.services.media_service import ensure_pdf_thumbnail
from tests.factories import make_community, make_discord_linked_user, make_event, make_event_detail, make_user

from event.tests._article_auto_generation_base import (
    ArticleConsent,
    ArticleState,
    OTHER_VIDEO_URL,
    SLIDE_NAME,
    TRANSCRIPT,
    VIDEO_ID,
    VIDEO_URL,
    _fake_transcript,
    _openrouter_client,
)


class FullSaveProtectionTest(TestCase):
    """承認・管理画面・API などのフル保存は、生成管理の列と、読み込み時から変えていない記事の列を書かない。"""

    def setUp(self):
        self.detail = make_event_detail(
            make_event(make_community(name='フル保存の集会')), status='pending', theme='テーマ',
        )

    def test_full_save_does_not_write_back_generation_columns(self):
        stale = EventDetail.objects.get(pk=self.detail.pk)
        notified = timezone.now()
        EventDetail.objects.filter(pk=self.detail.pk).update(
            article_generation_requested_at=notified, article_generation_attempts=2,
            article_body_hash='x' * 64, article_published_notified_at=notified,
        )

        stale.status = 'approved'
        stale.save()

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.status, 'approved')
        self.assertIsNotNone(self.detail.article_generation_requested_at)
        self.assertEqual(self.detail.article_generation_attempts, 2)
        self.assertEqual(self.detail.article_body_hash, 'x' * 64)
        self.assertIsNotNone(self.detail.article_published_notified_at)

    def test_full_save_does_not_write_back_unchanged_article(self):
        """読み込んだ後にキューが作った記事を、記事を変えていない古いインスタンスの保存で戻さない。"""
        stale = EventDetail.objects.get(pk=self.detail.pk)
        EventDetail.objects.filter(pk=self.detail.pk).update(
            h1='キューが作った記事', contents='キューが作った本文', meta_description='キューが作った要約',
        )

        stale.theme = '直したテーマ'
        stale.save()

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, '直したテーマ')
        self.assertEqual(self.detail.h1, 'キューが作った記事')
        self.assertEqual(self.detail.contents, 'キューが作った本文')
        self.assertEqual(self.detail.meta_description, 'キューが作った要約')

    def test_full_save_writes_article_changed_in_memory(self):
        stale = EventDetail.objects.get(pk=self.detail.pk)

        stale.contents = '手で直した本文'
        stale.save()
        stale.theme = 'もう一度保存'
        stale.save()

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.contents, '手で直した本文')
        self.assertEqual(self.detail.theme, 'もう一度保存')

    def test_insert_writes_every_column(self):
        detail = make_event_detail(
            make_event(make_community(name='新規の集会')),
            h1='新規の記事', article_generation_attempts=3,
        )

        detail.refresh_from_db()
        self.assertEqual(detail.h1, '新規の記事')
        self.assertEqual(detail.article_generation_attempts, 3)


@override_settings(GEMINI_MODEL='test-model')
@patch.dict('os.environ', {'OPENROUTER_API_KEY': 'test-key'}, clear=False)
@patch('event.services.content_generation_service.ensure_pdf_thumbnail', return_value=False)
@patch('event.services.content_generation_service._copy_uploaded_file_to_temp_path', return_value='/tmp/none.pdf')
@patch('event.services.content_generation_service._extract_pdf_text', return_value='')
@patch('event.services.content_generation_service.get_transcript', side_effect=_fake_transcript)
@patch('event.services.content_generation_service.OpenAI')
class GeneratedSourcesTest(TestCase):
    """生成ボタン等の保存も、generate_blog が実際に中身を使えた入力だけを生成元に記録する。"""

    def test_slide_whose_text_could_not_be_read_is_not_recorded(self, openai_class, *_mocks):
        openai_class.return_value = _openrouter_client()
        detail = make_event_detail(
            make_event(make_community(name='生成元の集会')), status='approved',
            youtube_url=VIDEO_URL, slide_file=SLIDE_NAME,
        )

        blog_output = generate_blog(detail, model='test-model')
        save_generated_article(detail, blog_output)

        self.assertIsNotNone(blog_output.sources)
        detail.refresh_from_db()
        self.assertEqual(detail.article_source_video_id, VIDEO_ID)
        self.assertEqual(detail.article_source_slide_name, '')

    def test_sources_are_not_part_of_the_llm_schema(self, *_mocks):
        """生成に使った入力は BlogOutput に持たせるが、LLM に渡す関数のスキーマには出さない。"""
        self.assertEqual(
            set(BlogOutput.model_json_schema()['properties']), {'title', 'meta_description', 'text', 'slide_pages'},
        )


class StaleEditFormTest(TestCase):
    """編集画面を開いた後にキューが記事を作っても、テーマを直して保存しただけで記事を消さない。"""

    def setUp(self):
        self.detail = make_event_detail(
            make_event(make_community(name='古い画面の集会')), status='approved',
            article_consent=ArticleConsent.OK,
        )

    def _open_then_generate(self):
        """画面を開き（hidden の値を控え）、その後にキューが記事を作る。"""
        opened = LTApplicationEditForm(instance=EventDetail.objects.get(pk=self.detail.pk))
        snapshot = opened['article_snapshot'].value()
        EventDetail.objects.filter(pk=self.detail.pk).update(
            h1='キューが作った記事', contents='キューが作った本文', meta_description='キューが作った要約',
        )
        return snapshot

    def _submit(self, snapshot, **extra):
        data = {'theme': '直したテーマ', 'speaker': '発表者', 'h1': '', 'contents': '', 'article_snapshot': snapshot}
        data.update(extra)
        form = LTApplicationEditForm(data=data, instance=EventDetail.objects.get(pk=self.detail.pk))
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.detail.refresh_from_db()

    def test_article_generated_after_opening_is_kept(self):
        self._submit(self._open_then_generate())

        self.assertEqual(self.detail.theme, '直したテーマ')
        self.assertEqual(self.detail.h1, 'キューが作った記事')
        self.assertEqual(self.detail.contents, 'キューが作った本文')
        self.assertEqual(self.detail.meta_description, 'キューが作った要約')

    def test_user_edit_of_article_wins(self):
        """利用者が記事の欄を実際に変えた時は、利用者の編集を優先して書く。"""
        self._submit(self._open_then_generate(), contents='利用者が書いた本文')

        self.assertEqual(self.detail.contents, '利用者が書いた本文')

    def test_form_without_snapshot_writes_as_before(self):
        """hidden の無い古い画面（デプロイ前に開いた画面）は今までどおり書く。"""
        self._open_then_generate()

        self._submit('', contents='古い画面の本文')

        self.assertEqual(self.detail.contents, '古い画面の本文')

    def test_snapshot_is_rendered_as_hidden_input(self):
        rendered = str(LTApplicationEditForm(instance=self.detail)['article_snapshot'])

        self.assertIn('type="hidden"', rendered)
        self.assertIn(article_body_hash('', '', ''), rendered)

    def test_summary_edited_after_opening_is_kept_with_user_edit(self):
        """画面を開いた後に要約だけが直されても、利用者の本文の編集は保存し、直された要約は残す。"""
        opened = LTApplicationEditForm(instance=EventDetail.objects.get(pk=self.detail.pk))
        EventDetail.objects.filter(pk=self.detail.pk).update(meta_description='管理画面で直した要約')

        self._submit(opened['article_snapshot'].value(), contents='利用者が書いた本文')

        self.assertEqual(self.detail.contents, '利用者が書いた本文')
        self.assertEqual(self.detail.meta_description, '管理画面で直した要約')

    def test_form_without_summary_field_does_not_write_summary(self):
        """要約の欄が無い画面の保存は要約を書かない（読み込んだ後に直された要約を古い値で戻さない）。"""
        snapshot = LTApplicationEditForm(instance=EventDetail.objects.get(pk=self.detail.pk))['article_snapshot']
        data = {'theme': '直したテーマ', 'speaker': '発表者', 'h1': '', 'contents': '',
                'article_snapshot': snapshot.value()}
        form = LTApplicationEditForm(data=data, instance=EventDetail.objects.get(pk=self.detail.pk))
        EventDetail.objects.filter(pk=self.detail.pk).update(meta_description='保存の直前に直した要約')
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, '直したテーマ')
        self.assertEqual(self.detail.meta_description, '保存の直前に直した要約')


@patch('event.services.content_generation_service.ensure_pdf_thumbnail', return_value=False)
class SaveGeneratedArticleTest(TestCase):
    """生成ボタン・保存と同時の生成の保存は、記事の列だけを書き、NG に変わっていたら書かない。"""

    OUTPUT = BlogOutput(title='生成した記事', meta_description='要約', text='本文')

    def setUp(self):
        self.owner = make_user(user_name='save_owner', email='save_owner@example.com')
        self.detail = make_event_detail(
            make_event(make_community(name='保存の集会', owner=self.owner)),
            status='approved',
            youtube_url=VIDEO_URL,
        )

    def test_does_not_write_back_columns_changed_while_generating(self, _thumbnail):
        stale = EventDetail.objects.get(pk=self.detail.pk)
        EventDetail.objects.filter(pk=self.detail.pk).update(
            theme='生成中に直したテーマ', article_published_notified_at=timezone.now(),
        )

        self.assertEqual(save_generated_article(stale, self.OUTPUT), SAVED)

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.h1, '生成した記事')
        self.assertEqual(self.detail.theme, '生成中に直したテーマ')
        self.assertIsNotNone(self.detail.article_published_notified_at)

    def test_refuses_when_consent_became_ng_while_generating(self, _thumbnail):
        stale = EventDetail.objects.get(pk=self.detail.pk)
        EventDetail.objects.filter(pk=self.detail.pk).update(article_consent=ArticleConsent.NG)

        self.assertEqual(save_generated_article(stale, self.OUTPUT), REFUSED)

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.h1, '')
        self.assertEqual(self.detail.article_consent, ArticleConsent.NG)

    def test_truncates_long_title_and_summary(self, _thumbnail):
        output = BlogOutput(title='タ' * 300, meta_description='要' * 300, text='本文')

        save_generated_article(self.detail, output)

        self.detail.refresh_from_db()
        self.assertEqual(len(self.detail.h1), 255)
        self.assertEqual(len(self.detail.meta_description), 255)
        self.assertEqual(self.detail.article_state(), ArticleState.AUTO)

    @patch('event.views.blog.generate_blog')
    def test_generate_button_does_not_publish_when_consent_became_ng(self, mock_generate_blog, _thumbnail):
        """生成ボタンを押した後、生成を待つ間に NG へ変えられたら、同意を戻さず記事も書かない。"""
        def flip_to_ng(*args, **kwargs):
            EventDetail.objects.filter(pk=self.detail.pk).update(article_consent=ArticleConsent.NG)
            return self.OUTPUT

        mock_generate_blog.side_effect = flip_to_ng
        self.client.force_login(self.owner)

        self.client.post(reverse('event:generate_blog', kwargs={'pk': self.detail.pk}))

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.article_consent, ArticleConsent.NG)
        self.assertEqual(self.detail.h1, '')

    def _output_from(self, video_id):
        """generate_blog が video_id の字幕で作った結果（生成に使った入力を持つ）。"""
        sources = BlogSources(transcript=TRANSCRIPT, pdf_content='', pdf_url='', video_id=video_id)
        return _with_sources(BlogOutput(title='生成した記事', meta_description='要約', text='本文'), sources)

    def _make_auto_target(self):
        """記事化 OK で生成待ちの印が無い発表にする。"""
        EventDetail.objects.filter(pk=self.detail.pk).update(
            article_consent=ArticleConsent.OK, article_generation_requested_at=None,
        )

    def test_does_not_overwrite_article_edited_while_generating(self, _thumbnail):
        """生成を待つ間に記事が書き換えられたら、書き換えた内容を優先して保存しない。"""
        started = EventDetail.objects.get(pk=self.detail.pk)
        EventDetail.objects.filter(pk=self.detail.pk).update(contents='生成中に書いた本文')

        self.assertEqual(save_generated_article(started, self.OUTPUT), EDITED)

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.contents, '生成中に書いた本文')
        self.assertEqual(self.detail.h1, '')
        self.assertIsNone(self.detail.article_generated_at)
        _thumbnail.assert_not_called()

    def test_does_not_overwrite_summary_edited_while_generating(self, _thumbnail):
        """生成を待つ間に要約だけが直されても、直した要約を優先して保存しない。"""
        started = EventDetail.objects.get(pk=self.detail.pk)
        EventDetail.objects.filter(pk=self.detail.pk).update(meta_description='生成中に直した要約')

        self.assertEqual(save_generated_article(started, self.OUTPUT), EDITED)

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.meta_description, '生成中に直した要約')
        self.assertEqual(self.detail.h1, '')

    def test_either_transcript_cache_field_change_prevents_save(self, _thumbnail):
        """字幕本文・動画 ID の片方だけが変わった時も、生成待ちを保持して書き込みを見送る。"""
        requested_at = timezone.now()
        for changed in ({'cached_transcript': '新しい字幕'}, {'cached_transcript_video_id': 'abcdefghijk'}):
            with self.subTest(changed=changed):
                EventDetail.objects.filter(pk=self.detail.pk).update(
                    cached_transcript='生成開始時の字幕', cached_transcript_video_id=VIDEO_ID,
                    article_generation_requested_at=requested_at)
                started = EventDetail.objects.get(pk=self.detail.pk)
                EventDetail.objects.filter(pk=self.detail.pk).update(**changed)

                self.assertEqual(save_generated_article(started, self.OUTPUT), EDITED)

                self.detail.refresh_from_db()
                self.assertEqual(self.detail.h1, '')
                self.assertIsNone(self.detail.article_generated_at)
                self.assertEqual(self.detail.article_generation_requested_at, requested_at)
                _thumbnail.assert_not_called()

    def test_inputs_changed_while_generating_leaves_regeneration_to_queue(self, _thumbnail):
        """生成を待つ間に動画が差し替わったら、記事は書くが生成元は記録せず、生成待ちの印を付ける。"""
        self._make_auto_target()
        started = EventDetail.objects.get(pk=self.detail.pk)
        EventDetail.objects.filter(pk=self.detail.pk).update(youtube_url=OTHER_VIDEO_URL)

        self.assertEqual(save_generated_article(started, self._output_from(VIDEO_ID)), SAVED)

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.h1, '生成した記事')
        # 自動生成のままとして扱う（手動扱いにするとキューが作り直さない）
        self.assertEqual(self.detail.article_state(), ArticleState.AUTO)
        self.assertEqual((self.detail.article_source_video_id, self.detail.article_source_slide_name), ('', ''))
        self.assertIsNotNone(self.detail.article_generation_requested_at)
        self.assertEqual(article_generation._skip_reason(self.detail), '')

    def test_all_inputs_removed_while_generating_is_not_saved(self, _thumbnail):
        """生成を待つ間に動画・PDF が全部外されたら、外された素材の記事は保存しない。"""
        self._make_auto_target()
        started = EventDetail.objects.get(pk=self.detail.pk)
        EventDetail.objects.filter(pk=self.detail.pk).update(youtube_url='', slide_file='')

        self.assertEqual(save_generated_article(started, self._output_from(VIDEO_ID)), EDITED)

        self.detail.refresh_from_db()
        self.assertNotEqual(self.detail.h1, '生成した記事')

    def test_inputs_changed_while_generating_keeps_existing_mark(self, _thumbnail):
        """入力が変わった時の生成待ちの印（処理中の締切を含む）は外さず、そのまま残す。"""
        self._make_auto_target()
        started = EventDetail.objects.get(pk=self.detail.pk)
        lease_until = timezone.now() + timedelta(minutes=15)
        EventDetail.objects.filter(pk=self.detail.pk).update(
            youtube_url=OTHER_VIDEO_URL, article_generation_requested_at=lease_until,
        )

        self.assertEqual(save_generated_article(started, self._output_from(VIDEO_ID)), SAVED)

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.article_generation_requested_at, lease_until)

    def test_same_inputs_record_sources_and_clear_mark(self, _thumbnail):
        """入力が変わっていなければ、これまでどおり生成元を記録して印を外す。"""
        self._make_auto_target()
        EventDetail.objects.filter(pk=self.detail.pk).update(article_generation_requested_at=timezone.now())
        started = EventDetail.objects.get(pk=self.detail.pk)

        self.assertEqual(save_generated_article(started, self._output_from(VIDEO_ID)), SAVED)

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.article_source_video_id, VIDEO_ID)
        self.assertIsNone(self.detail.article_generation_requested_at)

    @patch('event.views.blog.generate_blog')
    def test_generate_button_keeps_article_edited_while_generating(self, mock_generate_blog, _thumbnail):
        """生成ボタンを押した後、生成を待つ間に記事が編集されたら、編集を残して理由を伝える。"""
        def edit_then_respond(*args, **kwargs):
            EventDetail.objects.filter(pk=self.detail.pk).update(contents='生成中に書いた本文')
            return self.OUTPUT

        mock_generate_blog.side_effect = edit_then_respond
        self.client.force_login(self.owner)

        response = self.client.post(reverse('event:generate_blog', kwargs={'pk': self.detail.pk}))

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.contents, '生成中に書いた本文')
        sent = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertEqual(sent, [ARTICLE_EDITED_MESSAGE])


@patch('event.services.content_generation_service.ensure_pdf_thumbnail', return_value=False)
@patch('event.services.content_generation_service.generate_blog')
class StaleFormGenerateTest(TestCase):
    """画面を開いた後に記事が作られた発表でも、保存と同時の生成は「生成中に編集された」と誤判定しない。"""

    def setUp(self):
        self.user = make_discord_linked_user(user_name='stale_speaker', email='stale_speaker@example.com')
        self.detail = make_event_detail(
            make_event(make_community(name='古い画面で生成する集会')),
            applicant=self.user,
            status='approved',
            youtube_url=VIDEO_URL,
        )
        self.client.force_login(self.user)

    def test_generate_checkbox_after_article_was_made_elsewhere(self, mock_generate_blog, _thumbnail):
        url = reverse('account:lt_application_edit', kwargs={'pk': self.detail.pk})
        snapshot = LTApplicationEditForm(instance=EventDetail.objects.get(pk=self.detail.pk))['article_snapshot']
        EventDetail.objects.filter(pk=self.detail.pk).update(h1='別の画面で作った記事', contents='別の画面で作った本文')
        mock_generate_blog.return_value = BlogOutput(title='生成した記事', meta_description='要約', text='本文')

        response = self.client.post(url, {
            'theme': '直したテーマ', 'speaker': '発表者', 'youtube_url': VIDEO_URL,
            'h1': '', 'contents': '', 'article_snapshot': snapshot.value(), 'generate_blog_article': 'on',
        })

        self.assertEqual(response.status_code, 302)
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, '直したテーマ')
        self.assertEqual(self.detail.h1, '生成した記事')
        sent = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertNotIn(ARTICLE_EDITED_MESSAGE, ''.join(sent))


@patch('event.services.content_generation_service.ensure_pdf_thumbnail', return_value=False)
class GenerateOnSaveEditedTest(TestCase):
    """保存と同時の生成を待つ間に記事が編集されたら、編集を残してその旨を出す（発表者・主催者の編集画面）。"""

    OUTPUT = BlogOutput(title='生成した記事', meta_description='要約', text='本文')

    def setUp(self):
        self.owner = make_user(user_name='edited_owner', email='edited_owner@example.com')
        self.speaker = make_discord_linked_user(user_name='edited_speaker', email='edited_speaker@example.com')
        self.detail = make_event_detail(
            make_event(make_community(name='生成中に編集する集会', owner=self.owner)),
            applicant=self.speaker,
            status='approved',
            youtube_url=VIDEO_URL,
        )

    def _edit_then_respond(self, *args, **kwargs):
        EventDetail.objects.filter(pk=self.detail.pk).update(contents='生成中に書いた本文')
        return self.OUTPUT

    def _assert_edit_kept(self, response):
        self.assertEqual(response.status_code, 302)
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.contents, '生成中に書いた本文')
        self.assertEqual(self.detail.h1, '')
        sent = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertTrue(any(ARTICLE_EDITED_MESSAGE in message for message in sent), sent)

    @patch('event.services.content_generation_service.generate_blog')
    def test_applicant_edit_page(self, mock_generate_blog, _thumbnail):
        mock_generate_blog.side_effect = self._edit_then_respond
        self.client.force_login(self.speaker)

        response = self.client.post(reverse('account:lt_application_edit', kwargs={'pk': self.detail.pk}), {
            'theme': 'テーマ', 'speaker': '発表者', 'youtube_url': VIDEO_URL, 'generate_blog_article': 'on',
        })

        self._assert_edit_kept(response)

    @patch('event.views.crud_event_detail.generate_blog')
    def test_organizer_edit_page(self, mock_generate_blog, _thumbnail):
        mock_generate_blog.side_effect = self._edit_then_respond
        self.client.force_login(self.owner)

        response = self.client.post(reverse('event:detail_update', kwargs={'pk': self.detail.pk}), {
            'detail_type': 'LT', 'theme': 'テーマ', 'speaker': '発表者', 'start_time': '22:00',
            'duration': 30, 'youtube_url': VIDEO_URL, 'generate_blog_article': 'on',
        })

        self._assert_edit_kept(response)


class ThumbnailStoreTest(TestCase):
    """PDF のサムネイルは、作り終えた時に行のサムネイルが空の時だけ書く（作る間に上げられた画像を上書きしない）。"""

    UPLOADED = 'thumbnail/uploaded.jpg'

    def setUp(self):
        self.detail = make_event_detail(make_event(make_community(name='サムネイルの集会')), status='approved')
        self.detail.slide_file.save('thumbnail-test.pdf', ContentFile(b'%PDF-1.4\n%%EOF'), save=True)
        self.storage = EventDetail._meta.get_field('thumbnail_image').storage

    @staticmethod
    def _jpeg() -> bytes:
        buffer = BytesIO()
        Image.new('RGB', (16, 9), color='white').save(buffer, format='JPEG')
        return buffer.getvalue()

    def _upload_while_rendering(self, *args, **kwargs):
        """PDF から画像を作っている間に、利用者がサムネイルを上げる。"""
        EventDetail.objects.filter(pk=self.detail.pk).update(thumbnail_image=self.UPLOADED)
        return self._jpeg()

    def _db_thumbnail(self) -> str:
        return EventDetail.objects.values_list('thumbnail_image', flat=True).get(pk=self.detail.pk)

    @patch('event.services.media_service.run_pdf_worker')
    def test_stores_thumbnail_when_row_is_still_empty(self, run_pdf_worker):
        run_pdf_worker.return_value = self._jpeg()
        loaded = EventDetail.objects.get(pk=self.detail.pk)

        self.assertTrue(ensure_pdf_thumbnail(loaded, save=True))

        self.assertTrue(loaded.thumbnail_image.name.startswith('thumbnail/event_detail_'))
        self.assertEqual(self._db_thumbnail(), loaded.thumbnail_image.name)

    @patch('event.services.media_service.run_pdf_worker')
    def test_does_not_store_thumbnail_of_replaced_pdf(self, run_pdf_worker):
        """作る間に PDF が差し替えられたら、古い PDF の画像は書かずにストレージから消す。"""
        def replace_pdf_while_rendering(*args, **kwargs):
            EventDetail.objects.filter(pk=self.detail.pk).update(slide_file='slide/replaced.pdf')
            return self._jpeg()

        run_pdf_worker.side_effect = replace_pdf_while_rendering
        loaded = EventDetail.objects.get(pk=self.detail.pk)

        with patch.object(self.storage, 'delete', wraps=self.storage.delete) as delete:
            self.assertFalse(ensure_pdf_thumbnail(loaded, save=True))

        self.assertIn(self._db_thumbnail(), ('', None))
        delete.assert_called_once()

    @patch('event.services.media_service.run_pdf_worker')
    def test_keeps_thumbnail_uploaded_while_rendering(self, run_pdf_worker):
        """作る間に上げられた画像は上書きせず、作った画像はストレージから消す（孤児にしない）。"""
        run_pdf_worker.side_effect = self._upload_while_rendering
        loaded = EventDetail.objects.get(pk=self.detail.pk)

        with patch.object(self.storage, 'delete', wraps=self.storage.delete) as delete:
            self.assertFalse(ensure_pdf_thumbnail(loaded, save=True))

        self.assertEqual(self._db_thumbnail(), self.UPLOADED)
        self.assertEqual(loaded.thumbnail_image.name, self.UPLOADED)
        delete.assert_called_once()
        created_name = delete.call_args.args[0]
        self.assertTrue(created_name.startswith('thumbnail/event_detail_'))
        self.assertFalse(self.storage.exists(created_name))

    @patch('event.services.media_service.run_pdf_worker')
    def test_overwrite_still_replaces_existing_thumbnail(self, run_pdf_worker):
        """overwrite（PDF サムネイルのバックフィルの --force）は、これまでどおり今の画像を置き換える。"""
        run_pdf_worker.return_value = self._jpeg()
        EventDetail.objects.filter(pk=self.detail.pk).update(thumbnail_image=self.UPLOADED)
        loaded = EventDetail.objects.get(pk=self.detail.pk)

        self.assertTrue(ensure_pdf_thumbnail(loaded, save=True, overwrite=True))

        self.assertTrue(self._db_thumbnail().startswith('thumbnail/event_detail_'))

    @patch('event.services.media_service.run_pdf_worker')
    def test_generate_button_keeps_thumbnail_uploaded_while_rendering(self, run_pdf_worker):
        """生成ボタン（save_generated_article）の後のサムネイル作成も、上げられた画像を上書きしない。"""
        run_pdf_worker.side_effect = self._upload_while_rendering
        output = BlogOutput(title='生成した記事', meta_description='要約', text='本文')

        self.assertEqual(save_generated_article(EventDetail.objects.get(pk=self.detail.pk), output), SAVED)

        self.assertEqual(self._db_thumbnail(), self.UPLOADED)

    @patch('event.services.media_service.run_pdf_worker')
    def test_queue_keeps_thumbnail_uploaded_while_rendering(self, run_pdf_worker):
        """自動生成のキューが記事を書いた後のサムネイル作成も、上げられた画像を上書きしない。"""
        run_pdf_worker.side_effect = self._upload_while_rendering

        article_generation._after_generated(self.detail.pk)

        self.assertEqual(self._db_thumbnail(), self.UPLOADED)


@patch('event.notifications.post_discord_webhook')
@patch('event.notifications.send_mail', return_value=1)
class ArticlePublishedNotificationTest(TestCase):
    """記事を作った後の発表者への通知（申請結果の通知と同じメールと集会の Discord）。"""

    def setUp(self):
        self.applicant = make_user(user_name='notify_speaker', email='notify@example.com')
        self.community = make_community(
            name='通知の集会', webhook_url='https://discord.com/api/webhooks/123/token',
        )
        self.event = make_event(self.community, event_date=date.today() - timedelta(days=1))

    def _detail(self, status):
        return make_event_detail(
            self.event, applicant=self.applicant, status=status, h1='記事のタイトル',
            article_consent=EventDetail.ArticleConsent.OK,
        )

    def test_published_article_notifies_by_email_and_discord(self, send_mail, post_webhook):
        from event.notifications import notify_applicant_of_article_published

        detail = self._detail('approved')

        notify_applicant_of_article_published(detail, self.applicant)

        self.assertIn('発表の記事を公開しました', send_mail.call_args.kwargs['subject'])
        self.assertEqual(send_mail.call_args.kwargs['recipient_list'], ['notify@example.com'])
        html = send_mail.call_args.kwargs['html_message']
        self.assertIn(reverse('account:lt_application_edit', kwargs={'pk': detail.pk}), html)
        self.assertIn(reverse('event:detail', kwargs={'pk': detail.pk}), html)
        post_webhook.assert_called_once()
        embed = post_webhook.call_args.args[1]['embeds'][0]
        self.assertEqual(embed['title'], '📝 発表の記事を公開しました')

    def test_pending_article_says_created_and_skips_discord(self, send_mail, post_webhook):
        from event.notifications import notify_applicant_of_article_published

        notify_applicant_of_article_published(self._detail('pending'), self.applicant)

        self.assertIn('発表の記事を作成しました', send_mail.call_args.kwargs['subject'])
        self.assertIn('承認されると公開されます', send_mail.call_args.kwargs['html_message'])
        post_webhook.assert_not_called()

    def test_video_article_keeps_email_and_suppresses_old_discord(self, send_mail, post_webhook):
        """動画を使った記事は初回通知で告知を先に試し、成功したら既存の記事公開の Discord は送らない。"""
        from event.notifications import notify_applicant_of_article_published

        detail = self._detail('approved')
        detail.youtube_url = VIDEO_URL
        detail.save(update_fields=['youtube_url'])
        post_webhook.reset_mock()
        detail.article_source_video_id = VIDEO_ID
        detail.save(update_fields=['article_source_video_id'])
        notify_applicant_of_article_published(detail, self.applicant)

        send_mail.assert_called_once()
        self.assertIn('発表の記事を公開しました', send_mail.call_args.kwargs['subject'])
        post_webhook.assert_called_once()
        self.assertIn('動画と記事を公開しました', post_webhook.call_args.args[1]['content'])


@override_settings(REQUEST_TOKEN='test-token')
class RunArticleGenerationViewTest(TestCase):
    """Cloud Scheduler から呼ぶエンドポイントの認証と応答。"""

    def setUp(self):
        self.url = reverse('event:run_article_generation')

    def test_rejects_missing_or_wrong_token(self):
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.assertEqual(self.client.get(self.url, HTTP_REQUEST_TOKEN='wrong').status_code, 401)

    @override_settings(REQUEST_TOKEN='')
    def test_rejects_when_server_token_is_not_set(self):
        self.assertEqual(self.client.get(self.url, HTTP_REQUEST_TOKEN='').status_code, 401)

    @patch.dict('os.environ', {'REQUEST_TOKEN': 'env-token'})
    def test_token_is_read_from_settings(self):
        """隣の Scheduler 用エンドポイントと同じく settings.REQUEST_TOKEN と照合する（環境変数は直接見ない）。"""
        self.assertEqual(self.client.get(self.url, HTTP_REQUEST_TOKEN='env-token').status_code, 401)
        self.assertEqual(self.client.get(self.url, HTTP_REQUEST_TOKEN='test-token').status_code, 200)

    def test_returns_counts_as_json(self):
        response = self.client.get(self.url, HTTP_REQUEST_TOKEN='test-token')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            'generated': 0,
            'deferred': 0,
            'failed': 0,
            'skipped_manual': 0,
            'skipped': 0,
            'processed': 0,
            'pending': 0,
            'results': [],
            'slide_fetch': {'processed': 0, 'results': []},
            'article_notifications': {'sent': 0, 'skipped': 0, 'waiting': 0, 'failed': 0, 'processed': 0, 'pending': 0},
        })

    @patch('event.views.article_generation.process_article_generation_queue', return_value={})
    def test_limit_is_between_one_and_two(self, process_queue):
        ok = self.client.get(self.url, {'limit': '2'}, HTTP_REQUEST_TOKEN='test-token')
        too_many = self.client.get(self.url, {'limit': '3'}, HTTP_REQUEST_TOKEN='test-token')
        not_number = self.client.get(self.url, {'limit': 'x'}, HTTP_REQUEST_TOKEN='test-token')

        self.assertEqual(ok.status_code, 200)
        process_queue.assert_called_once_with(limit=2)
        self.assertEqual(too_many.status_code, 400)
        self.assertEqual(not_number.status_code, 400)

    def test_post_is_not_allowed(self):
        response = self.client.post(self.url, HTTP_REQUEST_TOKEN='test-token')

        self.assertEqual(response.status_code, 405)
