from datetime import time, timedelta
from unittest import mock

from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from community.models import CommunityMember
from event.models import EventDetail
from tests.factories import make_community, make_event, make_event_detail, make_user
from utils.vrchat_time import get_vrchat_today
from vket.auto_confirm import auto_confirm_schedules
from vket.models import VketCollaboration, VketParticipation, VketPresentation
from vket.services import confirm_participation_schedule, sync_participation_publication


class VketPr1MultiAngleSimulationTests(TestCase):
    """実運用を想定した多角的な HTTP / View / API / 複数ロール交差編集シミュレーション。"""

    def setUp(self):
        self.today = get_vrchat_today()
        self.future_date = self.today + timedelta(days=2)
        self.owner = make_user(user_name='owner_sim', email='owner_sim@example.com')
        self.speaker_user = make_user(user_name='speaker_sim', email='speaker_sim@example.com')
        self.admin = make_user(
            user_name='admin_sim',
            email='admin_sim@example.com',
            is_superuser=True,
            is_staff=True,
        )
        self.community = make_community(
            name='データサイエンティスト集会(Sim)',
            start_time=time(21, 0),
            duration=90,
            weekdays=[self.future_date.strftime('%a')],
            accepts_lt_application=True,
        )
        CommunityMember.objects.create(
            community=self.community,
            user=self.owner,
            role=CommunityMember.Role.OWNER,
        )
        self.collaboration = VketCollaboration.objects.create(
            slug='vket-2026-winter-sim',
            name='Vket 2026 Winter Sim',
            phase=VketCollaboration.Phase.ANNOUNCEMENT,
            period_start=self.today - timedelta(days=3),
            period_end=self.today + timedelta(days=10),
            registration_deadline=self.today + timedelta(days=5),
            lt_deadline=self.today + timedelta(days=5),
            settings_json={'top_banner': {'start': (timezone.now() - timedelta(days=1)).isoformat()}},
        )

    def _run_cron_auto_confirm(self):
        return self.client.get(
            reverse('vket:auto_confirm_run'),
            HTTP_REQUEST_TOKEN=settings.REQUEST_TOKEN,
        )

    def test_full_lifecycle_apply_normal_edit_cron_admin_reapply_and_api_safety(self):
        """
        文鎮さん事故の完全ライフサイクル再現:
        1. Vket申込み画面で「調整中」登録 → cron で公開・is_vket_collab=True
        2. 主催者が通常編集画面 (/event/detail/<pk>/update/) で正式タイトル＋スライドURL更新
        3. トップページ・API・Vket参加状況・Vket申込みフォーム初期値の全箇所に即反映
        4. cron 自動確定 3 回連打＋運営確定＋再公開でも先祖返りゼロ
        5. 今度は Vket申込み画面からタイトル微修正 → 全箇所に即反映＆cron 後も維持
        6. 公開 API の is_vket_collab が終始 True（録画安全境界の維持）
        """
        make_event(
            community=self.community,
            event_date=self.future_date,
            start_time=time(21, 0),
            duration=90,
        )
        self.collaboration.phase = VketCollaboration.Phase.ENTRY_OPEN
        self.collaboration.save(update_fields=['phase'])
        self.client.force_login(self.owner)
        with mock.patch('vket.activity._send_activity'), self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                reverse('vket:apply', kwargs={'pk': self.collaboration.pk}),
                {
                    'requested_date': self.future_date.isoformat(),
                    'requested_start_time': '21:00',
                    'requested_duration': '90',
                    'lt_slot_minutes': '30',
                    'organizer_note': '初回申込み',
                    'lt-TOTAL_FORMS': '1',
                    'lt-INITIAL_FORMS': '0',
                    'lt-MIN_NUM_FORMS': '0',
                    'lt-MAX_NUM_FORMS': '20',
                    'lt-0-speaker': 'ぶんちん',
                    'lt-0-theme': '調整中',
                    'lt-0-lt_start_time': '22:00',
                },
            )
        self.assertEqual(
            res.status_code,
            302,
            msg=(
                getattr(res.context.get('form') if res.context else None, 'errors', ''),
                getattr(res.context.get('formset') if res.context else None, 'errors', ''),
            ),
        )
        self.collaboration.phase = VketCollaboration.Phase.ANNOUNCEMENT
        self.collaboration.save(update_fields=['phase'])
        participation = VketParticipation.objects.get(
            collaboration=self.collaboration, community=self.community,
        )
        presentation = participation.presentations.get()

        # 1. cron 経由で初回公開
        cron_res = self._run_cron_auto_confirm()
        self.assertEqual(cron_res.status_code, 200)
        presentation.refresh_from_db()
        detail = presentation.published_event_detail
        self.assertIsNotNone(detail)
        self.assertEqual(detail.theme, '調整中')

        # 公開 API に is_vket_collab=True で出ることを確認
        api_detail = self.client.get('/api/v1/event_detail/').json()
        items = api_detail['results'] if isinstance(api_detail, dict) else api_detail
        matched = [item for item in items if item['id'] == detail.pk]
        self.assertEqual(len(matched), 1)
        self.assertTrue(matched[0]['event']['is_vket_collab'])
        self.assertEqual(matched[0]['theme'], '調整中')

        # 2. 主催者が通常編集画面から正式タイトル＋スライド URL を更新（直前にトップページキャッシュも温める）
        self.assertIn('調整中', self.client.get(reverse('ta_hub:index')).content.decode('utf-8'))
        formal_title = 'VRChat行動ログ分析ツールYAIBA-BIの紹介と今後の計画（案）'
        with self.captureOnCommitCallbacks(execute=True):
            edit_res = self.client.post(
                reverse('event:detail_update', kwargs={'pk': detail.pk}),
                {
                    'detail_type': 'LT',
                    'start_time': '22:00',
                    'duration': '30',
                    'speaker': 'ぶんちん',
                    'theme': formal_title,
                    'slide_url': 'https://example.com/yaiba-bi',
                    'youtube_url': '',
                    'h1': '',
                    'contents': '',
                    'meta_description': '',
                    'additional_info': '',
                    'recording_policy': detail.recording_policy,
                },
            )
        self.assertEqual(edit_res.status_code, 302)

        # 3. 公開画面・詳細ページ・API・Vket状況・Vket申込みフォーム初期値の全箇所に即反映
        detail.refresh_from_db()
        presentation.refresh_from_db()
        self.assertEqual(detail.theme, formal_title)
        self.assertEqual(presentation.theme, formal_title)

        index_html = self.client.get(reverse('ta_hub:index')).content.decode('utf-8')
        self.assertIn(formal_title, index_html)
        detail_html = self.client.get(reverse('event:detail', kwargs={'pk': detail.pk})).content.decode('utf-8')
        self.assertIn(formal_title, detail_html)
        status_html = self.client.get(reverse('vket:status', kwargs={'pk': self.collaboration.pk})).content.decode('utf-8')
        self.assertIn(formal_title, status_html)
        apply_html = self.client.get(reverse('vket:apply', kwargs={'pk': self.collaboration.pk})).content.decode('utf-8')
        self.assertIn(formal_title, apply_html)

        # 4. cron 3 回連打＋運営確定＋再公開でも戻らない
        for _ in range(3):
            self.assertEqual(self._run_cron_auto_confirm().status_code, 200)
        participation.refresh_from_db()
        confirm_participation_schedule(participation)
        sync_participation_publication(participation)

        detail.refresh_from_db()
        self.assertEqual(detail.theme, formal_title)
        api_after_raw = self.client.get('/api/v1/event_detail/').json()
        api_after_items = api_after_raw['results'] if isinstance(api_after_raw, dict) else api_after_raw
        api_after_cron = [item for item in api_after_items if item['id'] == detail.pk][0]
        self.assertEqual(api_after_cron['theme'], formal_title)
        self.assertTrue(api_after_cron['event']['is_vket_collab'])

        # 5. Vket 申込み画面からタイトル微修正 → 全箇所に即反映＆cron 後も維持
        final_title = 'VRChat行動ログ分析ツールYAIBA-BIの紹介と今後の計画'
        with mock.patch('vket.activity._send_activity'), self.captureOnCommitCallbacks(execute=True):
            res_reapply = self.client.post(
                reverse('vket:apply', kwargs={'pk': self.collaboration.pk}),
                {
                    'requested_date': self.future_date.isoformat(),
                    'requested_start_time': '21:00',
                    'requested_duration': '90',
                    'lt_slot_minutes': '30',
                    'organizer_note': '確定版',
                    'lt-TOTAL_FORMS': '1',
                    'lt-INITIAL_FORMS': '1',
                    'lt-MIN_NUM_FORMS': '0',
                    'lt-MAX_NUM_FORMS': '20',
                    'lt-0-presentation_id': str(presentation.pk),
                    'lt-0-speaker': 'ぶんちん',
                    'lt-0-theme': final_title,
                    'lt-0-lt_start_time': '22:00',
                },
            )
        self.assertEqual(res_reapply.status_code, 302)
        self.assertEqual(self._run_cron_auto_confirm().status_code, 200)

        detail.refresh_from_db()
        self.assertEqual(detail.theme, final_title)
        index_html_2 = self.client.get(reverse('ta_hub:index')).content.decode('utf-8')
        self.assertIn(final_title, index_html_2)
        api_final_raw = self.client.get('/api/v1/event_detail/').json()
        api_final_items = api_final_raw['results'] if isinstance(api_final_raw, dict) else api_final_raw
        api_final = [item for item in api_final_items if item['id'] == detail.pk][0]
        self.assertEqual(api_final['theme'], final_title)
        self.assertTrue(api_final['event']['is_vket_collab'])

    def test_applicant_non_member_edit_mirrors_and_survives_auto_confirm(self):
        """登壇者本人（非メンバー applicant）が通常編集画面から更新しても Vket へミラーされ自動確定で戻らない。"""
        event = make_event(community=self.community, event_date=self.future_date, start_time=time(21, 0), duration=90)
        participation = VketParticipation.objects.create(
            collaboration=self.collaboration, community=self.community,
            lifecycle=VketParticipation.Lifecycle.ACTIVE, progress=VketParticipation.Progress.REHEARSAL,
            requested_date=self.future_date, requested_start_time=time(21, 0), requested_duration=90,
            confirmed_date=self.future_date, confirmed_start_time=time(21, 0), confirmed_duration=90,
            applied_by=self.owner, applied_at=timezone.now() - timedelta(days=3),
            schedule_confirmed_at=timezone.now() - timedelta(days=2), published_event=event,
        )
        detail = make_event_detail(
            event,
            detail_type='LT',
            status='approved',
            start_time=time(21, 30),
            duration=30,
            speaker='ゲスト登壇者',
            theme='仮タイトル',
            applicant=self.speaker_user,
        )
        presentation = VketPresentation.objects.create(
            participation=participation,
            order=0,
            speaker='ゲスト登壇者',
            theme='仮タイトル',
            requested_start_time=time(21, 30),
            confirmed_start_time=time(21, 30),
            duration=30,
            status=VketPresentation.Status.CONFIRMED,
            published_event_detail=detail,
        )

        # 非メンバーの登壇者本人がログインして編集
        self.client.force_login(self.speaker_user)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                reverse('event:detail_update', kwargs={'pk': detail.pk}),
                {
                    'detail_type': 'LT',
                    'start_time': '21:30',
                    'duration': '30',
                    'speaker': 'ゲスト登壇者(確定)',
                    'theme': '本人が確定したLTタイトル',
                    'recording_policy': detail.recording_policy,
                    'article_consent': detail.article_consent or 'allow',
                    'slide_url': 'https://example.com/guest-slide',
                    'youtube_url': '',
                    'h1': '',
                    'contents': '',
                },
            )
        self.assertEqual(
            res.status_code,
            302,
            msg=getattr(res.context.get('form') if res.context else None, 'errors', ''),
        )
        presentation.refresh_from_db()
        self.assertEqual(presentation.theme, '本人が確定したLTタイトル')
        self.assertEqual(presentation.speaker, 'ゲスト登壇者(確定)')

        # 翌日の自動確定でも戻らない
        auto_confirm_schedules()
        detail.refresh_from_db()
        self.assertEqual(detail.theme, '本人が確定したLTタイトル')
        self.assertEqual(detail.speaker, 'ゲスト登壇者(確定)')

    def test_multiple_presentations_mixed_edit_delete_add_and_duration_preservation(self):
        """
        複数 LT 混在シミュレーション:
        - LT1: 個別持ち時間 45 分の既存発表（タイトル変更 → 即反映＆45分維持）
        - LT2: 既存発表（申込み画面から削除 → 次の自動確定で論理削除反映）
        - LT3: 新規追加（lt_slot_minutes=30 で作成 → 次の自動確定で公開）
        - LT4: 通常側で論理削除済みの発表（申込み再保存や自動確定で復活しない）
        """
        event = make_event(
            community=self.community,
            event_date=self.future_date,
            start_time=time(21, 0),
            duration=120,
        )
        participation = VketParticipation.objects.create(
            collaboration=self.collaboration,
            community=self.community,
            lifecycle=VketParticipation.Lifecycle.ACTIVE,
            progress=VketParticipation.Progress.REHEARSAL,
            requested_date=self.future_date,
            requested_start_time=time(21, 0),
            requested_duration=120,
            confirmed_date=self.future_date,
            confirmed_start_time=time(21, 0),
            confirmed_duration=120,
            lt_slot_minutes=30,
            applied_by=self.owner,
            applied_at=timezone.now() - timedelta(days=3),
            schedule_confirmed_at=timezone.now() - timedelta(days=2),
            published_event=event,
        )
        d1 = make_event_detail(
            event, detail_type='LT', status='approved',
            start_time=time(21, 0), duration=45, speaker='登壇者1', theme='演題1(旧)',
        )
        p1 = VketPresentation.objects.create(
            participation=participation, order=0, speaker='登壇者1', theme='演題1(旧)',
            requested_start_time=time(21, 0), confirmed_start_time=time(21, 0),
            duration=45, status=VketPresentation.Status.CONFIRMED, published_event_detail=d1,
        )
        d2 = make_event_detail(
            event, detail_type='LT', status='approved',
            start_time=time(21, 45), duration=30, speaker='登壇者2', theme='削除される演題',
        )
        p2 = VketPresentation.objects.create(
            participation=participation, order=1, speaker='登壇者2', theme='削除される演題',
            requested_start_time=time(21, 45), confirmed_start_time=time(21, 45),
            duration=30, status=VketPresentation.Status.CONFIRMED, published_event_detail=d2,
        )
        d4 = make_event_detail(
            event, detail_type='LT', status='approved',
            start_time=time(22, 15), duration=30, speaker='登壇者4', theme='論理削除済み演題',
        )
        VketPresentation.objects.create(
            participation=participation, order=2, speaker='登壇者4', theme='論理削除済み演題',
            requested_start_time=time(22, 15), confirmed_start_time=time(22, 15),
            duration=30, status=VketPresentation.Status.CONFIRMED, published_event_detail=d4,
        )
        d4.delete()  # 通常側で論理削除

        self.client.force_login(self.owner)
        with mock.patch('vket.activity._send_activity'):
            res = self.client.post(
                reverse('vket:apply', kwargs={'pk': self.collaboration.pk}),
                {
                    'requested_date': self.future_date.isoformat(),
                    'requested_start_time': '21:00',
                    'requested_duration': '120',
                    'lt_slot_minutes': '30',
                    'organizer_note': '混在操作テスト',
                    'lt-TOTAL_FORMS': '3',
                    'lt-INITIAL_FORMS': '2',
                    'lt-MIN_NUM_FORMS': '0',
                    'lt-MAX_NUM_FORMS': '20',
                    'lt-0-presentation_id': str(p1.pk),
                    'lt-0-speaker': '登壇者1',
                    'lt-0-theme': '演題1(確定)',
                    'lt-0-lt_start_time': '21:00',
                    'lt-1-presentation_id': str(p2.pk),
                    'lt-1-speaker': '登壇者2',
                    'lt-1-theme': '削除される演題',
                    'lt-1-lt_start_time': '21:45',
                    'lt-1-DELETE': 'on',
                    'lt-2-speaker': '登壇者3(新規)',
                    'lt-2-theme': '新規追加演題',
                    'lt-2-lt_start_time': '22:00',
                },
            )
        self.assertEqual(res.status_code, 302)

        # 即時反映チェック
        d1.refresh_from_db()
        p1.refresh_from_db()
        self.assertEqual(d1.theme, '演題1(確定)')
        self.assertEqual(d1.duration, 45)
        self.assertEqual(p1.duration, 45)

        # 自動確定実行
        auto_confirm_schedules()

        d1.refresh_from_db()
        self.assertEqual(d1.theme, '演題1(確定)')
        self.assertEqual(d1.duration, 45)
        self.assertFalse(EventDetail.objects.filter(pk=d2.pk).exists())
        self.assertFalse(EventDetail.objects.filter(pk=d4.pk).exists())
        p3 = participation.presentations.get(speaker='登壇者3(新規)')
        self.assertIsNotNone(p3.published_event_detail_id)
        self.assertEqual(p3.published_event_detail.theme, '新規追加演題')
        self.assertEqual(p3.published_event_detail.duration, 30)

    def test_normal_lt_application_approved_during_vket_then_edited_from_both_sides(self):
        """
        Vket コラボ開催回に通常 LT 申請→承認で追加された発表を、
        通常編集→自動確定→Vket申込み再保存→運営再公開しても両画面・APIが一切矛盾しない。
        """
        event = make_event(
            community=self.community,
            event_date=self.future_date,
            start_time=time(21, 0),
            duration=90,
        )
        participation = VketParticipation.objects.create(
            collaboration=self.collaboration,
            community=self.community,
            lifecycle=VketParticipation.Lifecycle.ACTIVE,
            progress=VketParticipation.Progress.REHEARSAL,
            requested_date=self.future_date,
            requested_start_time=time(21, 0),
            requested_duration=90,
            confirmed_date=self.future_date,
            confirmed_start_time=time(21, 0),
            confirmed_duration=90,
            lt_slot_minutes=30,
            applied_by=self.owner,
            applied_at=timezone.now() - timedelta(days=3),
            schedule_confirmed_at=timezone.now() - timedelta(days=2),
            published_event=event,
        )
        # 通常 LT 申請（pending）→ 主催者が承認
        applied_detail = make_event_detail(
            event,
            detail_type='LT',
            status='pending',
            start_time=time(21, 30),
            duration=20,
            speaker='通常申請者',
            theme='通常申請の仮演題',
            applicant=self.speaker_user,
        )
        self.client.force_login(self.owner)
        with mock.patch('vket.activity._send_activity'), self.captureOnCommitCallbacks(execute=True):
            approve_res = self.client.post(
                reverse('event:lt_application_approve', kwargs={'pk': applied_detail.pk}),
            )
        self.assertEqual(approve_res.status_code, 302)
        applied_detail.refresh_from_db()
        self.assertEqual(applied_detail.status, 'approved')
        linked_pres = VketPresentation.objects.get(published_event_detail=applied_detail)
        self.assertEqual(linked_pres.theme, '通常申請の仮演題')

        # 登壇者本人が通常編集でタイトル更新
        self.client.force_login(self.speaker_user)
        with self.captureOnCommitCallbacks(execute=True):
            edit_res = self.client.post(
                reverse('event:detail_update', kwargs={'pk': applied_detail.pk}),
                {
                    'detail_type': 'LT',
                    'start_time': '21:30',
                    'duration': '20',
                    'speaker': '通常申請者(確定)',
                    'theme': '通常申請の確定演題',
                    'recording_policy': applied_detail.recording_policy,
                    'article_consent': applied_detail.article_consent or 'allow',
                    'slide_url': '',
                    'youtube_url': '',
                    'h1': '',
                    'contents': '',
                },
            )
        self.assertEqual(
            edit_res.status_code,
            302,
            msg=getattr(edit_res.context.get('form') if edit_res.context else None, 'errors', ''),
        )
        linked_pres.refresh_from_db()
        self.assertEqual(linked_pres.theme, '通常申請の確定演題')

        # 自動確定 → 運営再公開 → 申込み画面再保存の順で叩いても全て一致し持ち時間20分も維持
        auto_confirm_schedules()
        sync_participation_publication(participation)
        self.client.force_login(self.owner)
        with mock.patch('vket.activity._send_activity'):
            reapply_res = self.client.post(
                reverse('vket:apply', kwargs={'pk': self.collaboration.pk}),
                {
                    'requested_date': self.future_date.isoformat(),
                    'requested_start_time': '21:00',
                    'requested_duration': '90',
                    'lt_slot_minutes': '30',
                    'organizer_note': '確認済み',
                    'lt-TOTAL_FORMS': '1',
                    'lt-INITIAL_FORMS': '1',
                    'lt-MIN_NUM_FORMS': '0',
                    'lt-MAX_NUM_FORMS': '20',
                    'lt-0-presentation_id': str(linked_pres.pk),
                    'lt-0-speaker': '通常申請者(確定)',
                    'lt-0-theme': '通常申請の確定演題(Vket追記)',
                    'lt-0-lt_start_time': '21:30',
                },
            )
        self.assertEqual(reapply_res.status_code, 302)
        auto_confirm_schedules()
        applied_detail.refresh_from_db()
        linked_pres.refresh_from_db()
        self.assertEqual(applied_detail.theme, '通常申請の確定演題(Vket追記)')
        self.assertEqual(linked_pres.theme, '通常申請の確定演題(Vket追記)')
        self.assertEqual(applied_detail.duration, 20)
        self.assertEqual(linked_pres.duration, 20)
