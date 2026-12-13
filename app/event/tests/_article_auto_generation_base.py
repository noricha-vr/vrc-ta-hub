"""記事自動生成テストの共通定数・モックヘルパー。"""

import json
from datetime import date, timedelta
from unittest.mock import MagicMock

from event.models import EventDetail
from vket.models import VketCollaboration, VketParticipation, VketPresentation

ArticleConsent = EventDetail.ArticleConsent
ArticleState = EventDetail.ArticleState

VIDEO_ID = 'rrKl0s23E0M'
VIDEO_URL = f'https://www.youtube.com/watch?v={VIDEO_ID}'
OTHER_VIDEO_URL = 'https://www.youtube.com/watch?v=abcdefghijk'
SLIDE_NAME = 'slide/0123456789abcdef.pdf'
TRANSCRIPT = '字幕のテキスト。発表で話した内容です。'
PDF_TEXT = 'PDFのテキスト。スライドに書いた内容です。'
GENERATED = {'title': '生成した記事のタイトル', 'meta_description': '記事の要約', 'text': '## 見出し\n生成した本文'}


def _fake_transcript(video_id, language='ja'):
    """本物の get_transcript と同じく、動画 ID が無ければ空文字を返す。"""
    return TRANSCRIPT if video_id else ''


def _openrouter_client(payload=None):
    """関数呼び出しで記事を返す OpenRouter クライアントのモック。"""
    tool_call = MagicMock(type="function")
    tool_call.function.arguments = json.dumps(payload or GENERATED, ensure_ascii=False)
    completion = MagicMock()
    completion.choices = [MagicMock(message=MagicMock(tool_calls=[tool_call]))]
    client = MagicMock()
    client.chat.completions.create.return_value = completion
    return client


def _sent_prompts(openai_class) -> list[str]:
    """OpenRouter に送ったユーザープロンプトの一覧。"""
    client = openai_class.return_value
    return [
        call.kwargs['messages'][1]['content']
        for call in client.chat.completions.create.call_args_list
    ]



def _link_vket_presentation(detail: EventDetail, applied_by) -> None:
    """applicant の無い Vket 由来の発表にする（申し込んだ人が発表の持ち主になる）。"""
    collaboration = VketCollaboration.objects.create(
        slug=f'article-vket-{detail.pk}',
        name='記事の Vket',
        period_start=date.today() - timedelta(days=2),
        period_end=date.today() + timedelta(days=2),
        registration_deadline=date.today() - timedelta(days=30),
        lt_deadline=date.today() - timedelta(days=10),
    )
    participation = VketParticipation.objects.create(
        collaboration=collaboration, community=detail.event.community, applied_by=applied_by,
    )
    VketPresentation.objects.create(
        participation=participation,
        published_event_detail=detail,
        status=VketPresentation.Status.CONFIRMED,
    )

