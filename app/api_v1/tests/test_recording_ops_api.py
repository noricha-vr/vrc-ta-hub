"""動画編集プロキシ・EDL v1 API の認証・同意境界・未承認ガード・基本ライフサイクルテスト。"""
from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from community.constants import RecordingPolicy
from api_v1.tests.schema_helpers import get_internal_schema
from event.admin import RecordingEditOrderAdmin, RecordingReviewItemAdmin
from event.models import RecordingEditOrder, RecordingReviewItem
from tests.factories import make_event_detail

from api_v1.tests._recording_ops_api_base import RecordingOpsAPITestBase, _valid_edl


class RecordingOpsAPIAuthAndLifecycleTest(RecordingOpsAPITestBase):
    @patch("event.services.recording_ops.storage.boto3.client")
    def test_auth_scope_and_permission_matrix(self, mock_boto_client):
        mock_s3 = MagicMock()
        mock_s3.generate_presigned_url.return_value = "https://r2.example.invalid/signed"
        mock_boto_client.return_value = mock_s3

        item = self._register_item(youtube_draft_video_id="", youtube_draft_privacy="")

        stop_item_url = reverse("recording-ops-review-item-stop-publish", kwargs={"review_item_id": item.pk})

        # 未認証は 401/403 + code
        anon = APIClient()
        for method, url in (
            ("post", self.upload_url),
            ("put", self.upsert_url),
            ("get", self.proxy_get_url),
            ("post", self.order_create_url),
            ("post", stop_item_url),
            ("post", self.order_claim_url),
            ("post", reverse("recording-ops-order-complete", kwargs={"order_id": 1})),
        ):
            resp = getattr(anon, method)(url, {}, format="json")
            self.assertIn(resp.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))
            self.assertIn("code", resp.data)

        # 一般ユーザー・集会オーナー（is_staff=False）は全 7 エンドポイント 403
        for client_user, key in ((self.regular_user, None), (self.community_owner, self.owner_write_key)):
            session_c = APIClient()
            session_c.force_login(client_user)
            clients = [session_c]
            if key:
                clients.append(self._api_client(key))
            for client in clients:
                for method, url in (
                    ("post", self.upload_url),
                    ("put", self.upsert_url),
                    ("get", self.proxy_get_url),
                    ("post", self.order_create_url),
                    ("post", stop_item_url),
                    ("post", self.order_claim_url),
                    ("post", reverse("recording-ops-order-complete", kwargs={"order_id": 1})),
                ):
                    resp = getattr(client, method)(url, {}, format="json")
                    self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        # スタッフ（is_staff=True, is_superuser=False）:
        # GET proxy-url と POST orders は通るが、4 つのワーカー向けエンドポイントは 403
        staff_session = APIClient()
        staff_session.force_login(self.staff)
        self.assertEqual(staff_session.get(self.proxy_get_url).status_code, status.HTTP_200_OK)
        self.assertEqual(
            staff_session.post(self.order_create_url, {"expected_revision": item.edl_revision}, format="json").status_code,
            status.HTTP_201_CREATED,
        )
        for method, url in (
            ("post", self.upload_url),
            ("put", self.upsert_url),
            ("post", self.order_claim_url),
            ("post", reverse("recording-ops-order-complete", kwargs={"order_id": 1})),
        ):
            for client in (staff_session, self._api_client(self.staff_write_key)):
                resp = getattr(client, method)(url, {}, format="json")
                self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        # staff の read キーは GET proxy-url 可・POST orders / stop-publish 不可
        staff_read = self._api_client(self.staff_read_key)
        self.assertEqual(staff_read.get(self.proxy_get_url).status_code, status.HTTP_200_OK)
        read_order_resp = staff_read.post(self.order_create_url, {"expected_revision": 2}, format="json")
        self.assertEqual(read_order_resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(read_order_resp.data["code"], "read_only_api_key")
        read_stop_resp = staff_read.post(stop_item_url, {"expected_revision": 2}, format="json")
        self.assertEqual(read_stop_resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(read_stop_resp.data["code"], "read_only_api_key")

        # superuser の read キーは POST/PUT 不可、session auth は APIKey 限定 4 エンドポイント不可
        super_read = self._api_client(self.super_read_key)
        for method, url in (
            ("post", self.upload_url),
            ("put", self.upsert_url),
            ("post", self.order_claim_url),
            ("post", reverse("recording-ops-order-complete", kwargs={"order_id": 1})),
        ):
            resp = getattr(super_read, method)(url, {}, format="json")
            self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(resp.data["code"], "read_only_api_key")

        super_session = APIClient()
        super_session.force_login(self.superuser)
        for method, url in (
            ("post", self.upload_url),
            ("put", self.upsert_url),
            ("post", self.order_claim_url),
            ("post", reverse("recording-ops-order-complete", kwargs={"order_id": 1})),
        ):
            resp = getattr(super_session, method)(url, {}, format="json")
            self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_csrf_enforced_for_session_but_exempt_for_api_key(self):
        item = self._register_item(youtube_draft_video_id="", youtube_draft_privacy="")

        session_csrf = APIClient(enforce_csrf_checks=True)
        session_csrf.force_login(self.staff)
        resp_session = session_csrf.post(
            self.order_create_url,
            {"expected_revision": item.edl_revision},
            format="json",
        )
        self.assertEqual(resp_session.status_code, status.HTTP_403_FORBIDDEN)

        api_csrf = APIClient(enforce_csrf_checks=True)
        api_csrf.credentials(HTTP_AUTHORIZATION=f"Bearer {self.staff_write_key}")
        resp_api = api_csrf.post(
            self.order_create_url,
            {"expected_revision": item.edl_revision},
            format="json",
        )
        self.assertEqual(resp_api.status_code, status.HTTP_201_CREATED)

    @patch("event.services.recording_ops.storage.boto3.client")
    def test_consent_boundary_rejects_allowed_forbidden_and_disallowed_community(self, mock_boto_client):
        mock_s3 = MagicMock()
        mock_s3.generate_presigned_url.return_value = "https://r2.example.invalid/signed"
        mock_boto_client.return_value = mock_s3

        super_client = self._api_client(self.super_write_key)
        staff_client = self._api_client(self.staff_write_key)

        for policy in (RecordingPolicy.ALLOWED, RecordingPolicy.FORBIDDEN):
            detail = make_event_detail(self.event, status="approved", recording_policy=policy)
            with self.subTest(policy=policy):
                for client, method, url, body in (
                    (super_client, "post", reverse("recording-ops-proxy-upload-url", kwargs={"detail_id": detail.pk}), {}),
                    (
                        super_client,
                        "put",
                        reverse("recording-ops-item-upsert", kwargs={"detail_id": detail.pk}),
                        {"proxy_r2_key": self._valid_proxy_key(detail.pk), "edl_json": _valid_edl()},
                    ),
                    (staff_client, "get", reverse("recording-ops-proxy-url", kwargs={"detail_id": detail.pk}), None),
                    (
                        staff_client,
                        "post",
                        reverse("recording-ops-order-create", kwargs={"detail_id": detail.pk}),
                        {"expected_revision": 1},
                    ),
                ):
                    resp = getattr(client, method)(url, body, format="json") if body is not None else client.get(url)
                    self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
                    self.assertEqual(resp.data["code"], "recording_not_permitted")

        disallowed_detail = make_event_detail(
            self.disallowed_event,
            status="approved",
            recording_policy=RecordingPolicy.PUBLIC,
        )
        resp = staff_client.post(
            reverse("recording-ops-order-create", kwargs={"detail_id": disallowed_detail.pk}),
            {"expected_revision": 1},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(resp.data["code"], "recording_not_permitted")

    @patch("event.services.recording_ops.storage.boto3.client")
    def test_upload_upsert_and_proxy_get_lifecycle(self, mock_boto_client):
        mock_s3 = MagicMock()
        mock_s3.generate_presigned_url.return_value = "https://r2.example.invalid/vrc-ta-hub-private/signed"
        mock_boto_client.return_value = mock_s3

        super_client = self._api_client(self.super_write_key)
        staff_client = self._api_client(self.staff_write_key)

        upload_resp = super_client.post(self.upload_url, {"expires_in": 300}, format="json")
        self.assertEqual(upload_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(upload_resp.data["expires_in"], 900)
        object_key = upload_resp.data["object_key"]

        # 不正なオブジェクトキーは拒否
        bad_key_resp = super_client.put(
            self.upsert_url,
            {"proxy_r2_key": f"recording-proxy/{self.detail.pk + 1}/{uuid.uuid4().hex}.mp4", "edl_json": _valid_edl()},
            format="json",
        )
        self.assertEqual(bad_key_resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(bad_key_resp.data["code"], "invalid_object_key")

        # 初回登録 -> 201
        upsert_resp = super_client.put(
            self.upsert_url,
            {
                "proxy_r2_key": object_key,
                "proxy_duration_sec": 1200.0,
                "edl_json": _valid_edl(),
            },
            format="json",
        )
        self.assertEqual(upsert_resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(upsert_resp.data["edl_revision"], 1)

        # 更新時の expected_revision 不一致 -> 409
        conflict_resp = super_client.put(
            self.upsert_url,
            {"edl_json": _valid_edl(start_sec=40.0), "expected_revision": 99},
            format="json",
        )
        self.assertEqual(conflict_resp.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(conflict_resp.data["code"], "revision_conflict")

        # 正常更新 -> edl_revision=2
        update_resp = super_client.put(
            self.upsert_url,
            {"edl_json": _valid_edl(start_sec=45.0), "expected_revision": 1},
            format="json",
        )
        self.assertEqual(update_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(update_resp.data["edl_revision"], 2)

        # GET 署名 URL（有効期限クランプ確認）
        get_resp = staff_client.get(f"{self.proxy_get_url}?expires_in=9999")
        self.assertEqual(get_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(get_resp.data["expires_in"], 1800)
        self.assertEqual(get_resp.data["edl_revision"], 2)
        self.assertNotIn("proxy_r2_key", get_resp.data)

        # 不正クエリ -> 400
        bad_query = staff_client.get(f"{self.proxy_get_url}?expires_in=abc")
        self.assertEqual(bad_query.status_code, status.HTTP_400_BAD_REQUEST)

        # 期限切れ -> 410
        RecordingReviewItem.objects.filter(event_detail=self.detail).update(
            proxy_expires_at=timezone.now() - timedelta(minutes=1)
        )
        expired_resp = staff_client.get(self.proxy_get_url)
        self.assertEqual(expired_resp.status_code, status.HTTP_410_GONE)
        self.assertEqual(expired_resp.data["code"], "proxy_expired")

    def test_recording_models_admin_is_readonly(self):
        request = RequestFactory().get("/admin/")
        request.user = self.superuser
        for admin_cls, model in (
            (RecordingReviewItemAdmin, RecordingReviewItem),
            (RecordingEditOrderAdmin, RecordingEditOrder),
        ):
            model_admin = admin_cls(model, AdminSite())
            self.assertFalse(model_admin.has_add_permission(request))
            self.assertFalse(model_admin.has_change_permission(request))
            self.assertFalse(model_admin.has_delete_permission(request))

    def test_openapi_schema_includes_recording_ops_endpoints(self):
        payload = get_internal_schema()
        paths = payload["paths"]

        machine_only = [
            ("/api/v1/recording-ops/pending-stops/list/", "post"),
            ("/api/v1/recording-ops/items/{detail_id}/ack-stopped-videos/", "post"),
            ("/api/v1/recording-ops/items/{detail_id}/mark-published/", "post"),
            ("/api/v1/recording-ops/items/{detail_id}/proxy-upload-url/", "post"),
            ("/api/v1/recording-ops/items/{detail_id}/", "put"),
            ("/api/v1/recording-ops/orders/claim/", "post"),
            ("/api/v1/recording-ops/orders/{order_id}/complete/", "post"),
        ]
        for path, method in machine_only:
            self.assertIn(path, paths)
            self.assertEqual(paths[path][method]["security"], [{"BearerAuth": []}, {"ApiKeyHeaderAuth": []}])

        schemas = payload["components"]["schemas"]
        self.assertEqual(set(schemas["StalePendingStopItem"]["required"]), {
            "event_detail_id", "review_item_id", "edl_revision", "youtube_draft_video_id", "stale_video_ids"})
        self.assertIn("transcript", schemas["RecordingOpsMarkPublishedRequestRequest"]["properties"])
        self.assertTrue({"cached_transcript_video_id", "cached_transcript_sha256"}.issubset(
            schemas["ProxyDownloadUrlResponse"]["properties"]))

        staff_paths = [
            ("/api/v1/recording-ops/items/{detail_id}/proxy-url/", "get"),
            ("/api/v1/recording-ops/items/{detail_id}/orders/", "post"),
            ("/api/v1/recording-ops/review-items/{review_item_id}/stop-publish/", "post"),
        ]
        for path, method in staff_paths:
            self.assertIn(path, paths)
            security = paths[path][method]["security"]
            self.assertEqual(security, [{"BearerAuth": []}, {"ApiKeyHeaderAuth": []}])
            self.assertNotIn({}, security)

    def test_unapproved_detail_blocks_normal_ops_but_allows_stop_publish_and_blocks_stop_cancel(self):
        from event.services.recording_ops.errors import RecordingConflictError
        from event.services.recording_ops.order_actions import cancel_edit_order

        super_client = self._api_client(self.super_write_key)
        staff_client = self._api_client(self.staff_write_key)

        for unapproved_status in ("pending", "rejected"):
            with self.subTest(status=unapproved_status):
                detail = make_event_detail(
                    self.event, status=unapproved_status, recording_policy=RecordingPolicy.PUBLIC
                )
                item = RecordingReviewItem.objects.create(
                    event_detail=detail,
                    proxy_r2_key=f"recording-proxy/{detail.pk}/{uuid.uuid4().hex}.mp4",
                    proxy_duration_sec=1200.0,
                    proxy_uploaded_at=timezone.now(),
                    proxy_expires_at=timezone.now() + timedelta(days=7),
                    review_status=RecordingReviewItem.ReviewStatus.UNLISTED_SCHEDULED,
                    youtube_draft_video_id="unappStop01",
                    youtube_draft_privacy=RecordingReviewItem.YouTubePrivacy.UNLISTED,
                    edl_revision=1,
                    edl_json=_valid_edl(),
                )

                up_resp = super_client.post(
                    reverse("recording-ops-proxy-upload-url", kwargs={"detail_id": detail.pk}),
                    {},
                    format="json",
                )
                self.assertEqual(up_resp.status_code, status.HTTP_403_FORBIDDEN)
                self.assertEqual(up_resp.data["code"], "recording_not_permitted")

                dl_resp = staff_client.get(
                    reverse("recording-ops-proxy-url", kwargs={"detail_id": detail.pk})
                )
                self.assertEqual(dl_resp.status_code, status.HTTP_403_FORBIDDEN)
                self.assertEqual(dl_resp.data["code"], "recording_not_permitted")

                upsert_resp = super_client.put(
                    reverse("recording-ops-item-upsert", kwargs={"detail_id": detail.pk}),
                    {
                        "expected_revision": 1,
                        "proxy_r2_key": f"recording-proxy/{detail.pk}/{uuid.uuid4().hex}.mp4",
                        "edl_json": _valid_edl(),
                    },
                    format="json",
                )
                self.assertEqual(upsert_resp.status_code, status.HTTP_403_FORBIDDEN)
                self.assertEqual(upsert_resp.data["code"], "recording_not_permitted")

                apply_resp = staff_client.post(
                    reverse("recording-ops-order-create", kwargs={"detail_id": detail.pk}),
                    {"expected_revision": 1, "order_type": RecordingEditOrder.OrderType.APPLY_EDL},
                    format="json",
                )
                self.assertEqual(apply_resp.status_code, status.HTTP_403_FORBIDDEN)
                self.assertEqual(apply_resp.data["code"], "recording_not_permitted")

                # 停止対象動画がある場合の stop_publish 作成は緊急停止例外として許可され、取り消しは拒否される
                stop_resp = staff_client.post(
                    reverse("recording-ops-order-create", kwargs={"detail_id": detail.pk}),
                    {"expected_revision": 1, "order_type": RecordingEditOrder.OrderType.STOP_PUBLISH},
                    format="json",
                )
                self.assertEqual(stop_resp.status_code, status.HTTP_201_CREATED)
                item.refresh_from_db()
                with self.assertRaises(RecordingConflictError) as ctx:
                    cancel_edit_order(
                        detail.pk,
                        stop_resp.data["id"],
                        expected_revision=item.edl_revision,
                        requested_by=self.staff,
                    )
                self.assertEqual(ctx.exception.code, "stop_publish_required")
