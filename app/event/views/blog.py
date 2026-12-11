import logging
from datetime import datetime

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import redirect
from django.views.generic import View

from event.services.content_generation_service import (
    ARTICLE_EDITED_MESSAGE,
    EDITED,
    REFUSED,
    SAVED,
    generate_blog,
    save_generated_article,
)
from event.models import EventDetail
from event.views.helpers import can_manage_event_detail
from website.settings import GEMINI_MODEL

logger = logging.getLogger(__name__)

ARTICLE_NG_MESSAGE = "発表者が記事化を NG にしているため、記事は生成できません。"

# BigQueryクライアントの遅延初期化
# CI環境でモジュールインポート時にGCP認証エラーが発生するのを防ぐ
_bigquery_client = None
_bigquery_project = None


def _get_bigquery_client():
    """BigQueryクライアントを遅延初期化して返す。

    GCP認証情報が必要になるまで初期化を遅延させることで、
    CI環境などGCP認証情報がない環境でもモジュールをインポートできる。
    """
    global _bigquery_client, _bigquery_project
    if _bigquery_client is None:
        import os
        if os.environ.get('TESTING'):
            from unittest.mock import MagicMock
            _bigquery_project = 'test-project'
            _bigquery_client = MagicMock()
        else:
            from google.auth import default
            from google.cloud import bigquery
            credentials, project = default()
            _bigquery_project = project
            _bigquery_client = bigquery.Client(
                credentials=credentials,
                project=project,
                location="asia-northeast1"
            )
    return _bigquery_client, _bigquery_project


class GenerateBlogView(LoginRequiredMixin, View):
    def post(self, request, pk):
        try:
            event_detail = EventDetail.objects.get(id=pk, status__in=('pending', 'approved'))

            if not can_manage_event_detail(request.user, event_detail):
                messages.error(request, "Invalid request. You don't have permission to perform this action.")
                return redirect('event:detail', pk=event_detail.id)

            # LTタイプのみ記事生成を許可
            if event_detail.detail_type != 'LT':
                messages.error(request, "記事の自動生成は発表タイプのみ利用可能です。")
                return redirect('event:detail', pk=event_detail.id)

            # 発表者が記事化を NG にした発表は、ボタンを出していなくてもサーバ側で断る
            if event_detail.is_article_ng:
                messages.error(request, ARTICLE_NG_MESSAGE)
                return redirect('event:detail', pk=event_detail.id)

            # BlogOutputモデルを受け取る
            blog_output = generate_blog(event_detail, model=GEMINI_MODEL)

            # 生成を待つ間に NG へ変わっていたら書かない。書くのは記事の列だけ（古い値で他の列を戻さない）
            outcome = save_generated_article(event_detail, blog_output)
            if outcome == SAVED:
                logger.info(f"ブログ記事が生成されました。: {event_detail.id}")
                messages.success(request, "ブログ記事が生成されました。")
            elif outcome == REFUSED:
                messages.error(request, ARTICLE_NG_MESSAGE)
            elif outcome == EDITED:
                messages.warning(request, ARTICLE_EDITED_MESSAGE)
            else:
                logger.warning(f"ブログ記事の生成に失敗しました（空の結果）: {event_detail.id}")
                messages.warning(request, "ブログ記事の生成に失敗しました。")

            return redirect('event:detail', pk=event_detail.id)

        except Exception:
            logger.exception("ブログ記事の生成中にエラーが発生しました")
            messages.error(request, "エラーが発生しました。しばらくしてから再度お試しください。")
            return redirect('event:detail', pk=pk)

    def save_to_bigquery(self, pk, video_id, user_id, transcript, prompt, response):
        client, project = _get_bigquery_client()
        dataset_id = "web"
        table_name = "event_blog_generation"
        table_id = f"{project}.{dataset_id}.{table_name}"

        # トークン情報を取得
        usage_metadata = response.usage_metadata
        prompt_token_count = usage_metadata.prompt_token_count
        candidates_token_count = usage_metadata.candidates_token_count
        total_token_count = usage_metadata.total_token_count

        rows_to_insert = [
            {
                "timestamp": datetime.now().isoformat(),
                "pk": pk,
                "video_id": video_id,
                "user_id": user_id,
                "transcript": transcript,
                "prompt": prompt,
                "response": response.text,
                "prompt_token_count": prompt_token_count,
                "output_token_count": candidates_token_count,
                "total_token_count": total_token_count
            }
        ]

        errors = client.insert_rows_json(table_id, rows_to_insert)

        if errors == []:
            logger.info(f"New rows have been added to {table_id}")
        else:
            logger.error(f"Encountered errors while inserting rows: {errors}")
