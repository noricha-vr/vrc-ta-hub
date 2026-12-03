"""記事の自動生成を Cloud Scheduler から少しずつ進めるエンドポイント。"""
import logging

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.utils.crypto import constant_time_compare
from django.views.decorators.http import require_http_methods

from event.services.slide_source import process_slide_fetch_queue

from event.services.article_generation import (
    DEFAULT_BATCH_SIZE,
    MAX_BATCH_SIZE,
    process_article_generation_queue,
    process_scheduled_article_notifications,
)

logger = logging.getLogger(__name__)


@require_http_methods(["GET"])
def run_article_generation(request):
    """Cloud Scheduler から 1 分ごとに呼ばれ、生成待ちの記事を 1〜2 件作る。

    認証は同じ event の Scheduler 用エンドポイント（send_slide_reminders 等）と同じく、
    Request-Token ヘッダーを settings.REQUEST_TOKEN と照合する（未設定なら常に拒否）。
    """
    request_token = request.headers.get("Request-Token", "")
    expected = settings.REQUEST_TOKEN or ""
    if not expected or not constant_time_compare(request_token, expected):
        return HttpResponse("Unauthorized", status=401)

    limit = _parse_limit(request.GET.get("limit"))
    if limit is None:
        return JsonResponse(
            {"error": f"limit must be an integer between 1 and {MAX_BATCH_SIZE}"},
            status=400,
        )
    # 読み込みは外部の応答を待つので、記事生成を待たせないよう後に回す。
    result = process_article_generation_queue(limit=limit)
    try:
        slide_fetch = process_slide_fetch_queue()
    except Exception:
        # 読み込みの失敗が記事生成を止めない。例外本文には取得先 URL が含まれうる。
        logger.error('slide_fetch', extra={'event_type': 'slide_fetch', 'service': 'speakerdeck', 'outcome': 'failed', 'reason': 'internal'})
        slide_fetch = {'processed': 0, 'error': 'internal'}
    result['slide_fetch'] = slide_fetch
    try:
        result['article_notifications'] = process_scheduled_article_notifications()
    except Exception:
        logger.exception('article_scheduled_notifications_failed', extra={
            'event_type': 'article_scheduled_notifications_failed',
        })
        result['article_notifications'] = {'processed': 0, 'error': 'internal'}
    return JsonResponse(result)


def _parse_limit(raw: str | None) -> int | None:
    """1 回に処理する件数。未指定は既定値、範囲外や数字でない時は None。"""
    if raw in (None, ""):
        return DEFAULT_BATCH_SIZE
    try:
        limit = int(raw)
    except ValueError:
        return None
    if not 1 <= limit <= MAX_BATCH_SIZE:
        return None
    return limit
