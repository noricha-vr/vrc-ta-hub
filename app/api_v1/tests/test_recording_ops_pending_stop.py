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
