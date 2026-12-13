"""動画編集 EDL v1 確定指示・claim キュー・期限切れ・完了処理の結合テスト。"""
from __future__ import annotations

from datetime import timedelta

from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from community.constants import RecordingPolicy
from event.models import EventDetail, RecordingEditOrder, RecordingReviewItem
from tests.factories import make_event_detail

from api_v1.tests._recording_ops_api_base import RecordingOpsAPITestBase, _valid_edl


class RecordingOpsAPIOrdersAndClaimTest(RecordingOpsAPITestBase):
    def test_order_conflict_revision_mismatch_active_order_and_public_lock(self):
        staff_client = self._api_client(self.staff_write_key)
        super_client = self._api_client(self.super_write_key)

        # プロキシ未登録時は 409
        not_ready = staff_client.post(self.order_create_url, {"expected_revision": 1}, format="json")
        self.assertEqual(not_ready.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(not_ready.data["code"], "proxy_not_ready")

        item = self._register_item(youtube_draft_video_id="", youtube_draft_privacy="")

        # expected_revision に bool/欠落 -> 400
        for bad_body in ({}, {"expected_revision": True}, {"expected_revision": "1"}):
            resp = staff_client.post(self.order_create_url, bad_body, format="json")
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

        # expected_revision 不一致 -> 409
        mismatch = staff_client.post(self.order_create_url, {"expected_revision": 99}, format="json")
        self.assertEqual(mismatch.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(mismatch.data["code"], "revision_conflict")
        self.assertEqual(mismatch.data["current"]["edl_revision"], 1)

        # 1 回目確定成功 -> rev 1 -> 2, order queued
        new_edl = _valid_edl(start_sec=60.0, end_sec=840.0)
        created = staff_client.post(
            self.order_create_url,
            {"expected_revision": 1, "edl_json": new_edl},
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        self.assertEqual(created.data["base_revision"], 1)
        self.assertEqual(created.data["target_revision"], 2)
        self.assertEqual(created.data["status"], "queued")
        self.assertEqual(created.data["edl_snapshot"]["trim"]["start_sec"], 60.0)

        # queued 中は最新 rev=2 を送っても 409 active_order_exists
        dup_resp = staff_client.post(self.order_create_url, {"expected_revision": 2}, format="json")
        self.assertEqual(dup_resp.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(dup_resp.data["code"], "active_order_exists")

        # queued 中の PUT も 409 active_order_exists
        put_during_order = super_client.put(
            self.upsert_url,
            {"edl_json": _valid_edl(start_sec=70.0), "expected_revision": 2},
            format="json",
        )
        self.assertEqual(put_during_order.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(put_during_order.data["code"], "active_order_exists")

        # claim -> running 中も 409 active_order_exists
        claim = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(claim.status_code, status.HTTP_200_OK)
        self.assertEqual(claim.data["order"]["id"], created.data["id"])
        self.assertEqual(claim.data["order"]["status"], "running")

        dup_running = staff_client.post(self.order_create_url, {"expected_revision": 2}, format="json")
        self.assertEqual(dup_running.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(dup_running.data["code"], "active_order_exists")

        # complete (succeeded, public 化 + youtube_url 更新)
        complete_url = reverse("recording-ops-order-complete", kwargs={"order_id": created.data["id"]})
        # target_revision 不一致 -> 409
        bad_rev = super_client.post(
            complete_url,
            {"target_revision": 1, "status": "succeeded", "youtube_url": "https://youtu.be/abcdefghijk"},
            format="json",
        )
        self.assertEqual(bad_rev.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(bad_rev.data["code"], "target_revision_mismatch")

        # 不正 YouTube URL -> 400
        for bad_yt in (
            "http://youtu.be/abcdefghijk",
            "https://evil.example/watch?v=abcdefghijk",
            "https://user:pass@youtu.be/abcdefghijk",
        ):
            bad_url_resp = super_client.post(
                complete_url,
                {"target_revision": 2, "status": "succeeded", "youtube_url": bad_yt},
                format="json",
            )
            self.assertEqual(bad_url_resp.status_code, status.HTTP_400_BAD_REQUEST)

        # 正常完了 -> EventDetail.youtube_url 更新・公開ロック
        ok_resp = super_client.post(
            complete_url,
            {
                "target_revision": 2,
                "status": "succeeded",
                "result_video_id": "abcdefghijk",
                "youtube_url": "https://youtu.be/abcdefghijk",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        self.assertEqual(ok_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(ok_resp.data["status"], "succeeded")

        self.detail.refresh_from_db()
        self.assertEqual(self.detail.youtube_url, "https://youtu.be/abcdefghijk")
        item.refresh_from_db()
        self.assertEqual(item.review_status, RecordingReviewItem.ReviewStatus.PUBLISHED)
        self.assertTrue(item.is_public_locked)

        # 完了済みの再報告は 409 order_not_running
        recomplete = super_client.post(
            complete_url,
            {"target_revision": 2, "status": "succeeded"},
            format="json",
        )
        self.assertEqual(recomplete.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(recomplete.data["code"], "order_not_running")

        # 公開済みロック時は apply_edl 拒否（409 public_locked）、stop_publish は許可
        locked_resp = staff_client.post(
            self.order_create_url,
            {"expected_revision": 2, "order_type": "apply_edl"},
            format="json",
        )
        self.assertEqual(locked_resp.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(locked_resp.data["code"], "public_locked")

        stop_resp = staff_client.post(
            self.order_create_url,
            {"expected_revision": 2, "order_type": "stop_publish"},
            format="json",
        )
        self.assertEqual(stop_resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(stop_resp.data["order_type"], "stop_publish")

        # stop_publish を claim しても、unlisted 完了報告は 400 で拒否する
        stop_claim = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(stop_claim.data["order"]["id"], stop_resp.data["id"])
        stop_unlisted = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": stop_resp.data["id"]}),
            {"target_revision": 3, "status": "succeeded", "youtube_draft_privacy": "unlisted"},
            format="json",
        )
        self.assertEqual(stop_unlisted.status_code, status.HTTP_400_BAD_REQUEST)

        # stop_publish 完了時は private_fixed とともに EventDetail.youtube_url も除去し、公開済みロックは維持される
        stop_complete = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": stop_resp.data["id"]}),
            {"target_revision": 3, "status": "succeeded"},
            format="json",
        )
        self.assertEqual(stop_complete.status_code, status.HTTP_200_OK)
        self.detail.refresh_from_db()
        self.assertIsNone(self.detail.youtube_url)
        item.refresh_from_db()
        self.assertEqual(item.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(item.youtube_draft_privacy, RecordingReviewItem.YouTubePrivacy.PRIVATE)
        self.assertTrue(item.is_public_locked)

        after_stop_apply = staff_client.post(
            self.order_create_url,
            {"expected_revision": 3, "order_type": "apply_edl"},
            format="json",
        )
        self.assertEqual(after_stop_apply.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(after_stop_apply.data["code"], "public_locked")

    def test_order_rejects_expanded_safe_bounds_and_malformed_edl_inputs(self):
        staff_client = self._api_client(self.staff_write_key)
        self._register_item()

        # safe_bounds を登録済み (0〜1200) から拡大/変更しようとすると 400
        expanded = _valid_edl(start_sec=10.0, end_sec=1300.0)
        expanded["safe_bounds"] = {"min_sec": 0.0, "max_sec": 1400.0}
        resp_expanded = staff_client.post(
            self.order_create_url,
            {"expected_revision": 1, "edl_json": expanded},
            format="json",
        )
        self.assertEqual(resp_expanded.status_code, status.HTTP_400_BAD_REQUEST)

        # unhashable action / 巨大整数でも 500 にならず 400
        bad_action_edl = _valid_edl()
        bad_action_edl["cuts"] = [
            {"id": "c1", "start_sec": 40.0, "end_sec": 50.0, "kind": "silence", "label": "x", "action": []}
        ]
        self.assertEqual(
            staff_client.post(
                self.order_create_url,
                {"expected_revision": 1, "edl_json": bad_action_edl},
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            staff_client.post(
                self.order_create_url,
                {"expected_revision": 10**400},
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_claim_cancels_orders_invalidated_by_consent_delete_or_expiry_and_picks_next(self):
        staff_client = self._api_client(self.staff_write_key)
        super_client = self._api_client(self.super_write_key)

        detail_deleted = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        detail_expired = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        detail_valid = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)

        self._register_item(self.detail)
        self._register_item(detail_deleted)
        self._register_item(detail_expired)
        self._register_item(detail_valid)

        o_consent = staff_client.post(self.order_create_url, {"expected_revision": 1}, format="json").data["id"]
        o_deleted = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_deleted.pk}),
            {"expected_revision": 1},
            format="json",
        ).data["id"]
        o_expired = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_expired.pk}),
            {"expected_revision": 1},
            format="json",
        ).data["id"]
        o_valid = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_valid.pk}),
            {"expected_revision": 1},
            format="json",
        ).data["id"]

        # キュー投入後に同意撤回・論理削除・期限切れを発生させる
        EventDetail.objects.filter(pk=self.detail.pk).update(recording_policy=RecordingPolicy.FORBIDDEN)
        detail_deleted.soft_delete()
        RecordingReviewItem.objects.filter(event_detail=detail_expired).update(
            proxy_expires_at=timezone.now() - timedelta(seconds=1)
        )

        claimed = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(claimed.status_code, status.HTTP_200_OK)
        self.assertEqual(claimed.data["order"]["id"], o_valid)

        for canceled_id in (o_consent, o_deleted, o_expired):
            order = RecordingEditOrder.objects.get(pk=canceled_id)
            self.assertEqual(order.status, RecordingEditOrder.Status.CANCELED)
            self.assertIsNone(order.active_lock_key)

    def test_claim_fifo_empty_queue_and_failed_retry_flow(self):
        staff_client = self._api_client(self.staff_write_key)
        super_client = self._api_client(self.super_write_key)

        # 空キュー
        empty = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(empty.status_code, status.HTTP_200_OK)
        self.assertIsNone(empty.data["order"])

        detail2 = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        self._register_item(self.detail)
        self._register_item(detail2)

        o1 = staff_client.post(self.order_create_url, {"expected_revision": 1}, format="json")
        o2 = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail2.pk}),
            {"expected_revision": 1},
            format="json",
        )
        self.assertEqual(o1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(o2.status_code, status.HTTP_201_CREATED)

        # 古い順に claim される
        c1 = super_client.post(self.order_claim_url, {}, format="json")
        c2 = super_client.post(self.order_claim_url, {}, format="json")
        c3 = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(c1.data["order"]["id"], o1.data["id"])
        self.assertEqual(c2.data["order"]["id"], o2.data["id"])
        self.assertIsNone(c3.data["order"])

        # o1 を failed 報告 -> ロック解放され、rev=2 で再確定指示できる
        fail_resp = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": o1.data["id"]}),
            {"target_revision": 2, "status": "failed", "error_message": "encode failed"},
            format="json",
        )
        self.assertEqual(fail_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(fail_resp.data["status"], "failed")
        self.assertEqual(fail_resp.data["error_message"], "encode failed")

        order1_db = RecordingEditOrder.objects.get(pk=o1.data["id"])
        self.assertIsNone(order1_db.active_lock_key)

        retry_resp = staff_client.post(self.order_create_url, {"expected_revision": 2}, format="json")
        self.assertEqual(retry_resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(retry_resp.data["base_revision"], 2)
        self.assertEqual(retry_resp.data["target_revision"], 3)

    def test_unlisted_or_needs_review_completion_does_not_leak_youtube_url_and_bad_url_is_400(self):
        staff_client = self._api_client(self.staff_write_key)
        super_client = self._api_client(self.super_write_key)

        item = self._register_item(youtube_draft_video_id="", youtube_draft_privacy="")
        order = staff_client.post(self.order_create_url, {"expected_revision": 1}, format="json")
        self.assertEqual(order.status_code, status.HTTP_201_CREATED)
        super_client.post(self.order_claim_url, {}, format="json")
        complete_url = reverse("recording-ops-order-complete", kwargs={"order_id": order.data["id"]})

        # URL 解析エラーや矛盾した公開状態・動画 ID 欠落の公開完了は 400
        for bad_payload in (
            {"target_revision": 2, "status": "succeeded", "youtube_url": "https://["},
            {"target_revision": 2, "status": "succeeded", "youtube_url": r"https://evil.example\.youtube.com/watch?v=abcdefghijk"},
            {"target_revision": 2, "status": "succeeded", "youtube_url": "https://evil.youtube.com/watch?v=abcdefghijk"},
            {
                "target_revision": 2,
                "status": "succeeded",
                "youtube_draft_privacy": "unlisted",
                "review_status": "published",
            },
            {
                "target_revision": 2,
                "status": "succeeded",
                "youtube_draft_privacy": "unlisted",
                "review_status": "private_fixed",
            },
            {
                "target_revision": 2,
                "status": "succeeded",
                "youtube_draft_privacy": "private",
                "review_status": "unlisted_scheduled",
            },
            {
                "target_revision": 2,
                "status": "succeeded",
                "youtube_draft_privacy": "public",
            },
            {
                "target_revision": 2,
                "status": "succeeded",
                "review_status": "published",
            },
        ):
            self.assertEqual(
                super_client.post(complete_url, bad_payload, format="json").status_code,
                status.HTTP_400_BAD_REQUEST,
                msg=f"Expected 400 for payload={bad_payload}",
            )
        item.refresh_from_db()
        self.assertFalse(item.is_public_locked)

        # 限定公開（needs_review / unlisted_scheduled）では EventDetail.youtube_url を更新しない
        draft_resp = super_client.post(
            complete_url,
            {
                "target_revision": 2,
                "status": "succeeded",
                "youtube_url": "https://youtu.be/dQw4w9WgXcQ",
                "youtube_draft_privacy": "unlisted",
                "review_status": "needs_review",
            },
            format="json",
        )
        self.assertEqual(draft_resp.status_code, status.HTTP_200_OK)
        self.detail.refresh_from_db()
        self.assertIsNone(self.detail.youtube_url)
        item.refresh_from_db()
        self.assertEqual(item.youtube_draft_video_id, "dQw4w9WgXcQ")
        self.assertEqual(item.review_status, RecordingReviewItem.ReviewStatus.NEEDS_REVIEW)

        # 既に youtube_draft_video_id がある項目は、次回の公開確定で result_video_id 省略可
        promote_order = staff_client.post(self.order_create_url, {"expected_revision": 2}, format="json")
        self.assertEqual(promote_order.status_code, status.HTTP_201_CREATED)
        super_client.post(self.order_claim_url, {}, format="json")
        promote_resp = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": promote_order.data["id"]}),
            {"target_revision": 3, "status": "succeeded", "youtube_draft_privacy": "public"},
            format="json",
        )
        self.assertEqual(promote_resp.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertEqual(item.review_status, RecordingReviewItem.ReviewStatus.PUBLISHED)
        self.assertTrue(item.is_public_locked)

        # 巨大整数クエリも 400
        self.assertEqual(
            staff_client.get(f"{self.proxy_get_url}?expires_in={'9' * 5000}").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_stale_running_order_expires_on_create_claim_and_direct_complete(self):
        staff_client = self._api_client(self.staff_write_key)
        super_client = self._api_client(self.super_write_key)

        detail_expired_pub = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_expired_pub = self._register_item(detail_expired_pub, youtube_draft_video_id="", youtube_draft_privacy="")
        # 1) 回収処理（claim/create）より先に期限切れ running へ直接 complete しても 409 order_lease_expired で拒否しつつ公開履歴と動画 ID は保全する
        direct_order = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_expired_pub.pk}),
            {"expected_revision": 1},
            format="json",
        )
        direct_order_id = direct_order.data["id"]
        super_client.post(self.order_claim_url, {}, format="json")
        RecordingEditOrder.objects.filter(pk=direct_order_id).update(
            started_at=timezone.now() - timedelta(minutes=31)
        )
        direct_late_complete = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": direct_order_id}),
            {
                "target_revision": 2,
                "status": "succeeded",
                "youtube_url": "https://youtu.be/abcdefghijk",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        self.assertEqual(direct_late_complete.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(direct_late_complete.data["code"], "order_lease_expired")
        detail_expired_pub.refresh_from_db()
        self.assertIsNone(detail_expired_pub.youtube_url)
        item_expired_pub.refresh_from_db()
        self.assertTrue(item_expired_pub.is_public_locked)
        self.assertEqual(item_expired_pub.youtube_draft_video_id, "abcdefghijk")
        direct_db = RecordingEditOrder.objects.get(pk=direct_order_id)
        self.assertEqual(direct_db.status, RecordingEditOrder.Status.FAILED)
        self.assertIsNone(direct_db.active_lock_key)

        # 2) 期限切れ running が残っていても新しいオーダー作成時に自動失効しブロックされない
        self._register_item()
        order_resp = staff_client.post(self.order_create_url, {"expected_revision": 1}, format="json")
        order_id = order_resp.data["id"]
        claim_resp = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(claim_resp.data["order"]["id"], order_id)

        RecordingEditOrder.objects.filter(pk=order_id).update(
            started_at=timezone.now() - timedelta(minutes=31)
        )

        stop_resp = staff_client.post(
            self.order_create_url,
            {"expected_revision": 2, "order_type": "stop_publish"},
            format="json",
        )
        self.assertEqual(stop_resp.status_code, status.HTTP_201_CREATED)

        old_order = RecordingEditOrder.objects.get(pk=order_id)
        self.assertEqual(old_order.status, RecordingEditOrder.Status.FAILED)
        self.assertIsNone(old_order.active_lock_key)

        # 旧ワーカーの遅延完了報告は 409 order_not_running で拒否される
        late_complete = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": order_id}),
            {"target_revision": 2, "status": "succeeded"},
            format="json",
        )
        self.assertEqual(late_complete.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(late_complete.data["code"], "order_not_running")

        # 3) claim 呼び出し時も期限切れ running を自動回収して解放し、別の期限切れ running への直 failed 報告も order_lease_expired で拒否
        new_claim = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(new_claim.data["order"]["id"], stop_resp.data["id"])
        RecordingEditOrder.objects.filter(pk=stop_resp.data["id"]).update(
            started_at=timezone.now() - timedelta(minutes=31)
        )
        # C-03: STOP_PUBLISH がリース失効したら即座に補償 STOP_PUBLISH が再投入・claim される
        requeued_claim = super_client.post(self.order_claim_url, {}, format="json")
        self.assertIsNotNone(requeued_claim.data["order"])
        self.assertEqual(requeued_claim.data["order"]["order_type"], RecordingEditOrder.OrderType.STOP_PUBLISH)
        stop_order = RecordingEditOrder.objects.get(pk=stop_resp.data["id"])
        self.assertEqual(stop_order.status, RecordingEditOrder.Status.FAILED)
        self.assertIsNone(stop_order.active_lock_key)
        # 補償 STOP_PUBLISH を失敗完了してロック解放後、次フェーズ（APPLY_EDL リース失効テスト）へ進む
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": requeued_claim.data["order"]["id"]}),
            {"target_revision": requeued_claim.data["order"]["target_revision"], "status": "failed", "error_message": "done"},
            format="json",
        )

        failed_order = staff_client.post(
            self.order_create_url,
            {"expected_revision": requeued_claim.data["order"]["target_revision"]},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        RecordingEditOrder.objects.filter(pk=failed_order.data["id"]).update(
            started_at=timezone.now() - timedelta(minutes=31)
        )
        direct_late_fail = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": failed_order.data["id"]}),
            {"target_revision": failed_order.data["target_revision"], "status": "failed", "error_message": "timed out"},
            format="json",
        )
        self.assertEqual(direct_late_fail.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(direct_late_fail.data["code"], "order_lease_expired")

    def test_partial_upsert_rejects_contradictory_privacy_status_and_non_11char_video_id(self):
        super_client = self._api_client(self.super_write_key)
        staff_client = self._api_client(self.staff_write_key)

        # 11 文字以外の動画 ID は PUT / complete いずれも 400
        bad_id_put = super_client.put(
            self.upsert_url,
            {
                "proxy_r2_key": self._valid_proxy_key(),
                "proxy_duration_sec": 1200.0,
                "edl_json": _valid_edl(),
                "youtube_draft_video_id": "short1",
            },
            format="json",
        )
        self.assertEqual(bad_id_put.status_code, status.HTTP_400_BAD_REQUEST)

        item = self._register_item(youtube_draft_video_id="dQw4w9WgXcQ", youtube_draft_privacy="private")
        order = staff_client.post(self.order_create_url, {"expected_revision": 1}, format="json")
        self.assertEqual(order.status_code, status.HTTP_201_CREATED)
        super_client.post(self.order_claim_url, {}, format="json")
        complete_url = reverse("recording-ops-order-complete", kwargs={"order_id": order.data["id"]})

        self.assertEqual(
            super_client.post(
                complete_url,
                {"target_revision": 2, "status": "succeeded", "result_video_id": "x"},
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # 公開履歴のない private_fixed / private を作成
        done = super_client.post(
            complete_url,
            {
                "target_revision": 2,
                "status": "succeeded",
                "youtube_draft_privacy": "private",
                "review_status": "private_fixed",
            },
            format="json",
        )
        self.assertEqual(done.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertFalse(item.is_public_locked)
        self.assertEqual(item.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)

        # youtube_draft_privacy="unlisted" だけの部分 PUT は private_fixed / unlisted 矛盾で 400
        bad_partial = super_client.put(
            self.upsert_url,
            {"expected_revision": 2, "youtube_draft_privacy": "unlisted"},
            format="json",
        )
        self.assertEqual(bad_partial.status_code, status.HTTP_400_BAD_REQUEST)

        # review_status="needs_review" と一緒に更新すれば整合して 200
        ok_pair = super_client.put(
            self.upsert_url,
            {
                "expected_revision": 2,
                "youtube_draft_privacy": "unlisted",
                "review_status": "needs_review",
            },
            format="json",
        )
        self.assertEqual(ok_pair.status_code, status.HTTP_200_OK)
        self.assertEqual(ok_pair.data["review_status"], RecordingReviewItem.ReviewStatus.NEEDS_REVIEW)
