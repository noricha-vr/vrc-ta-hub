"""記事の自動生成（本文ハッシュ・生成待ちの印・基本フォーム保護）のテスト。"""

from datetime import date, timedelta

from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from event.forms import EventDetailForm, LTApplicationEditForm
from event.models import EventDetail, article_body_hash
from event.services.article_generation import MAX_ATTEMPTS
from event.views.helpers import extract_video_id
from event.youtube_urls import youtube_video_id
from tests.factories import make_community, make_event, make_event_detail, make_user

from event.tests._article_auto_generation_base import (
    ArticleConsent,
    ArticleState,
    OTHER_VIDEO_URL,
    SLIDE_NAME,
    VIDEO_ID,
    VIDEO_URL,
)


class ArticleBodyHashTest(TestCase):
    """手動編集の判定に使う本文のハッシュと、記事の状態。"""

    def setUp(self):
        self.detail = make_event_detail(make_event(make_community(name='ハッシュの集会')))

    def test_form_round_trip_does_not_change_hash(self):
        """textarea の CRLF とフォームの前後空白の除去では、ハッシュは変わらない。"""
        self.assertEqual(
            article_body_hash('タイトル', '一行目\n二行目', '要約'),
            article_body_hash(' タイトル ', '一行目\r\n二行目\r\n', ' 要約\r\n'),
        )

    def test_title_body_or_summary_edit_changes_hash(self):
        """タイトル・本文・要約のどれを書き換えてもハッシュが変わる。"""
        original = article_body_hash('タイトル', '本文', '要約')
        self.assertNotEqual(original, article_body_hash('直したタイトル', '本文', '要約'))
        self.assertNotEqual(original, article_body_hash('タイトル', '直した本文', '要約'))
        self.assertNotEqual(original, article_body_hash('タイトル', '本文', '直した要約'))

    def test_state_is_none_without_article(self):
        self.assertEqual(self.detail.article_state(), ArticleState.NONE)

    def test_state_is_auto_after_generation(self):
        self.detail.h1, self.detail.contents = 'タイトル', '本文'
        self.detail.record_generated_article()

        self.assertEqual(self.detail.article_state(), ArticleState.AUTO)

    def test_state_is_manual_after_edit(self):
        self.detail.h1, self.detail.contents = 'タイトル', '本文'
        self.detail.record_generated_article()
        self.detail.contents = '発表者が直した本文'

        self.assertEqual(self.detail.article_state(), ArticleState.MANUAL)

    def test_state_is_manual_after_summary_edit(self):
        """要約だけを直した記事も手動扱いにする（次の生成で要約を上書きしない）。"""
        self.detail.h1, self.detail.contents, self.detail.meta_description = 'タイトル', '本文', '要約'
        self.detail.record_generated_article()
        self.detail.meta_description = '管理画面で直した要約'

        self.assertEqual(self.detail.article_state(), ArticleState.MANUAL)

    def test_article_without_hash_is_treated_as_manual(self):
        """この機能より前の記事や手書きの記事（ハッシュ無し）は上書きしない。"""
        self.detail.contents = '前からある記事'

        self.assertEqual(self.detail.article_state(), ArticleState.MANUAL)

    def test_emptied_article_is_none_even_with_hash(self):
        """生成した記事のタイトルも本文も空にしたら未生成に戻る（固定されず、自動で作り直せる）。"""
        self.detail.h1, self.detail.contents = 'タイトル', '本文'
        self.detail.record_generated_article()
        self.detail.h1, self.detail.contents = '', ' \r\n'

        self.assertEqual(self.detail.article_state(), ArticleState.NONE)


