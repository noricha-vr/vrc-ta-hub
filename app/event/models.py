import hashlib
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta
from typing import Optional

import filetype
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from django.utils.html import strip_tags

from community.constants import RECORDING_POLICY_DISPLAY_LABELS, WEEKDAY_CHOICES, RecordingPolicy
from community.models import Community
from event.youtube_urls import youtube_video_id

logger = logging.getLogger(__name__)

# 発表一覧カードに出す抜粋の最大文字数
EXCERPT_LENGTH = 120

# Markdown 記号を落とすための置換規則（適用順に並べる）
_MARKDOWN_STRIP_PATTERNS = (
    (re.compile(r'```.*?```', re.DOTALL), ' '),          # コードフェンス
    (re.compile(r'`([^`]*)`'), r'\1'),                    # インラインコード
    (re.compile(r'!\[[^\]]*\]\([^)]*\)'), ' '),           # 画像記法
    (re.compile(r'\[([^\]]*)\]\([^)]*\)'), r'\1'),        # リンク記法
    (re.compile(r'^\s{0,3}#{1,6}\s*', re.MULTILINE), ''),  # 見出し
    (re.compile(r'^\s{0,3}>\s?', re.MULTILINE), ''),      # 引用
    (re.compile(r'^\s{0,3}[-*+]\s+', re.MULTILINE), ''),  # 箇条書き
    (re.compile(r'^\s{0,3}(?:[-*_]\s*){3,}$', re.MULTILINE), ' '),  # 水平線
    (re.compile(r'[*~]{1,3}'), ''),                       # 強調・打ち消し
    # アンダースコアは強調記法のときだけ落とす（snake_case の識別子を壊さない）
    (re.compile(r'(?<![0-9A-Za-z])_{1,3}|_{1,3}(?![0-9A-Za-z])'), ''),
)


def _strip_markdown(text: str) -> str:
    """Markdown 記号と HTML タグを落とし、空白を 1 つに正規化した文字列を返す。"""
    if not text:
        return ''
    for pattern, replacement in _MARKDOWN_STRIP_PATTERNS:
        text = pattern.sub(replacement, text)
    return re.sub(r'\s+', ' ', strip_tags(text)).strip()


def _normalize_article_text(text: str) -> str:
    """フォーム保存で変わる改行コード（CRLF）と前後の空白を揃える。"""
    return (text or '').replace('\r\n', '\n').replace('\r', '\n').strip()


def article_is_empty(h1: Optional[str], contents: Optional[str]) -> bool:
    """記事のタイトルも本文も空か（空白・改行だけの時も空とみなす）。"""
    return not _normalize_article_text(h1 or '') and not _normalize_article_text(contents or '')


