"""apply_edl 正常完了時の pending_stop_video_ids 境界テスト。"""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from event.models import EventDetail, RecordingEditOrder, RecordingReviewItem
from event.services.recording_ops.completion import complete_edit_order
from event.services.recording_ops.items import upsert_recording_item
from event.services.recording_ops.orders import create_edit_order
from event.services.recording_ops.worker import claim_next_edit_order
from tests.factories import make_community, make_event, make_event_detail, make_user
from user_account.models import APIKey


def _edl(start: float = 0.0, end: float = 60.0) -> dict:
    return {
        "schema_version": 1,
        "safe_bounds": {"min_sec": 0.0, "max_sec": 120.0},
        "trim": {"start_sec": start, "end_sec": end},
        "cuts": [],
        "boundary_candidates": {"start": [], "end": []},
    }


class ApplyEdlPendingStopBoundaryTest(TestCase):
    def setUp(self):
        self.superuser = make_user(
            user_name="psb_super", email="psb_super@example.com", is_staff=True, is_superuser=True
        )
        _, self.super_key = APIKey.create_with_raw_key(user=self.superuser, name="psb-super")
        self.community = make_community(name="置換テスト集会", status="approved", recording_allowed=True)
        self.event = make_event(self.community, event_date=date(2026, 12, 6))
        self.detail = make_event_detail(
            self.event,
            detail_type="LT",
            status="approved",
            speaker="登壇者",
            theme="テーマ",
            recording_policy=EventDetail.RecordingPolicy.PUBLIC,
        )

    def _client(self) -> APIClient:
        client = APIClient()
        client.credentials(HTTP_X_API_KEY=self.super_key)
        return client

    def _proxy_url(self, item: RecordingReviewItem) -> dict:
        fake_res = SimpleNamespace(
            review_item=item,
            proxy_url="https://example.r2.cloudflarestorage.com/proxy.mp4?sig=1",
            expires_in=1200,
            expires_at=timezone.now() + timedelta(seconds=1200),
        )
        with mock.patch("api_v1.recording_ops_views.create_presigned_proxy_download_url", return_value=fake_res):
            resp = self._client().get(reverse("recording-ops-proxy-url", kwargs={"detail_id": self.detail.pk}))
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.json()

    def _setup_unlisted_item(self, video_id: str = "oldUnl00001", pending: list[str] | None = None) -> RecordingReviewItem:
        item, _ = upsert_recording_item(
            self.detail.pk,
            proxy_r2_key=f"recording-proxy/{self.detail.pk}/0123456789abcdef0123456789abcdef.mp4",
            transcript_r2_key=f"recording-transcript/{self.detail.pk}/0123456789abcdef0123456789abcdef.json",
            proxy_duration_sec=120.0,
            proxy_expires_at=timezone.now() + timedelta(days=30),
            edl_json=_edl(),
            youtube_draft_video_id=video_id,
            youtube_draft_privacy=RecordingReviewItem.YouTubePrivacy.UNLISTED,
            review_status=RecordingReviewItem.ReviewStatus.UNLISTED_SCHEDULED,
        )
        if pending is not None:
            item.pending_stop_video_ids = list(pending)
            item.save(update_fields=["pending_stop_video_ids"])
        return item

    def test_apply_edl_success_clears_replaced_unlisted_draft_from_pending_stop(self):
        item = self._setup_unlisted_item("oldUnl00001", pending=["oldUnl00001"])
        order = create_edit_order(
            self.detail.pk,
            order_type=RecordingEditOrder.OrderType.APPLY_EDL,
            expected_revision=item.edl_revision,
            edl_json=_edl(start=5.0, end=55.0),
            requested_by=self.superuser,
        )
        claimed = claim_next_edit_order()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.pk, order.pk)
        self.assertEqual(claimed.target_video_id, "oldUnl00001")

        complete_edit_order(
            order.pk,
            target_revision=order.target_revision,
            status=RecordingEditOrder.Status.SUCCEEDED,
            result_video_id="newUnl00002",
            youtube_draft_privacy=RecordingReviewItem.YouTubePrivacy.UNLISTED,
            review_status=RecordingReviewItem.ReviewStatus.UNLISTED_SCHEDULED,
        )
        item.refresh_from_db()
        self.assertEqual(item.youtube_draft_video_id, "newUnl00002")
        self.assertEqual(item.pending_stop_video_ids, [])
        data = self._proxy_url(item)
        self.assertFalse(data["has_pending_stop_videos"])

    def test_apply_edl_success_preserves_video_when_draft_changed_during_execution(self):
        item = self._setup_unlisted_item("oldUnl00001")
        order = create_edit_order(
            self.detail.pk,
            order_type=RecordingEditOrder.OrderType.APPLY_EDL,
            expected_revision=item.edl_revision,
            edl_json=_edl(start=5.0, end=55.0),
            requested_by=self.superuser,
        )
        claimed = claim_next_edit_order()
        self.assertEqual(claimed.target_video_id, "oldUnl00001")

        # 実行中に別オーダーの遅延報告等で youtube_draft_video_id が別動画へ書き換わった想定
        item.youtube_draft_video_id = "lateUnl0999"
        item.save(update_fields=["youtube_draft_video_id"])

        complete_edit_order(
            order.pk,
            target_revision=order.target_revision,
            status=RecordingEditOrder.Status.SUCCEEDED,
            result_video_id="newUnl00002",
            youtube_draft_privacy=RecordingReviewItem.YouTubePrivacy.UNLISTED,
            review_status=RecordingReviewItem.ReviewStatus.UNLISTED_SCHEDULED,
        )
        item.refresh_from_db()
        self.assertEqual(item.youtube_draft_video_id, "newUnl00002")
        self.assertIn("lateUnl0999", item.pending_stop_video_ids)
        data = self._proxy_url(item)
        self.assertTrue(data["has_pending_stop_videos"])

    def test_apply_edl_success_after_consent_revoked_still_preserves_pending_stop(self):
        item = self._setup_unlisted_item("oldUnl00001")
        order = create_edit_order(
            self.detail.pk,
            order_type=RecordingEditOrder.OrderType.APPLY_EDL,
            expected_revision=item.edl_revision,
            edl_json=_edl(start=5.0, end=55.0),
            requested_by=self.superuser,
        )
        claimed = claim_next_edit_order()
        self.assertEqual(claimed.target_video_id, "oldUnl00001")

        self.detail.recording_policy = EventDetail.RecordingPolicy.FORBIDDEN
        self.detail.save(update_fields=["recording_policy"])

        complete_edit_order(
            order.pk,
            target_revision=order.target_revision,
            status=RecordingEditOrder.Status.SUCCEEDED,
            result_video_id="newUnl00002",
            youtube_draft_privacy=RecordingReviewItem.YouTubePrivacy.UNLISTED,
            review_status=RecordingReviewItem.ReviewStatus.UNLISTED_SCHEDULED,
        )
        item.refresh_from_db()
        self.assertIn("oldUnl00001", item.pending_stop_video_ids)
        self.assertIn("newUnl00002", item.pending_stop_video_ids)
        self.assertTrue(
            RecordingEditOrder.objects.filter(
                review_item=item,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
                status=RecordingEditOrder.Status.QUEUED,
            ).exists()
        )