class YouTubeVideoIdTest(SimpleTestCase):
    """動画 ID は YouTube の URL からだけ取り出す（Discord のメッセージリンクは動画なし）。"""

    VIDEO_URLS = (
        f'https://www.youtube.com/watch?v={VIDEO_ID}',
        f'https://www.youtube.com/watch?v={VIDEO_ID}?t=123',  # ? が 2 つある崩れた URL
        f'https://youtu.be/{VIDEO_ID}?t=30',
        f'https://youtu.be/{VIDEO_ID}&t=30',  # ? ではなく & で続く崩れた URL
        f'https://www.youtu.be/{VIDEO_ID}',
        f'https://www.youtube.com/v/{VIDEO_ID}&hl=ja',
        f'https://www.youtube.com/live/{VIDEO_ID}?si=share',
        f'https://m.youtube.com/watch?v={VIDEO_ID}&t=1m',
        f'https://www.youtube.com/shorts/{VIDEO_ID}',
        f'https://www.youtube.com/embed/{VIDEO_ID}',
    )
    NOT_VIDEO_URLS = (
        'https://discord.com/channels/123456789012345678/234567890123456789/345678901234567890',
        f'https://example.com/watch?v={VIDEO_ID}',
        'https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv',
        'https://www.youtube.com/@handle',
        '',
        None,
    )

    def test_youtube_urls(self):
        for url in self.VIDEO_URLS:
            with self.subTest(url=url):
                self.assertEqual(youtube_video_id(url), VIDEO_ID)

    def test_non_youtube_urls(self):
        for url in self.NOT_VIDEO_URLS:
            with self.subTest(url=url):
                self.assertIsNone(youtube_video_id(url))

    def test_detail_page_and_model_agree(self):
        """詳細ページの埋め込み（extract_video_id）と EventDetail.video_id の判定が同じ。"""
        for url in self.VIDEO_URLS + self.NOT_VIDEO_URLS:
            with self.subTest(url=url):
                self.assertEqual(extract_video_id(url), EventDetail(youtube_url=url).video_id)


class PreviousValuesTest(TestCase):
    """保存前の値は event / ta_hub / twitter のシグナルで共有し、1 回の SELECT で読む。"""

    def test_pre_save_reads_previous_values_once(self):
        event = make_event(make_community(name='旧値の集会'), event_date=date.today() - timedelta(days=1))
        detail = make_event_detail(
            event, status='approved', article_consent=ArticleConsent.OK, slide_file=SLIDE_NAME,
        )
        detail = EventDetail.objects.get(pk=detail.pk)
        detail.youtube_url = VIDEO_URL

        with CaptureQueriesContext(connection) as queries:
            detail.save()

        sqls = [query['sql'] for query in queries.captured_queries]
        update_at = next(i for i, sql in enumerate(sqls) if sql.startswith('UPDATE "event_detail"'))
        selects_before_update = [
            sql for sql in sqls[:update_at] if sql.startswith('SELECT') and '"event_detail"' in sql
        ]
        self.assertEqual(len(selects_before_update), 1)
        # 共有した旧値が ta_hub・twitter のシグナルにも渡っている
        self.assertEqual(detail._old_youtube_url, '')
        self.assertEqual(detail._old_slide_file, SLIDE_NAME)
        self.assertEqual(detail._old_status, 'approved')
        self.assertEqual(detail._old_event_date, event.date)
        self.assertEqual(detail._old_index_detail_type, 'LT')

    def test_previous_values_are_not_reused_across_saves(self):
        detail = make_event_detail(make_event(make_community(name='旧値の集会 2')), theme='最初のテーマ')
        detail.theme = '2 回目のテーマ'
        detail.save()
        detail.theme = '3 回目のテーマ'
        detail.save()

        self.assertEqual(detail._old_theme, '2 回目のテーマ')


