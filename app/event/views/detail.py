import json
import logging
from datetime import timedelta
from typing import List, Dict

from django.core.cache import cache
from django.db.models import Sum
from django.http import Http404
from django.urls import reverse
from django.views.generic import DetailView

from analytics import services as analytics_services
from analytics.models import PageAnalytics
from analytics.video_stats import get_video_views, get_video_watch_times
from community.constants import WEEKDAY_CHOICES
from event.services.content_sanitizer import remove_invalid_slide_links
from event.services.markdown_processor import convert_markdown
from event.models import (
    Event, EventDetail, related_event_details_cache_key,
    speaker_event_details_cache_key, recent_event_details_cache_key,
)
from event.youtube_urls import youtube_video_id
from event.views.helpers import (
    can_manage_event_detail,
    extract_video_info,
    is_event_detail_admin,
)
from utils.vrchat_time import get_vrchat_today
from vket.services import get_vket_archive_post_for_event
from website.constants import CACHE_TTL_HOUR

logger = logging.getLogger(__name__)

# 同じ集会と、ほかの集会の新着を合わせたカードの件数
RELATED_ITEMS = 6


class EventDetailView(DetailView):
    model = EventDetail
    template_name = 'event/detail.html'
    context_object_name = 'event_detail'

    def get(self, request, *args, **kwargs):
        if not EventDetail.objects.filter(pk=kwargs['pk']).exists():
            from event.services.detail_redirect import detail_redirect
            response = detail_redirect(kwargs['pk'])
            if response is not None:
                return response
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        return super().get_queryset().select_related('event__community')

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        if obj.status == 'approved':
            return obj
        user = self.request.user
        if user.is_authenticated:
            if user.is_superuser:
                return obj
            if obj.event.community.can_edit(user):
                return obj
            if obj.applicant and obj.applicant == user:
                return obj
        raise Http404

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        event_detail = self.object
        video_id, start_time = extract_video_info(event_detail.youtube_url)
        context['video_id'] = video_id
        context['start_time'] = start_time
        context['is_discord'] = event_detail.youtube_url.startswith(
            'https://discord.com/') if event_detail.youtube_url else False
        context.update(self._article_context(event_detail))
        related = self._fetch_related_event_details(event_detail)
        speaker_related = self._fetch_speaker_event_details(event_detail, related)
        context['related_event_details'] = related
        context['speaker_event_details'] = speaker_related
        context['other_community_event_details'] = (
            self._fetch_other_community_event_details(event_detail, related, speaker_related)
            if len(related) < RELATED_ITEMS else []
        )

        # コミュニティの開催情報を追加
        community = event_detail.event.community
        context['community_schedule'] = {
            'weekdays': [dict(WEEKDAY_CHOICES)[day] for day in community.weekdays],
            'start_time': community.start_time,
            'end_time': community.end_time,
            'frequency': community.frequency
        }

        context['next_event'] = (
            Event.objects.filter(community=community, date__gte=get_vrchat_today())
            .order_by('date', 'start_time').first()
        )

        # Twitterボタン表示用のフラグとテンプレートを追加
        today = get_vrchat_today()
        twitter_display_until = event_detail.event.date + timedelta(days=7)
        context['twitter_button_active'] = today <= twitter_display_until
        context['twitter_templates'] = event_detail.event.community.twitter_template.all()

        # ユーザーがログインしていて、このイベントの集会管理者であるか確認
        if self.request.user.is_authenticated and event_detail.event.community.can_edit(self.request.user):
            context['is_community_owner'] = True
        else:
            context['is_community_owner'] = False
        context['can_manage_event_detail'] = can_manage_event_detail(
            self.request.user,
            event_detail,
        )
        # X告知ボタンは告知画面（TweetEventWithTemplateView）と同じく、
        # 集会の主催者・スタッフと superuser に出す
        context['can_tweet_event'] = event_detail.status != 'draft' and is_event_detail_admin(self.request.user, event_detail)
        context['vket_archive_post'] = (
            get_vket_archive_post_for_event(event_detail.event)
            if event_detail.detail_type == 'LT' and event_detail.status == 'approved'
            else None
        )

        context.update(self._analytics_context(event_detail))

        # 構造化データ（BlogPosting）を生成（ブログ記事のみ）
        try:
            if event_detail.detail_type == 'BLOG' or event_detail.has_article:
                request = self.request
                absolute_url = request.build_absolute_uri()

                images: List[str] = []
                # 発表のサムネイル（スライド由来）を最初に置く
                try:
                    if event_detail.thumbnail_image and getattr(event_detail.thumbnail_image, 'url', None):
                        images.append(request.build_absolute_uri(event_detail.thumbnail_image.url))
                except (OSError, ValueError):
                    logger.exception(
                        "Failed to add thumbnail to structured data: event_detail_id=%s", event_detail.pk,
                    )
                # コミュニティのポスター画像
                try:
                    poster = event_detail.event.community.poster_image
                    if poster and getattr(poster, 'url', None):
                        images.append(request.build_absolute_uri(poster.url))
                except (OSError, ValueError):
                    logger.exception(
                        "Failed to add community poster to structured data: event_detail_id=%s community_id=%s",
                        event_detail.pk,
                        event_detail.event.community_id,
                    )

                # YouTubeサムネイル
                if context.get('video_id'):
                    images.append(f"https://img.youtube.com/vi/{context['video_id']}/hqdefault.jpg")

                # 著者情報（発表者がいればPerson、いなければコミュニティ名のOrganization）
                if event_detail.speaker:
                    author_obj: Dict = {"@type": "Person", "name": event_detail.speaker}
                else:
                    author_obj = {"@type": "Organization", "name": event_detail.event.community.name}

                # パブリッシャ（コミュニティ）
                publisher_obj: Dict = {
                    "@type": "Organization",
                    "name": event_detail.event.community.name,
                }
                if images:
                    # ロゴとして最初の画像を使用（適切なロゴがない場合のフォールバック）
                    publisher_obj["logo"] = {"@type": "ImageObject", "url": images[0]}

                # メタディスクリプションのフォールバック（記事化 NG の記事の要約は使わない）
                description = (
                    event_detail.visible_meta_description or event_detail.theme or event_detail.title or ""
                ).strip()

                structured_data: Dict = {
                    "@context": "https://schema.org",
                    "@type": "BlogPosting",
                    "mainEntityOfPage": {"@type": "WebPage", "@id": absolute_url},
                    "headline": event_detail.title or "",
                    "url": absolute_url,
                    "inLanguage": "ja-JP",
                    "isAccessibleForFree": True,
                    "datePublished": event_detail.event.date.isoformat(),
                    "dateModified": event_detail.updated_at.isoformat(),
                    "description": description,
                    "publisher": publisher_obj,
                    "author": author_obj,
                }

                if images:
                    structured_data["image"] = images

                # 可能なら本文も追加（長すぎる場合はカット）。記事化 NG の記事の本文は出さない
                max_article_body_length = 10000
                if event_detail.has_article:
                    body_text = event_detail.contents
                    if len(body_text) > max_article_body_length:
                        body_text = body_text[:max_article_body_length]
                    structured_data["articleBody"] = body_text

                structured_data_json = json.dumps(structured_data, ensure_ascii=False)
                structured_data_json = structured_data_json.replace("</", "<\\/")
                context['structured_data_json'] = structured_data_json
                logger.info(f"Structured data prepared for EventDetail(BLOG): id={event_detail.id}")
        except Exception as e:
            logger.warning(f"Failed to prepare structured data for EventDetail id={event_detail.id}: {str(e)}")

        return context

    def _analytics_context(self, event_detail: EventDetail) -> Dict:
        """反響カード。発表者本人には自分の閲覧数・再生数だけを渡す。

        平均視聴時間は管理者だけに渡し、未取得ならキーも作らない。
        """
        user = self.request.user
        is_manager = is_event_detail_admin(user, event_detail)
        can_view = is_manager or can_manage_event_detail(user, event_detail)
        context = {'can_view_analytics': can_view}
        if not can_view:
            return context

        community_ids = [event_detail.event.community_id]
        if is_manager:
            allowed_ids = analytics_services.accessible_community_ids(user)
            community_ids = [pk for pk in community_ids if pk in allowed_ids]

        # 累計を返す既存サービスはないため、権限確認済みの発表だけを期間指定なしで合算する。
        total = PageAnalytics.objects.filter(
            community_id__in=community_ids,
            content_type=PageAnalytics.ContentType.EVENT_DETAIL,
            object_id=event_detail.pk,
        ).aggregate(pv=Sum('pv'))['pv'] or 0
        period = sum(row['pv'] for row in analytics_services.get_daily_series(
            community_ids,
            content_type=PageAnalytics.ContentType.EVENT_DETAIL,
            object_id=event_detail.pk,
            days=30,
        ))
        context['analytics_article_views'] = {'total': total, 'period': period}
        video_views = get_video_views([event_detail.pk], days=30).get(event_detail.pk)
        if video_views is not None:
            context['analytics_video_views'] = video_views
        context['analytics_has_data'] = bool(
            total or (video_views is not None and video_views['total'] is not None)
        )

        if is_manager:
            watch_times, _ = get_video_watch_times(
                [event_detail.pk] if community_ids else [], days=30,
            )
            if event_detail.pk in watch_times:
                context['analytics_average_view_duration'] = watch_times[event_detail.pk]
                context['analytics_has_data'] = True
            context['analytics_rank'] = analytics_services.get_event_detail_rank(
                community_ids, event_detail, days=30,
            )
            context['analytics_sources'] = analytics_services.get_source_categories(
                community_ids,
                content_type=PageAnalytics.ContentType.EVENT_DETAIL,
                object_id=event_detail.pk,
                days=30,
            )
            context['analytics_dashboard_url'] = (
                f"{reverse('analytics:dashboard')}?community={event_detail.event.community_id}"
            )
        return context

    @staticmethod
    def _article_context(event_detail: EventDetail) -> Dict:
        """記事の表示と生成ボタンの出し分け。記事化 NG の発表は本文（contents）と要約を出さない。

        タイトルは EventDetail.title が NG の時にテーマを返す。本文のデータは消さず、
        表示だけを止める（発表者が OK に戻せば元どおり表示する）。
        """
        article_visible = not event_detail.is_article_ng
        return {
            'article_visible': article_visible,
            # 自動生成のままの記事だけ「AI が要約したもの」と明記する（手動で作成・編集した記事には出さない）
            'show_ai_notice': (
                article_visible and event_detail.article_state() == EventDetail.ArticleState.AUTO
            ),
            # 修正前に生成した記事に残る、行き先の無いスライドリンクも表示時に消す
            'html_content': convert_markdown(remove_invalid_slide_links(event_detail.contents)) if article_visible else '',
            'can_generate_article': (
                article_visible
                and event_detail.status in ('pending', 'approved')
                and event_detail.detail_type == 'LT'
                and bool(event_detail.youtube_url or event_detail.article_pdf)
            ),
        }

    @staticmethod
    def _published_articles():
        """関連の枠に出してよい記事（承認済み・記事のタイトルあり・記事化 NG でない。論理削除は既定マネージャが除く）。"""
        return (
            EventDetail.objects.filter(status='approved', h1__isnull=False, h1__gt='')
            .exclude(article_consent=EventDetail.ArticleConsent.NG)
        )

    @classmethod
    def _cached_articles(cls, cache_key, *, limit, **filters) -> List[Dict]:
        """URL は保存せず、各枠で共通の公開条件に合う素のデータだけをキャッシュする。

        キャッシュは保存のシグナルでしか消えない。一括の更新・削除や、保存と同時に作り直したキャッシュで
        取り下げた記事が残っても出さないよう、キャッシュから読んだ時は今の公開条件で主キーを確かめ直す。
        """
        rows = cache.get(cache_key)
        if rows is None:
            rows = list(
                cls._published_articles().filter(**filters)
                .order_by('-created_at')
                .values(
                    'id', 'h1', 'speaker', 'theme', 'thumbnail_image', 'youtube_url',
                    'event__date', 'event__community_id', 'event__community__name',
                )[:limit]
            )
            cache.set(cache_key, rows, CACHE_TTL_HOUR)
            return rows
        if not rows:
            return rows
        published_ids = set(
            cls._published_articles().filter(pk__in=[row['id'] for row in rows]).values_list('id', flat=True)
        )
        return [row for row in rows if row['id'] in published_ids]

    @staticmethod
    def _article_cards(rows) -> List[Dict]:
        storage = EventDetail._meta.get_field('thumbnail_image').storage
        return [dict(
            row,
            thumbnail_url=storage.url(row['thumbnail_image']) if row['thumbnail_image'] else '',
            video_id=youtube_video_id(row['youtube_url']),
        ) for row in rows]

    def _fetch_related_event_details(self, event_detail: EventDetail) -> List[Dict]:
        # 自分を除く前の一覧を共有し、最初に開いた記事でキャッシュの内容を変えない。
        rows = self._cached_articles(
            related_event_details_cache_key(event_detail.event.community_id),
            event__community_id=event_detail.event.community_id, limit=RELATED_ITEMS + 1,
        )
        return self._article_cards([row for row in rows if row['id'] != event_detail.pk][:RELATED_ITEMS])

    def _fetch_speaker_event_details(self, event_detail, related) -> List[Dict]:
        if not event_detail.speaker:
            return []
        excluded = {event_detail.pk, *(row['id'] for row in related)}
        rows = self._cached_articles(
            speaker_event_details_cache_key(event_detail.speaker), speaker=event_detail.speaker,
            limit=RELATED_ITEMS + 1 + 3,
        )
        return self._article_cards([row for row in rows if row['id'] not in excluded][:3])

    def _fetch_other_community_event_details(self, event_detail, related, speaker_related) -> List[Dict]:
        excluded = {event_detail.pk, *(row['id'] for row in related + speaker_related)}
        rows = self._cached_articles(recent_event_details_cache_key(), limit=30)
        return self._article_cards([
            row for row in rows
            if row['event__community_id'] != event_detail.event.community_id and row['id'] not in excluded
        ][:RELATED_ITEMS - len(related)])
