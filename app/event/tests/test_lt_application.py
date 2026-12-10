"""LT申請機能のテスト"""
import re
from datetime import date, datetime, time, timedelta
from io import BytesIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from PIL import Image
from django.test import TestCase, Client
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile

from community.constants import WEEKDAY_ABBR, weekday_code
from community.models import Community, CommunityMember
from event.models import Event, EventDetail
from event.views.lt_application import _calc_next_lt_start_time
from tests.factories import make_community, make_event, make_event_detail
from user_account.tests.utils import create_discord_linked_user

User = get_user_model()

# 説明文中の「申請者」と混同しないよう、申請内容テーブルの見出しセルで判定する
APPLICANT_ROW_HEADER = '<dt class="col-sm-4">申請者</dt>'

def create_test_image():
    """テスト用の画像ファイルを生成する"""
    image = Image.new('RGB', (100, 100), color='red')
    buffer = BytesIO()
    image.save(buffer, format='JPEG')
    buffer.seek(0)
    return SimpleUploadedFile(
        name='test.jpg',
        content=buffer.read(),
        content_type='image/jpeg'
    )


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


class LTApplicationReviewTest(TestCase):
    """LT申請の承認/却下テスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.client = Client()

        # Discord連携済みの主催者
        self.owner = create_discord_linked_user(
            user_name='Owner',
            email='owner@example.com',
            password='ownerpass123'
        )

        # Discord連携済みの申請者
        self.applicant = create_discord_linked_user(
            user_name='Applicant',
            email='applicant@example.com',
            password='applicantpass123'
        )

        # 集会・イベント作成
        self.community = make_community(owner=self.owner)
        self.event = make_event(self.community)

        # 申請（pending状態のEventDetail）
        self.pending_application = make_event_detail(
            self.event,
            applicant=self.applicant,
            theme='Test Theme',
            speaker='Test Speaker',
            duration=15,
            status='pending',
        )

    def _review_post_data(self, action='approve', **overrides):
        """レビューフォームの必須フィールドを埋めた POST データを返す。"""
        data = {
            'action': action,
            'event': self.pending_application.event_id,
            'start_time': self.pending_application.start_time.strftime('%H:%M'),
            'duration': self.pending_application.duration,
            'rejection_reason': '',
        }
        data.update(overrides)
        return data

    def test_review_page_requires_login(self):
        """レビューページは未ログインユーザーにはアクセスできない"""
        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.get(url)

        # ログインページにリダイレクトされる
        self.assertEqual(response.status_code, 302)
        self.assertTrue('login' in response.url.lower())

    def test_review_page_requires_permission(self):
        """レビューページは管理者権限が必要"""
        # 申請者（非管理者）でログイン
        self.client.force_login(self.applicant)
        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.get(url)

        # リダイレクトされる
        self.assertEqual(response.status_code, 302)

    def test_owner_can_access_review_page(self):
        """主催者はレビューページにアクセスできる"""
        self.client.force_login(self.owner)
        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Test Theme')

    @patch('event.notifications.send_mail')
    def test_approve_application(self, mock_send_mail):
        """申請を承認できる"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, self._review_post_data(action='approve'))

        # リダイレクト確認
        self.assertEqual(response.status_code, 302)

        # ステータス更新確認
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'approved')

    def _prepare_reschedule(self):
        self.community.lt_start_offset_minutes = 15
        self.community.save(update_fields=['lt_start_offset_minutes'])
        make_event_detail(
            self.event, status='approved', start_time=time(22, 15), duration=30,
        )
        self.pending_application.start_time = time(22, 45)
        self.pending_application.save(update_fields=['start_time'])
        self.client.force_login(self.owner)
        return make_event(
            self.community, event_date=self.event.date + timedelta(days=14),
        )

    @patch('event.notifications.notify_applicant_of_result')
    def test_date_only_approval_recalculates_start_time_and_notifies(self, mock_notify):
        """開催日だけ変えた承認では空の回の開始時刻を再計算し、差分を通知する"""
        new_event = self._prepare_reschedule()
        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})

        response = self.client.post(url, self._review_post_data(event=new_event.pk))

        self.assertEqual(response.status_code, 302)
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'approved')
        self.assertEqual(self.pending_application.event_id, new_event.pk)
        self.assertEqual(self.pending_application.start_time, time(22, 15))
        self.assertIn(
            {'label': '開始時刻', 'before': '22:45', 'after': '22:15'},
            mock_notify.call_args.kwargs['schedule_changes'],
        )

    @patch('event.notifications.notify_applicant_of_result')
    def test_date_only_approval_starts_after_destination_lt(self, mock_notify):
        """移動先の承認待ち・承認済み発表の終了後に割り当てる"""
        new_event = self._prepare_reschedule()
        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        for status in ('pending', 'approved'):
            with self.subTest(status=status):
                slot = make_event_detail(
                    new_event, status=status, start_time=time(22, 15), duration=30,
                )
                self.pending_application.status = 'pending'
                self.pending_application.event = self.event
                self.pending_application.save(update_fields=['status', 'event'])

                response = self.client.post(url, self._review_post_data(event=new_event.pk))

                self.assertEqual(response.status_code, 302)
                self.pending_application.refresh_from_db()
                self.assertEqual(self.pending_application.status, 'approved')
                self.assertEqual(self.pending_application.event_id, new_event.pk)
                self.assertEqual(self.pending_application.start_time, time(22, 45))
                slot.delete()

    @patch('event.notifications.notify_applicant_of_result')
    def test_date_only_approval_ignores_rejected_and_non_lt_slots(self, mock_notify):
        """却下済みの発表や発表以外の枠は再計算に含めない"""
        new_event = self._prepare_reschedule()
        make_event_detail(new_event, status='rejected', start_time=time(23, 0))
        make_event_detail(new_event, detail_type='SPECIAL', status='approved', start_time=time(23, 0))
        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})

        response = self.client.post(url, self._review_post_data(event=new_event.pk))

        self.assertEqual(response.status_code, 302)
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.start_time, time(22, 15))

    @patch('event.notifications.notify_applicant_of_result')
    def test_date_change_approval_preserves_explicit_start_time(self, mock_notify):
        """開催日と開始時刻の両方を変えた場合は主催者の入力を使う"""
        new_event = self._prepare_reschedule()
        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})

        response = self.client.post(url, self._review_post_data(
            event=new_event.pk, start_time='23:10',
        ))

        self.assertEqual(response.status_code, 302)
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.start_time, time(23, 10))

    @patch('event.notifications.notify_applicant_of_result')
    def test_approval_without_date_change_preserves_start_time(self, mock_notify):
        """開催日を変えない承認では開始時刻を再計算しない"""
        self._prepare_reschedule()
        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})

        response = self.client.post(url, self._review_post_data())

        self.assertEqual(response.status_code, 302)
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.event_id, self.event.pk)
        self.assertEqual(self.pending_application.start_time, time(22, 45))
        self.assertEqual(mock_notify.call_args.kwargs['schedule_changes'], [])

    @patch('event.notifications.send_mail')
    def test_reject_application(self, mock_send_mail):
        """申請を却下できる"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, self._review_post_data(
            action='reject',
            rejection_reason='Test rejection reason',
        ))

        # リダイレクト確認
        self.assertEqual(response.status_code, 302)

        # ステータス更新確認
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'rejected')
        self.assertEqual(self.pending_application.rejection_reason, 'Test rejection reason')

    def test_reject_requires_reason(self):
        """却下時は理由が必要"""
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, self._review_post_data(action='reject'))

        # フォームエラーで再表示
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '却下する場合は理由を入力してください')

    @patch('event.notifications.send_mail')
    def test_approve_with_rescheduled_event(self, mock_send_mail):
        """開催日・開始時刻・持ち時間を変更して承認すると EventDetail に反映される"""
        mock_send_mail.return_value = 1
        other_event = make_event(self.community, event_date=date.today() + timedelta(days=21))
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, self._review_post_data(
            action='approve',
            event=other_event.pk,
            start_time='23:30',
            duration=25,
        ))

        self.assertEqual(response.status_code, 302)
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'approved')
        self.assertEqual(self.pending_application.event_id, other_event.pk)
        self.assertEqual(self.pending_application.start_time, time(23, 30))
        self.assertEqual(self.pending_application.duration, 25)

    @patch('event.notifications.send_mail')
    def test_reject_ignores_schedule_edits(self, mock_send_mail):
        """却下時は日時の編集値を反映しない"""
        mock_send_mail.return_value = 1
        other_event = make_event(self.community, event_date=date.today() + timedelta(days=21))
        original_event_id = self.pending_application.event_id
        original_start_time = self.pending_application.start_time
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, self._review_post_data(
            action='reject',
            rejection_reason='内容が集会の趣旨に合いません',
            event=other_event.pk,
            start_time='23:30',
            duration=25,
        ))

        self.assertEqual(response.status_code, 302)
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'rejected')
        self.assertEqual(self.pending_application.event_id, original_event_id)
        self.assertEqual(self.pending_application.start_time, original_start_time)

    def test_event_choice_label_shows_date_without_time(self):
        """開催日の選択肢は日付と曜日だけ（隣の開始時刻欄と紛らわしいので時刻は出さない）"""
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        field = self.client.get(url).context['form'].fields['event']
        label = field.label_from_instance(self.event)

        self.assertEqual(
            label,
            f"{self.event.date.year}年{self.event.date.month}月{self.event.date.day}日"
            f"({WEEKDAY_ABBR[weekday_code(self.event.date)]})",
        )
        self.assertNotIn(self.event.start_time.strftime('%H:%M'), label)

    def test_applicant_row_hidden_when_same_as_speaker(self):
        """発表者と申請者が同じ人なら申請者行を出さない"""
        self.pending_application.speaker = self.applicant.display_label
        self.pending_application.save(update_fields=['speaker'])
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.get(url)

        self.assertNotContains(response, APPLICANT_ROW_HEADER, html=True)

    def test_applicant_row_shown_for_proxy_application(self):
        """代理申請（発表者と申請者が別名）なら申請者行を出す"""
        self.pending_application.speaker = '登壇する人'
        self.pending_application.save(update_fields=['speaker'])
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.get(url)

        self.assertContains(response, APPLICANT_ROW_HEADER, html=True)
        self.assertContains(response, self.applicant.display_label)

    def test_applicant_row_hidden_when_applicant_is_missing(self):
        """申請者が紐づいていない発表では申請者行を出さない"""
        self.pending_application.applicant = None
        self.pending_application.save(update_fields=['applicant'])
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.get(url)

        self.assertNotContains(response, APPLICANT_ROW_HEADER, html=True)

    def test_event_choices_limited_to_own_open_future_events(self):
        """開催日の選択肢は自集会の受付中・未来イベントと現在割当中イベントに限る"""
        other_community = make_community(name='Other Community')
        other_community_event = make_event(other_community)
        past_event = make_event(self.community, event_date=date.today() - timedelta(days=7))
        closed_event = make_event(
            self.community,
            event_date=date.today() + timedelta(days=28),
            accepts_lt_application=False,
        )
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        choices = self.client.get(url).context['form'].fields['event'].queryset

        self.assertIn(self.event, choices)
        self.assertNotIn(other_community_event, choices)
        self.assertNotIn(past_event, choices)
        self.assertNotIn(closed_event, choices)

    def test_event_choices_exclude_yesterday_in_jst_early_morning(self):
        """JST 早朝でも前日の回は候補に入らない（UTC 基準だと前日が今日扱いで混入する）"""
        # JST 2026-08-20 01:30 = UTC 2026-08-19 16:30。now().date() だと 8/19 になる
        jst_early_morning = datetime(
            2026, 8, 20, 1, 30, tzinfo=ZoneInfo('Asia/Tokyo')
        )
        yesterday_event = make_event(self.community, event_date=date(2026, 8, 19))
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        # 実時刻だけを差し替え、日付の解釈（UTC か JST か）は実装に判定させる
        with patch(
            'django.utils.timezone.now',
            return_value=jst_early_morning.astimezone(ZoneInfo('UTC')),
        ):
            choices = self.client.get(url).context['form'].fields['event'].queryset

        self.assertNotIn(yesterday_event, choices)

    def test_currently_assigned_event_stays_selectable_when_closed(self):
        """受付停止済みの割当中イベントも選択肢に残る"""
        self.event.accepts_lt_application = False
        self.event.save(update_fields=['accepts_lt_application'])
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        choices = self.client.get(url).context['form'].fields['event'].queryset

        self.assertIn(self.event, choices)

    @patch('event.notifications.send_mail')
    def test_reschedule_is_shown_in_result_mail(self, mock_send_mail):
        """日時変更ありで承認するとメール本文に変更前後が載る"""
        mock_send_mail.return_value = 1
        other_event = make_event(self.community, event_date=date.today() + timedelta(days=21))
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        self.client.post(url, self._review_post_data(
            action='approve',
            event=other_event.pk,
        ))

        html_message = mock_send_mail.call_args.kwargs['html_message']
        self.assertIn('主催者による日時変更', html_message)
        self.assertIn(self.event.date.strftime('%Y-%m-%d'), html_message)
        self.assertIn(other_event.date.strftime('%Y-%m-%d'), html_message)

    @patch('event.notifications.send_mail')
    def test_result_mail_shows_presentation_start_time(self, mock_send_mail):
        """結果メールには集会ではなく発表個別の開始時刻を載せる"""
        mock_send_mail.return_value = 1
        self.pending_application.start_time = time(23, 15)
        self.pending_application.save(update_fields=['start_time'])
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        self.client.post(url, self._review_post_data(
            action='approve',
            start_time='23:15',
        ))

        html_message = mock_send_mail.call_args.kwargs['html_message']
        self.assertIn('23:15', html_message)

    @patch('event.notifications.send_mail')
    def test_approve_keeps_concurrent_applicant_edit(self, mock_send_mail):
        """レビュー画面を開いた後に申請者が直した内容を承認で巻き戻さない"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        EventDetail.objects.filter(pk=self.pending_application.pk).update(
            theme='申請者が直したテーマ'
        )
        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        self.client.post(url, self._review_post_data(action='approve'))

        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.theme, '申請者が直したテーマ')
        self.assertEqual(self.pending_application.status, 'approved')

    @patch('event.notifications.send_mail')
    def test_reject_keeps_concurrent_schedule_edit(self, mock_send_mail):
        """却下は日時を触らないので、別経路で変わった日時をそのまま残す"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        post_data = self._review_post_data(
            action='reject', rejection_reason='今回は見送ります'
        )
        EventDetail.objects.filter(pk=self.pending_application.pk).update(
            start_time=time(23, 45)
        )

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        self.client.post(url, post_data)

        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.start_time, time(23, 45))
        self.assertEqual(self.pending_application.status, 'rejected')

    @patch('event.notifications.send_mail')
    def test_no_reschedule_section_when_unchanged(self, mock_send_mail):
        """日時を変更せず承認した場合は変更明示セクションを出さない"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        self.client.post(url, self._review_post_data(action='approve'))

        html_message = mock_send_mail.call_args.kwargs['html_message']
        self.assertNotIn('主催者による日時変更', html_message)

    def test_owner_can_view_approved_application(self):
        """承認済み申請も主催者は閲覧でき、追加情報が表示される"""
        self.pending_application.status = 'approved'
        self.pending_application.additional_info = 'Discord ID: somnicat#1234\n配信時注意: BGM注意'
        self.pending_application.save()

        self.client.force_login(self.owner)
        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Test Theme')
        self.assertContains(response, 'Discord ID: somnicat#1234')
        self.assertContains(response, '承認済み')
        # 承認/却下フォームは表示されない
        self.assertNotContains(response, 'name="action"')

    def test_owner_can_view_rejected_application_with_reason(self):
        """却下済み申請も閲覧でき、却下理由が表示される"""
        self.pending_application.status = 'rejected'
        self.pending_application.rejection_reason = 'テーマが集会の趣旨に合いません'
        self.pending_application.save()

        self.client.force_login(self.owner)
        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'テーマが集会の趣旨に合いません')
        self.assertContains(response, '却下')
        self.assertNotContains(response, 'name="action"')

    def test_post_to_processed_application_is_blocked(self):
        """処理済み申請への POST はリダイレクトされ、状態は変わらない"""
        self.pending_application.status = 'approved'
        self.pending_application.save()

        self.client.force_login(self.owner)
        url = reverse('event:lt_application_review', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, {
            'action': 'reject',
            'rejection_reason': '気が変わった',
        })

        # review ページにリダイレクトされる（my_list ではなく自身に戻して閲覧継続）
        self.assertEqual(response.status_code, 302)
        self.pending_application.refresh_from_db()
        # 既に approved のまま、上書きされない
        self.assertEqual(self.pending_application.status, 'approved')


