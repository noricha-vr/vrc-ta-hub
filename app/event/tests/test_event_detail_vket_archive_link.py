"""発表詳細ページから公開済み Vket 動画アーカイブ記事へのリンク表示テスト."""
from datetime import date, time

from django.test import TestCase
from django.urls import reverse

from news.models import Category, Post
from tests.factories import make_community, make_event, make_event_detail, make_user
from vket.models import VketCollaboration, VketParticipation


class EventDetailVketArchiveLinkTests(TestCase):
    """Vket コラボ発表詳細ページのアーカイブリンク表示."""

    @classmethod
    def setUpTestData(cls):
        cls.category, _ = Category.objects.get_or_create(
            slug="activity", defaults={"name": "活動報告", "order": 1},
        )
        cls.community = make_community(name="アーカイブ連携集会")
        cls.collab_date = date(2026, 12, 10)
        cls.other_date = date(2026, 12, 24)
        cls.collab_event = make_event(
            cls.community, event_date=cls.collab_date, start_time=time(21, 0), weekday="Thu",
        )
        cls.other_event = make_event(
            cls.community, event_date=cls.other_date, start_time=time(21, 0), weekday="Thu",
        )
        cls.collab_detail = make_event_detail(
            cls.collab_event, status="approved", theme="Vket発表", contents="本文",
        )
        cls.blog_detail = make_event_detail(
            cls.collab_event, detail_type="BLOG", status="approved", theme="ブログ記事", contents="本文",
        )
        cls.special_detail = make_event_detail(
            cls.collab_event, detail_type="SPECIAL", status="approved", theme="特別企画", contents="本文",
        )
        cls.pending_detail = make_event_detail(
            cls.collab_event, status="pending", theme="承認待ち発表", contents="本文",
        )
        cls.other_detail = make_event_detail(
            cls.other_event, status="approved", theme="通常発表", contents="本文",
        )
        cls.post = Post.objects.create(
            title="Vket 2026 Winter 動画アーカイブ",
            slug="vket-2026-winter",
            body_markdown="まとめ本文",
            category=cls.category,
            is_published=True,
        )
        cls.collaboration = VketCollaboration.objects.create(
            slug="2026-winter",
            name="Vket 2026 Winter",
            phase=VketCollaboration.Phase.LOCKED,
            period_start=date(2026, 12, 5),
            period_end=date(2026, 12, 20),
            registration_deadline=date(2026, 11, 20),
            lt_deadline=date(2026, 12, 1),
            settings_json={"archive_news_slug": cls.post.slug},
        )
        cls.participation = VketParticipation.objects.create(
            collaboration=cls.collaboration,
            community=cls.community,
            lifecycle=VketParticipation.Lifecycle.ACTIVE,
            confirmed_date=cls.collab_date,
            confirmed_start_time=time(21, 0),
            published_event=cls.collab_event,
        )

    def test_published_archive_link_is_shown_for_vket_detail(self):
        response = self.client.get(reverse("event:detail", kwargs={"pk": self.collab_detail.pk}))
        self.assertEqual(response.status_code, 200)
        archive_url = reverse("news:detail", kwargs={"slug": self.post.slug})
        self.assertContains(response, f'href="{archive_url}"')
        self.assertContains(response, self.post.title)

    def test_archive_link_is_hidden_for_non_vket_detail(self):
        response = self.client.get(reverse("event:detail", kwargs={"pk": self.other_detail.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "ed-vket-archive")

    def test_unpublished_archive_post_is_not_linked(self):
        self.post.is_published = False
        self.post.save(update_fields=["is_published"])
        response = self.client.get(reverse("event:detail", kwargs={"pk": self.collab_detail.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "ed-vket-archive")

    def test_draft_collaboration_archive_is_not_linked(self):
        self.collaboration.phase = VketCollaboration.Phase.DRAFT
        self.collaboration.save(update_fields=["phase"])
        response = self.client.get(reverse("event:detail", kwargs={"pk": self.collab_detail.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "ed-vket-archive")

    def test_invalid_or_missing_archive_slug_is_ignored(self):
        for value in (None, [], {}, 123, "", "nonexistent-slug"):
            self.collaboration.settings_json = {"archive_news_slug": value} if value is not None else {}
            self.collaboration.save(update_fields=["settings_json"])
            response = self.client.get(reverse("event:detail", kwargs={"pk": self.collab_detail.pk}))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "ed-vket-archive")

    def test_archive_link_is_hidden_for_non_lt_or_unapproved_details(self):
        for detail in (self.blog_detail, self.special_detail):
            response = self.client.get(reverse("event:detail", kwargs={"pk": detail.pk}))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "ed-vket-archive")
        # pending は匿名閲覧で 404 になるため申請者ログインで確認する
        applicant = make_user(user_name="pending_speaker", email="pending@example.com")
        self.pending_detail.applicant = applicant
        self.pending_detail.save(update_fields=["applicant"])
        self.client.force_login(applicant)
        response = self.client.get(reverse("event:detail", kwargs={"pk": self.pending_detail.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "ed-vket-archive")

    def test_published_event_fallback_matches_by_date_and_start_time(self):
        self.participation.published_event = None
        self.participation.save(update_fields=["published_event"])
        response = self.client.get(reverse("event:detail", kwargs={"pk": self.collab_detail.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ed-vket-archive")

        self.participation.confirmed_start_time = time(22, 0)
        self.participation.save(update_fields=["confirmed_start_time"])
        response = self.client.get(reverse("event:detail", kwargs={"pk": self.collab_detail.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "ed-vket-archive")