class FormSaveKeepsGenerationColumnsTest(TestCase):
    """フォームの保存は、記事の自動生成が管理する列を古い値で上書きしない。"""

    def setUp(self):
        self.owner = make_user(user_name='keep_owner', email='keep_owner@example.com')
        self.detail = make_event_detail(
            make_event(make_community(name='上書きの集会', owner=self.owner)),
            status='approved',
            article_consent=ArticleConsent.OK,
        )

    def _write_generation_columns_meanwhile(self):
        """フォームを開いている間に自動生成が書いた値（フォームのインスタンスは古いまま）。"""
        now = timezone.now()
        EventDetail.objects.filter(pk=self.detail.pk).update(
            article_generation_requested_at=now,
            article_generation_attempts=2,
            article_body_hash='x' * 64,
            article_published_notified_at=now,
        )

    def _assert_generation_columns_kept(self):
        self.detail.refresh_from_db()
        self.assertIsNotNone(self.detail.article_generation_requested_at)
        self.assertEqual(self.detail.article_generation_attempts, 2)
        self.assertEqual(self.detail.article_body_hash, 'x' * 64)
        self.assertIsNotNone(self.detail.article_published_notified_at)

    def test_applicant_edit_form(self):
        form = LTApplicationEditForm(
            data={'theme': '直したテーマ', 'speaker': '発表者'},
            instance=EventDetail.objects.get(pk=self.detail.pk),
        )
        self.assertTrue(form.is_valid(), form.errors)
        self._write_generation_columns_meanwhile()

        form.save()

        self._assert_generation_columns_kept()
        self.assertEqual(self.detail.theme, '直したテーマ')

    def test_organizer_edit_form(self):
        form = EventDetailForm(
            data={
                'detail_type': 'LT', 'theme': '主催者が直したテーマ', 'speaker': '発表者',
                'start_time': '22:00', 'duration': 30,
            },
            instance=EventDetail.objects.get(pk=self.detail.pk),
        )
        self.assertTrue(form.is_valid(), form.errors)
        self._write_generation_columns_meanwhile()

        form.save()

        self._assert_generation_columns_kept()
        self.assertEqual(self.detail.theme, '主催者が直したテーマ')


