"""EventDetailFormのテスト"""
from datetime import date, time, timedelta
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, RequestFactory
from django.test import override_settings
from django.contrib.auth import get_user_model

from community.models import Community, CommunityMember
from event.forms import EventDetailForm, LTApplicationEditForm
from event.models import Event, EventDetail
from tests.factories import make_community, make_community_member, make_event, make_event_detail, make_user
from twitter.models import TweetQueue
from vket.models import VketCollaboration, VketParticipation

User = get_user_model()

class EventDetailFormCleanTest(TestCase):
    """EventDetailForm.clean()のテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.factory = RequestFactory()

        # ユーザー作成
        self.user = User.objects.create_user(
            user_name='TestUser',
            email='test@example.com',
            password='testpass123'
        )

        # 集会作成
        self.community = Community.objects.create(
            name='Test Community',
            start_time=time(22, 0),
            duration=60,
            weekdays=['Mon'],
            frequency='Every week',
            organizers='Test Organizer',
            status='approved'
        )
        CommunityMember.objects.create(
            community=self.community,
            user=self.user,
            role=CommunityMember.Role.OWNER,
        )

        # イベント作成（下の Vket 固定日 2026-12-10 と同じ日にならないよう回避）
        event_date = date.today() + timedelta(days=7)
        if event_date == date(2026, 12, 10):
            event_date += timedelta(days=1)
        self.event = Event.objects.create(
            community=self.community,
            date=event_date,
            start_time=time(22, 0),
            duration=60,
            weekday='Mon'
        )

        # 既存のEventDetail（更新テスト用）
        self.existing_detail = EventDetail.objects.create(
            event=self.event,
            detail_type='LT',
            theme='Existing Theme',
            speaker='Existing Speaker',
            start_time=time(22, 0),
            duration=30
        )

        self.locked_event = Event.objects.create(
            community=self.community,
            date=date(2026, 12, 10),
            start_time=time(22, 0),
            duration=60,
            weekday='Thu'
        )
        self.locked_detail = EventDetail.objects.create(
            event=self.locked_event,
            detail_type='LT',
            theme='Locked Theme',
            speaker='Locked Speaker',
            start_time=time(22, 0),
            duration=30
        )
        self.vket_collaboration = VketCollaboration.objects.create(
            slug='winter-2026',
            name='Vket 2026 Winter',
            phase=VketCollaboration.Phase.LOCKED,
            period_start=date(2026, 12, 1),
            period_end=date(2026, 12, 31),
            registration_deadline=date(2026, 11, 20),
            lt_deadline=date(2026, 11, 30),
        )
        VketParticipation.objects.create(
            collaboration=self.vket_collaboration,
            community=self.community,
            lifecycle=VketParticipation.Lifecycle.ACTIVE,
            published_event=self.locked_event,
        )

    def _create_request(self):
        """テスト用のリクエストオブジェクトを作成"""
        request = self.factory.get('/')
        request.user = self.user
        return request

    def test_thumbnail_image_field_accepts_images(self):
        """イベント詳細フォームでサムネイル画像をアップロードできる."""
        form = EventDetailForm(instance=self.existing_detail)

        self.assertIn('thumbnail_image', form.fields)
        self.assertEqual(form.fields['thumbnail_image'].widget.attrs['accept'], 'image/*')
        self.assertIn('自動トリミング', form.fields['thumbnail_image'].help_text)
        self.assertIn('はみ出した部分', form.fields['thumbnail_image'].help_text)

    def test_presentation_requires_theme_and_speaker(self):
        """新規・編集とも欠落、空文字、空白だけの発表情報を拒否する。"""
        for form_class in (EventDetailForm, LTApplicationEditForm):
            for editing in (False, True):
                for field in ('theme', 'speaker'):
                    for value in (None, '', ' \t\n\u3000'):
                        with self.subTest(form=form_class, editing=editing, field=field, value=value):
                            data = {
                                'detail_type': 'LT', 'theme': 'テーマ', 'speaker': '発表者',
                                'start_time': '22:00', 'duration': 30, 'article_consent': 'ok',
                            }
                            if value is None:
                                data.pop(field)
                            else:
                                data[field] = value
                            instance = self.existing_detail if editing else EventDetail(event=self.event)
                            form = form_class(data=data, instance=instance)
                            self.assertFalse(form.is_valid())
                            self.assertIn(field, form.errors)

    def test_empty_presentation_post_does_not_save_or_queue_tweet(self):
        """ブラウザの必須チェックを迂回しても保存・投稿予約しない。"""
        from django.urls import reverse

        self.client.force_login(self.user)
        detail_count = EventDetail.objects.count()
        queue_count = TweetQueue.objects.count()
        response = self.client.post(
            reverse('event:detail_create', kwargs={'event_pk': self.event.pk}),
            {'detail_type': 'LT', 'start_time': '22:00', 'duration': 30, 'article_consent': 'ok'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('theme', response.context['form'].errors)
        self.assertIn('speaker', response.context['form'].errors)
        self.assertEqual(EventDetail.objects.count(), detail_count)
        self.assertEqual(TweetQueue.objects.count(), queue_count)

    def test_lt_application_edit_form_accepts_thumbnail_image(self):
        """LT申請者編集フォームでもサムネイル画像をアップロードできる."""
        form = LTApplicationEditForm(instance=self.existing_detail)

        self.assertIn('thumbnail_image', form.fields)
        self.assertEqual(form.fields['thumbnail_image'].widget.attrs['accept'], 'image/*')

    def test_slide_entry_has_pdf_and_link_options(self):
        """スライドPDFアップロードをURL入力より先に表示する."""
        form = EventDetailForm(instance=self.existing_detail)
        self.assertEqual(list(form.fields['slide_entry'].choices), [('pdf', 'PDF をアップロード'), ('link', 'リンクから読み込む')])
        self.assertIn('最大 30MB', form.fields['slide_file'].help_text)
        self.assertIn('Speaker Deck', form.fields['slide_url'].help_text)

    def test_lt_application_edit_form_has_pdf_and_link_options(self):
        """LT申請者編集フォームでもスライドPDFアップロードをURL入力より先に表示する."""
        form = LTApplicationEditForm(instance=self.existing_detail)
        self.assertEqual(list(form.fields['slide_entry'].choices), [('pdf', 'PDF をアップロード'), ('link', 'リンクから読み込む')])
        self.assertIn('最大 30MB', form.fields['slide_file'].help_text)
        self.assertIn('Speaker Deck', form.fields['slide_url'].help_text)

    @patch('event.services.media_service.ensure_pdf_thumbnail')
    def test_event_detail_form_save_generates_pdf_thumbnail(self, mock_ensure_pdf_thumbnail):
        """EventDetailForm保存時にPDFサムネイル補完を実行する."""
        request = self._create_request()
        form_data = {
            'detail_type': 'LT',
            'theme': 'Updated Theme',
            'speaker': 'Updated Speaker',
            'start_time': '22:00',
            'duration': 30,
            'slide_url': '',
            'youtube_url': '',
            'h1': '',
            'contents': '',
            'generate_blog_article': False,
        }
        form = EventDetailForm(data=form_data, request=request, instance=self.existing_detail)

        self.assertTrue(form.is_valid(), msg=f"Form errors: {form.errors}")
        saved = form.save()

        self.assertEqual(saved, self.existing_detail)
        mock_ensure_pdf_thumbnail.assert_called_once_with(saved, save=True)

    @override_settings(AWS_S3_CUSTOM_DOMAIN='data.vrc-ta-hub.com')
    @patch('event.services.media_service.ensure_pdf_thumbnail')
    def test_event_detail_form_save_syncs_slide_share_thumbnail_image(self, mock_ensure_pdf_thumbnail):
        """フォーム保存後に生成されたPDFサムネイルを未投稿slide_shareキューへ反映する."""
        request = self._create_request()
        past_event = Event.objects.create(
            community=self.community,
            date=date.today() - timedelta(days=1),
            start_time=time(21, 0),
            duration=60,
            weekday='Mon',
        )
        detail = EventDetail.objects.create(
            event=past_event,
            detail_type='LT',
            status='approved',
            theme='Past Theme',
            speaker='Past Speaker',
            start_time=time(21, 0),
            duration=30,
        )
        TweetQueue.objects.all().delete()

        def set_thumbnail(instance, save=False):
            instance.thumbnail_image = 'thumbnail/generated.jpg'
            EventDetail.objects.filter(pk=instance.pk).update(
                thumbnail_image='thumbnail/generated.jpg',
            )
            return True

        mock_ensure_pdf_thumbnail.side_effect = set_thumbnail
        form_data = {
            'detail_type': 'LT',
            'theme': 'Past Theme',
            'speaker': 'Past Speaker',
            'start_time': '21:00',
            'duration': 30,
            'slide_url': '',
            'youtube_url': '',
            'h1': '',
            'contents': '',
            'generate_blog_article': False,
        }
        pdf = SimpleUploadedFile(
            'slides.pdf',
            b'%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF',
            content_type='application/pdf',
        )
        form = EventDetailForm(
            data=form_data,
            files={'slide_file': pdf},
            request=request,
            instance=detail,
        )

        self.assertTrue(form.is_valid(), msg=f"Form errors: {form.errors}")
        form.save()

        queue = TweetQueue.objects.get(tweet_type='slide_share', event_detail=detail)
        self.assertIn('thumbnail/generated.jpg', queue.image_url)
        mock_ensure_pdf_thumbnail.assert_called_once()

    @patch('event.services.media_service.ensure_pdf_thumbnail')
    def test_lt_application_edit_form_save_generates_pdf_thumbnail(self, mock_ensure_pdf_thumbnail):
        """LT申請者編集フォーム保存時にもPDFサムネイル補完を実行する."""
        form_data = {
            'theme': 'Updated Theme',
            'speaker': 'Updated Speaker',
            'slide_url': '',
            'youtube_url': '',
            'h1': '',
            'contents': '',
            'generate_blog_article': False,
        }
        form = LTApplicationEditForm(data=form_data, instance=self.existing_detail)

        self.assertTrue(form.is_valid(), msg=f"Form errors: {form.errors}")
        saved = form.save()

        self.assertEqual(saved, self.existing_detail)
        mock_ensure_pdf_thumbnail.assert_called_once_with(saved, save=True)

    def test_blog_type_copies_h1_to_theme(self):
        """BLOGタイプでh1が設定されている場合、themeにh1がコピーされる"""
        request = self._create_request()
        form_data = {
            'detail_type': 'BLOG',
            'h1': 'My Blog Title',
            'theme': '',  # 空欄でも h1 がコピーされる
            'speaker': '',
            'start_time': '22:00',
            'duration': 30,
            'contents': 'Blog content here',
            'generate_blog_article': False,
        }

        form = EventDetailForm(data=form_data, request=request, instance=self.existing_detail)
        self.assertTrue(form.is_valid(), msg=f"Form errors: {form.errors}")

        cleaned_data = form.cleaned_data
        self.assertEqual(cleaned_data['theme'], 'My Blog Title')

    def test_blog_type_with_empty_h1_sets_default_theme(self):
        """BLOGタイプでh1が空の場合、themeが「Blog」になる"""
        request = self._create_request()
        form_data = {
            'detail_type': 'BLOG',
            'h1': '',  # 空
            'theme': '',
            'speaker': '',
            'start_time': '22:00',
            'duration': 30,
            'contents': 'Blog content here',
            'generate_blog_article': False,
        }

        form = EventDetailForm(data=form_data, request=request, instance=self.existing_detail)
        self.assertTrue(form.is_valid(), msg=f"Form errors: {form.errors}")

        cleaned_data = form.cleaned_data
        self.assertEqual(cleaned_data['theme'], 'Blog')

    def test_blog_type_sets_default_speaker(self):
        """BLOGタイプではspeakerが空文字に設定される"""
        request = self._create_request()
        form_data = {
            'detail_type': 'BLOG',
            'h1': 'Test Title',
            'theme': '',
            'speaker': 'Some Speaker',  # 入力があっても上書きされる
            'start_time': '22:00',
            'duration': 30,
            'contents': 'Blog content here',
            'generate_blog_article': False,
        }

        form = EventDetailForm(data=form_data, request=request, instance=self.existing_detail)
        self.assertTrue(form.is_valid(), msg=f"Form errors: {form.errors}")

        cleaned_data = form.cleaned_data
        self.assertEqual(cleaned_data['speaker'], '')

    def test_blog_type_sets_default_duration(self):
        """BLOGタイプではdurationが30に設定される"""
        request = self._create_request()
        form_data = {
            'detail_type': 'BLOG',
            'h1': 'Test Title',
            'theme': '',
            'speaker': '',
            'start_time': '22:00',
            'duration': 60,  # 入力があっても上書きされる
            'contents': 'Blog content here',
            'generate_blog_article': False,
        }

        form = EventDetailForm(data=form_data, request=request, instance=self.existing_detail)
        self.assertTrue(form.is_valid(), msg=f"Form errors: {form.errors}")

        cleaned_data = form.cleaned_data
        self.assertEqual(cleaned_data['duration'], 30)

    def test_special_type_sets_default_theme(self):
        """SPECIALタイプではthemeが「Special Event」になる"""
        request = self._create_request()
        form_data = {
            'detail_type': 'SPECIAL',
            'h1': '',
            'theme': '',
            'speaker': '',
            'start_time': '22:00',
            'duration': 30,
            'contents': 'Special event content',
            'generate_blog_article': False,
        }

        form = EventDetailForm(data=form_data, request=request, instance=self.existing_detail)
        self.assertTrue(form.is_valid(), msg=f"Form errors: {form.errors}")

        cleaned_data = form.cleaned_data
        self.assertEqual(cleaned_data['theme'], 'Special Event')

    def test_special_type_preserves_duration(self):
        """SPECIALタイプでは入力した持ち時間が保存される"""
        request = self._create_request()
        form_data = {
            'detail_type': 'SPECIAL',
            'h1': '',
            'theme': '',
            'speaker': '',
            'start_time': '22:00',
            'duration': 30,  # 特別企画でも入力値を使う
            'contents': 'Special event content',
            'generate_blog_article': False,
        }

        form = EventDetailForm(data=form_data, request=request, instance=self.existing_detail)
        self.assertTrue(form.is_valid(), msg=f"Form errors: {form.errors}")

        cleaned_data = form.cleaned_data
        self.assertEqual(cleaned_data['duration'], 30)

    def test_lt_type_preserves_user_input(self):
        """LTタイプではユーザー入力が保持される"""
        request = self._create_request()
        form_data = {
            'detail_type': 'LT',
            'h1': '',
            'theme': 'User Entered Theme',
            'speaker': 'User Entered Speaker',
            'start_time': '22:30',
            'duration': 45,
            'contents': 'LT content',
            'generate_blog_article': False,
        }

        form = EventDetailForm(data=form_data, request=request, instance=self.existing_detail)
        self.assertTrue(form.is_valid(), msg=f"Form errors: {form.errors}")

        cleaned_data = form.cleaned_data
        self.assertEqual(cleaned_data['theme'], 'User Entered Theme')
        self.assertEqual(cleaned_data['speaker'], 'User Entered Speaker')
        self.assertEqual(cleaned_data['duration'], 45)

    def test_vket_locked_detail_rejects_start_time_change_for_non_superuser(self):
        """Vket 期間中は非 superuser が開始時間を変更できない."""
        request = self._create_request()
        form_data = {
            'detail_type': 'LT',
            'h1': '',
            'theme': 'Locked Theme',
            'speaker': 'Locked Speaker',
            'start_time': '22:30',
            'duration': 30,
            'contents': 'LT content',
            'generate_blog_article': False,
        }

        form = EventDetailForm(data=form_data, request=request, instance=self.locked_detail)

        self.assertFalse(form.is_valid())
        self.assertIn('start_time', form.errors)

    def test_vket_locked_detail_rejects_duration_change_for_non_superuser(self):
        """Vket 期間中は非 superuser が発表時間を変更できない."""
        request = self._create_request()
        form_data = {
            'detail_type': 'LT',
            'h1': '',
            'theme': 'Locked Theme',
            'speaker': 'Locked Speaker',
            'start_time': '22:00',
            'duration': 45,
            'contents': 'LT content',
            'generate_blog_article': False,
        }

        form = EventDetailForm(data=form_data, request=request, instance=self.locked_detail)

        self.assertFalse(form.is_valid())
        self.assertIn('duration', form.errors)

    def test_vket_locked_detail_allows_datetime_change_for_superuser(self):
        """Vket 期間中でも superuser は日時変更できる."""
        self.user.is_superuser = True
        self.user.save(update_fields=['is_superuser'])
        request = self._create_request()
        form_data = {
            'detail_type': 'LT',
            'h1': '',
            'theme': 'Locked Theme',
            'speaker': 'Locked Speaker',
            'start_time': '22:30',
            'duration': 45,
            'contents': 'LT content',
            'generate_blog_article': False,
        }

        form = EventDetailForm(data=form_data, request=request, instance=self.locked_detail)

        self.assertTrue(form.is_valid(), msg=f"Form errors: {form.errors}")

    def test_vket_locked_detail_keeps_datetime_when_detail_type_changes(self):
        """Vket 期間中は detail_type の補正でも日時を変更しない."""
        request = self._create_request()
        form_data = {
            'detail_type': 'SPECIAL',
            'h1': '',
            'theme': '',
            'speaker': '',
            'contents': 'Special event content',
            'generate_blog_article': False,
        }

        form = EventDetailForm(data=form_data, request=request, instance=self.locked_detail)

        self.assertTrue(form.is_valid(), msg=f"Form errors: {form.errors}")
        self.assertEqual(form.cleaned_data['start_time'], time(22, 0))
        self.assertEqual(form.cleaned_data['duration'], 30)


class GenerateBlogArticleCheckboxDefaultTest(TestCase):
    """記事生成チェックボックスの初期値のテスト"""

    def setUp(self):
        self.community = Community.objects.create(
            name='Checkbox Community',
            start_time=time(22, 0),
            duration=60,
            weekdays=['Mon'],
            frequency='Every week',
            organizers='Test Organizer',
            status='approved',
        )
        self.event = Event.objects.create(
            community=self.community,
            date=date.today() + timedelta(days=7),
            start_time=time(22, 0),
            duration=60,
            weekday='Mon',
        )

    def _create_detail(self, **kwargs):
        return EventDetail.objects.create(
            event=self.event,
            detail_type='LT',
            theme='Theme',
            speaker='Speaker',
            start_time=time(22, 0),
            duration=30,
            **kwargs,
        )

    def test_generate_checkbox_default_off_when_contents_exist(self):
        """meta_description が空でも手書き本文があれば再生成をデフォルトOFFにする."""
        detail = self._create_detail(contents='手書きの本文です', meta_description='')

        event_detail_form = EventDetailForm(instance=detail)
        lt_form = LTApplicationEditForm(instance=detail)

        self.assertFalse(event_detail_form.fields['generate_blog_article'].initial)
        self.assertFalse(lt_form.initial['generate_blog_article'])

    def test_generate_checkbox_default_on_when_article_is_empty(self):
        """記事が未生成なら再生成をデフォルトONにする."""
        detail = self._create_detail()

        event_detail_form = EventDetailForm(instance=detail)
        lt_form = LTApplicationEditForm(instance=detail)

        self.assertTrue(event_detail_form.fields['generate_blog_article'].initial)
        self.assertTrue(lt_form.initial['generate_blog_article'])


class EventDetailCreateDefaultsTest(TestCase):
    """主催者の新規登録を申請と同じ初期値・入力部品にそろえる。"""

    def setUp(self):
        self.user = make_user(
            user_name='organizer', email='organizer@example.com',
            display_name='主催者', x_account='old_handle',
        )
        self.community = make_community(
            name='対象の集会', owner=self.user, start_time=time(22),
            lt_start_offset_minutes=15, default_lt_duration=25,
            lt_application_template='発表の概要：', recording_allowed=True,
        )
        self.event = make_event(self.community, start_time=time(22))
        self.request = RequestFactory().get('/')
        self.request.user = self.user

    def _form(self, data=None, **kwargs):
        return EventDetailForm(
            data=data, instance=kwargs.pop('instance', EventDetail(event=self.event)),
            request=self.request, **kwargs,
        )

    def _data(self, **kwargs):
        return {
            'detail_type': 'LT', 'theme': '発表テーマ', 'speaker': self.user.display_label,
            'start_time': '22:15', 'duration': 25, 'article_consent': 'ok',
            'x_account': 'https://x.com/new_handle', 'additional_info': '発表の概要：実装について',
            'generate_blog_article': False, **kwargs,
        }

    def _detail(self, **kwargs):
        return make_event_detail(
            self.event, theme='既存の発表', speaker='発表者',
            start_time=time(22, 15), duration=30, **kwargs,
        )

    def test_initial_time_includes_offset_and_duration_uses_community(self):
        form = self._form()
        self.assertEqual(form.fields['start_time'].initial, time(22, 15))
        self.assertEqual(form.fields['duration'].initial, 25)
        self.assertEqual(form['start_time'].value(), time(22, 15))
        self.assertEqual(form['duration'].value(), 25)
        self.assertIn('変更できます', form.fields['start_time'].help_text)
        self.assertFalse(form.fields['start_time'].disabled)
        self.assertFalse(form.fields['duration'].disabled)

    def test_initial_time_follows_approved_and_pending_presentations_only(self):
        for status in ('approved', 'pending'):
            with self.subTest(status=status):
                detail = self._detail(detail_type='LT', status=status)
                self.assertEqual(self._form()['start_time'].value(), time(22, 45))
                detail.delete()
        self._detail(detail_type='LT', status='rejected')
        self._detail(detail_type='SPECIAL', status='approved')
        self.assertEqual(self._form()['start_time'].value(), time(22, 15))

    def test_initial_time_uses_event_community_instead_of_first_membership(self):
        other = make_community(name='別の集会', start_time=time(20), lt_start_offset_minutes=45)
        CommunityMember.objects.filter(community=self.community, user=self.user).delete()
        make_community_member(other, self.user, role=CommunityMember.Role.OWNER)
        make_community_member(self.community, self.user, role=CommunityMember.Role.OWNER)
        self.assertEqual(self._form()['start_time'].value(), time(22, 15))

    def test_no_event_keeps_membership_fallback(self):
        form = self._form(instance=EventDetail())
        self.assertEqual(form.fields['start_time'].initial, time(22))
        self.assertEqual(form.fields['duration'].initial, 30)

    def test_initial_speaker_x_account_template_and_article_consent(self):
        form = self._form()
        self.assertEqual(form['speaker'].value(), self.user.display_label)
        self.assertEqual(form['x_account'].value(), 'old_handle')
        self.assertEqual(form['additional_info'].value(), self.community.lt_application_template)
        self.assertEqual(form['article_consent'].value(), EventDetail.ArticleConsent.OK)
        self.assertEqual(form.fields['speaker'].label, '発表者名')

    def test_new_blog_uses_event_start_instead_of_next_presentation_time(self):
        self._detail(detail_type='LT', status='approved')
        form = self._form(self._data(detail_type='BLOG'))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['start_time'], self.event.start_time)

    @patch('event.services.media_service.ensure_pdf_thumbnail')
    def test_own_presentation_saves_applicant_and_x_without_changing_display_name(self, mock_thumbnail):
        form = self._form(self._data(speaker=f'  {self.user.display_label}  '))
        self.assertTrue(form.is_valid(), form.errors)
        detail = form.save()
        detail.refresh_from_db()
        self.user.refresh_from_db()
        self.assertEqual(detail.applicant_id, self.user.pk)
        self.assertEqual(detail.speaker, self.user.display_label)
        self.assertEqual(self.user.x_account, 'new_handle')
        self.assertEqual(self.user.display_name, '主催者')
        self.assertEqual(detail.additional_info, '発表の概要：実装について')
        self.assertEqual(detail.article_consent, EventDetail.ArticleConsent.OK)

    @patch('event.services.media_service.ensure_pdf_thumbnail')
    def test_proxy_presentation_does_not_update_user_or_set_applicant(self, mock_thumbnail):
        form = self._form(self._data(speaker='別の発表者'))
        self.assertTrue(form.is_valid(), form.errors)
        detail = form.save()
        detail.refresh_from_db()
        self.user.refresh_from_db()
        self.assertIsNone(detail.applicant_id)
        self.assertEqual(self.user.x_account, 'old_handle')
        self.assertEqual(self.user.display_name, '主催者')

    def test_x_account_is_normalized_and_validated(self):
        form = self._form(self._data(x_account='@valid_handle'))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['x_account'], 'valid_handle')
        form = self._form(self._data(x_account='invalid handle'))
        self.assertFalse(form.is_valid())
        self.assertIn('x_account', form.errors)

    def test_new_presentation_requires_article_consent(self):
        from event.forms.mixins import ARTICLE_CONSENT_REQUIRED_MESSAGE

        for value in (None, ''):
            with self.subTest(value=value):
                data = self._data(article_consent=value)
                if value is None:
                    data.pop('article_consent')
                form = self._form(data)
                self.assertFalse(form.is_valid())
                self.assertEqual(form.errors['article_consent'], [ARTICLE_CONSENT_REQUIRED_MESSAGE])

    @patch('event.services.media_service.ensure_pdf_thumbnail')
    def test_special_and_blog_ignore_new_presentation_fields(self, mock_thumbnail):
        for detail_type in ('SPECIAL', 'BLOG'):
            for consent in ('', 'invalid', 'ok'):
                with self.subTest(detail_type=detail_type, consent=consent):
                    form = self._form(self._data(
                        detail_type=detail_type, article_consent=consent,
                        x_account='invalid handle', additional_info=self.community.lt_application_template,
                    ))
                    self.assertTrue(form.is_valid(), form.errors)
                    detail = form.save()
                    self.assertEqual(
                        detail.article_consent, EventDetail._meta.get_field('article_consent').get_default(),
                    )
                    self.assertEqual(detail.additional_info, '')
                    self.assertIsNone(detail.applicant_id)
        self.user.refresh_from_db()
        self.assertEqual(self.user.x_account, 'old_handle')

    def test_unchanged_additional_info_template_is_accepted_by_both_forms(self):
        from event.forms import LTApplicationForm

        form = self._form(self._data(additional_info=f'  {self.community.lt_application_template}  '))
        application = LTApplicationForm(
            data={**self._data(), 'event': self.event.pk, 'additional_info': self.community.lt_application_template},
            community=self.community, user=self.user,
        )
        for candidate in (form, application):
            with self.subTest(form=type(candidate).__name__):
                self.assertTrue(candidate.is_valid(), candidate.errors)
                self.assertEqual(candidate.cleaned_data['additional_info'], self.community.lt_application_template)

    def test_edit_excludes_new_fields_and_preserves_existing_values(self):
        detail = self._detail(detail_type='LT', article_consent='ng', additional_info='登録済みの情報')
        form = self._form(self._data(article_consent='ok'), instance=detail)
        for name in ('x_account', 'article_consent', 'additional_info'):
            self.assertNotIn(name, form.fields)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.instance.article_consent, 'ng')
        self.assertEqual(form.instance.additional_info, '登録済みの情報')
        self.assertEqual(form.fields['start_time'].help_text, '')

    def test_application_and_create_render_shared_fields_and_cards(self):
        from django.urls import reverse
        from allauth.socialaccount.models import SocialAccount

        SocialAccount.objects.create(user=self.user, provider='discord', uid='presenter-add-organizer')
        self.client.force_login(self.user)
        for url in (
            reverse('event:detail_create', kwargs={'event_pk': self.event.pk}),
            reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk}),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                for template in (
                    'event/includes/presentation_field.html',
                    'event/includes/presentation_recording_card.html',
                    'event/includes/presentation_additional_info_card.html',
                ):
                    self.assertTemplateUsed(response, template)
                for name in ('theme', 'speaker', 'x_account', 'recording_policy', 'article_consent', 'additional_info'):
                    self.assertContains(response, f'data-field="{name}"', count=1)
                self.assertContains(response, '<section class="admin-card" data-detail-card>', count=2)