def article_body_hash(h1: str, contents: str, meta_description: str) -> str:
    """記事（タイトル・本文・要約）の SHA-256 を返す。

    生成で書く 3 列のどれを手で直しても自動生成のままと判定しないよう、3 列とも含める
    （要約だけを管理画面や API で直した記事も、次の生成で上書きしない）。
    ブラウザの textarea は改行を CRLF で送り、フォームは前後の空白を落とすため、
    何も変えずに保存しただけで本文が変わる。正規化してから計算し、手動編集と誤判定しない。
    """
    payload = json.dumps(
        [
            _normalize_article_text(h1),
            _normalize_article_text(contents),
            _normalize_article_text(meta_description),
        ],
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def related_event_details_cache_key(community_id: int) -> str:
    """発表詳細ページの「この集会の他の発表」のキャッシュキー。"""
    return f'related_event_details_v2_community_{community_id}'


def speaker_event_details_cache_key(speaker: str) -> str:
    """発表者名をキャッシュキーへ直接含めず、固定長にする。"""
    digest = hashlib.sha256(speaker.encode('utf-8')).hexdigest()
    return f'related_event_details_v2_speaker_{digest}'


def recent_event_details_cache_key() -> str:
    return 'related_event_details_v2_recent'


# 記事の自動生成が管理する列。フォームの保存やフル保存では書き戻さない
# （開いていた画面・読み込んだ時の古い値で、キューが書いた値を消さない）
ARTICLE_CONTROL_FIELDS = (
    'article_generation_requested_at',
    'article_generation_attempts',
    'article_generation_deferrals',
    'article_generation_last_error',
    'article_generated_at',
    'article_source_video_id',
    'article_source_slide_name',
    'article_body_hash',
    'article_published_notified_at',
    'article_notification_pending_since',
    'video_article_announced_id',
)
# 記事の列。フル保存では、読み込んだ時から変えていなければ書かない（その間にキューが作った記事を戻さない）
ARTICLE_BODY_FIELDS = ('h1', 'contents', 'meta_description')
# 却下された発表の申請状態。記事の自動生成と、記事の公開の通知の対象外
REJECTED_STATUS = 'rejected'
# 動画と記事の公開を集会へ告知する発表の種別（LT と特別回。twitter の PRESENTATION_DETAIL_TYPES と同じ）
VIDEO_ARTICLE_DETAIL_TYPES = ('LT', 'SPECIAL')
# 動画と記事の告知は開催日からこの日数以内の発表だけ（告知の列を足す前に公開した昔の動画を流さないため）
VIDEO_ARTICLE_RECENT_DAYS = 30


def article_generation_request_values(now: Optional[datetime] = None) -> dict:
    """生成待ちの印を新しく付ける時の列の値。試行・見送りの回数とエラーは数え直す。"""
    return {
        'article_generation_requested_at': now or timezone.now(),
        'article_generation_attempts': 0,
        'article_generation_deferrals': 0,
        'article_generation_last_error': '',
    }

# 保存前の値を見るシグナル（event / ta_hub / twitter）が使う列。保存ごとに 1 回の SELECT で読む
PREVIOUS_VALUE_FIELDS = (
    'status', 'slide_url', 'youtube_url', 'slide_file', 'slide_source_file', 'speaker', 'theme', 'start_time',
    'duration', 'detail_type', 'event_id', 'event__date', 'event__community_id', 'article_consent', 'h1', 'contents',
    'article_source_video_id', 'deleted_at', 'thumbnail_image', 'updated_at',
)
_PREVIOUS_VALUES_NOT_LOADED = object()


SLIDE_FETCH_FIELDS = (
    'slide_source_file', 'slide_fetch_status', 'slide_fetch_error', 'slide_fetch_url',
    'slide_fetched_at', 'slide_source_page_count', 'slide_fetch_started_at', 'slide_fetch_attempts',
    'slide_generate_article_hash',
)


def slide_source_storage():
    from django.core.files.storage import storages
    return storages['slide_source']


def slide_source_upload_to(instance, filename):
    return f'slide-source/{uuid.uuid4().hex}.pdf'


def slide_file_upload_to(instance, filename):
    """スライドPDFを `slide/<uuid>.pdf` に正規化する。

    元のファイル名（個人情報や推測可能名を含む可能性）を公開URLに出さず、
    R2上での衝突も避ける。拡張子はストレージ側のContent-Type判定用に `.pdf` を強制。
    """
    ext = os.path.splitext(filename)[1].lower()
    if ext != '.pdf':
        ext = '.pdf'
    return f'slide/{uuid.uuid4().hex}{ext}'


def validate_pdf_file(value):
    """PDFファイルのバリデーション（拡張子 + マジックバイト検証）

    Args:
        value: アップロードされたファイルオブジェクト

    Raises:
        ValidationError: PDFファイルでない場合
    """
    if value:
        # 拡張子チェック
        if not value.name.lower().endswith('.pdf'):
            raise ValidationError('PDFファイルのみアップロード可能です。')

        # 拡張子偽装（.pdf だが実体はHTML/JSなど）を防ぐため、PDFのマジックナンバーを確認
        try:
            header = value.read(5)
            value.seek(0)
        except Exception:
            raise ValidationError('PDFファイルのみアップロード可能です。')

        if header != b'%PDF-':
            raise ValidationError('PDFファイルのみアップロード可能です。')

        # マジックバイト検証
        # filetypeライブラリが必要とする最小バイト数を読み取り
        header = value.read(262)
        value.seek(0)  # ファイルポインタをリセット

        kind = filetype.guess(header)
        if kind is None or kind.mime != 'application/pdf':
            raise ValidationError('有効なPDFファイルではありません。ファイルの内容を確認してください。')


class RecurrenceRule(models.Model):
    """定期イベントのルール"""
    FREQUENCY_CHOICES = [
        ('WEEKLY', '毎週'),
        ('MONTHLY_BY_DATE', '毎月（日付指定）'),
        ('MONTHLY_BY_WEEK', '毎月（第N曜日）'),
        ('OTHER', 'その他（自由記述）'),
    ]
    
    community = models.ForeignKey(Community, on_delete=models.CASCADE, related_name='recurrence_rules', verbose_name='集会', null=True, blank=True)
    frequency = models.CharField(max_length=20, choices=FREQUENCY_CHOICES, verbose_name='頻度')
    interval = models.IntegerField(default=1, verbose_name='間隔')  # 何週間/月ごとか
    week_of_month = models.IntegerField(null=True, blank=True, verbose_name='第N週')  # MONTHLY_BY_WEEKの場合
    custom_rule = models.TextField(null=True, blank=True, verbose_name='カスタムルール')  # OTHERの場合の自由記述
    start_date = models.DateField(null=True, blank=True, verbose_name='起点日',
                                  help_text='定期イベントの起点となる日付。隔週の場合はこの日付を基準に計算されます。')
    end_date = models.DateField(null=True, blank=True, verbose_name='終了日')
    # 冪等性保証用: generate_recurring_events 実行時、最後に生成完了した日付を記録する。
    # 既存の Event.objects.filter(...).exists() チェックで重複は防げているが、
    # 進捗トラッキングとリカバリ判断（どこまで生成済みか）を可視化するために保持する。
    last_generated_date = models.DateField(
        null=True,
        blank=True,
        verbose_name='最終生成日',
        help_text='最後にイベント生成した日付（冪等性保証・進捗トラッキング用）',
    )

    # 管理用フィールド
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = '定期ルール'
        verbose_name_plural = '定期ルール'
    
    def __str__(self):
        community_name = self.community.name if self.community else "未設定"
        if self.frequency == 'OTHER':
            return f"{community_name} - {self.custom_rule[:50]}..."
        return f"{community_name} - {dict(self.FREQUENCY_CHOICES).get(self.frequency, '')}"
    
    def is_occurrence_date(self, check_date):
        """指定された日付がこのルールに従う開催日かどうかを判定"""
        if not self.start_date:
            return True  # 起点日が設定されていない場合は常にTrue
        
        if self.end_date and check_date > self.end_date:
            return False  # 終了日を過ぎている場合はFalse
        
        if self.frequency == 'WEEKLY':
            # 曜日が一致しているかチェック
            if check_date.weekday() != self.start_date.weekday():
                return False
            
            # 起点日からの経過週数を計算
            days_diff = (check_date - self.start_date).days
            weeks_diff = days_diff // 7
            
            # intervalごとに開催されるかチェック
            return weeks_diff % self.interval == 0
        
        # その他の頻度の場合は現在の実装を維持
        return True
    
    def get_next_occurrence(self, after_date):
        """指定日以降の次回開催日を取得"""
        if not self.start_date:
            return None
        
        if self.frequency == 'WEEKLY':
            # 起点日の曜日を取得
            start_weekday = self.start_date.weekday()
            
            # after_dateを起点日の曜日に合わせる
            current_date = after_date
            while current_date.weekday() != start_weekday:
                current_date += timedelta(days=1)
            
            # 開催日になるまで進める
            while not self.is_occurrence_date(current_date):
                current_date += timedelta(days=7)
            
            return current_date
        
        return None
    
    def delete_future_events(self, delete_from_date=None):
        """この定期ルールに関連する未来のイベントを削除
        
        Args:
            delete_from_date: この日付以降のイベントを削除（指定しない場合は今日以降）
        
        Returns:
            削除されたイベント数
        """
        if delete_from_date is None:
            delete_from_date = timezone.now().date()
        
        # このルールに関連するマスターイベントを取得
        master_events = Event.objects.filter(
            recurrence_rule=self,
            is_recurring_master=True
        )
        
        deleted_count = 0
        
        for master_event in master_events:
            # マスターイベント自体が未来の場合
            if master_event.date >= delete_from_date:
                # マスターイベントとその全てのインスタンスを削除
                instance_count = master_event.recurring_instances.count()
                master_event.delete()  # カスケード削除でインスタンスも削除される
                deleted_count += instance_count + 1
            else:
                # マスターイベントは過去だが、インスタンスに未来のものがある場合
                future_instances = master_event.recurring_instances.filter(
                    date__gte=delete_from_date
                )
                deleted_count += future_instances.count()
                future_instances.delete()
        
        return deleted_count
    
    def delete(self, *args, **kwargs):
        """定期ルールを削除する際のカスタム処理
        
        delete_future_events: 未来のイベントも削除するかどうか（デフォルト：True）
        """
        delete_future_events = kwargs.pop('delete_future_events', True)
        
        if delete_future_events:
            deleted_count = self.delete_future_events()
            logger.info(
                "Deleted %s future events related to this recurrence rule.",
                deleted_count,
            )
        
        super().delete(*args, **kwargs)


class Event(models.Model):
    community = models.ForeignKey(Community, on_delete=models.CASCADE, related_name='events', verbose_name='集会')
    date = models.DateField('開催日', db_index=True)
    start_time = models.TimeField('開始時刻', default='22:00')
    duration = models.IntegerField('開催時間（分）', default=60)
    weekday = models.CharField('曜日', max_length=5, choices=WEEKDAY_CHOICES, blank=True)
    google_calendar_event_id = models.CharField('GoogleカレンダーイベントID', max_length=255, blank=True, null=True)

    # 定期イベント関連フィールド
    recurrence_rule = models.ForeignKey(RecurrenceRule, null=True, blank=True, on_delete=models.SET_NULL, verbose_name='定期ルール')
    is_recurring_master = models.BooleanField(default=False, verbose_name='定期イベントの親')
    recurring_master = models.ForeignKey('self', null=True, blank=True, on_delete=models.CASCADE, related_name='recurring_instances', verbose_name='親イベント')

    # LT申請機能
    accepts_lt_application = models.BooleanField('LT申し込み受付', default=True)

    class Meta:
        verbose_name = 'イベント'
        verbose_name_plural = 'イベント'
        db_table = 'event'
        constraints = [
            models.UniqueConstraint(
                fields=['community', 'date', 'start_time'],
                name='event_unique_community_date_start_time',
            ),
        ]

    def __str__(self):
        return f"{self.community.name} - {self.date} - {self.start_time}"

    @property
    def end_time(self):
        start_datetime = datetime.combine(self.date, self.start_time)
        end_datetime = start_datetime + timedelta(minutes=self.duration)
        return end_datetime.time()
    
    @property
    def is_recurring_instance(self):
        """定期イベントのインスタンスかどうか"""
        return self.recurring_master is not None
    
    @property
    def start_at(self):
        """開始日時"""
        if self.start_time:
            return datetime.combine(self.date, self.start_time)
        return datetime.combine(self.date, datetime.min.time())


class EventOccurrenceTombstone(models.Model):
    """ユーザーが削除・移動した定期イベントの開催日を記録する。"""

    class Reason(models.TextChoices):
        DELETED = 'deleted', '削除'
        RESCHEDULED = 'rescheduled', '日付移動'

    community = models.ForeignKey(
        Community,
        on_delete=models.CASCADE,
        related_name='event_occurrence_tombstones',
        verbose_name='集会',
    )
    date = models.DateField('元の開催日')
    original_start_time = models.TimeField('元の開始時刻')
    reason = models.CharField('理由', max_length=16, choices=Reason.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'event_occurrence_tombstone'
        constraints = [
            models.UniqueConstraint(
                fields=['community', 'date'],
                name='event_tombstone_unique_community_date',
            ),
        ]

    def __str__(self):
        return f"{self.community.name} - {self.date} ({self.get_reason_display()})"


class EventDetailQuerySet(models.QuerySet):
    """QuerySet レベルで ``.delete()`` を soft delete に倒す。

    ``EventDetail.objects.filter(...).delete()`` のような既存コードを
    ハードコードのまま soft delete 化するためのフック。物理削除したい場合は
    ``hard_delete()`` を呼ぶか、``all_objects`` 側を経由する。
    """

    def published(self):
        return self.filter(status='approved')

    def delete(self):
        # update() は save() を発火させない高速 UPDATE。auto_now を伴う
        # updated_at は明示的に揃え、復元時の操作とも整合させる。
        now = timezone.now()
        target_ids = list(self.values_list('pk', flat=True))
        if not target_ids:
            return 0
        with transaction.atomic():
            updated = EventDetail.all_objects.filter(
                pk__in=target_ids,
                deleted_at__isnull=True,
            ).update(deleted_at=now, updated_at=now)
            if updated:
                review_detail_ids = list(
                    RecordingReviewItem.objects.filter(event_detail_id__in=target_ids)
                    .order_by('event_detail_id')
                    .values_list('event_detail_id', flat=True)
                )
                if review_detail_ids:
                    from event.services.recording_ops.revocation import revoke_recording_for_detail
                    for detail_id in review_detail_ids:
                        revoke_recording_for_detail(detail_id)
        return updated

    def hard_delete(self):
        return super().delete()

    def restore(self):
        now = timezone.now()
        target_ids = list(
            self.filter(deleted_at__isnull=False).values_list('pk', flat=True)
        )
        if not target_ids:
            return 0
        updated = EventDetail.all_objects.filter(
            pk__in=target_ids,
            deleted_at__isnull=False,
        ).update(deleted_at=None, updated_at=now)
        if updated:
            from twitter.signals import sync_presentation_tweet_for_restored_detail
            for detail in EventDetail.objects.filter(
                pk__in=target_ids,
            ).select_related('event', 'event__community'):
                sync_presentation_tweet_for_restored_detail(detail)
        return updated


class EventDetailManager(models.Manager):
    """生存中（soft delete されていない）EventDetail のみを返すマネージャ。

    既存コード（views / API / 集計）の ``EventDetail.objects.filter(...)`` の挙動を
    変えないために、デフォルトマネージャの段階で ``deleted_at IS NULL`` で絞る。
    削除済みレコードを含めたい場合は ``EventDetail.all_objects`` を使う。
    """

    def get_queryset(self):
        return EventDetailQuerySet(self.model, using=self._db).filter(deleted_at__isnull=True)

    def published(self):
        return self.get_queryset().published()


class EventDetailAllManager(models.Manager):
    """削除済みを含む全 EventDetail を返すマネージャ。

    QuerySet レベルでの ``.delete()`` も soft delete として動作するよう
    EventDetailQuerySet を使用する。本当に物理削除したい場合は
    ``EventDetail.all_objects.filter(...).hard_delete()`` を呼ぶ。
    """

    def get_queryset(self):
        return EventDetailQuerySet(self.model, using=self._db)


class EventDetail(models.Model):
    TYPE_CHOICES = [
        ('LT', '発表'),
        ('SPECIAL', '特別企画'),
        ('BLOG', 'ブログ'),
    ]

    STATUS_CHOICES = [
        ('draft', '下書き（公開前）'),
        ('pending', '承認待ち'),
        ('approved', '承認済み'),
        ('rejected', '却下'),
    ]

    class ArticleConsent(models.TextChoices):
        """発表者本人が選ぶ、発表の記事化の可否。"""

        UNANSWERED = 'unanswered', '未回答'
        OK = 'ok', '記事化 OK（スライド画像の掲載を含む）'
        NG = 'ng', '記事化 NG'

    class SlideFetchStatus(models.TextChoices):
        EMPTY = '', '未登録'
        PENDING = 'pending', '読み込み待ち'
        FETCHING = 'fetching', '読み込み中'
        SUCCESS = 'success', 'PDF 読み込み済み'
        FAILED = 'failed', '読み込み失敗'

    class ArticleState(models.TextChoices):
        """記事の書き手。自動生成で上書きしてよいかの判定に使う（保存はしない）。"""

        NONE = 'none', '未生成'
        AUTO = 'auto', '自動生成のまま'
        MANUAL = 'manual', '手動で作成・編集済み'

    created_at = models.DateTimeField('作成日時', auto_now_add=True)
    updated_at = models.DateTimeField('更新日時', auto_now=True)
    # NULL = 生存。タイムスタンプ入り = soft delete 済み。
    # 関連する TweetQueue / analytics を孤立させずに残し、復元できるようにする。
    deleted_at = models.DateTimeField('削除日時', null=True, blank=True, db_index=True)
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name='details', verbose_name='イベント')
    detail_type = models.CharField('タイプ', max_length=10, choices=TYPE_CHOICES, default='LT', db_index=True)
    start_time = models.TimeField('開始時刻', default='22:00', db_index=True)
    duration = models.IntegerField('発表の持ち時間（分）', default=30)
    youtube_url = models.URLField('YouTube URL', blank=True, null=True)
    slide_url = models.URLField('スライド URL', blank=True, null=True)
    slide_file = models.FileField('スライド', blank=True, null=True, upload_to=slide_file_upload_to, validators=[validate_pdf_file])
    slide_source_file = models.FileField(
        '記事に使う PDF', blank=True, null=True, storage=slide_source_storage,
        upload_to=slide_source_upload_to, validators=[validate_pdf_file],
    )
    slide_fetch_status = models.CharField(max_length=10, choices=SlideFetchStatus.choices, blank=True, default='', db_default='', db_index=True)
    slide_fetch_error = models.CharField(max_length=32, blank=True, default='', db_default='')
    slide_fetch_url = models.URLField(blank=True, default='', db_default='')
    slide_fetched_at = models.DateTimeField(blank=True, null=True)
    slide_source_page_count = models.PositiveIntegerField(blank=True, null=True)
    slide_fetch_started_at = models.DateTimeField(blank=True, null=True)
    slide_fetch_attempts = models.PositiveIntegerField(default=0, db_default=0)
    # 保存時に記事の生成を頼まれ、PDF の読み込みを待っている。頼まれた時の記事のハッシュを持つ。
    slide_generate_article_hash = models.CharField(max_length=64, blank=True, default='', db_default='')
    thumbnail_image = models.ImageField(
        'サムネイル画像',
        blank=True,
        null=True,
        upload_to='thumbnail/',
        help_text='記事ページの上部に表示する画像',
    )
    speaker = models.CharField('発表者', max_length=200, blank=True, default='',
                               help_text="VRChat表示名が望ましい。ただし、表記揺れはそのうち勝手に調整します",
                               db_index=True)
    theme = models.CharField('テーマ', max_length=100, blank=True, default='', db_index=True)
    h1 = models.CharField('タイトル(H1)', max_length=255, blank=True, default='', db_index=True)
    contents = models.TextField('内容', blank=True, default='')
    meta_description = models.CharField(
        'メタディスクリプション', max_length=255, blank=True, default='')

    cached_transcript = models.TextField(
        blank=True,
        default='',
        help_text='YouTube字幕のキャッシュ（ブログ再生成時のAPI再取得防止）',
    )
    cached_transcript_video_id = models.CharField(max_length=32, blank=True, default='')

    # LT申請関連フィールド
    status = models.CharField(
        '申請状態', max_length=10, choices=STATUS_CHOICES, default='approved', db_index=True
    )
    source_url = models.URLField('元の投稿 URL', blank=True, default='', db_default='')
    source = models.CharField('登録経路', max_length=50, blank=True, default='', db_default='')
    applicant = models.ForeignKey(
        'user_account.CustomUser', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='lt_applications', verbose_name='申請者'
    )
    rejection_reason = models.TextField('却下理由', blank=True, default='')
    additional_info = models.TextField(
        '追加情報',
        blank=True,
        default='',
        help_text='登壇者が入力した追加情報'
    )

    # 選択肢の正本は community.constants（集会の撮影ステータスの初期値と共有するため）。
    RecordingPolicy = RecordingPolicy

    # 自動撮影の可否。API で公開し、録画ツールがこの値を見て撮影・公開を判断する。
    # db_default: migration 適用後もしばらく動く旧リビジョンの INSERT（列を知らない）を通すため
    recording_policy = models.CharField(
        '撮影',
        max_length=20,
        choices=RecordingPolicy.choices,
        default=RecordingPolicy.PUBLIC,
        db_default=RecordingPolicy.PUBLIC,
    )

    # 記事化の同意。発表者本人だけが選ぶ。既存行は「未回答」で、今までどおり記事を表示し自動生成はしない。
    # 以下の NOT NULL 列の db_default も、migration 適用後に動く旧リビジョンの INSERT を通すため
    article_consent = models.CharField(
        '記事化',
        max_length=16,
        choices=ArticleConsent.choices,
        default=ArticleConsent.UNANSWERED,
        db_default=ArticleConsent.UNANSWERED,
    )
    # 記事の自動生成の待ち行列。NULL = 待ちなし。この時刻を過ぎたものから処理する
    # （処理中は締切、失敗時は次の再試行の時刻が入る）
    article_generation_requested_at = models.DateTimeField(
        '記事の生成待ち', null=True, blank=True, db_index=True,
    )
    article_generation_attempts = models.PositiveSmallIntegerField(
        '記事の生成の試行回数', default=0, db_default=0,
    )
    # 字幕が付くのを待って見送った回数。失敗の回数（attempts）とは分けて数える
    article_generation_deferrals = models.PositiveSmallIntegerField(
        '記事の生成の字幕待ちの回数', default=0, db_default=0,
    )
    article_generation_last_error = models.CharField(
        '記事の生成の最後のエラー', max_length=255, blank=True, default='', db_default='',
    )
    # 生成した記事の記録。本文のハッシュが今の本文と違えば、手動で編集されたとみなす
    article_generated_at = models.DateTimeField('記事の生成日時', null=True, blank=True)
    article_source_video_id = models.CharField(
        '記事の生成元の動画 ID', max_length=32, blank=True, default='', db_default='',
    )
    article_source_slide_name = models.CharField(
        '記事の生成元の PDF', max_length=255, blank=True, default='', db_default='',
    )
    article_body_hash = models.CharField(
        '記事の本文のハッシュ', max_length=64, blank=True, default='', db_default='',
    )
    # 自動生成した記事を発表者に知らせた日時。知らせるのは最初の 1 回だけ（作り直しでは送らない）
    article_published_notified_at = models.DateTimeField('記事の公開を知らせた日時', null=True, blank=True)
    # 発表終了前のため記事公開のお知らせを待機している印（NULL は待ちなし）
    article_notification_pending_since = models.DateTimeField(
        '記事の公開通知待ち開始日時', null=True, blank=True, db_index=True,
    )
    # 動画と記事の公開を集会へ告知した動画 ID。同じ動画は 1 回だけ告知する（作り直し・付け直しでは送らない）
    video_article_announced_id = models.CharField(
        '動画と記事を告知した動画 ID', max_length=32, blank=True, default='', db_default='',
    )

    # soft delete 用マネージャ。`objects` は既存挙動互換（生存のみ）、
    # `all_objects` は削除済みを含む全件。Django は宣言順の最初の Manager を
    # default_manager として扱うため、`objects` を先に置く。
    objects = EventDetailManager()
    all_objects = EventDetailAllManager()

    class Meta:
        verbose_name = 'イベント詳細'
        verbose_name_plural = 'イベント詳細'
        db_table = 'event_detail'
        indexes = [
            models.Index(fields=['event', 'start_time']),
            models.Index(fields=['event', '-start_time']),
            models.Index(fields=['detail_type']),
        ]

    def __str__(self):
        return f"{self.event} - {self.theme} - {self.speaker}"

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._remember_article_body()
        return instance

    def refresh_from_db(self, *args, **kwargs):
        super().refresh_from_db(*args, **kwargs)
        self._remember_article_body()

    def _remember_article_body(self) -> None:
        """読み込んだ時（保存した時）の記事の列の値を覚える。読み込んでいない列は覚えない。"""
        source = self.__dict__.get('slide_source_file')
        self._loaded_slide_source_name = getattr(source, 'name', source) or ''
        self._loaded_article_body = {
            name: self.__dict__[name] for name in ARTICLE_BODY_FIELDS if name in self.__dict__
        }

    def save(self, *args, **kwargs):
        if self._is_full_update(kwargs):
            kwargs['update_fields'] = self._update_fields_for_full_save()
        # 保存前の値は保存ごとに 1 回だけ読み、pre_save の各シグナルで使い回す
        self._previous_values = _PREVIOUS_VALUES_NOT_LOADED
        try:
            with transaction.atomic():
                if not getattr(self, '_vket_publication_sync', False):
                    fields = kwargs.get('update_fields')
                    if fields is None or {'theme', 'speaker', 'duration', 'start_time', 'event', 'deleted_at'}.intersection(fields):
                        from vket.application_link import lock_linked_detail
                        lock_linked_detail(self)
                super().save(*args, **kwargs)
        finally:
            self._previous_values = None
        self._remember_article_body()

    def _is_full_update(self, kwargs) -> bool:
        """既存の行を update_fields 無しで保存するか（承認・管理画面・API・Vket の公開など）。"""
        return (
            kwargs.get('update_fields') is None
            and not kwargs.get('force_insert')
            and not self._state.adding
            and self.pk is not None
        )

    def _update_fields_for_full_save(self) -> list[str]:
        """フル保存で書く列。生成管理の列と、読み込んだ時から変えていない記事の列は書かない。

        LLM の生成やキューを待つ間に読み込んだ古いインスタンスを保存しても、その間にキューが書いた
        生成管理の列や記事を古い値で戻さないため。読み込んでいない（遅延）列も Django と同じく書かない。
        """
        loaded = getattr(self, '_loaded_article_body', None) or {}
        skipped = set(ARTICLE_CONTROL_FIELDS) | set(SLIDE_FETCH_FIELDS[1:])
        source = self.__dict__.get('slide_source_file')
        source_name = getattr(source, 'name', source) or ''
        if getattr(self, '_loaded_slide_source_name', None) == source_name:
            skipped.add('slide_source_file')
        skipped.update(name for name, value in loaded.items() if getattr(self, name) == value)
        deferred = self.get_deferred_fields()
        return [
            field.name for field in self._meta.concrete_fields
            if not field.primary_key and field.name not in skipped and field.attname not in deferred
        ]

    def previous_values(self) -> dict:
        """保存前の DB の値（``PREVIOUS_VALUE_FIELDS``）。新規や行が無い時は空の dict。

        pre_save のシグナルから呼ぶ。保存の途中では 1 回だけ問い合わせて使い回す。
        """
        cached = getattr(self, '_previous_values', None)
        if cached is not None and cached is not _PREVIOUS_VALUES_NOT_LOADED:
            return cached
        values = {}
        if self.pk is not None:
            values = EventDetail.objects.filter(pk=self.pk).values(*PREVIOUS_VALUE_FIELDS).first() or {}
        if cached is _PREVIOUS_VALUES_NOT_LOADED:
            self._previous_values = values
        return values

    @classmethod
    def fields_without_article_control(cls) -> list[str]:
        """記事の自動生成が管理する列を除いた列名。フォームの保存の ``update_fields`` に使う。"""
        return [
            field.name for field in cls._meta.concrete_fields
            if not field.primary_key and field.name not in ARTICLE_CONTROL_FIELDS
        ]

    def soft_delete(self):
        """deleted_at を現在時刻でマークする（論理削除）。

        既存の ``post_delete`` ハンドラ（キャッシュ無効化・リマインダー同期等）が
        UI からの「消えたように見える」状態に追従するよう、論理削除でも post_delete
        シグナルを発火させる。物理削除しないため Django 標準の post_delete は
        送られないので、手動で送る。
        """
        from django.db.models.signals import post_delete

        self.deleted_at = timezone.now()
        self.save(update_fields=['deleted_at'])
        post_delete.send(sender=type(self), instance=self, using=self._state.db)

    def restore(self):
        """論理削除を取り消し、生存状態に戻す。"""
        self.deleted_at = None
        self.save(update_fields=['deleted_at'])

    def delete(self, using=None, keep_parents=False):
        """既存コードの ``instance.delete()`` を soft delete に置き換える。

        物理削除が本当に必要な場合は ``hard_delete()`` を明示的に呼ぶこと。
        """
        self.soft_delete()

    def hard_delete(self, using=None, keep_parents=False):
        """物理削除（DB から行を消す）を行う。

        通常は使わない。マイグレーション・データ移行・管理コマンドで
        本当に row を消したい場合のみ使用する。
        """
        return super().delete(using=using, keep_parents=keep_parents)

    @property
    def title(self):
        """画面に出すタイトル。記事化 NG の発表は記事のタイトル（h1）を使わずテーマにする。"""
        if self.h1 and not self.is_article_ng:
            return self.h1
        return self.theme

    @property
    def end_at(self) -> datetime:
        event_start = datetime.combine(self.event.date, self.event.start_time)
        detail_start = datetime.combine(self.event.date, self.start_time)
        if event_start - detail_start > timedelta(hours=12):
            detail_start += timedelta(days=1)
        return timezone.make_aware(
            detail_start, timezone.get_default_timezone(),
        ) + timedelta(minutes=self.duration)

    def is_presentation_ended(self, now: datetime | None = None) -> bool:
        return (now or timezone.now()) >= self.end_at

    @property
    def end_time(self):
        start_datetime = datetime.combine(self.event.date, self.start_time)
        end_datetime = start_datetime + timedelta(minutes=self.duration)
        return end_datetime.time()

    @property
    def video_id(self) -> Optional[str]:
        """YouTube の動画 ID。Discord のメッセージリンクなど YouTube 以外の URL では None。"""
        return youtube_video_id(self.youtube_url)

    @property
    def recording_policy_display_label(self) -> str:
        """表示用のボット撮影設定ラベル。旧値 allowed も分かりやすい表記で返す。"""
        return RECORDING_POLICY_DISPLAY_LABELS.get(
            self.recording_policy,
            self.get_recording_policy_display(),
        )

    @classmethod
    def materials_q(cls) -> models.Q:
        """記事・動画・スライドのいずれかを持つ発表を選ぶ Q を返す。

        発表一覧の既定表示（「資料あり」）と ``has_materials`` の判定を
        同じ定義に揃えるため、条件はここだけで定義する。記事化 NG の記事は表示しないので数えない。
        """
        return (
            (models.Q(contents__gt='') & ~models.Q(article_consent=cls.ArticleConsent.NG))
            | (models.Q(youtube_url__isnull=False) & ~models.Q(youtube_url=''))
            | (models.Q(slide_url__isnull=False) & ~models.Q(slide_url=''))
            | (models.Q(slide_file__isnull=False) & ~models.Q(slide_file=''))
        )

    @classmethod
    def video_q(cls) -> models.Q:
        """YouTube の動画がある発表を選ぶ Q を返す（発表一覧の「動画あり」）。

        youtube_url には Discord のメッセージリンクも入るので、ホスト名で YouTube だけに絞る。
        """
        # shortcut: ホスト名だけで見るのでチャンネル URL なども通る。誤って混ざる例が出たら video_id を列に持たせる
        return models.Q(
            youtube_url__iregex=r'^(https?://)?([a-z0-9-]+\.)*(youtube\.com|youtube-nocookie\.com|youtu\.be)(:[0-9]+)?([/?#]|$)'
        )

    @property
    def has_materials(self) -> bool:
        """``materials_q()`` と同じ条件をインスタンス側で判定する。"""
        return bool(self.has_article or self.youtube_url or self.slide_url or self.slide_file)

    @property
    def has_article(self) -> bool:
        """表示できる記事の本文があるか。記事化 NG の発表は本文があっても False。"""
        return bool(self.contents) and not self.is_article_ng

    @property
    def visible_meta_description(self) -> str:
        """画面に出してよい記事の要約（meta_description）。記事化 NG の発表は空文字。"""
        return '' if self.is_article_ng else (self.meta_description or '')

    def get_excerpt(self, length: int = EXCERPT_LENGTH) -> str:
        """一覧カードに出す抜粋テキストを返す。

        ``meta_description`` があればそれを優先し、無ければ ``contents`` から
        Markdown 記号を落として組み立てる。``convert_markdown`` は重いので使わない。

        Args:
            length: 最大文字数。超える場合は末尾を ``…`` に置き換える。

        Returns:
            抜粋文字列。素材が無い時と、記事化 NG の発表は空文字。
        """
        if self.is_article_ng:
            return ''
        source = (self.meta_description or '').strip()
        if not source:
            source = _strip_markdown(self.contents or '')
        if len(source) <= length:
            return source
        return source[:length - 1].rstrip() + '…'

    @property
    def is_article_ng(self) -> bool:
        """発表者が記事化を NG にしているか。NG なら記事を生成も表示もしない。"""
        return self.article_consent == self.ArticleConsent.NG

    @property
    def article_pdf(self):
        """記事の入力用 PDF。公開用の URL には使わない。"""
        # 読み込んだ後に API や管理画面でリンクだけ変わった時、その PDF は今のリンクの中身ではない。
        outdated = self.slide_fetch_url and self.slide_fetch_url != (self.slide_url or '')
        if self.slide_source_file and not outdated:
            return self.slide_source_file
        return self.slide_file

    @property
    def slide_service(self):
        from event.services.slide_source import slide_service
        return slide_service(self.slide_url)

    @property
    def slide_service_label(self):
        from event.services.slide_source import SLIDE_SERVICE_LABELS
        return SLIDE_SERVICE_LABELS.get(self.slide_service, '')

    @property
    def can_auto_generate_article(self) -> bool:
        """記事の自動生成の対象か（判定は ``is_auto_generation_target``）。"""
        return self.is_auto_generation_target(
            detail_type=self.detail_type,
            article_consent=self.article_consent,
            status=self.status,
            deleted_at=self.deleted_at,
            has_slide=bool(self.article_pdf),
            youtube_url=self.youtube_url,
        )

    @property
    def slide_generate_requested(self) -> bool:
        """読み込み後の生成を頼まれていて、頼まれた時から記事が変わっていないか。"""
        return bool(self.slide_generate_article_hash) and (
            self.slide_generate_article_hash == self.current_article_hash()
        )

    @property
    def slide_generate_waiting(self) -> bool:
        """生成の依頼が PDF の読み込みを待っているか。読み込めなかった後は待たない。"""
        return self.slide_generate_requested and self.slide_fetch_status in (
            self.SlideFetchStatus.PENDING, self.SlideFetchStatus.FETCHING,
        )

    @property
    def can_generate_in_queue(self) -> bool:
        """キューが記事を作ってよいか。頼まれた発表は、記事化が未回答でも保存時の生成と同じく作る。"""
        if not self.slide_generate_requested or self.is_article_ng:
            return self.can_auto_generate_article
        return self.is_auto_generation_target(
            detail_type=self.detail_type,
            article_consent=self.ArticleConsent.OK,
            status=self.status,
            deleted_at=self.deleted_at,
            has_slide=bool(self.article_pdf),
            youtube_url=self.youtube_url,
        )

    @classmethod
    def is_auto_generation_target(cls, *, detail_type, article_consent, status, deleted_at,
                                  has_slide: bool, youtube_url) -> bool:
        """記事化 OK の発表で、却下・削除されておらず、YouTube 動画か PDF があるか。

        保存前の値（``previous_values``）でも同じ判定をするため、列の値を受け取る。
        youtube_url が Discord のメッセージリンクの時は字幕が取れないので、動画ありとは数えない。
        """
        return (
            detail_type == 'LT'
            and article_consent == cls.ArticleConsent.OK
            and status in ('pending', 'approved')
            and deleted_at is None
            and bool(has_slide or youtube_video_id(youtube_url))
        )

    @classmethod
    def article_notifiable_q(cls) -> models.Q:
        """記事の公開を発表者に知らせてよい発表（記事化 OK で、却下も論理削除もされていない）。

        通知日時を入れる UPDATE の条件に使い、知らせる直前に NG・却下・削除へ変わった発表には送らない。
        同意・申請状態・削除の条件は ``is_auto_generation_target`` と揃える。
        """
        return (
            models.Q(article_consent=cls.ArticleConsent.OK, deleted_at__isnull=True)
            & models.Q(status__in=('pending', 'approved'))
        )

    def video_article_ready(self) -> bool:
        """動画と記事の公開を集会へ告知してよい状態か。

        開催日から VIDEO_ARTICLE_RECENT_DAYS 日以内の承認済みの LT・特別回で、記事化してよく（行を読み直して判定）、動画と空でない記事があり、
        記事が今の動画から作ったものか手動の記事の時に真。真なら既存の記事公開の Discord は送らない。
        """
        video_id = self.video_id
        if self.status != 'approved' or self.detail_type not in VIDEO_ARTICLE_DETAIL_TYPES or not video_id:
            return False
        if self.event.date < timezone.localdate() - timedelta(days=VIDEO_ARTICLE_RECENT_DAYS):
            return False
        state = self.article_state()
        if state == self.ArticleState.NONE:
            return False
        if self.article_source_video_id != video_id and state != self.ArticleState.MANUAL:
            return False
        return EventDetail.all_objects.filter(self.article_notifiable_q(), pk=self.pk).exists()

    def article_state(self) -> str:
        """今の記事が未生成・自動生成のまま・手動で作成/編集済みのどれかを返す。

        タイトルも本文も空なら、ハッシュが残っていても未生成（空にした記事も自動で作り直せる）。
        要約は空かどうかの判定に入れない（要約の欄が無い編集画面でも、記事を空にして作り直せるように）。
        ハッシュが無いのに本文がある記事（この機能より前の記事や手書きの記事）は、
        自動で上書きしないよう手動扱いにする。
        """
        if article_is_empty(self.h1, self.contents):
            return self.ArticleState.NONE
        if self.article_body_hash and self.current_article_hash() == self.article_body_hash:
            return self.ArticleState.AUTO
        return self.ArticleState.MANUAL

    def current_article_hash(self) -> str:
        """今の記事の 3 列（タイトル・本文・要約）のハッシュ。"""
        return article_body_hash(self.h1, self.contents, self.meta_description)

    def article_sources(self) -> tuple[str, str]:
        """今ある生成の入力（動画 ID と PDF の保存名）を返す。無い方は空文字。"""
        slide_name = self.article_pdf.name if self.article_pdf else ''
        return self.video_id or '', slide_name or ''

    def record_generated_article(self, used_sources: Optional[tuple[str, str]] = None,
                                 generated_at=None) -> list[str]:
        """今の本文を生成した記事として記録し、生成待ちの印を外す。

        Args:
            used_sources: 生成に中身を使えた入力（動画 ID, PDF の保存名）。字幕が取れなかった動画は空文字にする。
                省略時は今ある入力をそのまま記録する。
            generated_at: 生成日時。省略時は現在時刻。

        Returns:
            変更した列名。``save(update_fields=...)`` に渡す（フル保存では生成管理の列は書かれない）。
        """
        sources = used_sources if used_sources is not None else self.article_sources()
        fields = self.record_generated_body(sources=sources, generated_at=generated_at)
        self.article_generation_requested_at = None
        self.article_generation_attempts = 0
        self.article_generation_deferrals = 0
        self.article_generation_last_error = ''
        return [
            *fields,
            'article_generation_requested_at',
            'article_generation_attempts',
            'article_generation_deferrals',
            'article_generation_last_error',
        ]

    def record_generated_body(self, sources: tuple[str, str] = ('', ''), generated_at=None) -> list[str]:
        """今の本文を自動生成の記事として記録する。生成待ちの印には触らない。

        生成している間に動画・PDF が変わった時は、生成元を空のまま記録する。記事は自動生成のまま
        （手動扱いにしてキューを止めない）で、生成元が今の入力と合わないので、キューが新しい入力で作り直す。

        Returns:
            変更した列名。
        """
        self.article_source_video_id, self.article_source_slide_name = sources
        self.article_body_hash = self.current_article_hash()
        self.article_generated_at = generated_at or timezone.now()
        return [
            'article_source_video_id',
            'article_source_slide_name',
            'article_body_hash',
            'article_generated_at',
        ]


class MaterialUploadReminderLog(models.Model):
    """発表資料アップロード依頼の送信・除外結果を記録する。"""

    class Status(models.TextChoices):
        SENT = "sent", "送信済み"
        SKIPPED_BY_NOTE = "skipped_by_note", "備考で除外"

    class DiscordDMStatus(models.TextChoices):
        SENDING = "sending", "送信中"
        SENT = "sent", "送信済み"
        FORBIDDEN = "forbidden", "受信不可"
        FAILED = "failed", "送信失敗"

    event_detail = models.OneToOneField(
        EventDetail,
        on_delete=models.CASCADE,
        related_name="material_upload_reminder_log",
        verbose_name="イベント詳細",
    )
    status = models.CharField("状態", max_length=30, choices=Status.choices, db_index=True)
    reason = models.TextField("理由", blank=True, default="")
    matched_intent = models.CharField("一致した意図", max_length=100, blank=True, default="")
    confidence = models.CharField("信頼度", max_length=20, blank=True, default="")
    sent_at = models.DateTimeField("送信日時", null=True, blank=True)
    discord_dm_status = models.CharField(
        # 旧リビジョンが列を知らずに INSERT しても通るよう、DB 側にも既定値を持たせる。
        "Discord DM の状態", max_length=20, choices=DiscordDMStatus.choices, blank=True, default="", db_default=""
    )
    discord_dm_sent_at = models.DateTimeField("Discord DM 送信日時", null=True, blank=True)
    follow_up_sent_at = models.DateTimeField("1週間後リマインド送信日時", null=True, blank=True, db_index=True)
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        verbose_name = "発表資料アップロード依頼ログ"
        verbose_name_plural = "発表資料アップロード依頼ログ"
        db_table = "event_material_upload_reminder_log"


class RecordingReviewItem(models.Model):
    """撮影動画の編集プロキシ参照と EDL v1 状態を管理する。"""

    class ReviewStatus(models.TextChoices):
        UNRECORDED = "unrecorded", "未録画"
        PROCESSING = "processing", "処理中"
        NEEDS_REVIEW = "needs_review", "確認待ち"
        UNLISTED_SCHEDULED = "unlisted_scheduled", "限定公開で設定済み"
        PUBLISHED = "published", "公開済み"
        PRIVATE_FIXED = "private_fixed", "非公開確定"
        EXPIRED = "expired", "期限切れ"

    class YouTubePrivacy(models.TextChoices):
        UNLISTED = "unlisted", "限定公開"
        PRIVATE = "private", "非公開"
        PUBLIC = "public", "公開"

    event_detail = models.OneToOneField(
        EventDetail,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recording_review",
        verbose_name="イベント詳細",
    )
    proxy_r2_key = models.CharField("プロキシ動画 R2 キー", max_length=255, blank=True, default="")
    transcript_r2_key = models.CharField("文字起こし R2 キー", max_length=255, blank=True, default="")
    proxy_duration_sec = models.FloatField("プロキシ再生時間（秒）", null=True, blank=True)
    proxy_uploaded_at = models.DateTimeField("プロキシ登録日時", null=True, blank=True)
    proxy_expires_at = models.DateTimeField("プロキシ有効期限", null=True, blank=True)
    review_status = models.CharField(
        "レビュー状態",
        max_length=32,
        choices=ReviewStatus.choices,
        default=ReviewStatus.UNRECORDED,
        db_index=True,
    )
    edl_revision = models.PositiveIntegerField("EDL リビジョン", default=1)
    worker_synced_revision = models.PositiveIntegerField(
        "ワーカー同期済み EDL リビジョン",
        null=True,
        blank=True,
        default=None,
    )
    edl_json = models.JSONField("EDL v1 JSON", default=dict, blank=True)
    youtube_draft_video_id = models.CharField("YouTube 下書き動画 ID", max_length=32, blank=True, default="")
    pending_stop_video_ids = models.JSONField("停止待ち動画 ID 一覧", default=list, blank=True)
    compensating_stop_pending = models.BooleanField("保留中の補償公開停止あり", default=False)
    youtube_draft_privacy = models.CharField(
        "YouTube 下書き公開設定",
        max_length=16,
        choices=YouTubePrivacy.choices,
        blank=True,
        default="",
    )
    public_locked_at = models.DateTimeField("公開ロック日時", null=True, blank=True)
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        verbose_name = "録画レビュー項目"
        verbose_name_plural = "録画レビュー項目"
        db_table = "event_recording_review_item"

    def __str__(self) -> str:
        return f"RecordingReviewItem(detail={self.event_detail_id}, rev={self.edl_revision}, status={self.review_status})"

    def save(self, *args, **kwargs):
        if (
            self.review_status == self.ReviewStatus.PUBLISHED
            or self.youtube_draft_privacy == self.YouTubePrivacy.PUBLIC
        ) and self.public_locked_at is None:
            self.public_locked_at = timezone.now()
            update_fields = kwargs.get("update_fields")
            if update_fields is not None and "public_locked_at" not in update_fields:
                kwargs["update_fields"] = [*update_fields, "public_locked_at"]
        super().save(*args, **kwargs)

    @property
    def is_public_locked(self) -> bool:
        """YouTube 公開済みのため apply_edl による再差し替えを禁止するか。"""
        return (
            self.review_status == self.ReviewStatus.PUBLISHED
            or self.youtube_draft_privacy == self.YouTubePrivacy.PUBLIC
            or self.public_locked_at is not None
        )


class RecordingEditOrder(models.Model):
    """編集プロキシの確定指示を非同期ワーカーへ渡す排他キュー。"""

    class OrderType(models.TextChoices):
        APPLY_EDL = "apply_edl", "EDL 適用"
        STOP_PUBLISH = "stop_publish", "公開停止"
        REOPEN_REVIEW = "reopen_review", "確認待ちへ復帰"

    class Status(models.TextChoices):
        QUEUED = "queued", "待機中"
        RUNNING = "running", "処理中"
        SUCCEEDED = "succeeded", "完了"
        FAILED = "failed", "失敗"
        CANCELED = "canceled", "キャンセル"

    ACTIVE_STATUSES = (Status.QUEUED, Status.RUNNING)
    TERMINAL_STATUSES = (Status.SUCCEEDED, Status.FAILED, Status.CANCELED)

    review_item = models.ForeignKey(
        RecordingReviewItem,
        on_delete=models.CASCADE,
        related_name="edit_orders",
        verbose_name="録画レビュー項目",
    )
    event_detail = models.ForeignKey(
        EventDetail,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recording_edit_orders",
        verbose_name="イベント詳細",
    )
    order_type = models.CharField(
        "指示種別",
        max_length=24,
        choices=OrderType.choices,
        default=OrderType.APPLY_EDL,
        db_index=True,
    )
    target_video_id = models.CharField("対象動画 ID", max_length=32, blank=True, default="")
    base_revision = models.PositiveIntegerField("変更前リビジョン")
    target_revision = models.PositiveIntegerField("対象リビジョン")
    edl_snapshot = models.JSONField("EDL スナップショット", default=dict, blank=True)
    status = models.CharField(
        "状態",
        max_length=16,
        choices=Status.choices,
        default=Status.QUEUED,
        db_index=True,
    )
    # MySQL 8 は部分一意制約に非対応のため、進行中のみ `item:<review_item_id>` を入れ、
    # 終端状態で NULL に戻すことで SQLite/MySQL 双方で進行中 1 件の排他制約を DB レベルで保証する。
    active_lock_key = models.CharField(
        "アクティブ排他キー",
        max_length=64,
        null=True,
        blank=True,
        unique=True,
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recording_edit_orders",
        verbose_name="実行スタッフ",
    )
    result_video_id = models.CharField("結果動画 ID", max_length=32, blank=True, default="")
    error_message = models.TextField("エラーメッセージ", blank=True, default="")
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    started_at = models.DateTimeField("開始日時", null=True, blank=True)
    completed_at = models.DateTimeField("完了日時", null=True, blank=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        verbose_name = "録画編集確定キュー"
        verbose_name_plural = "録画編集確定キュー"
        db_table = "event_recording_edit_order"
        indexes = [
            models.Index(fields=["status", "created_at"]),
            models.Index(fields=["review_item", "created_at"]),
        ]

    def __str__(self) -> str:
        return (
            f"RecordingEditOrder(id={self.pk}, item={self.review_item_id}, "
            f"type={self.order_type}, target_rev={self.target_revision}, status={self.status})"
        )

    def save(self, *args, **kwargs):
        if self.status in self.ACTIVE_STATUSES:
            if self.review_item_id is not None:
                self.active_lock_key = f"item:{self.review_item_id}"
        else:
            self.active_lock_key = None

        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "status" in update_fields and "active_lock_key" not in update_fields:
            kwargs["update_fields"] = [*update_fields, "active_lock_key"]
        super().save(*args, **kwargs)


class RecordingOpsSnapshot(models.Model):
    """外部録画運用集計の統計スナップショットを保存する。"""

    schema_version = models.PositiveSmallIntegerField("スキーマバージョン", default=1)
    snapshot_at = models.DateTimeField("スナップショット日時")
    payload = models.JSONField("スナップショット JSON", default=dict)
    received_at = models.DateTimeField("受信日時", auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "録画運用スナップショット"
        verbose_name_plural = "録画運用スナップショット"
        db_table = "event_recording_ops_snapshot"
        ordering = ["-snapshot_at", "-id"]
        indexes = [
            models.Index(fields=["snapshot_at", "id"]),
        ]

    def __str__(self) -> str:
        return (
            f"RecordingOpsSnapshot(id={self.pk}, version={self.schema_version}, "
            f"snapshot_at={self.snapshot_at})"
        )