class ArticleGenerationRequestTest(TestCase):
    """生成待ちの印（article_generation_requested_at）を付ける条件。"""

    def setUp(self):
        self.event = make_event(make_community(name='印の集会'), event_date=date.today() - timedelta(days=1))

    def _detail(self, **extra):
        defaults = {'status': 'approved', 'article_consent': ArticleConsent.OK}
        defaults.update(extra)
        return make_event_detail(self.event, **defaults)

    def _requested_at(self, detail):
        return EventDetail.objects.values_list('article_generation_requested_at', flat=True).get(pk=detail.pk)

    def _as_generated(self, detail):
        """自動生成のままの記事がある状態にする。"""
        detail.h1, detail.contents = '生成した記事', '## 見出し\n生成した本文\n'
        fields = detail.record_generated_article()
        detail.save(update_fields=['h1', 'contents', *fields])
        return detail

    def test_marks_when_slide_is_added(self):
        detail = self._detail()
        self.assertIsNone(self._requested_at(detail))

        detail.slide_file = SLIDE_NAME
        detail.save()

        self.assertIsNotNone(self._requested_at(detail))

    def test_marks_when_video_is_added_with_update_fields(self):
        """save(update_fields=...) で動画だけ保存しても印が残る。"""
        detail = self._detail()

        detail.youtube_url = VIDEO_URL
        detail.save(update_fields=['youtube_url'])

        self.assertIsNotNone(self._requested_at(detail))

    def test_marks_when_video_changes_on_auto_article(self):
        detail = self._as_generated(self._detail(youtube_url=VIDEO_URL))
        self.assertIsNone(self._requested_at(detail))

        detail.youtube_url = OTHER_VIDEO_URL
        detail.save()

        self.assertIsNotNone(self._requested_at(detail))

    def test_marks_when_consent_changes_to_ok(self):
        detail = self._detail(article_consent=ArticleConsent.UNANSWERED, youtube_url=VIDEO_URL)
        self.assertIsNone(self._requested_at(detail))

        detail.article_consent = ArticleConsent.OK
        detail.save()

        self.assertIsNotNone(self._requested_at(detail))

    def test_resets_attempts_and_error_when_marked(self):
        detail = self._detail(article_generation_attempts=3, article_generation_last_error='no_source_text')

        detail.youtube_url = VIDEO_URL
        detail.save()

        detail.refresh_from_db()
        self.assertEqual(detail.article_generation_attempts, 0)
        self.assertEqual(detail.article_generation_last_error, '')

    def test_does_not_mark_unanswered_or_ng(self):
        for consent in (ArticleConsent.UNANSWERED, ArticleConsent.NG):
            with self.subTest(consent=consent):
                detail = self._detail(article_consent=consent)

                detail.youtube_url = VIDEO_URL
                detail.save()

                self.assertIsNone(self._requested_at(detail))

    def test_does_not_mark_manually_written_article(self):
        detail = self._detail(contents='発表者が書いた記事')

        detail.youtube_url = VIDEO_URL
        detail.save()

        self.assertIsNone(self._requested_at(detail))

    def test_does_not_mark_edited_auto_article(self):
        detail = self._as_generated(self._detail(youtube_url=VIDEO_URL))
        detail.contents = '発表者が直した本文'
        detail.save()

        detail.youtube_url = OTHER_VIDEO_URL
        detail.save()

        self.assertIsNone(self._requested_at(detail))

    def test_does_not_mark_when_input_is_removed(self):
        detail = self._as_generated(self._detail(youtube_url=VIDEO_URL, slide_file=SLIDE_NAME))

        detail.youtube_url = ''
        detail.save()

        self.assertIsNone(self._requested_at(detail))

    def test_does_not_mark_rejected_or_non_presentation(self):
        for extra in ({'status': 'rejected'}, {'detail_type': 'BLOG'}):
            with self.subTest(extra=extra):
                detail = self._detail(**extra)

                detail.youtube_url = VIDEO_URL
                detail.save()

                self.assertIsNone(self._requested_at(detail))

    def test_marks_when_rejected_presentation_is_approved(self):
        """却下から承認に変わって対象になった時も印を付ける（承認画面と同じ update_fields）。"""
        detail = self._detail(status='rejected', youtube_url=VIDEO_URL)
        self.assertIsNone(self._requested_at(detail))

        detail.status = 'approved'
        detail.save(update_fields=['status', 'updated_at'])

        self.assertIsNotNone(self._requested_at(detail))

    def test_marks_when_restored_from_soft_delete(self):
        """論理削除から復元して対象に戻った時も印を付ける（restore の update_fields は deleted_at だけ）。"""
        detail = self._detail(youtube_url=VIDEO_URL)
        detail.soft_delete()
        EventDetail.all_objects.filter(pk=detail.pk).update(article_generation_requested_at=None)

        detail.restore()

        self.assertIsNotNone(self._requested_at(detail))

    def test_marks_when_detail_type_becomes_presentation(self):
        detail = self._detail(detail_type='SPECIAL', youtube_url=VIDEO_URL)
        self.assertIsNone(self._requested_at(detail))

        detail.detail_type = 'LT'
        detail.save()

        self.assertIsNotNone(self._requested_at(detail))

    def test_does_not_mark_when_target_saves_without_input_change(self):
        """対象のまま入力も変わらない保存（テーマの修正など）では印を付けない。"""
        detail = self._as_generated(self._detail(youtube_url=VIDEO_URL))

        detail.theme = '直したテーマ'
        detail.save()

        self.assertIsNone(self._requested_at(detail))

    def test_marks_emptied_article_when_input_changes(self):
        """記事を空にした後に入力が変われば、ハッシュが残っていても作り直す（手動扱いで固定しない）。"""
        detail = self._as_generated(self._detail(youtube_url=VIDEO_URL))
        detail.h1, detail.contents = '', ''
        detail.save()

        detail.slide_file = SLIDE_NAME
        detail.save()

        self.assertIsNotNone(self._requested_at(detail))

    def test_discord_link_is_not_a_video(self):
        """youtube_url が Discord のメッセージリンクだけなら動画なしとして扱い、印を付けない。"""
        detail = self._detail(youtube_url='https://discord.com/channels/123456789012345678/234567890123456789')

        self.assertIsNone(detail.video_id)
        self.assertFalse(detail.can_auto_generate_article)
        self.assertIsNone(self._requested_at(detail))

    def test_same_video_with_timestamp_does_not_mark(self):
        """同じ動画の再生位置（?t=）を付け替えただけでは作り直さない。"""
        detail = self._as_generated(self._detail(youtube_url=VIDEO_URL))

        detail.youtube_url = f'{VIDEO_URL}&t=120'
        detail.save()

        self.assertIsNone(self._requested_at(detail))

    def test_unchanged_resave_after_form_round_trip_keeps_auto(self):
        """テーマだけ直して保存しても（本文は CRLF になる）、自動生成のままとして扱う。"""
        detail = self._as_generated(self._detail(youtube_url=VIDEO_URL))
        detail.theme = '直したテーマ'
        detail.contents = detail.contents.replace('\n', '\r\n') + '\r\n'
        detail.save()

        detail.slide_file = SLIDE_NAME
        detail.save()

        self.assertEqual(detail.article_state(), ArticleState.AUTO)
        self.assertIsNotNone(self._requested_at(detail))

    def test_marks_when_auto_article_is_emptied(self):
        """自動生成した記事のタイトルと本文を両方空にしたら、入力が変わらなくても作り直す。"""
        detail = self._as_generated(self._detail(youtube_url=VIDEO_URL))

        detail.h1, detail.contents = '', ''
        detail.save()

        self.assertIsNotNone(self._requested_at(detail))

    def test_marks_when_article_is_emptied_in_edit_form(self):
        """発表者の編集画面で記事の欄を空にして保存した時も作り直す（空白・改行だけも空とみなす）。"""
        detail = self._as_generated(self._detail(youtube_url=VIDEO_URL))
        opened = LTApplicationEditForm(instance=EventDetail.objects.get(pk=detail.pk))
        data = {
            'theme': detail.theme, 'speaker': detail.speaker, 'youtube_url': VIDEO_URL,
            'h1': ' ', 'contents': '\r\n', 'article_snapshot': opened['article_snapshot'].value(),
        }

        form = LTApplicationEditForm(data=data, instance=EventDetail.objects.get(pk=detail.pk))
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        self.assertIsNotNone(self._requested_at(detail))

    def test_marks_when_manually_written_article_is_emptied(self):
        """手で書いた記事を空にした時も、未作成と同じに扱って作る（article_state の判定と揃える）。"""
        detail = self._detail(youtube_url=VIDEO_URL)
        EventDetail.objects.filter(pk=detail.pk).update(article_generation_requested_at=None)
        detail.refresh_from_db()
        detail.h1, detail.contents = '発表者が書いた記事', '発表者が書いた本文'
        detail.save()
        self.assertIsNone(self._requested_at(detail))

        detail.h1, detail.contents = '', ''
        detail.save()

        self.assertIsNotNone(self._requested_at(detail))

    def test_marks_when_contents_is_emptied_with_update_fields(self):
        """本文だけの保存（update_fields=['contents']）で記事が空になった時も拾う。"""
        detail = self._as_generated(self._detail(youtube_url=VIDEO_URL))
        detail.h1 = ''
        detail.save(update_fields=['h1'])
        self.assertIsNone(self._requested_at(detail))

        detail.contents = ''
        detail.save(update_fields=['contents'])

        self.assertIsNotNone(self._requested_at(detail))

    def test_does_not_mark_when_empty_article_is_saved_again(self):
        """空のままの記事を保存し直しただけでは印を付けない（諦めた生成を保存のたびに数え直さない）。"""
        detail = self._detail(youtube_url=VIDEO_URL)
        EventDetail.objects.filter(pk=detail.pk).update(
            article_generation_requested_at=None, article_generation_attempts=MAX_ATTEMPTS,
        )
        detail.refresh_from_db()

        detail.theme = '直したテーマ'
        detail.save()

        self.assertIsNone(self._requested_at(detail))

    def test_stale_full_save_does_not_treat_article_as_emptied(self):
        """記事が空の時に読み込んだ古いインスタンスを保存しても、その後に作られた記事を空にしたとはみなさない。"""
        detail = self._detail(youtube_url=VIDEO_URL)
        EventDetail.objects.filter(pk=detail.pk).update(article_generation_requested_at=None)
        stale = EventDetail.objects.get(pk=detail.pk)
        self._as_generated(EventDetail.objects.get(pk=detail.pk))

        stale.theme = '直したテーマ'
        stale.save()

        self.assertIsNone(self._requested_at(detail))
        detail.refresh_from_db()
        self.assertEqual(detail.h1, '生成した記事')
