"""動画公開停止の保留・物理削除・遅延報告・差し替え再開の結合テスト。"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from community.constants import RecordingPolicy
from event.models import RecordingEditOrder, RecordingReviewItem
from event.services.recurrence_override import delete_event_with_tombstones
from tests.factories import make_event, make_event_detail

from api_v1.tests._recording_ops_api_base import RecordingOpsAPITestBase


class RecordingOpsAPIStopRecoveryTest(RecordingOpsAPITestBase):
    def test_pending_stop_prevents_private_fixed_and_allows_manual_stop_publish(self):
        staff_client = self._api_client(self.staff_write_key)
        super_client = self._api_client(self.super_write_key)

        # 1) unlisted 動画 A の状態で同意撤回＋進行中の別動画 B が private で完了しても、
        # private_fixed にならず動画 A 向けの compensating stop_publish が積まれてから解決される
        detail_a = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_a = self._register_item(
            detail_a,
            youtube_draft_video_id="videoA99999",
            youtube_draft_privacy="unlisted",
        )
        ord_b = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_a.pk}),
            {"expected_revision": 1},
            format="json",
        )
        self.assertEqual(ord_b.status_code, status.HTTP_201_CREATED)
        claim_b = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(claim_b.data["order"]["id"], ord_b.data["id"])

        detail_a.recording_policy = RecordingPolicy.FORBIDDEN
        detail_a.save(update_fields=["recording_policy"])

        complete_b = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": ord_b.data["id"]}),
            {
                "target_revision": ord_b.data["target_revision"],
                "status": "succeeded",
                "result_video_id": "videoB88888",
                "youtube_draft_privacy": "private",
            },
            format="json",
        )
        self.assertEqual(complete_b.status_code, status.HTTP_200_OK)
        item_a.refresh_from_db()
        self.assertNotEqual(item_a.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertIn("videoA99999", item_a.pending_stop_video_ids)
        self.assertEqual(item_a.youtube_draft_video_id, "videoA99999")
        self.assertEqual(item_a.youtube_draft_privacy, "")

        claim_stop_a = super_client.post(self.order_claim_url, {}, format="json")
        self.assertIsNotNone(claim_stop_a.data["order"])
        self.assertEqual(
            claim_stop_a.data["order"]["order_type"],
            RecordingEditOrder.OrderType.STOP_PUBLISH,
        )
        self.assertEqual(claim_stop_a.data["order"]["target_video_id"], "videoA99999")
        complete_stop_a = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": claim_stop_a.data["order"]["id"]}),
            {
                "target_revision": claim_stop_a.data["order"]["target_revision"],
                "status": "succeeded",
                "result_video_id": "videoA99999",
            },
            format="json",
        )
        self.assertEqual(complete_stop_a.status_code, status.HTTP_200_OK)
        item_a.refresh_from_db()
        self.assertEqual(item_a.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(item_a.pending_stop_video_ids, [])

        # 2) PUT で youtube_draft_video_id を空に戻した場合も pending_stop_video_ids に残るため、
        # 同意撤回後・論理削除後の手動 stop_publish が 403/404 ではなく 201 で作成できる
        detail_m = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_m = self._register_item(
            detail_m,
            youtube_draft_video_id="manualA1234",
            youtube_draft_privacy="unlisted",
        )
        put_clear = super_client.put(
            reverse("recording-ops-item-upsert", kwargs={"detail_id": detail_m.pk}),
            {
                "expected_revision": item_m.edl_revision,
                "review_status": "needs_review",
                "youtube_draft_video_id": "",
                "youtube_draft_privacy": "",
            },
            format="json",
        )
        self.assertEqual(put_clear.status_code, status.HTTP_200_OK)
        item_m.refresh_from_db()
        self.assertEqual(item_m.pending_stop_video_ids, ["manualA1234"])

        detail_m.recording_policy = RecordingPolicy.FORBIDDEN
        detail_m.save(update_fields=["recording_policy"])
        claim_auto = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(claim_auto.data["order"]["target_video_id"], "manualA1234")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": claim_auto.data["order"]["id"]}),
            {
                "target_revision": claim_auto.data["order"]["target_revision"],
                "status": "failed",
                "error_message": "temporary error",
            },
            format="json",
        )
        item_m.refresh_from_db()
        retry_after_revoke = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_m.pk}),
            {
                "order_type": RecordingEditOrder.OrderType.STOP_PUBLISH,
                "expected_revision": item_m.edl_revision,
            },
            format="json",
        )
        self.assertEqual(retry_after_revoke.status_code, status.HTTP_201_CREATED)
        self.assertEqual(retry_after_revoke.data["target_video_id"], "manualA1234")

        claim_fail2 = super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": claim_fail2.data["order"]["id"]}),
            {
                "target_revision": claim_fail2.data["order"]["target_revision"],
                "status": "failed",
                "error_message": "second error",
            },
            format="json",
        )
        detail_m.deleted_at = timezone.now()
        detail_m.save(update_fields=["deleted_at"])
        claim_del_auto = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(claim_del_auto.data["order"]["target_video_id"], "manualA1234")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": claim_del_auto.data["order"]["id"]}),
            {
                "target_revision": claim_del_auto.data["order"]["target_revision"],
                "status": "failed",
                "error_message": "third error",
            },
            format="json",
        )
        item_m.refresh_from_db()
        retry_after_delete = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_m.pk}),
            {
                "order_type": RecordingEditOrder.OrderType.STOP_PUBLISH,
                "expected_revision": item_m.edl_revision,
            },
            format="json",
        )
        self.assertEqual(retry_after_delete.status_code, status.HTTP_201_CREATED)
        self.assertEqual(retry_after_delete.data["target_video_id"], "manualA1234")
        claim_m_end = super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": claim_m_end.data["order"]["id"]}),
            {
                "target_revision": claim_m_end.data["order"]["target_revision"],
                "status": "succeeded",
                "result_video_id": "manualA1234",
            },
            format="json",
        )

        # 3) 同意有効のまま unlisted 動画 A を保持しつつ別動画 B が private で完了した場合も、
        # 自動的に動画 A 向けの補償 stop_publish が積まれ、完了後に private_fixed へ収束する
        detail_v = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_v = self._register_item(
            detail_v,
            youtube_draft_video_id="validA12345",
            youtube_draft_privacy="unlisted",
        )
        ord_v = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_v.pk}),
            {"expected_revision": 1},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        done_v = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": ord_v.data["id"]}),
            {
                "target_revision": ord_v.data["target_revision"],
                "status": "succeeded",
                "result_video_id": "validB54321",
                "youtube_draft_privacy": "private",
            },
            format="json",
        )
        self.assertEqual(done_v.status_code, status.HTTP_200_OK)
        item_v.refresh_from_db()
        self.assertNotEqual(item_v.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(item_v.pending_stop_video_ids, ["validA12345"])

        claim_valid_stop = super_client.post(self.order_claim_url, {}, format="json")
        self.assertIsNotNone(claim_valid_stop.data["order"])
        self.assertEqual(
            claim_valid_stop.data["order"]["order_type"],
            RecordingEditOrder.OrderType.STOP_PUBLISH,
        )
        self.assertEqual(claim_valid_stop.data["order"]["target_video_id"], "validA12345")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": claim_valid_stop.data["order"]["id"]}),
            {
                "target_revision": claim_valid_stop.data["order"]["target_revision"],
                "status": "succeeded",
                "result_video_id": "validA12345",
            },
            format="json",
        )
        item_v.refresh_from_db()
        self.assertEqual(item_v.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(item_v.pending_stop_video_ids, [])

        # 4) needs_review + youtube_draft_privacy="private" の旧仮動画から新動画（private）へ
        # apply_edl succeeded した場合は、旧動画 ID へ巻き戻らず不要 stop_publish も起票しない
        detail_priv_draft = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_priv_draft = self._register_item(
            detail_priv_draft,
            youtube_draft_video_id="zoXMaW0pT6E",
            youtube_draft_privacy="private",
        )
        self.assertEqual(item_priv_draft.review_status, RecordingReviewItem.ReviewStatus.NEEDS_REVIEW)

        ord_priv_draft = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_priv_draft.pk}),
            {"expected_revision": 1},
            format="json",
        )
        self.assertEqual(ord_priv_draft.status_code, status.HTTP_201_CREATED)
        claim_priv_draft = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(claim_priv_draft.data["order"]["id"], ord_priv_draft.data["id"])

        done_priv_draft = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": ord_priv_draft.data["id"]}),
            {
                "target_revision": ord_priv_draft.data["target_revision"],
                "status": "succeeded",
                "result_video_id": "5KYgDL4H-Yg",
                "youtube_draft_privacy": "private",
                "review_status": "private_fixed",
            },
            format="json",
        )
        self.assertEqual(done_priv_draft.status_code, status.HTTP_200_OK)
        item_priv_draft.refresh_from_db()
        self.assertEqual(item_priv_draft.youtube_draft_video_id, "5KYgDL4H-Yg")
        self.assertEqual(item_priv_draft.youtube_draft_privacy, RecordingReviewItem.YouTubePrivacy.PRIVATE)
        self.assertEqual(item_priv_draft.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(item_priv_draft.pending_stop_video_ids, [])
        self.assertEqual(item_priv_draft.edl_revision, 2)
        self.assertFalse(
            RecordingEditOrder.objects.filter(
                review_item=item_priv_draft,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
            ).exists()
        )
        with patch("event.services.recording_ops.storage.boto3.client") as mock_boto:
            mock_boto.return_value.generate_presigned_url.return_value = (
                "https://r2.example.invalid/vrc-ta-hub-private/signed-966"
            )
            proxy_resp = staff_client.get(
                reverse("recording-ops-proxy-url", kwargs={"detail_id": detail_priv_draft.pk})
            )
        self.assertEqual(proxy_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(proxy_resp.data["youtube_draft_video_id"], "5KYgDL4H-Yg")
        self.assertEqual(proxy_resp.data["youtube_draft_privacy"], RecordingReviewItem.YouTubePrivacy.PRIVATE)
        self.assertEqual(proxy_resp.data["review_status"], RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(proxy_resp.data["edl_revision"], 2)

        # 5) needs_review + private の旧仮動画から unlisted へ差し替えた場合も旧仮動画は pending に積まない
        detail_priv_to_unl = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_priv_to_unl = self._register_item(
            detail_priv_to_unl,
            youtube_draft_video_id="oldPriv1234",
            youtube_draft_privacy="private",
        )
        ord_priv_to_unl = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_priv_to_unl.pk}),
            {"expected_revision": 1},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        done_priv_to_unl = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": ord_priv_to_unl.data["id"]}),
            {
                "target_revision": ord_priv_to_unl.data["target_revision"],
                "status": "succeeded",
                "result_video_id": "newUnl56789",
                "youtube_draft_privacy": "unlisted",
                "review_status": "unlisted_scheduled",
            },
            format="json",
        )
        self.assertEqual(done_priv_to_unl.status_code, status.HTTP_200_OK)
        item_priv_to_unl.refresh_from_db()
        self.assertEqual(item_priv_to_unl.youtube_draft_video_id, "newUnl56789")
        self.assertEqual(item_priv_to_unl.youtube_draft_privacy, RecordingReviewItem.YouTubePrivacy.UNLISTED)
        self.assertEqual(item_priv_to_unl.review_status, RecordingReviewItem.ReviewStatus.UNLISTED_SCHEDULED)
        self.assertEqual(item_priv_to_unl.pending_stop_video_ids, [])
        self.assertFalse(
            RecordingEditOrder.objects.filter(
                review_item=item_priv_to_unl,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
            ).exists()
        )

    def test_physical_delete_stop_publish_failure_and_lease_expiry_retries(self):
        staff_client = self._api_client(self.staff_write_key)
        super_client = self._api_client(self.super_write_key)

        ephemeral_event = make_event(self.community, event_date=timezone.localdate() + timedelta(days=30))
        detail_phys = make_event_detail(ephemeral_event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_phys = self._register_item(
            detail_phys,
            youtube_draft_video_id="physdel1234",
            youtube_draft_privacy="unlisted",
        )
        delete_event_with_tombstones(ephemeral_event)
        item_phys.refresh_from_db()
        self.assertIsNone(item_phys.event_detail_id)

        retry_url = reverse("recording-ops-review-item-stop-publish", kwargs={"review_item_id": item_phys.pk})

        # 経路 1: 物理削除後の stop_publish が worker failed で終了しても review_item_id 指定で再試行可能
        c1 = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(c1.data["order"]["order_type"], RecordingEditOrder.OrderType.STOP_PUBLISH)
        f1 = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": c1.data["order"]["id"]}),
            {
                "target_revision": c1.data["order"]["target_revision"],
                "status": "failed",
                "error_message": "youtube temporary error",
            },
            format="json",
        )
        self.assertEqual(f1.status_code, status.HTTP_200_OK)
        self.assertEqual(
            staff_client.post(
                reverse("recording-ops-order-create", kwargs={"detail_id": detail_phys.pk}),
                {"order_type": RecordingEditOrder.OrderType.STOP_PUBLISH, "expected_revision": 1},
                format="json",
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        item_phys.refresh_from_db()
        r1 = staff_client.post(retry_url, {"expected_revision": item_phys.edl_revision}, format="json")
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        self.assertIsNone(r1.data["event_detail_id"])
        self.assertEqual(r1.data["target_video_id"], "physdel1234")

        # 経路 2: 物理削除後の stop_publish が running のままリース失効→ C-03 により自動で補償 stop_publish が再投入・claim される
        c2 = super_client.post(self.order_claim_url, {}, format="json")
        RecordingEditOrder.objects.filter(pk=c2.data["order"]["id"]).update(
            started_at=timezone.now() - timedelta(minutes=31)
        )
        sweep = super_client.post(self.order_claim_url, {}, format="json")
        self.assertIsNotNone(sweep.data["order"])
        self.assertEqual(sweep.data["order"]["order_type"], RecordingEditOrder.OrderType.STOP_PUBLISH)
        self.assertEqual(sweep.data["order"]["target_video_id"], "physdel1234")
        c3 = sweep
        RecordingEditOrder.objects.filter(pk=c3.data["order"]["id"]).update(
            started_at=timezone.now() - timedelta(minutes=31)
        )
        late = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": c3.data["order"]["id"]}),
            {"target_revision": c3.data["order"]["target_revision"], "status": "succeeded"},
            format="json",
        )
        self.assertEqual(late.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(late.data["code"], "order_lease_expired")
        item_phys.refresh_from_db()
        r3 = staff_client.post(retry_url, {"expected_revision": item_phys.edl_revision}, format="json")
        self.assertEqual(r3.status_code, status.HTTP_201_CREATED)

        c4 = super_client.post(self.order_claim_url, {}, format="json")
        done = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": c4.data["order"]["id"]}),
            {
                "target_revision": c4.data["order"]["target_revision"],
                "status": "succeeded",
                "result_video_id": "physdel1234",
            },
            format="json",
        )
        self.assertEqual(done.status_code, status.HTTP_200_OK)
        item_phys.refresh_from_db()
        self.assertEqual(item_phys.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(item_phys.pending_stop_video_ids, [])

        # 孤立した未公開項目（動画なし・公開状態なし）は 409 nothing_to_stop、存在しない ID は 404
        empty_event = make_event(self.community, event_date=timezone.localdate() + timedelta(days=31))
        empty_detail = make_event_detail(empty_event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        empty_item = self._register_item(empty_detail, youtube_draft_video_id="", youtube_draft_privacy="")
        delete_event_with_tombstones(empty_event)
        empty_item.refresh_from_db()
        nothing = staff_client.post(
            reverse("recording-ops-review-item-stop-publish", kwargs={"review_item_id": empty_item.pk}),
            {"expected_revision": empty_item.edl_revision},
            format="json",
        )
        self.assertEqual(nothing.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(nothing.data["code"], "nothing_to_stop")
        missing = staff_client.post(
            reverse("recording-ops-review-item-stop-publish", kwargs={"review_item_id": 9999999}),
            {"expected_revision": 1},
            format="json",
        )
        self.assertEqual(missing.status_code, status.HTTP_404_NOT_FOUND)

    def test_late_public_after_stop_and_new_video_without_privacy_trigger_compensating_stop(self):
        staff_client = self._api_client(self.staff_write_key)
        super_client = self._api_client(self.super_write_key)

        # 1) 同意有効のまま手動 stop_publish が完了した後、先行して失効した apply_edl から
        # 遅延で public 完了報告が届いても補償 stop_publish が投入される
        detail_late = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_late = self._register_item(detail_late, youtube_draft_video_id="", youtube_draft_privacy="")
        old_ord = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_late.pk}),
            {"expected_revision": 1},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        RecordingEditOrder.objects.filter(pk=old_ord.data["id"]).update(
            started_at=timezone.now() - timedelta(minutes=31)
        )
        ord_b = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_late.pk}),
            {"expected_revision": 2},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": ord_b.data["id"]}),
            {
                "target_revision": ord_b.data["target_revision"],
                "status": "succeeded",
                "result_video_id": "newpubB1234",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        item_late.refresh_from_db()
        stop_ord = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_late.pk}),
            {"order_type": RecordingEditOrder.OrderType.STOP_PUBLISH, "expected_revision": item_late.edl_revision},
            format="json",
        )
        self.assertEqual(stop_ord.status_code, status.HTTP_201_CREATED)
        super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": stop_ord.data["id"]}),
            {"target_revision": stop_ord.data["target_revision"], "status": "succeeded", "result_video_id": "newpubB1234"},
            format="json",
        )
        item_late.refresh_from_db()
        self.assertEqual(item_late.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)

        late_resp = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": old_ord.data["id"]}),
            {
                "target_revision": old_ord.data["target_revision"],
                "status": "succeeded",
                "result_video_id": "latepubA123",
                "youtube_draft_privacy": "public",
                "review_status": "published",
            },
            format="json",
        )
        self.assertEqual(late_resp.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(late_resp.data["code"], "order_not_running")
        claim_comp = super_client.post(self.order_claim_url, {}, format="json")
        self.assertIsNotNone(claim_comp.data["order"])
        self.assertEqual(claim_comp.data["order"]["order_type"], RecordingEditOrder.OrderType.STOP_PUBLISH)
        self.assertEqual(claim_comp.data["order"]["target_video_id"], "latepubA123")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": claim_comp.data["order"]["id"]}),
            {"target_revision": claim_comp.data["order"]["target_revision"], "status": "succeeded", "result_video_id": "latepubA123"},
            format="json",
        )
        item_late.refresh_from_db()
        self.assertEqual(item_late.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(item_late.pending_stop_video_ids, [])

        # 2) 動画 A が private_fixed/private の状態で再編集→実行中に同意撤回→別動画 B を privacy 省略で完了しても、
        # A の private を引き継がず、B を停止待ちに入れて補償 stop_publish を発行する
        detail_priv = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_priv = self._register_item(
            detail_priv,
            review_status=RecordingReviewItem.ReviewStatus.NEEDS_REVIEW,
            youtube_draft_video_id="oldprivA123",
            youtube_draft_privacy="private",
        )
        item_priv.review_status = RecordingReviewItem.ReviewStatus.PRIVATE_FIXED
        item_priv.save(update_fields=["review_status"])

        ord_new_b = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_priv.pk}),
            {"expected_revision": item_priv.edl_revision},
            format="json",
        )
        self.assertEqual(ord_new_b.status_code, status.HTTP_201_CREATED)
        super_client.post(self.order_claim_url, {}, format="json")

        detail_priv.recording_policy = RecordingPolicy.FORBIDDEN
        detail_priv.save(update_fields=["recording_policy"])

        done_new_b = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": ord_new_b.data["id"]}),
            {
                "target_revision": ord_new_b.data["target_revision"],
                "status": "succeeded",
                "result_video_id": "newunkB1234",
            },
            format="json",
        )
        self.assertEqual(done_new_b.status_code, status.HTTP_200_OK)
        item_priv.refresh_from_db()
        self.assertNotEqual(item_priv.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(item_priv.youtube_draft_privacy, "")
        self.assertEqual(item_priv.pending_stop_video_ids, ["newunkB1234"])

        claim_stop_b = super_client.post(self.order_claim_url, {}, format="json")
        self.assertIsNotNone(claim_stop_b.data["order"])
        self.assertEqual(claim_stop_b.data["order"]["order_type"], RecordingEditOrder.OrderType.STOP_PUBLISH)
        self.assertEqual(claim_stop_b.data["order"]["target_video_id"], "newunkB1234")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": claim_stop_b.data["order"]["id"]}),
            {"target_revision": claim_stop_b.data["order"]["target_revision"], "status": "succeeded", "result_video_id": "newunkB1234"},
            format="json",
        )
        item_priv.refresh_from_db()
        self.assertEqual(item_priv.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(item_priv.pending_stop_video_ids, [])

    def test_put_video_change_and_deferred_stop_resume_across_order_outcomes(self):
        staff_client = self._api_client(self.staff_write_key)
        super_client = self._api_client(self.super_write_key)

        # 1a) private_fixed/private の動画 A に対し PUT で別動画 B の ID だけ渡しても private_fixed/private を継承しない
        detail_put1 = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_put1 = self._register_item(
            detail_put1,
            review_status=RecordingReviewItem.ReviewStatus.NEEDS_REVIEW,
            youtube_draft_video_id="putoldA1234",
            youtube_draft_privacy="private",
        )
        item_put1.review_status = RecordingReviewItem.ReviewStatus.PRIVATE_FIXED
        item_put1.save(update_fields=["review_status"])
        put_new = super_client.put(
            reverse("recording-ops-item-upsert", kwargs={"detail_id": detail_put1.pk}),
            {"expected_revision": item_put1.edl_revision, "youtube_draft_video_id": "putnewB1234"},
            format="json",
        )
        self.assertEqual(put_new.status_code, status.HTTP_200_OK)
        item_put1.refresh_from_db()
        self.assertEqual(item_put1.review_status, RecordingReviewItem.ReviewStatus.NEEDS_REVIEW)
        self.assertEqual(item_put1.youtube_draft_privacy, "")
        detail_put1.recording_policy = RecordingPolicy.FORBIDDEN
        detail_put1.save(update_fields=["recording_policy"])
        c_put1 = super_client.post(self.order_claim_url, {}, format="json")
        self.assertIsNotNone(c_put1.data["order"])
        self.assertEqual(c_put1.data["order"]["order_type"], RecordingEditOrder.OrderType.STOP_PUBLISH)
        self.assertEqual(c_put1.data["order"]["target_video_id"], "putnewB1234")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": c_put1.data["order"]["id"]}),
            {"target_revision": c_put1.data["order"]["target_revision"], "status": "succeeded", "result_video_id": "putnewB1234"},
            format="json",
        )

        # 1b) PUT で review_status=needs_review のみ指定しても旧 private は消え、続く complete でも非公開確定にならない
        detail_put2 = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_put2 = self._register_item(
            detail_put2,
            review_status=RecordingReviewItem.ReviewStatus.NEEDS_REVIEW,
            youtube_draft_video_id="putnrA12345",
            youtube_draft_privacy="private",
        )
        item_put2.review_status = RecordingReviewItem.ReviewStatus.PRIVATE_FIXED
        item_put2.save(update_fields=["review_status"])
        put_nr = super_client.put(
            reverse("recording-ops-item-upsert", kwargs={"detail_id": detail_put2.pk}),
            {"expected_revision": item_put2.edl_revision, "review_status": "needs_review"},
            format="json",
        )
        self.assertEqual(put_nr.status_code, status.HTTP_200_OK)
        item_put2.refresh_from_db()
        self.assertEqual(item_put2.youtube_draft_privacy, "")
        ord_put2 = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_put2.pk}),
            {"expected_revision": item_put2.edl_revision},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        done_put2 = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": ord_put2.data["id"]}),
            {"target_revision": ord_put2.data["target_revision"], "status": "succeeded"},
            format="json",
        )
        self.assertEqual(done_put2.status_code, status.HTTP_200_OK)
        item_put2.refresh_from_db()
        self.assertNotEqual(item_put2.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        detail_put2.recording_policy = RecordingPolicy.FORBIDDEN
        detail_put2.save(update_fields=["recording_policy"])
        c_put2 = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(c_put2.data["order"]["order_type"], RecordingEditOrder.OrderType.STOP_PUBLISH)
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": c_put2.data["order"]["id"]}),
            {"target_revision": c_put2.data["order"]["target_revision"], "status": "succeeded", "result_video_id": "putnrA12345"},
            format="json",
        )

        # 2) stop_publish 完了後・後続 apply_edl C 実行中に旧指示から遅延 public 報告が届いて保留された場合、
        # C が unlisted 成功 / failed / claim リース失効 / 遅延 complete 失効 / 新規オーダー作成時スイープ /
        # 期限切れキャンセルのどの経路で終わっても補償停止が再開される
        for idx, outcome in enumerate(
            ("unlisted_succeed", "failed", "claim_sweep", "late_expire", "create_sweep", "claim_proxy_expired")
        ):
            detail_d = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
            item_d = self._register_item(detail_d, youtube_draft_video_id="", youtube_draft_privacy="")
            old_d = staff_client.post(
                reverse("recording-ops-order-create", kwargs={"detail_id": detail_d.pk}),
                {"expected_revision": 1},
                format="json",
            )
            super_client.post(self.order_claim_url, {}, format="json")
            RecordingEditOrder.objects.filter(pk=old_d.data["id"]).update(
                started_at=timezone.now() - timedelta(minutes=31)
            )
            b_vid = f"midvidB000{idx}"
            ord_b = staff_client.post(
                reverse("recording-ops-order-create", kwargs={"detail_id": detail_d.pk}),
                {"expected_revision": 2},
                format="json",
            )
            super_client.post(self.order_claim_url, {}, format="json")
            super_client.post(
                reverse("recording-ops-order-complete", kwargs={"order_id": ord_b.data["id"]}),
                {
                    "target_revision": ord_b.data["target_revision"],
                    "status": "succeeded",
                    "result_video_id": b_vid,
                    "youtube_draft_privacy": "unlisted",
                },
                format="json",
            )
            item_d.refresh_from_db()
            stop_b = staff_client.post(
                reverse("recording-ops-order-create", kwargs={"detail_id": detail_d.pk}),
                {"order_type": RecordingEditOrder.OrderType.STOP_PUBLISH, "expected_revision": item_d.edl_revision},
                format="json",
            )
            super_client.post(self.order_claim_url, {}, format="json")
            super_client.post(
                reverse("recording-ops-order-complete", kwargs={"order_id": stop_b.data["id"]}),
                {"target_revision": stop_b.data["target_revision"], "status": "succeeded", "result_video_id": b_vid},
                format="json",
            )

            item_d.refresh_from_db()
            ord_c = staff_client.post(
                reverse("recording-ops-order-create", kwargs={"detail_id": detail_d.pk}),
                {"expected_revision": item_d.edl_revision},
                format="json",
            )
            self.assertEqual(ord_c.status_code, status.HTTP_201_CREATED)
            if outcome != "claim_proxy_expired":
                super_client.post(self.order_claim_url, {}, format="json")

            late_vid = f"lateA00000{idx}"
            if outcome == "claim_proxy_expired":
                RecordingReviewItem.objects.filter(pk=item_d.pk).update(
                    pending_stop_video_ids=[late_vid],
                    compensating_stop_pending=True,
                    proxy_expires_at=timezone.now() - timedelta(minutes=1),
                )
            else:
                late_r = super_client.post(
                    reverse("recording-ops-order-complete", kwargs={"order_id": old_d.data["id"]}),
                    {
                        "target_revision": old_d.data["target_revision"],
                        "status": "succeeded",
                        "result_video_id": late_vid,
                        "youtube_draft_privacy": "public",
                        "review_status": "published",
                    },
                    format="json",
                )
                self.assertEqual(late_r.status_code, status.HTTP_409_CONFLICT)

            if outcome == "unlisted_succeed":
                c_vid = f"nextC00000{idx}"
                res_c = super_client.post(
                    reverse("recording-ops-order-complete", kwargs={"order_id": ord_c.data["id"]}),
                    {
                        "target_revision": ord_c.data["target_revision"],
                        "status": "succeeded",
                        "result_video_id": c_vid,
                        "youtube_draft_privacy": "unlisted",
                    },
                    format="json",
                )
                self.assertEqual(res_c.status_code, status.HTTP_200_OK)
            elif outcome == "failed":
                res_c = super_client.post(
                    reverse("recording-ops-order-complete", kwargs={"order_id": ord_c.data["id"]}),
                    {
                        "target_revision": ord_c.data["target_revision"],
                        "status": "failed",
                        "error_message": "worker failed",
                    },
                    format="json",
                )
                self.assertEqual(res_c.status_code, status.HTTP_200_OK)
            elif outcome == "claim_sweep":
                RecordingEditOrder.objects.filter(pk=ord_c.data["id"]).update(
                    started_at=timezone.now() - timedelta(minutes=31)
                )
            elif outcome == "create_sweep":
                RecordingEditOrder.objects.filter(pk=ord_c.data["id"]).update(
                    started_at=timezone.now() - timedelta(minutes=31)
                )
                item_d.refresh_from_db()
                requeue_c = staff_client.post(
                    reverse("recording-ops-order-create", kwargs={"detail_id": detail_d.pk}),
                    {"expected_revision": item_d.edl_revision},
                    format="json",
                )
                self.assertEqual(requeue_c.status_code, status.HTTP_409_CONFLICT)
                self.assertEqual(requeue_c.data["code"], "active_order_exists")
            elif outcome == "claim_proxy_expired":
                pass
            else:
                RecordingEditOrder.objects.filter(pk=ord_c.data["id"]).update(
                    started_at=timezone.now() - timedelta(minutes=31)
                )
                late_c = super_client.post(
                    reverse("recording-ops-order-complete", kwargs={"order_id": ord_c.data["id"]}),
                    {"target_revision": ord_c.data["target_revision"], "status": "succeeded"},
                    format="json",
                )
                self.assertEqual(late_c.status_code, status.HTTP_409_CONFLICT)
                self.assertEqual(late_c.data["code"], "order_lease_expired")

            stopped_targets = []
            while len(stopped_targets) < 5:
                nxt = super_client.post(self.order_claim_url, {}, format="json")
                if nxt.data["order"] is None:
                    break
                self.assertEqual(nxt.data["order"]["order_type"], RecordingEditOrder.OrderType.STOP_PUBLISH)
                stopped_targets.append(nxt.data["order"]["target_video_id"])
                super_client.post(
                    reverse("recording-ops-order-complete", kwargs={"order_id": nxt.data["order"]["id"]}),
                    {
                        "target_revision": nxt.data["order"]["target_revision"],
                        "status": "succeeded",
                        "result_video_id": nxt.data["order"]["target_video_id"],
                    },
                    format="json",
                )
            self.assertIn(late_vid, stopped_targets)
            item_d.refresh_from_db()
            self.assertEqual(item_d.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
            self.assertEqual(item_d.pending_stop_video_ids, [])
            self.assertFalse(item_d.compensating_stop_pending)
