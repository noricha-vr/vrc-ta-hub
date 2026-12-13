"""動画編集プロキシ・EDL v1 確定指示キュー API テストの共通基盤。"""
from __future__ import annotations

import uuid
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from community.constants import RecordingPolicy
from event.models import EventDetail, RecordingReviewItem
from tests.factories import make_community, make_event, make_event_detail, make_user
from user_account.models import APIKey


def _r2_settings():
    return override_settings(
        AWS_ACCESS_KEY_ID="test-r2-key",
        AWS_SECRET_ACCESS_KEY="test-r2-secret",
        AWS_STORAGE_BUCKET_NAME="vrc-ta-hub-public",
        AWS_PRIVATE_STORAGE_BUCKET_NAME="vrc-ta-hub-private",
        AWS_S3_ENDPOINT_URL="https://r2.example.invalid",
    )


def _valid_edl(start_sec: float = 30.0, end_sec: float = 900.0) -> dict:
    return {
        "schema_version": 1,
        "safe_bounds": {"min_sec": 0.0, "max_sec": 1200.0},
        "trim": {"start_sec": start_sec, "end_sec": end_sec},
        "boundary_candidates": {"start": [30.0], "end": [900.0]},
        "cuts": [],
    }


@_r2_settings()
class RecordingOpsAPITestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = make_user(
            user_name="rec_super",
            email="rec_super@example.com",
            is_staff=True,
            is_superuser=True,
        )
        cls.staff = make_user(
            user_name="rec_staff",
            email="rec_staff@example.com",
            is_staff=True,
            is_superuser=False,
        )
        cls.community_owner = make_user(
            user_name="rec_owner",
            email="rec_owner@example.com",
            is_staff=False,
            is_superuser=False,
        )
        cls.regular_user = make_user(
            user_name="rec_regular",
            email="rec_regular@example.com",
            is_staff=False,
            is_superuser=False,
        )

        cls.community = make_community(
            name="録画編集集会",
            owner=cls.community_owner,
            recording_allowed=True,
        )
        cls.disallowed_community = make_community(
            name="非許可集会",
            owner=cls.community_owner,
            recording_allowed=False,
        )
        cls.event = make_event(cls.community)
        cls.disallowed_event = make_event(cls.disallowed_community)

        _, cls.super_write_key = APIKey.create_with_raw_key(user=cls.superuser, name="super-write")
        super_read_obj, cls.super_read_key = APIKey.create_with_raw_key(user=cls.superuser, name="super-read")
        super_read_obj.scope = APIKey.SCOPE_READ
        super_read_obj.save(update_fields=["scope"])

        _, cls.staff_write_key = APIKey.create_with_raw_key(user=cls.staff, name="staff-write")
        staff_read_obj, cls.staff_read_key = APIKey.create_with_raw_key(user=cls.staff, name="staff-read")
        staff_read_obj.scope = APIKey.SCOPE_READ
        staff_read_obj.save(update_fields=["scope"])

        _, cls.owner_write_key = APIKey.create_with_raw_key(user=cls.community_owner, name="owner-write")

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.detail = make_event_detail(
            self.event,
            status="approved",
            recording_policy=RecordingPolicy.PUBLIC,
        )
        self.upload_url = reverse("recording-ops-proxy-upload-url", kwargs={"detail_id": self.detail.pk})
        self.upsert_url = reverse("recording-ops-item-upsert", kwargs={"detail_id": self.detail.pk})
        self.proxy_get_url = reverse("recording-ops-proxy-url", kwargs={"detail_id": self.detail.pk})
        self.order_create_url = reverse("recording-ops-order-create", kwargs={"detail_id": self.detail.pk})
        self.order_claim_url = reverse("recording-ops-order-claim")

    def _api_client(self, raw_key: str) -> APIClient:
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")
        return client

    def _valid_proxy_key(self, detail_id: int | None = None) -> str:
        target = detail_id or self.detail.pk
        return f"recording-proxy/{target}/{uuid.uuid4().hex}.mp4"

    def _register_item(self, detail: EventDetail | None = None, **extra) -> RecordingReviewItem:
        target = detail or self.detail
        payload = {
            "proxy_r2_key": self._valid_proxy_key(target.pk),
            "proxy_duration_sec": 1200.0,
            "edl_json": _valid_edl(),
            "youtube_draft_video_id": "dQw4w9WgXcQ",
            "youtube_draft_privacy": "unlisted",
        }
        payload.update(extra)
        url = reverse("recording-ops-item-upsert", kwargs={"detail_id": target.pk})
        resp = self._api_client(self.super_write_key).put(url, payload, format="json")
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        return RecordingReviewItem.objects.get(event_detail=target)