class LTApplicationListTest(TestCase):
    """LT申請一覧のテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.client = Client()

        # Discord連携済みの主催者
        self.owner = create_discord_linked_user(
            user_name='Owner',
            email='owner@example.com',
            password='ownerpass123'
        )

        # Discord連携済みの申請者
        self.applicant = create_discord_linked_user(
            user_name='Applicant',
            email='applicant@example.com',
            password='applicantpass123'
        )

        # 集会・イベント作成（accepts_lt_application は元コードと同様デフォルトのまま）
        self.community = make_community(owner=self.owner)
        self.event = make_event(self.community)

        # 各ステータスの申請を作成（時刻は元コード通り）
        self.pending_app = make_event_detail(
            self.event,
            applicant=self.applicant,
            theme='Pending Theme',
            speaker='Speaker 1',
            duration=15,
            status='pending',
            start_time=time(22, 0),
        )
        self.approved_app = make_event_detail(
            self.event,
            applicant=self.applicant,
            theme='Approved Theme',
            speaker='Speaker 2',
            duration=15,
            status='approved',
            start_time=time(22, 15),
        )
        self.rejected_app = make_event_detail(
            self.event,
            applicant=self.applicant,
            theme='Rejected Theme',
            speaker='Speaker 3',
            duration=15,
            status='rejected',
            rejection_reason='Test reason',
            start_time=time(22, 30),
        )

    def test_list_redirects_to_my_list(self):
        """申請一覧URLはマイリストにリダイレクトされる"""
        self.client.force_login(self.owner)
        url = reverse('community:lt_application_list', kwargs={'pk': self.community.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 302)
        self.assertIn('my_list', response.url)


class LTApplicationApproveRejectViewTest(TestCase):
    """LT申請の承認/却下ビュー（新API）のテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.client = Client()

        # Discord連携済みの主催者
        self.owner = create_discord_linked_user(
            user_name='Owner',
            email='owner@example.com',
            password='ownerpass123'
        )

        # Discord連携済みの申請者
        self.applicant = create_discord_linked_user(
            user_name='Applicant',
            email='applicant@example.com',
            password='applicantpass123'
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
            user=self.owner,
            role=CommunityMember.Role.OWNER
        )

        # イベント作成
        self.event = Event.objects.create(
            community=self.community,
            date=date.today() + timedelta(days=7),
            start_time=time(22, 0),
            duration=60,
            weekday='Mon',
            accepts_lt_application=True
        )

        # 申請（pending状態のEventDetail）
        self.pending_application = EventDetail.objects.create(
            event=self.event,
            detail_type='LT',
            theme='Test Theme',
            speaker='Test Speaker',
            duration=15,
            start_time=time(22, 0),
            status='pending',
            applicant=self.applicant
        )

    @patch('event.notifications.send_mail')
    def test_approve_via_new_endpoint(self, mock_send_mail):
        """新しいエンドポイントで申請を承認できる"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_approve', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url)

        # リダイレクト確認
        self.assertEqual(response.status_code, 302)

        # ステータス更新確認
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'approved')

    @patch('event.notifications.send_mail')
    def test_reject_via_new_endpoint(self, mock_send_mail):
        """新しいエンドポイントで申請を却下できる"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_reject', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, {
            'rejection_reason': 'Test rejection reason',
        })

        # リダイレクト確認
        self.assertEqual(response.status_code, 302)

        # ステータス更新確認
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'rejected')
        self.assertEqual(self.pending_application.rejection_reason, 'Test rejection reason')

    def test_reject_requires_reason(self):
        """却下時は理由が必要"""
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_reject', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, {
            'rejection_reason': '',  # 空
        })

        # リダイレクト（エラーメッセージ付き）
        self.assertEqual(response.status_code, 302)

        # ステータスは変更されていない
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'pending')

    def test_approve_requires_permission(self):
        """承認には管理者権限が必要"""
        self.client.force_login(self.applicant)

        url = reverse('event:lt_application_approve', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url)

        # リダイレクト（権限エラー）
        self.assertEqual(response.status_code, 302)

        # ステータスは変更されていない
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'pending')

    def test_reject_requires_permission(self):
        """却下には管理者権限が必要"""
        self.client.force_login(self.applicant)

        url = reverse('event:lt_application_reject', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, {
            'rejection_reason': 'Test reason',
        })

        # リダイレクト（権限エラー）
        self.assertEqual(response.status_code, 302)

        # ステータスは変更されていない
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'pending')

    def test_approve_already_processed(self):
        """既に処理済みの申請は承認できない"""
        self.pending_application.status = 'approved'
        self.pending_application.save()

        self.client.force_login(self.owner)

        url = reverse('event:lt_application_approve', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url)

        # リダイレクト
        self.assertEqual(response.status_code, 302)

    def test_reject_already_processed(self):
        """既に処理済みの申請は却下できない"""
        self.pending_application.status = 'approved'
        self.pending_application.save()

        self.client.force_login(self.owner)

        url = reverse('event:lt_application_reject', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, {
            'rejection_reason': 'Test reason',
        })

        # リダイレクト
        self.assertEqual(response.status_code, 302)

        # ステータスは変更されていない（approvedのまま）
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'approved')

    @patch('event.notifications.send_mail')
    def test_approve_ajax_response(self, mock_send_mail):
        """AJAX経由での承認時にJSONレスポンスが返る"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_approve', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'status': 'approved'})

        # ステータス更新も確認
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'approved')

    @patch('event.notifications.send_mail')
    def test_reject_ajax_response(self, mock_send_mail):
        """AJAX経由での却下時にJSONレスポンスが返る"""
        mock_send_mail.return_value = 1
        self.client.force_login(self.owner)

        url = reverse('event:lt_application_reject', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(
            url,
            {'rejection_reason': 'Test rejection reason'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'status': 'rejected'})

        # ステータス更新も確認
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'rejected')
        self.assertEqual(self.pending_application.rejection_reason, 'Test rejection reason')

    def test_approve_ajax_permission_error(self):
        """AJAX経由で権限エラー時にステータス403とJSONが返る"""
        self.client.force_login(self.applicant)

        url = reverse('event:lt_application_approve', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

        self.assertEqual(response.status_code, 403)
        response_data = response.json()
        self.assertEqual(response_data['success'], False)
        self.assertIn('error', response_data)

        # ステータスは変更されていない
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'pending')

    def test_reject_ajax_already_processed(self):
        """AJAX経由で既処理申請時にステータス400とJSONが返る"""
        self.pending_application.status = 'approved'
        self.pending_application.save()

        self.client.force_login(self.owner)

        url = reverse('event:lt_application_reject', kwargs={'pk': self.pending_application.pk})
        response = self.client.post(
            url,
            {'rejection_reason': 'Test reason'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest'
        )

        self.assertEqual(response.status_code, 400)
        response_data = response.json()
        self.assertEqual(response_data['success'], False)
        self.assertIn('error', response_data)

        # ステータスは変更されていない（approvedのまま）
        self.pending_application.refresh_from_db()
        self.assertEqual(self.pending_application.status, 'approved')


class CommunityDetailFilterTest(TestCase):
    """コミュニティ詳細ページでのEventDetailフィルタリングテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.client = Client()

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

        # 未来のイベント作成
        self.event = Event.objects.create(
            community=self.community,
            date=date.today() + timedelta(days=7),
            start_time=time(22, 0),
            duration=60,
            weekday='Mon'
        )

        # 承認済みのEventDetail
        self.approved_detail = EventDetail.objects.create(
            event=self.event,
            theme='Approved Theme',
            speaker='Approved Speaker',
            status='approved',
            duration=15,
            start_time=time(22, 0),
        )

        # 承認待ちのEventDetail
        self.pending_detail = EventDetail.objects.create(
            event=self.event,
            theme='Pending Theme',
            speaker='Pending Speaker',
            status='pending',
            applicant=self.user,
            duration=15,
            start_time=time(22, 15),
        )

    def test_community_detail_only_shows_approved_details(self):
        """コミュニティ詳細ページでは承認済みのEventDetailのみ表示"""
        url = reverse('community:detail', kwargs={'pk': self.community.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Approved Theme')
        self.assertNotContains(response, 'Pending Theme')


class EventModelTest(TestCase):
    """Eventモデルのテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.user = User.objects.create_user(
            user_name='TestUser',
            email='test@example.com',
            password='testpass123'
        )

        self.community = Community.objects.create(
            name='Test Community',
            start_time=time(22, 0),
            duration=60,
            weekdays=['Mon'],
            frequency='Every week',
            organizers='Test Organizer',
            status='approved'
        )

    def test_accepts_lt_application_default_true(self):
        """accepts_lt_applicationのデフォルト値はTrue"""
        event = Event.objects.create(
            community=self.community,
            date=date.today() + timedelta(days=7),
            start_time=time(22, 0),
            duration=60,
            weekday='Mon'
        )

        self.assertTrue(event.accepts_lt_application)


class EventDetailModelTest(TestCase):
    """EventDetailモデルのテスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.user = User.objects.create_user(
            user_name='TestUser',
            email='test@example.com',
            password='testpass123'
        )

        self.community = Community.objects.create(
            name='Test Community',
            start_time=time(22, 0),
            duration=60,
            weekdays=['Mon'],
            frequency='Every week',
            organizers='Test Organizer',
            status='approved'
        )

        self.event = Event.objects.create(
            community=self.community,
            date=date.today() + timedelta(days=7),
            start_time=time(22, 0),
            duration=60,
            weekday='Mon'
        )

    def test_status_default_approved(self):
        """statusのデフォルト値はapproved"""
        detail = EventDetail.objects.create(
            event=self.event,
            theme='Test Theme',
            speaker='Test Speaker',
            duration=15,
            start_time=time(22, 0),
        )

        self.assertEqual(detail.status, 'approved')

    def test_applicant_can_be_null(self):
        """applicantはnull可"""
        detail = EventDetail.objects.create(
            event=self.event,
            theme='Test Theme',
            speaker='Test Speaker',
            duration=15,
            start_time=time(22, 0),
        )

        self.assertIsNone(detail.applicant)

    def test_additional_info_default_empty(self):
        """additional_infoのデフォルト値は空文字"""
        detail = EventDetail.objects.create(
            event=self.event,
            theme='Test Theme',
            speaker='Test Speaker',
            duration=15,
            start_time=time(22, 0),
        )

        self.assertEqual(detail.additional_info, '')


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
        self.community_with_template = Community.objects.create(
            name='Community With Template',
            start_time=time(22, 0),
            duration=60,
            weekdays=['Mon'],
            frequency='Every week',
            organizers='Test Organizer',
            status='approved',
            lt_application_template='【発表概要】\n\n【対象者】\n',
        )
        CommunityMember.objects.create(
            community=self.community_with_template,
            user=self.user,
            role=CommunityMember.Role.OWNER
        )

        # テンプレートなし集会作成
        self.community_without_template = Community.objects.create(
            name='Community Without Template',
            start_time=time(22, 0),
            duration=60,
            weekdays=['Tue'],
            frequency='Every week',
            organizers='Test Organizer',
            status='approved',
            lt_application_template='',
        )
        CommunityMember.objects.create(
            community=self.community_without_template,
            user=self.user,
            role=CommunityMember.Role.OWNER
        )

        # 未来のイベント作成
        self.event_with_template = Event.objects.create(
            community=self.community_with_template,
            date=date.today() + timedelta(days=7),
            start_time=time(22, 0),
            duration=60,
            weekday='Mon',
            accepts_lt_application=True
        )

        self.event_without_template = Event.objects.create(
            community=self.community_without_template,
            date=date.today() + timedelta(days=8),
            start_time=time(22, 0),
            duration=60,
            weekday='Tue',
            accepts_lt_application=True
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


class LTApplicationReviewAdditionalInfoTest(TestCase):
    """LT申請レビュー画面での追加情報表示テスト"""

    def setUp(self):
        """テスト用データの準備"""
        self.client = Client()

        # Discord連携済みの主催者
        self.owner = create_discord_linked_user(
            user_name='Owner',
            email='owner@example.com',
            password='ownerpass123'
        )

        # Discord連携済みの申請者
        self.applicant = create_discord_linked_user(
            user_name='Applicant',
            email='applicant@example.com',
            password='applicantpass123'
        )

        # 集会作成
        self.community = Community.objects.create(
            name='Test Community',
            start_time=time(22, 0),
            duration=60,
            weekdays=['Mon'],
            frequency='Every week',
            organizers='Test Organizer',
            status='approved',
            lt_application_template='【発表概要】\n',
        )
        CommunityMember.objects.create(
            community=self.community,
            user=self.owner,
            role=CommunityMember.Role.OWNER
        )

        # イベント作成
        self.event = Event.objects.create(
            community=self.community,
            date=date.today() + timedelta(days=7),
            start_time=time(22, 0),
            duration=60,
            weekday='Mon',
            accepts_lt_application=True
        )

        # 追加情報付き申請
        self.application_with_info = EventDetail.objects.create(
            event=self.event,
            detail_type='LT',
            theme='Test Theme',
            speaker='Test Speaker',
            duration=15,
            start_time=time(22, 0),
            status='pending',
            applicant=self.applicant,
            additional_info='【発表概要】VRChatの技術について発表します。'
        )

        # 追加情報なし申請
        self.application_without_info = EventDetail.objects.create(
            event=self.event,
            detail_type='LT',
            theme='Test Theme 2',
            speaker='Test Speaker 2',
            duration=15,
            start_time=time(22, 15),
            status='pending',
            applicant=self.applicant,
            additional_info=''
        )

    def test_review_page_shows_additional_info(self):
        """レビューページで追加情報が表示される"""
        self.client.force_login(self.owner)
        url = reverse('event:lt_application_review', kwargs={'pk': self.application_with_info.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '追加情報')
        self.assertContains(response, 'VRChatの技術について発表します')

    def test_review_page_hides_additional_info_when_empty(self):
        """追加情報が空の場合はセクションが表示されない"""
        self.client.force_login(self.owner)
        url = reverse('event:lt_application_review', kwargs={'pk': self.application_without_info.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        # 「追加情報」というラベルが表示されないことを確認
        # ただし、テーブルヘッダーとして「追加情報」がないことを確認
        self.assertNotContains(response, 'VRChatの技術について')