class StalePendingStopAPITest(ApplyEdlPendingStopBoundaryTest):
    def _list(self, data=None, client=None):
        return (client or self._client()).post(reverse('recording-ops-pending-stops-list'), data or {}, format='json')

    def _ack(self, item, ids, client=None):
        return (client or self._client()).post(
            reverse('recording-ops-ack-stopped-videos', kwargs={'detail_id': self.detail.pk}),
            {'expected_revision': item.edl_revision, 'expected_draft_video_id': item.youtube_draft_video_id, 'video_ids': ids}, format='json')

    def test_list_ack_and_idempotency(self):
        item = self._setup_unlisted_item('newUnl00002', ['oldUnl00001'])
        result = self._list().json()
        self.assertEqual(result['items'], [{'event_detail_id': self.detail.pk, 'review_item_id': item.pk,
            'edl_revision': item.edl_revision, 'youtube_draft_video_id': 'newUnl00002', 'stale_video_ids': ['oldUnl00001']}])
        self.assertFalse(result['has_more'])
        response = self._ack(item, ['oldUnl00001'])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.json()['cleared_video_ids'], ['oldUnl00001'])
        self.assertFalse(response.json()['has_pending_stop_videos'])
        self.assertEqual(self._ack(item, ['oldUnl00001']).json()['cleared_video_ids'], [])

    def test_reference_protection_and_validation(self):
        item = self._setup_unlisted_item('newUnl00002', ['oldUnl00001', 'other000001'])
        other = make_event_detail(self.event, status='approved', recording_policy=EventDetail.RecordingPolicy.PUBLIC)
        for url in ('https://youtu.be/other000001', 'https://youtube.com/shorts/other000001', 'https://youtube.com/embed/other000001'):
            EventDetail.objects.filter(pk=other.pk).update(youtube_url=url)
            self.assertEqual(self._list().json()['items'][0]['stale_video_ids'], ['oldUnl00001'])
            self.assertEqual(self._ack(item, ['oldUnl00001', 'other000001']).status_code, 400)
            item.refresh_from_db()
            self.assertEqual(item.pending_stop_video_ids, ['oldUnl00001', 'other000001'])
        EventDetail.objects.filter(pk=other.pk).update(youtube_url='https://youtube.com/watch?v=unrelat0001&x=other000001')
        self.assertEqual(self._list().json()['items'][0]['stale_video_ids'], ['oldUnl00001', 'other000001'])
        for ids in ([], ['bad'], ['oldUnl00001'] * 51, ['oldUnl00001', 'newUnl00002']):
            self.assertEqual(self._ack(item, ids).status_code, 400)

    def test_state_rechecked_after_listing(self):
        item = self._setup_unlisted_item('newUnl00002', ['oldUnl00001'])
        self.assertEqual(len(self._list().json()['items']), 1)
        RecordingReviewItem.objects.filter(pk=item.pk).update(youtube_draft_video_id='another0001')
        self.assertEqual(self._ack(item, ['oldUnl00001']).status_code, 409)
        RecordingReviewItem.objects.filter(pk=item.pk).update(youtube_draft_video_id=item.youtube_draft_video_id)
        EventDetail.objects.filter(pk=self.detail.pk).update(recording_policy=EventDetail.RecordingPolicy.FORBIDDEN)
        self.assertEqual(self._ack(item, ['oldUnl00001']).status_code, 403)
        item.refresh_from_db()
        self.assertEqual(item.pending_stop_video_ids, ['oldUnl00001'])

    def test_orders_excluded_and_conflict(self):
        item = self._setup_unlisted_item('newUnl00002', ['oldUnl00001'])
        for order_type in RecordingEditOrder.OrderType.values:
            order = RecordingEditOrder.objects.create(review_item=item, event_detail=self.detail, order_type=order_type,
                base_revision=item.edl_revision, target_revision=item.edl_revision + 1, status=RecordingEditOrder.Status.QUEUED)
            self.assertEqual(self._list().json()['items'], [])
            self.assertEqual(self._ack(item, ['oldUnl00001']).status_code, 409)
            order.delete()
        item.refresh_from_db()
        self.assertEqual(item.pending_stop_video_ids, ['oldUnl00001'])

    def test_authentication(self):
        item = self._setup_unlisted_item('newUnl00002', ['oldUnl00001'])
        read, key = APIKey.create_with_raw_key(user=self.superuser, name='read')
        read.scope = APIKey.SCOPE_READ
        read.save(update_fields=['scope'])
        staff = make_user(user_name='pendingstaff', email='pendingstaff@example.com', is_staff=True)
        _, staff_key = APIKey.create_with_raw_key(user=staff, name='staff')
        clients = [APIClient(), APIClient(), APIClient(), APIClient()]
        clients[0].credentials(HTTP_X_API_KEY=key)
        clients[1].credentials(HTTP_X_API_KEY=staff_key)
        clients[2].force_login(self.superuser)
        for client in clients:
            self.assertIn(self._list(client=client).status_code, (401, 403))
            self.assertIn(self._ack(item, ['oldUnl00001'], client=client).status_code, (401, 403))
        self.assertEqual(self._list().status_code, 200)

    def test_proxy_transcript_metadata(self):
        import hashlib
        item = self._setup_unlisted_item()
        EventDetail.objects.filter(pk=self.detail.pk).update(cached_transcript='字幕', cached_transcript_video_id='oldUnl00001')
        data = self._proxy_url(item)
        self.assertEqual(data['cached_transcript_video_id'], 'oldUnl00001')
        self.assertEqual(data['cached_transcript_sha256'], hashlib.sha256('字幕'.encode()).hexdigest())

    def test_cursor_crosses_excluded_batch_and_active_order_on_other_item(self):
        for index in range(51):
            detail = make_event_detail(self.event, status='approved', recording_policy=EventDetail.RecordingPolicy.PUBLIC)
            RecordingReviewItem.objects.create(event_detail=detail, review_status=RecordingReviewItem.ReviewStatus.NEEDS_REVIEW,
                youtube_draft_video_id='newUnl00002', pending_stop_video_ids=['newUnl00002'])
        item = self._setup_unlisted_item('newUnl00002', ['oldUnl00001'])
        first = self._list({'limit': 1}).json()
        self.assertEqual(first['items'][0]['review_item_id'], item.pk)
        self.assertFalse(first['has_more'])
        later_detail = make_event_detail(self.event, status='approved', recording_policy=EventDetail.RecordingPolicy.PUBLIC)
        later = RecordingReviewItem.objects.create(event_detail=later_detail, review_status=RecordingReviewItem.ReviewStatus.NEEDS_REVIEW,
            youtube_draft_video_id='different01', pending_stop_video_ids=['other000001'])
        first = self._list({'limit': 1}).json()
        self.assertTrue(first['has_more'])
        second = self._list({'after_review_item_id': first['next_after_review_item_id']}).json()
        self.assertEqual(second['items'][0]['review_item_id'], later.pk)
        RecordingEditOrder.objects.create(review_item=later, event_detail=later_detail, order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
            base_revision=1, target_revision=2, status=RecordingEditOrder.Status.QUEUED)
        self.assertEqual(self._list().json()['items'][0]['review_item_id'], item.pk)

    def test_other_community_reference_after_list_and_physical_deletion(self):
        item = self._setup_unlisted_item('newUnl00002', ['oldUnl00001'])
        self.assertEqual(len(self._list().json()['items']), 1)
        community = make_community(name='別集会', status='approved', recording_allowed=True)
        event = make_event(community, event_date=date(2026, 12, 6))
        other = make_event_detail(event, status='approved', recording_policy=EventDetail.RecordingPolicy.PUBLIC)
        EventDetail.objects.filter(pk=other.pk).update(youtube_url='https://youtu.be/oldUnl00001')
        self.assertEqual(self._ack(item, ['oldUnl00001']).status_code, 400)
        item.refresh_from_db()
        self.assertEqual(item.pending_stop_video_ids, ['oldUnl00001'])
        detail_id = self.detail.pk
        self.detail.hard_delete()
        self.detail.pk = detail_id
        self.assertEqual(self._ack(item, ['oldUnl00001']).status_code, 404)

    def test_scan_limit_returns_resume_cursor(self):
        details = [make_event_detail(self.event, status='approved', recording_policy=EventDetail.RecordingPolicy.PUBLIC) for _ in range(501)]
        RecordingReviewItem.objects.bulk_create([
            RecordingReviewItem(event_detail=detail, review_status=RecordingReviewItem.ReviewStatus.NEEDS_REVIEW,
                youtube_draft_video_id='newUnl00002', pending_stop_video_ids=['newUnl00002']) for detail in details
        ])
        first = self._list().json()
        self.assertEqual(first['items'], [])
        self.assertTrue(first['has_more'])
        self.assertIsNotNone(first['next_after_review_item_id'])
        second = self._list({'after_review_item_id': first['next_after_review_item_id']}).json()
        self.assertEqual(second['items'], [])
        self.assertFalse(second['has_more'])

    def test_current_url_and_other_draft_references_are_protected(self):
        item = self._setup_unlisted_item('newUnl00002', ['oldUnl00001', 'other000001'])
        EventDetail.objects.filter(pk=self.detail.pk).update(youtube_url='https://youtu.be/oldUnl00001')
        other = make_event_detail(self.event, status='approved', recording_policy=EventDetail.RecordingPolicy.PUBLIC)
        RecordingReviewItem.objects.create(event_detail=other, youtube_draft_video_id='other000001')
        self.assertEqual(self._list().json()['items'], [])
        for vid in ('oldUnl00001', 'other000001'):
            self.assertEqual(self._ack(item, [vid]).status_code, 400)
        item.refresh_from_db()
        self.assertEqual(item.pending_stop_video_ids, ['oldUnl00001', 'other000001'])
        for ids in ([12345678901], ['oldUnl00001\n']):
            self.assertEqual(self._ack(item, ids).status_code, 400)
