"""LT申請レビュー画面および追加情報表示のテスト。"""

from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import Client, TestCase
from django.urls import reverse

from community.constants import WEEKDAY_ABBR, weekday_code
from event.models import EventDetail
from tests.factories import (
    make_community,
    make_event,
    make_event_detail,
)
from user_account.tests.utils import create_discord_linked_user

# 説明文中の「申請者」と混同しないよう、申請内容テーブルの見出しセルで判定する
APPLICANT_ROW_HEADER = '<dt class="col-sm-4">申請者</dt>'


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
        self.community = make_community(
            owner=self.owner,
            lt_application_template='【発表概要】\n',
        )

        # イベント作成
        self.event = make_event(self.community)

        # 追加情報付き申請
        self.application_with_info = make_event_detail(
            self.event,
            theme='Test Theme',
            speaker='Test Speaker',
            duration=15,
            start_time=time(22, 0),
            status='pending',
            applicant=self.applicant,
            additional_info='【発表概要】VRChatの技術について発表します。',
        )

        # 追加情報なし申請
        self.application_without_info = make_event_detail(
            self.event,
            theme='Test Theme 2',
            speaker='Test Speaker 2',
            duration=15,
            start_time=time(22, 15),
            status='pending',
            applicant=self.applicant,
            additional_info='',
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
