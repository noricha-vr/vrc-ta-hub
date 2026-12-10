from datetime import time, timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from community.models import CommunityMember
from event.forms.event_detail import EventDetailForm
from event.models import EventDetail
from tests.factories import make_community, make_event, make_event_detail, make_user
from utils.vrchat_time import get_vrchat_today
from vket.auto_confirm import auto_confirm_schedules
from vket.models import VketCollaboration, VketParticipation, VketPresentation
from vket.services import (
    confirm_participation_schedule,
    delete_requested_presentation,
    sync_participation_publication,
)


class VketPr1StopOverwriteTests(TestCase):
    """PR 1 (#1000): 先祖返り・逆方向上書き・過去日上書き・乖離診断の回帰テスト。"""

    def setUp(self):
        self.today = get_vrchat_today()
        self.future_date = self.today + timedelta(days=3)
        self.past_date = self.today - timedelta(days=2)
        self.owner = make_user(user_name='owner', email='owner@example.com')
        self.community = make_community(name='データサイエンティスト集会', start_time=time(21, 0), duration=90)
        CommunityMember.objects.create(community=self.community, user=self.owner, role=CommunityMember.Role.OWNER)
        self.collaboration = VketCollaboration.objects.create(
            slug='vket-2026-winter-pr1',
            name='Vket 2026 Winter',
            phase=VketCollaboration.Phase.ANNOUNCEMENT,
            period_start=self.today - timedelta(days=5),
            period_end=self.today + timedelta(days=10),
            registration_deadline=self.today - timedelta(days=3),
            lt_deadline=self.today + timedelta(days=5),
        )
        self.event = make_event(
            community=self.community,
            event_date=self.future_date,
            start_time=time(21, 0),
            duration=90,
        )
        self.participation = VketParticipation.objects.create(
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
            applied_by=self.owner,
            applied_at=timezone.now() - timedelta(days=7),
            schedule_confirmed_at=timezone.now() - timedelta(days=5),
            published_event=self.event,
        )
        self.detail = make_event_detail(
            self.event,
            detail_type='LT',
            status='approved',
            start_time=time(22, 0),
            duration=30,
            speaker='ぶんちん',
            theme='調整中',
            applicant=self.owner,
        )
        self.presentation = VketPresentation.objects.create(
            participation=self.participation,
            order=0,
            speaker='ぶんちん',
            theme='調整中',
            requested_start_time=time(22, 0),
            confirmed_start_time=time(22, 0),
            duration=30,
            status=VketPresentation.Status.CONFIRMED,
            published_event_detail=self.detail,
        )

    def test_vket_origin_detail_edit_mirrors_to_presentation_and_survives_all_sync_paths(self):
        """Vket 起票の発表を通常編集した後、auto_confirm・運営確定・公開同期のいずれでも戻らない。"""
        self.detail.theme = 'VRChat行動ログ分析ツール紹介'
        self.detail.speaker = 'ぶんちん(更新)'
        self.detail.save(update_fields=['theme', 'speaker', 'updated_at'])

        self.presentation.refresh_from_db()
        self.assertEqual(self.presentation.theme, 'VRChat行動ログ分析ツール紹介')
        self.assertEqual(self.presentation.speaker, 'ぶんちん(更新)')

        auto_confirm_schedules()
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, 'VRChat行動ログ分析ツール紹介')
        self.assertEqual(self.detail.speaker, 'ぶんちん(更新)')

        confirm_participation_schedule(self.participation)
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, 'VRChat行動ログ分析ツール紹介')

        sync_participation_publication(self.participation)
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, 'VRChat行動ログ分析ツール紹介')

    def test_unrelated_form_save_does_not_clobber_unapplied_vket_edits(self):
        """スライドURL等の無関係列だけ更新しても、Vket 側の未反映編集（テーマ・希望時刻）を消さない。"""
        VketPresentation.objects.filter(pk=self.presentation.pk).update(
            theme='Vket申込み側で直した演題',
            requested_start_time=time(21, 30),
        )
        request = mock.Mock(user=self.owner)
        form = EventDetailForm(
            data={
                'detail_type': 'LT',
                'start_time': '22:00',
                'duration': 30,
                'speaker': 'ぶんちん',
                'theme': '調整中',
                'slide_url': 'https://example.com/slides',
                'youtube_url': '',
                'h1': '',
                'contents': '',
                'meta_description': '',
                'additional_info': '',
                'recording_policy': self.detail.recording_policy,
            },
            instance=self.detail,
            request=request,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        self.presentation.refresh_from_db()
        self.assertEqual(self.presentation.theme, 'Vket申込み側で直した演題')
        self.assertEqual(self.presentation.requested_start_time, time(21, 30))

    def test_preexisting_newer_detail_drift_preserved_across_all_three_sync_paths(self):
        """配備前から EventDetail.updated_at > VketPresentation.updated_at の既存乖離が 3 経路すべてで保護される。"""
        old_ts = timezone.now() - timedelta(hours=5)
        new_ts = timezone.now() - timedelta(hours=1)
        VketPresentation.objects.filter(pk=self.presentation.pk).update(
            theme='調整中',
            speaker='旧発表者',
            updated_at=old_ts,
        )
        EventDetail.all_objects.filter(pk=self.detail.pk).update(
            theme='本番で先に直された正式タイトル',
            speaker='新発表者',
            updated_at=new_ts,
        )

        # 1. auto_confirm_schedules
        with self.assertLogs('vket.auto_confirm', level='WARNING') as logs:
            result = auto_confirm_schedules()
        self.assertEqual(result['confirmed'], 0)
        self.assertTrue(any('vket_auto_confirm_overwrite_skipped' in line for line in logs.output))
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, '本番で先に直された正式タイトル')
        self.assertEqual(self.detail.speaker, '新発表者')

        # 2. confirm_participation_schedule（運営確定: 希望時刻だけ異なる場合でも updated_at を巻き上げない）
        VketPresentation.objects.filter(pk=self.presentation.pk).update(requested_start_time=time(21, 0))
        self.participation.refresh_from_db()
        with self.assertLogs('vket.services', level='WARNING') as logs:
            confirm_participation_schedule(self.participation)
        self.assertTrue(any('vket_publication_text_overwrite_preserved' in line for line in logs.output))
        self.detail.refresh_from_db()
        self.presentation.refresh_from_db()
        self.assertEqual(self.detail.theme, '本番で先に直された正式タイトル')
        self.assertEqual(self.detail.speaker, '新発表者')
        self.assertEqual(self.presentation.updated_at, old_ts)

        # 3. 日時をリセットせず連続で sync_participation_publication / auto_confirm_schedules を呼んでも保護が維持される
        with self.assertLogs('vket.services', level='WARNING') as logs:
            sync_participation_publication(self.participation)
        self.assertTrue(any('vket_publication_text_overwrite_preserved' in line for line in logs.output))
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, '本番で先に直された正式タイトル')

        # さらに運営が別時刻へ確定しても本文保護と時刻反映が両立し、次回同期でも戻らない
        with self.assertLogs('vket.services', level='WARNING') as logs:
            confirm_participation_schedule(self.participation, presentation_times={self.presentation.pk: time(21, 30)})
        self.assertTrue(any('vket_publication_text_overwrite_preserved' in line for line in logs.output))
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, '本番で先に直された正式タイトル')
        self.assertEqual(self.detail.speaker, '新発表者')
        self.assertEqual(self.detail.start_time, time(21, 30))

        auto_confirm_schedules()
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, '本番で先に直された正式タイトル')
        self.assertEqual(self.detail.speaker, '新発表者')

    def test_apply_view_updates_linked_detail_immediately_even_for_past_event_and_keeps_custom_duration(self):
        """申込み画面でのテーマ・発表者変更は過去回でも即 EventDetail に反映され、個別持ち時間は保持される。"""
        past_event = make_event(community=self.community, event_date=self.past_date, start_time=time(21, 0), duration=90)
        self.participation.requested_date = self.past_date
        self.participation.confirmed_date = self.past_date
        self.participation.published_event = past_event
        self.participation.lt_slot_minutes = 30
        self.participation.save()
        self.detail.event = past_event
        self.detail.duration = 45
        self.detail._vket_publication_sync = True
        self.detail.save(update_fields=['event', 'duration', 'updated_at'])
        self.detail._vket_publication_sync = False
        VketPresentation.objects.filter(pk=self.presentation.pk).update(duration=45)

        self.client.force_login(self.owner)
        with mock.patch('vket.activity._send_activity'):
            response = self.client.post(
                reverse('vket:apply', kwargs={'pk': self.collaboration.pk}),
                {
                    'requested_date': self.past_date.isoformat(),
                    'requested_start_time': '21:00',
                    'requested_duration': '90',
                    'lt_slot_minutes': '30',
                    'organizer_note': '',
                    'lt-TOTAL_FORMS': '1',
                    'lt-INITIAL_FORMS': '1',
                    'lt-MIN_NUM_FORMS': '0',
                    'lt-MAX_NUM_FORMS': '20',
                    'lt-0-presentation_id': str(self.presentation.pk),
                    'lt-0-speaker': 'ぶんちん(確定)',
                    'lt-0-theme': '過去回でも即反映されるタイトル',
                    'lt-0-lt_start_time': '22:00',
                },
            )
        self.assertEqual(response.status_code, 302)
        self.detail.refresh_from_db()
        self.presentation.refresh_from_db()
        self.assertEqual(self.detail.theme, '過去回でも即反映されるタイトル')
        self.assertEqual(self.detail.speaker, 'ぶんちん(確定)')
        self.assertEqual(self.presentation.duration, 45)

    def test_auto_confirm_past_guard_and_pending_deletions(self):
        """全日付が過去なら自動確定スキップ（ただし削除待ちは適用）。希望日のみ未来ならスキップしない。published_event=None でも安全。"""
        # 1. 全日付が過去＋削除待ちあり
        past_event = make_event(community=self.community, event_date=self.past_date, start_time=time(21, 0), duration=90)
        self.participation.requested_date = self.past_date
        self.participation.confirmed_date = self.past_date
        self.participation.published_event = past_event
        self.participation.save()
        self.detail.event = past_event
        self.detail._vket_publication_sync = True
        self.detail.save(update_fields=['event', 'updated_at'])
        self.detail._vket_publication_sync = False

        removed_detail = make_event_detail(
            past_event, detail_type='LT', status='approved',
            start_time=time(21, 30), duration=30, speaker='取り下げ者', theme='削除待ち',
        )
        removed_pres = VketPresentation.objects.create(
            participation=self.participation, order=1, speaker='取り下げ者', theme='削除待ち',
            requested_start_time=time(21, 30), confirmed_start_time=time(21, 30),
            duration=30, status=VketPresentation.Status.CONFIRMED, published_event_detail=removed_detail,
        )
        delete_requested_presentation(removed_pres)
        # 過去回のプレゼンに差分を作っても過去回なので上書きしない
        VketPresentation.objects.filter(pk=self.presentation.pk).update(theme='古い値', updated_at=timezone.now() + timedelta(minutes=1))

        # 2. published_event=None で過去日の別参加（AttributeError にならない）
        other_comm = make_community(name='未公開過去集会')
        VketParticipation.objects.create(
            collaboration=self.collaboration,
            community=other_comm,
            lifecycle=VketParticipation.Lifecycle.ACTIVE,
            progress=VketParticipation.Progress.APPLIED,
            requested_date=self.past_date,
            requested_start_time=time(20, 0),
            requested_duration=60,
            published_event=None,
        )

        result = auto_confirm_schedules()
        self.assertEqual(result['confirmed'], 0)
        self.assertFalse(EventDetail.objects.filter(pk=removed_detail.pk).exists())
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, '調整中')

        # 3. 公開日は過去だが希望日が未来に振替された場合はスキップしない
        self.participation.requested_date = self.future_date
        self.participation.save(update_fields=['requested_date', 'updated_at'])
        result2 = auto_confirm_schedules()
        self.assertEqual(result2['confirmed'], 1)
        self.participation.refresh_from_db()
        self.assertEqual(self.participation.confirmed_date, self.future_date)

    def test_vket_origin_moved_to_another_event_is_not_pulled_back(self):
        """Vket 起票発表を別 Event へ移動したとき、次の自動確定で元 Event へ往復しない。"""
        other_event = make_event(community=self.community, event_date=self.future_date + timedelta(days=2), start_time=time(21, 0), duration=90)
        self.detail.event = other_event
        self.detail.save(update_fields=['event', 'updated_at'])

        self.presentation.refresh_from_db()
        self.assertEqual(self.presentation.status, VketPresentation.Status.SUBMITTED)

        confirm_participation_schedule(self.participation, use_requested=True)
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.event_id, other_event.pk)

    def test_event_update_view_time_shift_with_vket_origin_detail(self):
        """EventUpdateView（lock_application_event 経由）の時刻シフトでもロック順・ミラーが正常動作する。"""
        superuser = make_user(user_name='admin', email='admin@example.com', is_superuser=True, is_staff=True)
        CommunityMember.objects.create(community=self.community, user=superuser, role=CommunityMember.Role.OWNER)
        self.client.force_login(superuser)
        response = self.client.post(
            reverse('event:update', kwargs={'pk': self.event.pk}),
            {'start_time': '20:30', 'duration': 90},
        )
        self.assertEqual(response.status_code, 302)
        self.detail.refresh_from_db()
        self.presentation.refresh_from_db()
        self.assertEqual(self.detail.start_time, time(21, 30))
        self.assertEqual(self.presentation.confirmed_start_time, time(21, 30))

    def test_diagnose_vket_presentation_drift_command(self):
        """diagnose_vket_presentation_drift が読み取り専用で差分と更新日時順序を出力する。"""
        old_ts = timezone.now() - timedelta(hours=3)
        new_ts = timezone.now() - timedelta(hours=1)
        VketPresentation.objects.filter(pk=self.presentation.pk).update(theme='調整中', updated_at=old_ts)
        EventDetail.all_objects.filter(pk=self.detail.pk).update(theme='新タイトル', updated_at=new_ts)

        out = StringIO()
        call_command('diagnose_vket_presentation_drift', collaboration_slug=self.collaboration.slug, stdout=out)
        output = out.getvalue()
        self.assertIn(f'presentation_id={self.presentation.pk}', output)
        self.assertIn(f'event_detail_id={self.detail.pk}', output)
        self.assertIn('fields=theme', output)
        self.assertIn('newer=detail_newer', output)
        self.assertIn('total_linked=1 drift_count=1 detail_newer_count=1 presentation_newer_count=0', output)

    def test_apply_save_without_text_change_preserves_existing_drift_protection(self):
        """本文未変更の再保存・時刻変更・時刻自動補完で updated_at を巻き上げず既存乖離の保護を維持する。"""
        old_ts = timezone.now() - timedelta(hours=5)
        new_ts = timezone.now() - timedelta(hours=1)
        VketPresentation.objects.filter(pk=self.presentation.pk).update(
            theme='調整中',
            speaker='ぶんちん',
            updated_at=old_ts,
        )
        EventDetail.all_objects.filter(pk=self.detail.pk).update(
            theme='公開側で更新済みの正式タイトル',
            speaker='ぶんちん(公開)',
            updated_at=new_ts,
        )

        self.client.force_login(self.owner)
        with mock.patch('vket.activity._send_activity'):
            # 1. 何も変えずそのまま再保存
            res1 = self.client.post(
                reverse('vket:apply', kwargs={'pk': self.collaboration.pk}),
                {
                    'requested_date': self.future_date.isoformat(),
                    'requested_start_time': '21:00',
                    'requested_duration': '90',
                    'lt_slot_minutes': '30',
                    'organizer_note': 'メモのみ更新',
                    'lt-TOTAL_FORMS': '1',
                    'lt-INITIAL_FORMS': '1',
                    'lt-MIN_NUM_FORMS': '0',
                    'lt-MAX_NUM_FORMS': '20',
                    'lt-0-presentation_id': str(self.presentation.pk),
                    'lt-0-speaker': 'ぶんちん',
                    'lt-0-theme': '調整中',
                    'lt-0-lt_start_time': '22:00',
                },
            )
            self.assertEqual(res1.status_code, 302)
            self.presentation.refresh_from_db()
            self.assertEqual(self.presentation.updated_at, old_ts)

            # 2. 本文は変えず希望時刻だけ変更して保存
            res2 = self.client.post(
                reverse('vket:apply', kwargs={'pk': self.collaboration.pk}),
                {
                    'requested_date': self.future_date.isoformat(),
                    'requested_start_time': '21:00',
                    'requested_duration': '90',
                    'lt_slot_minutes': '30',
                    'organizer_note': 'メモのみ更新',
                    'lt-TOTAL_FORMS': '1',
                    'lt-INITIAL_FORMS': '1',
                    'lt-MIN_NUM_FORMS': '0',
                    'lt-MAX_NUM_FORMS': '20',
                    'lt-0-presentation_id': str(self.presentation.pk),
                    'lt-0-speaker': 'ぶんちん',
                    'lt-0-theme': '調整中',
                    'lt-0-lt_start_time': '21:30',
                },
            )
            self.assertEqual(res2.status_code, 302)
            self.presentation.refresh_from_db()
            self.assertEqual(self.presentation.requested_start_time, time(21, 30))
            self.assertEqual(self.presentation.updated_at, old_ts)

            # 3. 希望時刻を空で保存し _fill_missing_lt_start_times が自動補完しても updated_at 不変
            res3 = self.client.post(
                reverse('vket:apply', kwargs={'pk': self.collaboration.pk}),
                {
                    'requested_date': self.future_date.isoformat(),
                    'requested_start_time': '21:00',
                    'requested_duration': '90',
                    'lt_slot_minutes': '30',
                    'organizer_note': 'メモのみ更新',
                    'lt-TOTAL_FORMS': '1',
                    'lt-INITIAL_FORMS': '1',
                    'lt-MIN_NUM_FORMS': '0',
                    'lt-MAX_NUM_FORMS': '20',
                    'lt-0-presentation_id': str(self.presentation.pk),
                    'lt-0-speaker': 'ぶんちん',
                    'lt-0-theme': '調整中',
                    'lt-0-lt_start_time': '',
                },
            )
            self.assertEqual(res3.status_code, 302)
            self.presentation.refresh_from_db()
            self.assertEqual(self.presentation.requested_start_time, time(21, 0))
            self.assertEqual(self.presentation.updated_at, old_ts)

        # 自動確定を回しても公開側の本文は上書きされない
        auto_confirm_schedules()
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, '公開側で更新済みの正式タイトル')
        self.assertEqual(self.detail.speaker, 'ぶんちん(公開)')

    def test_apply_view_cannot_overwrite_moved_or_other_community_detail(self):
        """別Event・別集会へ移動した公開詳細を元の申込み画面から書き換えられない。"""
        # 1. 同一集会の別Eventへ移動（SUBMITTED 化）
        other_event = make_event(
            community=self.community,
            event_date=self.future_date + timedelta(days=2),
            start_time=time(21, 0),
            duration=90,
        )
        self.detail.event = other_event
        self.detail.save(update_fields=['event', 'updated_at'])

        self.client.force_login(self.owner)
        with mock.patch('vket.activity._send_activity'), self.assertLogs('vket.services', level='WARNING') as logs:
            res = self.client.post(
                reverse('vket:apply', kwargs={'pk': self.collaboration.pk}),
                {
                    'requested_date': self.future_date.isoformat(),
                    'requested_start_time': '21:00',
                    'requested_duration': '90',
                    'lt_slot_minutes': '30',
                    'organizer_note': '',
                    'lt-TOTAL_FORMS': '1',
                    'lt-INITIAL_FORMS': '1',
                    'lt-MIN_NUM_FORMS': '0',
                    'lt-MAX_NUM_FORMS': '20',
                    'lt-0-presentation_id': str(self.presentation.pk),
                    'lt-0-speaker': '改ざん発表者',
                    'lt-0-theme': '改ざんタイトル',
                    'lt-0-lt_start_time': '22:00',
                },
            )
        self.assertEqual(res.status_code, 302)
        self.assertTrue(any('vket_linked_detail_text_sync_skipped' in line for line in logs.output))
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, '調整中')
        self.assertEqual(self.detail.speaker, 'ぶんちん')

        # 2. 別集会の Event へ移動した詳細も、元の参加の申込み画面からは書き換えられない
        other_community = make_community(name='別集会')
        foreign_event = make_event(
            community=other_community,
            event_date=self.future_date + timedelta(days=3),
            start_time=time(21, 0),
            duration=90,
        )
        EventDetail.all_objects.filter(pk=self.detail.pk).update(event=foreign_event)
        VketPresentation.objects.filter(pk=self.presentation.pk).update(
            status=VketPresentation.Status.CONFIRMED,
            theme='調整中',
        )
        with mock.patch('vket.activity._send_activity'), self.assertLogs('vket.services', level='WARNING') as logs2:
            res2 = self.client.post(
                reverse('vket:apply', kwargs={'pk': self.collaboration.pk}),
                {
                    'requested_date': self.future_date.isoformat(),
                    'requested_start_time': '21:00',
                    'requested_duration': '90',
                    'lt_slot_minutes': '30',
                    'organizer_note': '',
                    'lt-TOTAL_FORMS': '1',
                    'lt-INITIAL_FORMS': '1',
                    'lt-MIN_NUM_FORMS': '0',
                    'lt-MAX_NUM_FORMS': '20',
                    'lt-0-presentation_id': str(self.presentation.pk),
                    'lt-0-speaker': '別集会への改ざん者',
                    'lt-0-theme': '別集会への改ざんタイトル',
                    'lt-0-lt_start_time': '22:00',
                },
            )
        self.assertEqual(res2.status_code, 302)
        self.assertTrue(any('vket_linked_detail_text_sync_skipped' in line for line in logs2.output))
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.event_id, foreign_event.pk)
        self.assertEqual(self.detail.theme, '調整中')

    def test_mirror_preserves_unresolved_text_drift_on_partial_or_non_text_edit(self):
        """既存本文乖離がある状態で duration や片方の本文列だけ更新しても、未解消の本文乖離保護が外れない。"""
        old_ts = timezone.now() - timedelta(hours=5)
        new_ts = timezone.now() - timedelta(hours=1)
        VketPresentation.objects.filter(pk=self.presentation.pk).update(
            theme='調整中', speaker='旧発表者', updated_at=old_ts,
        )
        EventDetail.all_objects.filter(pk=self.detail.pk).update(
            theme='公開側で更新済みの正式タイトル', speaker='新発表者', updated_at=new_ts,
        )
        self.detail.refresh_from_db()
        self.detail.duration = 45
        self.detail.save(update_fields=['duration', 'updated_at'])
        self.presentation.refresh_from_db()
        self.assertEqual(self.presentation.duration, 45)
        self.assertEqual(self.presentation.updated_at, old_ts)

        self.detail.speaker = '新発表者(更新)'
        self.detail.save(update_fields=['speaker', 'updated_at'])
        self.presentation.refresh_from_db()
        self.assertEqual(self.presentation.speaker, '新発表者(更新)')
        self.assertEqual(self.presentation.theme, '調整中')
        self.assertEqual(self.presentation.updated_at, old_ts)

        auto_confirm_schedules()
        confirm_participation_schedule(self.participation)
        sync_participation_publication(self.participation)
        self.detail.refresh_from_db()
        self.assertEqual(self.detail.theme, '公開側で更新済みの正式タイトル')
        self.assertEqual(self.detail.speaker, '新発表者(更新)')
        self.assertEqual(self.detail.duration, 45)

    def test_lock_application_event_excludes_moved_source_participation_from_import_candidates(self):
        """別参加の開催回へ発表を移動しても、移動元の参加が取り込み候補へ混ざらない。"""
        from vket.application_link import link_approved_application, lock_application_event

        other_collab = VketCollaboration.objects.create(
            slug='vket-2026-winter-other',
            name='Vket Other',
            phase=VketCollaboration.Phase.ANNOUNCEMENT,
            period_start=self.today - timedelta(days=5),
            period_end=self.today + timedelta(days=10),
            registration_deadline=self.today - timedelta(days=3),
            lt_deadline=self.today + timedelta(days=5),
        )
        other_event = make_event(
            community=self.community,
            event_date=self.future_date + timedelta(days=2),
            start_time=time(21, 0),
            duration=90,
        )
        other_part = VketParticipation.objects.create(
            collaboration=other_collab,
            community=self.community,
            lifecycle=VketParticipation.Lifecycle.ACTIVE,
            progress=VketParticipation.Progress.REHEARSAL,
            requested_date=other_event.date,
            requested_start_time=time(21, 0),
            requested_duration=90,
            confirmed_date=other_event.date,
            confirmed_start_time=time(21, 0),
            confirmed_duration=90,
            applied_by=self.owner,
            applied_at=timezone.now() - timedelta(days=5),
            schedule_confirmed_at=timezone.now() - timedelta(days=4),
            published_event=other_event,
        )
        self.detail.event = other_event
        self.detail.save(update_fields=['event', 'updated_at'])

        candidates = lock_application_event(other_event)
        self.assertEqual([p.pk for p in candidates], [other_part.pk])

        new_detail = make_event_detail(
            other_event, detail_type='LT', status='approved',
            start_time=time(21, 30), duration=30, speaker='新規登壇者', theme='別回への新規発表',
        )
        imported = link_approved_application(new_detail, notify=False)
        self.assertIsNotNone(imported)
        self.assertEqual(imported.participation_id, other_part.pk)
