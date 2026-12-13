"""LT申請フォームおよび追加情報入力のテスト。"""

import re
from datetime import date, time, timedelta
from unittest.mock import patch

from django.test import Client, TestCase
from django.urls import reverse

from event.models import EventDetail
from event.views.lt_application import _calc_next_lt_start_time
from tests.factories import (
    make_community,
    make_event,
    make_event_detail,
)
from user_account.tests.utils import create_discord_linked_user


class LTApplicationFormTest(TestCase):
    """LT申請フォームのテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.client = Client()

        # Discord連携済みユーザー作成（ミドルウェアでリダイレクトされないため）
        self.user = create_discord_linked_user(
            user_name='TestUser',
            email='test@example.com',
            password='testpass123'
        )

        # 集会作成（オーナーとして TestUser を紐づけ）
        self.community = make_community(owner=self.user)

        # 未来のイベント作成
        self.future_event = make_event(self.community)

        # LT受付しないイベント
        self.no_lt_event = make_event(
            self.community,
            event_date=date.today() + timedelta(days=14),
            accepts_lt_application=False,
        )

    def test_lt_application_form_displays(self):
        """LT申請フォームが正しく表示される"""
        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '発表を申請')
        self.assertContains(response, 'Test Community')
        self.assertContains(
            response,
            '発表の持ち時間: 30分（発表と質疑応答を含む）',
        )
        self.assertContains(
            response,
            '変更したい時は備考欄へ。主催者が調整します。',
        )
        self.assertNotContains(response, 'id="id_duration"')
        self.assertContains(response, 'アカウントの表示名にも保存します。')
        self.assertContains(response, 'Hub の X の告知にあなたの @ID を載せます。URL でも可。次回から入力不要です。')
        form = response.context['form']
        self.assertEqual(form.fields['event'].help_text, '')
        self.assertEqual(form.fields['theme'].help_text, '')
        self.assertNotContains(response, '発表したい開催日を選択してください')
        self.assertNotContains(response, '発表内容を簡潔に表すテーマを入力してください')
        self.assertNotRegex(response.content.decode(), r'<small\b[^>]*>\s*</small>')

    def test_application_page_keeps_user_input_escaped(self):
        """固定ヘルプを HTML 化しても集会名などの autoescape は維持する。"""
        self.community.name = '<script>alert("name")</script>'
        self.community.save(update_fields=['name'])
        self.client.force_login(self.user)

        response = self.client.get(reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '&lt;script&gt;alert(&quot;name&quot;)&lt;/script&gt;')
        self.assertNotContains(response, '<script>alert("name")</script>')

    def test_anonymous_lt_application_shows_public_shell(self):
        """未ログインユーザーにはログイン案内を表示し、申込みフォームは出さない"""
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'ログインして発表を申し込む')
        self.assertNotContains(response, 'name="theme"')
        self.assertEqual(response['X-Robots-Tag'], 'noindex')

    def test_lt_application_only_shows_accepting_events(self):
        """LT受付中のイベントのみ選択肢に表示される"""
        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})
        response = self.client.get(url)

        form = response.context['form']
        event_queryset = form.fields['event'].queryset

        # LT受付中のイベントのみ
        self.assertIn(self.future_event, event_queryset)
        self.assertNotIn(self.no_lt_event, event_queryset)

    @patch('event.notifications.send_mail')
    def test_lt_application_creates_event_detail(self, mock_send_mail):
        """LT申請でEventDetailが作成される"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.user)

        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})
        response = self.client.post(url, {
            'event': self.future_event.pk,
            'theme': 'Test Theme',
            'speaker': 'TestSpeaker',
            'article_consent': 'ok',
        })

        # リダイレクト確認
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(
            response,
            reverse(
                'event:lt_application_complete',
                kwargs={'community_pk': self.community.pk},
            ),
        )

        # EventDetailが作成されたか確認
        event_detail = EventDetail.objects.filter(
            event=self.future_event,
            theme='Test Theme'
        ).first()

        self.assertIsNotNone(event_detail)
        self.assertEqual(event_detail.speaker, 'TestSpeaker')
        self.assertEqual(event_detail.duration, self.community.default_lt_duration)
        self.assertEqual(event_detail.status, 'pending')
        self.assertEqual(event_detail.applicant, self.user)

    @patch('event.notifications.send_mail')
    def test_lt_application_uses_default_offset_30(self, mock_send_mail):
        """デフォルトのオフセット 30 分で LT 開始時刻が計算される"""
        mock_send_mail.return_value = 1
        # デフォルト値は 30。明示的に確認
        self.community.lt_start_offset_minutes = 30
        self.community.save(update_fields=['lt_start_offset_minutes'])

        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})
        self.client.post(url, {
            'event': self.future_event.pk,
            'theme': 'Offset30',
            'speaker': 'Speaker',
            'article_consent': 'ok',
        })

        event_detail = EventDetail.objects.get(event=self.future_event, theme='Offset30')
        # event.start_time = 22:00、オフセット30分 → 22:30
        self.assertEqual(event_detail.start_time, time(22, 30))

    @patch('event.notifications.send_mail')
    def test_lt_application_ignores_posted_duration(self, mock_send_mail):
        """POSTされた持ち時間ではなく集会のデフォルトを保存する。"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})

        response = self.client.post(url, {
            'event': self.future_event.pk,
            'theme': 'Duration Override Attempt',
            'speaker': 'Speaker',
            'article_consent': 'ok',
            'duration': 5,
        })

        self.assertEqual(response.status_code, 302)
        event_detail = EventDetail.objects.get(
            event=self.future_event,
            theme='Duration Override Attempt',
        )
        self.assertEqual(event_detail.duration, self.community.default_lt_duration)

    def test_lt_application_complete_page_displays_slide_video_flow(self):
        """申請完了ページに承認後の発表準備フローが表示される"""
        self.client.force_login(self.user)
        url = reverse(
            'event:lt_application_complete',
            kwargs={'community_pk': self.community.pk},
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '発表を申請しました。主催者の承認をお待ちください。')
        self.assertContains(response, 'PDFで書き出す')
        self.assertContains(response, 'WebScreenで動画に変換')
        self.assertContains(response, 'https://web-screen.net/ja/pdf/')
        self.assertContains(response, 'URLをスライドオブジェクトへ')
        self.assertContains(response, '/guide/speaker/slide-video/')

    def test_lt_application_complete_page_requires_login(self):
        """未ログインユーザーは申請完了ページからログインページへリダイレクトされる"""
        url = reverse(
            'event:lt_application_complete',
            kwargs={'community_pk': self.community.pk},
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, 302)
        self.assertTrue('login' in response.url.lower())

    @patch('event.notifications.send_mail')
    def test_lt_application_uses_custom_offset(self, mock_send_mail):
        """カスタムオフセットが LT 開始時刻に反映される"""
        mock_send_mail.return_value = 1
        self.community.lt_start_offset_minutes = 45
        self.community.save(update_fields=['lt_start_offset_minutes'])

        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})
        self.client.post(url, {
            'event': self.future_event.pk,
            'theme': 'Offset45',
            'speaker': 'Speaker',
            'article_consent': 'ok',
        })

        event_detail = EventDetail.objects.get(event=self.future_event, theme='Offset45')
        # event.start_time = 22:00、オフセット45分 → 22:45
        self.assertEqual(event_detail.start_time, time(22, 45))

    @patch('event.notifications.send_mail')
    def test_lt_application_offset_zero(self, mock_send_mail):
        """オフセット 0 のときは event.start_time と一致（旧挙動と同等）"""
        mock_send_mail.return_value = 1
        self.community.lt_start_offset_minutes = 0
        self.community.save(update_fields=['lt_start_offset_minutes'])

        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})
        self.client.post(url, {
            'event': self.future_event.pk,
            'theme': 'Offset0',
            'speaker': 'Speaker',
            'article_consent': 'ok',
        })

        event_detail = EventDetail.objects.get(event=self.future_event, theme='Offset0')
        self.assertEqual(event_detail.start_time, time(22, 0))

    @patch('event.notifications.send_mail')
    def test_lt_application_assigns_start_time_after_pending_lt(self, mock_send_mail):
        """承認待ちLTの終了時刻を次のLTの開始時刻にする。"""
        mock_send_mail.return_value = 1
        make_event_detail(
            self.future_event,
            theme='First LT',
            start_time=time(22, 30),
            duration=15,
            status='pending',
        )
        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})

        self.client.post(url, {
            'event': self.future_event.pk,
            'theme': 'Second LT',
            'speaker': 'Speaker',
            'article_consent': 'ok',
        })
        second_lt = EventDetail.objects.get(event=self.future_event, theme='Second LT')
        self.assertEqual(second_lt.start_time, time(22, 45))

        self.client.post(url, {
            'event': self.future_event.pk,
            'theme': 'Third LT',
            'speaker': 'Speaker',
            'article_consent': 'ok',
        })
        third_lt = EventDetail.objects.get(event=self.future_event, theme='Third LT')
        self.assertEqual(third_lt.start_time, time(23, 15))

    @patch('event.notifications.send_mail')
    def test_lt_application_ignores_rejected_lt_for_start_time(self, mock_send_mail):
        """却下済みLTは次の開始時刻の計算対象から除外する。"""
        mock_send_mail.return_value = 1
        make_event_detail(
            self.future_event,
            theme='Rejected LT',
            start_time=time(23, 0),
            duration=15,
            status='rejected',
        )
        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})

        self.client.post(url, {
            'event': self.future_event.pk,
            'theme': 'New LT',
            'speaker': 'Speaker',
            'article_consent': 'ok',
        })

        new_lt = EventDetail.objects.get(event=self.future_event, theme='New LT')
        self.assertEqual(new_lt.start_time, time(22, 30))

    @patch('event.notifications.send_mail')
    def test_lt_application_uses_latest_existing_lt_end_time(self, mock_send_mail):
        """LT間に空きがあっても最も遅い終了時刻の後に割り当てる。"""
        mock_send_mail.return_value = 1
        make_event_detail(
            self.future_event,
            theme='Early LT',
            start_time=time(22, 30),
            duration=15,
            status='approved',
        )
        make_event_detail(
            self.future_event,
            theme='Late LT',
            start_time=time(23, 20),
            duration=10,
            status='approved',
        )
        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})

        self.client.post(url, {
            'event': self.future_event.pk,
            'theme': 'New LT',
            'speaker': 'Speaker',
            'article_consent': 'ok',
        })

        new_lt = EventDetail.objects.get(event=self.future_event, theme='New LT')
        self.assertEqual(new_lt.start_time, time(23, 30))

    @patch('event.notifications.send_mail')
    def test_lt_application_handles_start_time_across_midnight(self, mock_send_mail):
        """日付をまたぐLTでもイベント開始時刻からの経過時間で順序付ける。"""
        mock_send_mail.return_value = 1
        overnight_event = make_event(
            self.community,
            event_date=date.today() + timedelta(days=8),
            start_time=time(23, 50),
        )
        make_event_detail(
            overnight_event,
            theme='Overnight LT',
            start_time=time(23, 50),
            duration=30,
            status='pending',
        )
        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})

        self.client.post(url, {
            'event': overnight_event.pk,
            'theme': 'After Midnight LT',
            'speaker': 'Speaker',
            'article_consent': 'ok',
        })

        new_lt = EventDetail.objects.get(event=overnight_event, theme='After Midnight LT')
        self.assertEqual(new_lt.start_time, time(0, 20))

    def test_lt_application_context_includes_next_start_times(self):
        """画面用コンテキストに開催日ごとの開始予定時刻を含める。"""
        make_event_detail(
            self.future_event,
            theme='Existing LT',
            start_time=time(22, 30),
            duration=15,
            status='approved',
        )
        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community.pk})

        response = self.client.get(url)

        self.assertEqual(response.context['next_start_times'][self.future_event.pk], '22:45')
        self.assertContains(response, 'id="next-start-times"')

    def test_calc_next_lt_start_time_uses_offset_without_existing_lt(self):
        """既存LTがない場合は従来どおりオフセット後を返す。"""
        self.assertEqual(
            _calc_next_lt_start_time(time(22, 0), [], 30),
            time(22, 30),
        )

    def test_calc_next_lt_start_time_ignores_lt_ending_before_event_offset(self):
        """開始前に終了する手動配置LTでもオフセットを下回らない。"""
        self.assertEqual(
            _calc_next_lt_start_time(
                time(21, 0),
                [(time(20, 0), 30)],
                30,
            ),
            time(21, 30),
        )

    def test_calc_next_lt_start_time_floors_early_existing_lt_at_offset(self):
        """既存LTの終了がオフセットより早い場合はオフセットから開始する。"""
        self.assertEqual(
            _calc_next_lt_start_time(
                time(21, 0),
                [(time(21, 5), 10)],
                30,
            ),
            time(21, 30),
        )


class LTApplicationAdditionalInfoTest(TestCase):
    """LT申請の追加情報フィールドのテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.client = Client()

        # Discord連携済みユーザー作成
        self.user = create_discord_linked_user(
            user_name='TestUser',
            email='test@example.com',
            password='testpass123'
        )

        # テンプレート付き集会作成
        self.community_with_template = make_community(
            name='Community With Template',
            owner=self.user,
            lt_application_template='【発表概要】\n\n【対象者】\n',
        )

        # テンプレートなし集会作成
        self.community_without_template = make_community(
            name='Community Without Template',
            owner=self.user,
            weekdays=['Tue'],
            lt_application_template='',
        )

        # 未来のイベント作成
        self.event_with_template = make_event(self.community_with_template)

        self.event_without_template = make_event(
            self.community_without_template,
            event_date=date.today() + timedelta(days=8),
            weekday='Tue',
        )

    def test_additional_info_field_shown_with_template(self):
        """テンプレートがある集会では初期値入りで追加情報フィールドが表示される"""
        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community_with_template.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '追加情報')
        template = self.community_with_template.lt_application_template
        form = response.context['form']
        field = form.fields['additional_info']
        self.assertEqual(field.initial, template)
        self.assertNotIn('placeholder', field.widget.attrs)
        self.assertRegex(
            response.content.decode(),
            rf'<textarea[^>]*name="additional_info"[^>]*>\s*{re.escape(template)}</textarea>',
        )

    def test_additional_info_field_shown_without_template(self):
        """テンプレートがない集会でも追加情報フィールドが表示される"""
        self.client.force_login(self.user)
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community_without_template.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertIn('additional_info', form.fields)
        self.assertNotIn('placeholder', form.fields['additional_info'].widget.attrs)
        self.assertContains(response, '追加情報')
        self.assertIn('name="additional_info"', response.content.decode())

    @patch('event.notifications.send_mail')
    def test_submit_with_template_same_as_template_succeeds(self, mock_send_mail):
        """テンプレートと同一内容のままでも送信が成功する"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.user)

        template = self.community_with_template.lt_application_template
        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community_with_template.pk})
        response = self.client.post(url, {
            'event': self.event_with_template.pk,
            'theme': 'Template Unchanged Theme',
            'speaker': 'TestSpeaker',
            'article_consent': 'ok',
            'additional_info': template,
        })

        self.assertEqual(response.status_code, 302)
        event_detail = EventDetail.objects.filter(
            event=self.event_with_template,
            theme='Template Unchanged Theme',
        ).first()
        self.assertIsNotNone(event_detail)
        self.assertEqual(event_detail.additional_info, template.strip())

    @patch('event.notifications.send_mail')
    def test_submit_with_valid_additional_info_succeeds(self, mock_send_mail):
        """有効な追加情報で送信が成功する"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.user)

        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community_with_template.pk})
        response = self.client.post(url, {
            'event': self.event_with_template.pk,
            'theme': 'Test Theme',
            'speaker': 'TestSpeaker',
            'article_consent': 'ok',
            'additional_info': '【発表概要】VRChatの技術について発表します。【対象者】初心者向け。',
        })

        # リダイレクト確認
        self.assertEqual(response.status_code, 302)

        # EventDetailが作成されたか確認
        event_detail = EventDetail.objects.filter(
            event=self.event_with_template,
            theme='Test Theme'
        ).first()

        self.assertIsNotNone(event_detail)
        self.assertIn('VRChatの技術', event_detail.additional_info)

    @patch('event.notifications.send_mail')
    def test_submit_without_template_no_additional_info(self, mock_send_mail):
        """テンプレートなし集会では追加情報なしで送信できる"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.user)

        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community_without_template.pk})
        response = self.client.post(url, {
            'event': self.event_without_template.pk,
            'theme': 'Test Theme',
            'speaker': 'TestSpeaker',
            'article_consent': 'ok',
            # additional_info は未入力
        })

        # リダイレクト確認
        self.assertEqual(response.status_code, 302)

        # EventDetailが作成されたか確認
        event_detail = EventDetail.objects.filter(
            event=self.event_without_template,
            theme='Test Theme'
        ).first()

        self.assertIsNotNone(event_detail)
        self.assertEqual(event_detail.additional_info, '')

    @patch('event.notifications.send_mail')
    def test_submit_without_template_with_additional_info_succeeds(self, mock_send_mail):
        """テンプレートなし集会でも追加情報を自由記入できる"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.user)

        url = reverse('event:lt_application_create', kwargs={'community_pk': self.community_without_template.pk})
        response = self.client.post(url, {
            'event': self.event_without_template.pk,
            'theme': 'Free Info Theme',
            'speaker': 'TestSpeaker',
            'article_consent': 'ok',
            'additional_info': '事前共有したい補足情報です。',
        })

        self.assertEqual(response.status_code, 302)

        event_detail = EventDetail.objects.filter(
            event=self.event_without_template,
            theme='Free Info Theme'
        ).first()

        self.assertIsNotNone(event_detail)
        self.assertEqual(event_detail.additional_info, '事前共有したい補足情報です。')
