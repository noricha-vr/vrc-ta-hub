"""動画公開停止（stop_publish）・同意撤回・複数動画隔離の結合テスト。"""
from __future__ import annotations

from datetime import timedelta

from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from community.constants import RecordingPolicy
from event.models import EventDetail, RecordingEditOrder, RecordingReviewItem
from event.services.recurrence_override import delete_event_with_tombstones
from tests.factories import make_community, make_event, make_event_detail

from api_v1.tests._recording_ops_api_base import RecordingOpsAPITestBase


class RecordingOpsAPIStopPublishTest(RecordingOpsAPITestBase):
    def test_soft_deleted_detail_returns_404_and_consent_revoked_triggers_compensating_stop(self):
        staff_client = self._api_client(self.staff_write_key)
        super_client = self._api_client(self.super_write_key)

        item = self._register_item(youtube_draft_video_id="", youtube_draft_privacy="")
        order = staff_client.post(self.order_create_url, {"expected_revision": 1}, format="json")
        self.assertEqual(order.status_code, status.HTTP_201_CREATED)
        super_client.post(self.order_claim_url, {}, format="json")

        # 実行中に発表同意が forbidden へ撤回された場合（youtube_url 省略でも補償 stop_publish を投入する）
        EventDetail.objects.filter(pk=self.detail.pk).update(recording_policy=RecordingPolicy.FORBIDDEN)
        complete_resp = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": order.data["id"]}),
            {
                "target_revision": 2,
                "status": "succeeded",
                "result_video_id": "abcdefghijk",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        self.assertEqual(complete_resp.status_code, status.HTTP_200_OK)
        self.detail.refresh_from_db()
        self.assertIsNone(self.detail.youtube_url)
        item.refresh_from_db()
        self.assertEqual(item.edl_revision, 3)

        # 自動投入された補償 stop_publish を claim/complete して private_fixed へ落とせる
        comp_claim = super_client.post(self.order_claim_url, {}, format="json")
        self.assertIsNotNone(comp_claim.data["order"])
        self.assertEqual(comp_claim.data["order"]["order_type"], RecordingEditOrder.OrderType.STOP_PUBLISH)
        comp_done = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": comp_claim.data["order"]["id"]}),
            {"target_revision": 3, "status": "succeeded"},
            format="json",
        )
        self.assertEqual(comp_done.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertEqual(item.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(item.youtube_draft_privacy, RecordingReviewItem.YouTubePrivacy.PRIVATE)

        # 別の発表で集会許可撤回・論理削除の補償経路も確認（youtube_url 既存値があれば除去）
        detail2 = make_event_detail(
            self.event,
            speaker="発表者2",
            theme="補償停止テスト",
            status="approved",
            recording_policy=RecordingPolicy.PUBLIC,
            youtube_url="https://youtu.be/legacyvid01",
        )
        item2 = self._register_item(detail2, youtube_draft_video_id="", youtube_draft_privacy="")
        order2 = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail2.pk}),
            {"expected_revision": 1},
            format="json",
        )
        self.assertEqual(order2.status_code, status.HTTP_201_CREATED)
        super_client.post(self.order_claim_url, {}, format="json")
        self.community.recording_allowed = False
        self.community.save(update_fields=["recording_allowed"])
        resp2 = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": order2.data["id"]}),
            {
                "target_revision": 2,
                "status": "succeeded",
                "youtube_url": "https://youtu.be/newpublic11",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        self.assertEqual(resp2.status_code, status.HTTP_200_OK, resp2.data)
        detail2.refresh_from_db()
        self.assertIsNone(detail2.youtube_url)
        self.assertTrue(
            RecordingEditOrder.objects.filter(
                review_item=item2,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
                status=RecordingEditOrder.Status.QUEUED,
            ).exists()
        )
        # claim してキューを消化したうえで、論理削除後 apply_edl 実行中完了の補償停止と手動 stop_publish を確認
        claim2 = super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": claim2.data["order"]["id"]}),
            {"target_revision": claim2.data["order"]["target_revision"], "status": "succeeded"},
            format="json",
        )

        self.community.recording_allowed = True
        self.community.save(update_fields=["recording_allowed"])
        detail3 = make_event_detail(
            self.event,
            speaker="発表者3",
            theme="論理削除時停止テスト",
            status="approved",
            recording_policy=RecordingPolicy.PUBLIC,
        )
        item3 = self._register_item(detail3, youtube_draft_video_id="", youtube_draft_privacy="")
        order3 = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail3.pk}),
            {"expected_revision": 1},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        detail3.soft_delete()
        resp3 = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": order3.data["id"]}),
            {
                "target_revision": 2,
                "status": "succeeded",
                "result_video_id": "deletedvid0",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        self.assertEqual(resp3.status_code, status.HTTP_200_OK, resp3.data)
        self.assertTrue(
            RecordingEditOrder.objects.filter(
                review_item=item3,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
                status=RecordingEditOrder.Status.QUEUED,
            ).exists()
        )
        claim3 = super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": claim3.data["order"]["id"]}),
            {"target_revision": claim3.data["order"]["target_revision"], "status": "succeeded"},
            format="json",
        )

        # 論理削除後は通常操作と apply_edl は 404 だが、既存動画がある場合の stop_publish は手動作成できる
        self.assertEqual(
            staff_client.get(reverse("recording-ops-proxy-url", kwargs={"detail_id": detail3.pk})).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            staff_client.post(
                reverse("recording-ops-order-create", kwargs={"detail_id": detail3.pk}),
                {"expected_revision": 3},
                format="json",
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        stop_after_delete = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail3.pk}),
            {"expected_revision": 3, "order_type": "stop_publish"},
            format="json",
        )
        self.assertEqual(stop_after_delete.status_code, status.HTTP_201_CREATED)

    def test_expired_failed_late_report_and_settings_revocation_enqueue_stop_publish(self):
        staff_client = self._api_client(self.staff_write_key)
        super_client = self._api_client(self.super_write_key)

        # 1) 同意撤回後に 30 分超過の遅延完了報告が届いた場合: 409 を返しつつ動画 ID 保全と補償 stop_publish を投入
        item1 = self._register_item(youtube_draft_video_id="", youtube_draft_privacy="")
        o1 = staff_client.post(self.order_create_url, {"expected_revision": 1}, format="json")
        super_client.post(self.order_claim_url, {}, format="json")
        EventDetail.objects.filter(pk=self.detail.pk).update(recording_policy=RecordingPolicy.FORBIDDEN)
        RecordingEditOrder.objects.filter(pk=o1.data["id"]).update(
            started_at=timezone.now() - timedelta(minutes=31)
        )
        late_exp = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": o1.data["id"]}),
            {
                "target_revision": 2,
                "status": "succeeded",
                "result_video_id": "latevid1234",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        self.assertEqual(late_exp.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(late_exp.data["code"], "order_lease_expired")
        item1.refresh_from_db()
        self.assertEqual(item1.youtube_draft_video_id, "latevid1234")
        self.assertTrue(item1.is_public_locked)
        self.assertTrue(
            RecordingEditOrder.objects.filter(
                review_item=item1,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
                status=RecordingEditOrder.Status.QUEUED,
            ).exists()
        )
        # claim して stop_publish を消化
        c1 = super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": c1.data["order"]["id"]}),
            {"target_revision": c1.data["order"]["target_revision"], "status": "succeeded"},
            format="json",
        )

        # 2) claim 回収で既に FAILED になったオーダーへの遅延動画 ID 報告でも 409 order_not_running を維持しつつ補償停止
        detail2 = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item2 = self._register_item(detail2, youtube_draft_video_id="", youtube_draft_privacy="")
        o2 = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail2.pk}),
            {"expected_revision": 1},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        RecordingEditOrder.objects.filter(pk=o2.data["id"]).update(
            started_at=timezone.now() - timedelta(minutes=31)
        )
        EventDetail.objects.filter(pk=detail2.pk).update(recording_policy=RecordingPolicy.FORBIDDEN)
        # claim スイープが o2 を自動失敗化
        sweep = super_client.post(self.order_claim_url, {}, format="json")
        self.assertIsNone(sweep.data["order"])
        late_after_sweep = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": o2.data["id"]}),
            {
                "target_revision": 2,
                "status": "succeeded",
                "result_video_id": "sweptvid123",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        self.assertEqual(late_after_sweep.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(late_after_sweep.data["code"], "order_not_running")
        item2.refresh_from_db()
        self.assertEqual(item2.youtube_draft_video_id, "sweptvid123")
        self.assertTrue(
            RecordingEditOrder.objects.filter(
                review_item=item2,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
                status=RecordingEditOrder.Status.QUEUED,
            ).exists()
        )
        c2 = super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": c2.data["order"]["id"]}),
            {"target_revision": c2.data["order"]["target_revision"], "status": "succeeded"},
            format="json",
        )

        # 3) 後続処理失敗（status="failed"）で動画 ID を返した場合も、同意撤回中なら動画 ID を保全し補償停止投入
        detail3 = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item3 = self._register_item(detail3, youtube_draft_video_id="", youtube_draft_privacy="")
        o3 = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail3.pk}),
            {"expected_revision": 1},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        EventDetail.objects.filter(pk=detail3.pk).update(recording_policy=RecordingPolicy.FORBIDDEN)
        partial_fail = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": o3.data["id"]}),
            {
                "target_revision": 2,
                "status": "failed",
                "result_video_id": "failvid1234",
                "youtube_draft_privacy": "public",
                "error_message": "post-publish hook failed",
            },
            format="json",
        )
        self.assertEqual(partial_fail.status_code, status.HTTP_200_OK)
        item3.refresh_from_db()
        self.assertEqual(item3.youtube_draft_video_id, "failvid1234")
        self.assertTrue(item3.is_public_locked)
        self.assertTrue(
            RecordingEditOrder.objects.filter(
                review_item=item3,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
                status=RecordingEditOrder.Status.QUEUED,
            ).exists()
        )
        c3 = super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": c3.data["order"]["id"]}),
            {"target_revision": c3.data["order"]["target_revision"], "status": "succeeded"},
            format="json",
        )

        # 4) 集会設定画面で撮影許可 OFF（recording_allowed=false）にすると既存公開 URL 除去と stop_publish を自動予約
        detail4 = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item4 = self._register_item(detail4, youtube_draft_video_id="pubvid12345", youtube_draft_privacy="unlisted")
        o4 = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail4.pk}),
            {"expected_revision": 1},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        pub_done = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": o4.data["id"]}),
            {
                "target_revision": 2,
                "status": "succeeded",
                "youtube_url": "https://youtu.be/pubvid12345",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        self.assertEqual(pub_done.status_code, status.HTTP_200_OK)
        detail4.refresh_from_db()
        self.assertEqual(detail4.youtube_url, "https://youtu.be/pubvid12345")

        self.client.force_login(self.community_owner)
        settings_resp = self.client.post(
            reverse("community:update_lt_settings", kwargs={"pk": self.community.pk}),
            {
                "accepts_lt_application": "on",
                "recording_allowed": "false",
                "default_lt_duration": "30",
                "lt_start_offset_minutes": "30",
            },
        )
        self.assertEqual(settings_resp.status_code, status.HTTP_302_FOUND)
        detail4.refresh_from_db()
        self.assertIsNone(detail4.youtube_url)
        self.assertTrue(
            RecordingEditOrder.objects.filter(
                review_item=item4,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
                status=RecordingEditOrder.Status.QUEUED,
            ).exists()
        )
        c4 = super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": c4.data["order"]["id"]}),
            {"target_revision": c4.data["order"]["target_revision"], "status": "succeeded"},
            format="json",
        )

    def test_multi_video_stop_isolation_bulk_delete_move_community_and_cascade_preservation(self):
        staff_client = self._api_client(self.staff_write_key)
        super_client = self._api_client(self.super_write_key)

        # 1) 停止処理中の遅延別動画報告: videoB を stop_publish 中に旧オーダーから videoA が届いても、A が private_fixed 扱いにならず別 stop_publish が積まれる
        detail_ab = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_ab = self._register_item(detail_ab, youtube_draft_video_id="", youtube_draft_privacy="")
        old_a = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_ab.pk}),
            {"expected_revision": 1},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        RecordingEditOrder.objects.filter(pk=old_a.data["id"]).update(
            started_at=timezone.now() - timedelta(minutes=31)
        )
        # 別オーダーを作成（old_a は自動失効）して videoB を公開
        ord_b = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_ab.pk}),
            {"expected_revision": 2},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": ord_b.data["id"]}),
            {
                "target_revision": 3,
                "status": "succeeded",
                "result_video_id": "videoB12345",
                "youtube_url": "https://youtu.be/videoB12345",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        # videoB の stop_publish を作成して claim 済みの間に、旧 old_a から videoA の遅延報告が来る
        stop_b = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_ab.pk}),
            {"expected_revision": 3, "order_type": "stop_publish"},
            format="json",
        )
        claim_b = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(claim_b.data["order"]["target_video_id"], "videoB12345")

        late_a = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": old_a.data["id"]}),
            {
                "target_revision": 2,
                "status": "succeeded",
                "result_video_id": "videoA12345",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        self.assertEqual(late_a.status_code, status.HTTP_409_CONFLICT)

        # stop_b が完了しても videoA が残っているため private_fixed にならず videoA の stop_publish が追加キュー投入される
        done_b = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": stop_b.data["id"]}),
            {
                "target_revision": stop_b.data["target_revision"],
                "status": "succeeded",
                "result_video_id": "videoB12345",
            },
            format="json",
        )
        self.assertEqual(done_b.status_code, status.HTTP_200_OK)
        item_ab.refresh_from_db()
        self.assertNotEqual(item_ab.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        claim_a = super_client.post(self.order_claim_url, {}, format="json")
        self.assertIsNotNone(claim_a.data["order"])
        self.assertEqual(claim_a.data["order"]["order_type"], RecordingEditOrder.OrderType.STOP_PUBLISH)
        self.assertEqual(claim_a.data["order"]["target_video_id"], "videoA12345")
        done_a = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": claim_a.data["order"]["id"]}),
            {
                "target_revision": claim_a.data["order"]["target_revision"],
                "status": "succeeded",
                "result_video_id": "videoA12345",
            },
            format="json",
        )
        self.assertEqual(done_a.status_code, status.HTTP_200_OK)
        item_ab.refresh_from_db()
        self.assertEqual(item_ab.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(item_ab.pending_stop_video_ids, [])

        # 2) 同意有効中の failed 報告でも public 指定なら公開済みロックが付き上書き不可になる
        detail_fail_pub = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_fp = self._register_item(detail_fail_pub, youtube_draft_video_id="", youtube_draft_privacy="")
        ord_fp = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_fail_pub.pk}),
            {"expected_revision": 1},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        fail_pub_resp = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": ord_fp.data["id"]}),
            {
                "target_revision": 2,
                "status": "failed",
                "result_video_id": "pubfail1234",
                "youtube_draft_privacy": "public",
                "error_message": "notify failed after publish",
            },
            format="json",
        )
        self.assertEqual(fail_pub_resp.status_code, status.HTTP_200_OK)
        item_fp.refresh_from_db()
        self.assertTrue(item_fp.is_public_locked)
        self.assertEqual(item_fp.youtube_draft_video_id, "pubfail1234")

        # 3) 非許可集会への所属変更で自動停止予約される
        detail_move = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_move = self._register_item(detail_move, youtube_draft_video_id="movevid1234", youtube_draft_privacy="unlisted")
        detail_move.youtube_url = "https://youtu.be/movevid1234"
        detail_move.save(update_fields=["youtube_url"])
        detail_move.event = self.disallowed_event
        detail_move.save(update_fields=["event"])
        detail_move.refresh_from_db()
        self.assertIsNone(detail_move.youtube_url)
        self.assertTrue(
            RecordingEditOrder.objects.filter(
                review_item=item_move,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
                status=RecordingEditOrder.Status.QUEUED,
            ).exists()
        )
        cm = super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": cm.data["order"]["id"]}),
            {"target_revision": cm.data["order"]["target_revision"], "status": "succeeded"},
            format="json",
        )

        # 4) QuerySet 一括 delete()（EventDetailQuerySet.delete）でも停止予約される
        detail_bulk = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_bulk = self._register_item(detail_bulk, youtube_draft_video_id="bulkvid1234", youtube_draft_privacy="unlisted")
        EventDetail.objects.filter(pk=detail_bulk.pk).delete()
        self.assertTrue(
            RecordingEditOrder.objects.filter(
                review_item=item_bulk,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
                status=RecordingEditOrder.Status.QUEUED,
            ).exists()
        )
        cb = super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": cb.data["order"]["id"]}),
            {"target_revision": cb.data["order"]["target_revision"], "status": "succeeded"},
            format="json",
        )

        # 5) 親イベントの物理削除（delete_event_with_tombstones -> event.delete()）でも動画 ID と stop_publish が保持され、claim/complete できる
        ephemeral_event = make_event(self.community, event_date=timezone.localdate() + timedelta(days=14))
        detail_cas = make_event_detail(ephemeral_event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_cas = self._register_item(detail_cas, youtube_draft_video_id="cascad12345", youtube_draft_privacy="unlisted")
        delete_event_with_tombstones(ephemeral_event)
        item_cas.refresh_from_db()
        self.assertIsNone(item_cas.event_detail_id)
        self.assertEqual(item_cas.youtube_draft_video_id, "cascad12345")
        claim_cas = super_client.post(self.order_claim_url, {}, format="json")
        self.assertIsNotNone(claim_cas.data["order"])
        self.assertEqual(claim_cas.data["order"]["order_type"], RecordingEditOrder.OrderType.STOP_PUBLISH)
        self.assertIsNone(claim_cas.data["order"]["event_detail_id"])
        self.assertEqual(claim_cas.data["order"]["target_video_id"], "cascad12345")
        done_cas = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": claim_cas.data["order"]["id"]}),
            {"target_revision": claim_cas.data["order"]["target_revision"], "status": "succeeded"},
            format="json",
        )
        self.assertEqual(done_cas.status_code, status.HTTP_200_OK)
        item_cas.refresh_from_db()
        self.assertEqual(item_cas.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)

        # 6) apply_recording_opt_in コマンドの一括 UPDATE でも撮影許可 OFF にされた集会の動画へ stop_publish を積む
        opt_community = make_community(name="一括停止テスト集会", owner=self.community_owner, recording_allowed=True)
        opt_event = make_event(opt_community)
        detail_opt = make_event_detail(opt_event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_opt = self._register_item(detail_opt, youtube_draft_video_id="optinv12345", youtube_draft_privacy="unlisted")
        call_command("apply_recording_opt_in", "--keep-community-id", str(self.community.pk))
        self.assertTrue(
            RecordingEditOrder.objects.filter(
                review_item=item_opt,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
                status=RecordingEditOrder.Status.QUEUED,
            ).exists()
        )
        c_opt = super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": c_opt.data["order"]["id"]}),
            {"target_revision": c_opt.data["order"]["target_revision"], "status": "succeeded"},
            format="json",
        )

        # 7) stop_publish の完了報告で対象動画と異なる動画 ID（または URL）は 400 拒否し、停止待ちを消さない
        detail_mis = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_mis = self._register_item(detail_mis, youtube_draft_video_id="targetA1234", youtube_draft_privacy="unlisted")
        EventDetail.objects.filter(pk=detail_mis.pk).update(recording_policy=RecordingPolicy.FORBIDDEN)
        stop_mis = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_mis.pk}),
            {"expected_revision": 1, "order_type": "stop_publish"},
            format="json",
        )
        self.assertEqual(stop_mis.status_code, status.HTTP_201_CREATED)
        claim_mis = super_client.post(self.order_claim_url, {}, format="json")
        self.assertEqual(claim_mis.data["order"]["target_video_id"], "targetA1234")
        bad_stop_complete = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": stop_mis.data["id"]}),
            {
                "target_revision": stop_mis.data["target_revision"],
                "status": "succeeded",
                "result_video_id": "otherB12345",
            },
            format="json",
        )
        self.assertEqual(bad_stop_complete.status_code, status.HTTP_400_BAD_REQUEST)
        ok_stop_complete = super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": stop_mis.data["id"]}),
            {
                "target_revision": stop_mis.data["target_revision"],
                "status": "succeeded",
                "result_video_id": "targetA1234",
            },
            format="json",
        )
        self.assertEqual(ok_stop_complete.status_code, status.HTTP_200_OK)
        item_mis.refresh_from_db()
        self.assertEqual(item_mis.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)

        # 8) 同意有効中の遅延別動画報告は旧未停止動画も両方保全し、後から同意撤回で全件停止できる
        detail_both = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_both = self._register_item(detail_both, youtube_draft_video_id="", youtube_draft_privacy="")
        old_both_a = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_both.pk}),
            {"expected_revision": 1},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        RecordingEditOrder.objects.filter(pk=old_both_a.data["id"]).update(
            started_at=timezone.now() - timedelta(minutes=31)
        )
        ord_both_b = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_both.pk}),
            {"expected_revision": 2},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": ord_both_b.data["id"]}),
            {
                "target_revision": 3,
                "status": "succeeded",
                "result_video_id": "videoB22222",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        # 同意有効中に old_both_a から別動画 A が遅延到着
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": old_both_a.data["id"]}),
            {
                "target_revision": 2,
                "status": "succeeded",
                "result_video_id": "videoA11111",
                "youtube_draft_privacy": "public",
            },
            format="json",
        )
        item_both.refresh_from_db()
        self.assertIn("videoB22222", item_both.pending_stop_video_ids)
        self.assertIn("videoA11111", item_both.pending_stop_video_ids)

        # 後から同意撤回すると、両方とも順次 stop_publish されるまで private_fixed にならない
        detail_both.recording_policy = RecordingPolicy.FORBIDDEN
        detail_both.save(update_fields=["recording_policy"])
        stop_first = super_client.post(self.order_claim_url, {}, format="json")
        first_vid = stop_first.data["order"]["target_video_id"]
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": stop_first.data["order"]["id"]}),
            {"target_revision": stop_first.data["order"]["target_revision"], "status": "succeeded", "result_video_id": first_vid},
            format="json",
        )
        item_both.refresh_from_db()
        self.assertNotEqual(item_both.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        stop_second = super_client.post(self.order_claim_url, {}, format="json")
        second_vid = stop_second.data["order"]["target_video_id"]
        self.assertNotEqual(first_vid, second_vid)
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": stop_second.data["order"]["id"]}),
            {"target_revision": stop_second.data["order"]["target_revision"], "status": "succeeded", "result_video_id": second_vid},
            format="json",
        )
        item_both.refresh_from_db()
        self.assertEqual(item_both.review_status, RecordingReviewItem.ReviewStatus.PRIVATE_FIXED)
        self.assertEqual(item_both.pending_stop_video_ids, [])

        # 9) 動画 ID 未取得の failed public 報告でも公開ロックが付く + 親 Event の community 変更で停止予約される
        detail_novid = make_event_detail(self.event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_novid = self._register_item(detail_novid, youtube_draft_video_id="", youtube_draft_privacy="")
        ord_nv = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": detail_novid.pk}),
            {"expected_revision": 1},
            format="json",
        )
        super_client.post(self.order_claim_url, {}, format="json")
        super_client.post(
            reverse("recording-ops-order-complete", kwargs={"order_id": ord_nv.data["id"]}),
            {
                "target_revision": 2,
                "status": "failed",
                "youtube_draft_privacy": "public",
                "error_message": "public without id",
            },
            format="json",
        )
        item_novid.refresh_from_db()
        self.assertTrue(item_novid.is_public_locked)

        move_event = make_event(self.community, event_date=timezone.localdate() + timedelta(days=21))
        detail_ev_move = make_event_detail(move_event, status="approved", recording_policy=RecordingPolicy.PUBLIC)
        item_ev_move = self._register_item(detail_ev_move, youtube_draft_video_id="evmove12345", youtube_draft_privacy="unlisted")
        move_event.community = self.disallowed_community
        move_event.save(update_fields=["community"])
        self.assertTrue(
            RecordingEditOrder.objects.filter(
                review_item=item_ev_move,
                order_type=RecordingEditOrder.OrderType.STOP_PUBLISH,
                status=RecordingEditOrder.Status.QUEUED,
            ).exists()
        )
