# Create your models here.
from urllib.parse import urlparse

from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from django.db import transaction
from rest_framework import serializers

from community.constants import WEEKDAY_JP, WEEKDAY_ORDER as WEEKDAY_SORT_ORDER
from community.models import BotInstallation, Community, CommunityMember
from event.models import Event, EventDetail, RecurrenceRule, article_generation_request_values
from event.youtube_urls import youtube_video_id
from website.discord_delivery import select_community_discord_delivery
from vket.services import get_vket_collaboration_slug


def _extract_group_id(group_url):
    """group_url からVRChatグループIDを抽出する。

    vrc.group: パス直下のコード（例: VRCTS.5197）
    vrchat.com: grp_ で始まるセグメント（例: grp_ad1356bc-...）
    """
    if not group_url:
        return None
    parsed = urlparse(group_url)
    host = parsed.netloc.lower()
    segments = [s for s in parsed.path.split('/') if s]
    if not segments:
        return None
    if 'vrc.group' in host:
        return segments[0]
    if 'vrchat.com' in host:
        return next((s for s in segments if s.startswith('grp_')), None)
    return None


class DiscordCommunityMembershipSerializer(serializers.Serializer):
    id = serializers.IntegerField(source='community_id')
    name = serializers.CharField(source='community.name')
    role = serializers.ChoiceField(choices=CommunityMember.Role.choices)
    recording_allowed = serializers.BooleanField(source='community.recording_allowed')


class CommunityByDiscordSerializer(serializers.Serializer):
    discord_id = serializers.CharField()
    communities = DiscordCommunityMembershipSerializer(many=True)


class BotInstallationSerializer(serializers.ModelSerializer):
    community_id = serializers.IntegerField(read_only=True)
    webhook_configured = serializers.SerializerMethodField()
    hub_delivery = serializers.SerializerMethodField()

    def get_webhook_configured(self, obj) -> bool:
        return bool(obj.community.notification_webhook_url)

    @extend_schema_field(serializers.ChoiceField(choices=['bot', 'webhook', 'none']))
    def get_hub_delivery(self, obj):
        return select_community_discord_delivery(obj.community).kind

    class Meta:
        model = BotInstallation
        fields = ['id', 'community_id', 'status', 'guild_id', 'notification_channel_id',
                  'webhook_configured', 'hub_delivery']
        read_only_fields = fields


class CommunitySerializer(serializers.ModelSerializer):
    poster_image = serializers.SerializerMethodField()
    group_id = serializers.SerializerMethodField()
    start_time = serializers.TimeField(format='%H:%M')

    class Meta:
        model = Community
        fields = [
            'id', 'name', 'created_at', 'updated_at', 'start_time', 'duration', 'weekdays',
            'frequency', 'organizers', 'group_url', 'group_id', 'organizer_url', 'sns_url',
            'discord', 'twitter_hashtag', 'poster_image', 'description',
            'platform', 'tags', 'allow_poster_repost', 'recording_allowed'
        ]

    def get_poster_image(self, obj) -> str | None:
        if obj.poster_image:
            return obj.poster_image.url
        return None

    def get_group_id(self, obj) -> str | None:
        return _extract_group_id(obj.group_url)


@extend_schema_serializer(component_name='GatheringList')
class GatheringListSchemaSerializer(serializers.Serializer):
    """GatheringList の OpenAPI スキーマ定義。"""

    FIELD_DEFINITIONS = (
        ('ジャンル', serializers.CharField),
        ('曜日', serializers.CharField),
        ('イベント名', serializers.CharField),
        ('開始時刻', serializers.CharField),
        ('開催周期', serializers.CharField),
        ('主催・副主催', serializers.CharField),
        ('Join先', serializers.CharField),
        ('グループID', serializers.CharField),
        ('Discord', serializers.CharField),
        ('Twitter', serializers.CharField),
        ('ハッシュタグ', serializers.CharField),
        ('ポスター', serializers.URLField),
        ('イベント紹介', serializers.CharField),
        ('ポスター転載可', serializers.BooleanField),
    )

    def get_fields(self):
        fields = {}
        for field_name, field_class in self.FIELD_DEFINITIONS:
            field_kwargs = {'allow_null': True}
            if field_class is serializers.CharField:
                field_kwargs['allow_blank'] = True
            fields[field_name] = field_class(**field_kwargs)
        return fields


class GatheringListSerializer(GatheringListSchemaSerializer):
    """TaAGatheringListSys 向けの JSON 形式に変換する。"""

    GENRE_LABELS = {
        'tech': '技術系',
        'academic': '学術系',
    }
    # 曜日ラベル・並び順の正本は community.constants
    WEEKDAY_LABELS = WEEKDAY_JP
    WEEKDAY_ORDER = WEEKDAY_SORT_ORDER

    @classmethod
    def normalize_choice_list(cls, value):
        if isinstance(value, list):
            return value
        if isinstance(value, tuple):
            return list(value)
        if isinstance(value, str):
            return [value] if value else []
        return []

    @classmethod
    def get_primary_weekday_code(cls, value):
        weekdays = cls.normalize_choice_list(value)
        return weekdays[0] if weekdays else 'Other'

    @classmethod
    def get_weekday_sort_index(cls, value):
        weekday = cls.get_primary_weekday_code(value)
        return cls.WEEKDAY_ORDER.get(weekday, cls.WEEKDAY_ORDER['Other'])

    def to_representation(self, instance):
        tags = self.normalize_choice_list(instance.tags)
        genre = (
            self.GENRE_LABELS['tech']
            if 'tech' in tags
            else self.GENRE_LABELS['academic']
            if 'academic' in tags
            else 'その他'
        )

        primary_weekday = self.get_primary_weekday_code(instance.weekdays)

        return {
            'ジャンル': genre,
            '曜日': self.WEEKDAY_LABELS.get(primary_weekday, 'その他'),
            'イベント名': instance.name,
            '開始時刻': instance.start_time.strftime('%H:%M') if instance.start_time else '',
            '開催周期': instance.frequency or '',
            '主催・副主催': instance.organizers or '',
            'Join先': instance.group_url or instance.organizer_url or '',
            'グループID': _extract_group_id(instance.group_url),
            'Discord': instance.discord or '',
            'Twitter': instance.sns_url or '',
            'ハッシュタグ': instance.twitter_hashtag or '',
            'ポスター': self._build_absolute_url(self._get_poster_url(instance)),
            'イベント紹介': instance.description or '',
            'ポスター転載可': instance.allow_poster_repost,
        }

    def _get_poster_url(self, instance):
        poster_image = getattr(instance, 'poster_image', None)
        if not poster_image:
            return None

        try:
            return poster_image.url
        except ValueError:
            return None

    def _build_absolute_url(self, url):
        if not url:
            return None
        if urlparse(url).scheme:
            return url

        request = self.context.get('request')
        if request is None:
            return url
        return request.build_absolute_uri(url)


class VketCollabFieldsMixin(serializers.Serializer):
    is_vket_collab = serializers.SerializerMethodField()
    vket_collaboration_slug = serializers.SerializerMethodField()

    def _vket_slug(self, obj):
        if hasattr(obj, '_vket_collab_slug'):
            return obj._vket_collab_slug
        event = obj.event if isinstance(obj, EventDetail) else obj
        obj._vket_collab_slug = get_vket_collaboration_slug(event)
        return obj._vket_collab_slug

    def get_is_vket_collab(self, obj) -> bool:
        return self._vket_slug(obj) is not None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_vket_collaboration_slug(self, obj):
        return self._vket_slug(obj)


class EventSerializer(VketCollabFieldsMixin, serializers.ModelSerializer):
    community = CommunitySerializer()  # ネストしてコミュニティ情報を含める
    start_time = serializers.TimeField(format='%H:%M')

    class Meta:
        model = Event
        fields = ['id', 'community', 'date', 'start_time', 'duration', 'weekday',
                  'is_vket_collab', 'vket_collaboration_slug']


class EventDetailSerializer(serializers.ModelSerializer):
    event = EventSerializer()  # ネストしてイベント情報を含める

    def to_representation(self, instance):
        if hasattr(instance, '_vket_collab_slug'):
            instance.event._vket_collab_slug = instance._vket_collab_slug
        return super().to_representation(instance)

    class Meta:
        model = EventDetail
        fields = [
            'id', 'event', 'detail_type', 'start_time', 'duration', 'youtube_url', 'slide_url',
            'slide_file', 'thumbnail_image', 'speaker', 'theme', 'additional_info', 'recording_policy'
        ]


class EventDetailWriteSerializer(serializers.ModelSerializer):
    """EventDetail作成・更新用シリアライザー"""
    special_recording_error = '特別企画の撮影は API では設定できません。主催者の画面で出演者全員の確認をつけて設定してください。'
    status = serializers.ChoiceField(choices=[('pending', '承認待ち')], required=False)
    generate_from_pdf = serializers.BooleanField(
        write_only=True, required=False, default=False,
        help_text='現在このパラメータ自体は自動生成を起動しません（記事自動生成は別途、同意・状態・資料登録条件により非同期で予約されます）。',
    )
    # 録画側で作った字幕。YouTube はクラウドの IP からの字幕取得を弾くので、記事生成の字幕キャッシュへ直接入れる
    transcript = serializers.CharField(
        write_only=True, required=False, allow_blank=False, max_length=200_000,
        help_text='通常は省略できる連携用の字幕。YouTube 動画 URL がある発表のみ登録できます。',
    )

    def to_internal_value(self, data):
        if hasattr(data, 'get'):
            raw_status = data.get('status')
            if isinstance(raw_status, str) and raw_status.strip() == 'draft':
                raise serializers.ValidationError({'status': '公開前の状態は API から指定できません。'})
            raw_source = data.get('source')
            if isinstance(raw_source, str) and raw_source.strip() == 'vket':
                raise serializers.ValidationError({'source': 'この登録経路は API から指定できません。'})
        # 状態は作成時だけ受け付ける。更新で承認済みを pending に戻すと、作成済みの告知キューが残ったまま投稿されるため。
        # 以前は status を書き込めず値を問わず黙って無視していたので、既存の利用者を壊さないよう更新では検証前に捨てる
        if self.instance is not None and hasattr(data, 'keys') and 'status' in data:
            data = data.copy()
            data.pop('status')
        return super().to_internal_value(data)

    def validate_source(self, value):
        if isinstance(value, str) and value.strip() == 'vket':
            raise serializers.ValidationError('この登録経路は API から指定できません。')
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        instance = self.instance or EventDetail()
        # 撮影の扱いは登壇者の同意なので、作成時だけ受け付ける。更新は発表者・主催者の画面だけで行い、
        # API キー（録画や bot などの自動処理）からは変えさせない。同じ値の送り直しは通す
        if (
            self.instance is not None
            and 'recording_policy' in attrs
            and attrs['recording_policy'] != self.instance.recording_policy
        ):
            raise serializers.ValidationError({
                'recording_policy': '撮影の扱いは API では変更できません。発表者・主催者の画面で変更してください。',
            })
        if self.instance is not None:
            # 同じ値でも保存の対象から外す（読み込みから保存までの間に画面で変えた同意を古い値で戻さない）
            attrs.pop('recording_policy', None)
        if attrs.get('detail_type', instance.detail_type) == 'SPECIAL':
            policy = (
                instance.recording_policy if self.instance is not None
                else attrs.get('recording_policy', EventDetail.RecordingPolicy.FORBIDDEN)
            )
            if (
                (self.instance is None or instance.detail_type != 'SPECIAL')
                and policy != EventDetail.RecordingPolicy.FORBIDDEN
            ):
                raise serializers.ValidationError({'recording_policy': self.special_recording_error})
            # 字幕だけの更新は記事の save() を起こさない。それ以外の保存は画面と同じテーマに揃える。
            transcript_only = (
                'transcript' in attrs
                and not attrs.get('generate_from_pdf')
                and not attrs.keys() - {'transcript', 'generate_from_pdf'}
            )
            if not transcript_only:
                attrs['theme'] = self._special_theme(attrs.get('h1', instance.h1))
                self._theme_mirrored = True
        if 'transcript' in attrs and not youtube_video_id(attrs.get('youtube_url', instance.youtube_url)):
            raise serializers.ValidationError({'transcript': 'YouTube の動画 URL がある発表にだけ字幕を登録できます。'})
        if attrs.get('detail_type', instance.detail_type) == 'LT':
            errors = {}
            for field_name, label in (('theme', 'テーマ'), ('speaker', '発表者')):
                value = attrs.get(field_name, getattr(instance, field_name))
                if not value or not value.strip():
                    errors[field_name] = f'{label}を入力してください。'
            if errors:
                raise serializers.ValidationError(errors)
        return attrs

    class Meta:
        model = EventDetail
        fields = [
            'id', 'event', 'detail_type', 'start_time', 'duration', 'youtube_url',
            'slide_url', 'slide_file', 'thumbnail_image', 'speaker', 'theme', 'h1', 'contents',
            'meta_description', 'additional_info', 'recording_policy', 'status', 'source_url', 'source',
            'generate_from_pdf', 'transcript'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
        extra_kwargs = {
            'source': {'help_text': '通常は省略できる連携用の登録経路。vket は指定できません。'},
            'source_url': {'help_text': '通常は省略できる連携元の URL。'},
        }
        
    def validate_event(self, value):
        """イベントの所有者確認"""
        request = self.context.get('request')
        if request and hasattr(request, 'user'):
            # Superuserは全てのイベントにアクセス可能
            if request.user.is_superuser:
                return value
            # 一般ユーザーは自分のコミュニティのイベントのみ
            if not value.community.is_manager(request.user):
                raise serializers.ValidationError("このイベントへの権限がありません。")
        return value
    
    def create(self, validated_data):
        generate_from_pdf = validated_data.pop('generate_from_pdf', False)
        transcript = validated_data.pop('transcript', None)
        # 撮影の扱いを送らなかった登録は、登壇者が選んでいないので撮らない（モデルの既定値 public にしない）
        validated_data.setdefault('recording_policy', EventDetail.RecordingPolicy.FORBIDDEN)
        instance = super().create(validated_data)
        self._store_transcript(instance, transcript)
        
        # PDF自動生成が有効で、PDFファイルがある場合
        if generate_from_pdf and instance.slide_file:
            # ここでPDF処理タスクをトリガー（後で実装）
            pass
            
        return instance
    
    def update(self, instance, validated_data):
        generate_from_pdf = validated_data.pop('generate_from_pdf', False)
        transcript = validated_data.pop('transcript', None)
        # 字幕だけの更新では save() を呼ばない（post_save が当日の告知キューを作り直し、投稿済みの本文を消すため）
        if validated_data or generate_from_pdf or transcript is None:
            with transaction.atomic():
                from vket.application_link import lock_linked_detail

                # save() は行全体を書くので、撮影の扱いだけは保存の直前に DB の最新値を読み直して使う。
                # ロックは Vket 側と同じ順（Vket の行 → 発表）で取り、画面からの保存とのデッドロックを避ける
                # 集会を移す更新では、save() が後でロックするのと同じ移動先の行を先に取る（移動元は取らない）
                if 'event' in validated_data:
                    instance.event = validated_data['event']
                lock_linked_detail(instance)
                # 種類とタイトルも読み直す。送っていない項目を検証前の古い値で書き戻すと、
                # 画面で変えた種類・撮影の組み合わせが確認なしの「特別企画で撮影する」に戻りうるため
                current_type, current_policy, current_h1, current_theme = (
                    EventDetail.objects.select_for_update()
                    .values_list('detail_type', 'recording_policy', 'h1', 'theme')
                    .get(pk=instance.pk)
                )
                instance.detail_type = current_type
                instance.recording_policy = current_policy
                if 'h1' not in validated_data:
                    instance.h1 = current_h1
                if getattr(self, '_theme_mirrored', False) or 'theme' not in validated_data:
                    instance.theme = current_theme
                final_type = validated_data.get('detail_type', current_type)
                if (
                    final_type == 'SPECIAL'
                    and current_type != 'SPECIAL'
                    and current_policy != EventDetail.RecordingPolicy.FORBIDDEN
                ):
                    raise serializers.ValidationError({'recording_policy': self.special_recording_error})
                # テーマは実際に保存される種類・タイトルから作り直す
                if final_type == 'SPECIAL':
                    validated_data['theme'] = self._special_theme(validated_data.get('h1', instance.h1))
                elif getattr(self, '_theme_mirrored', False):
                    validated_data.pop('theme', None)
                instance = super().update(instance, validated_data)
        self._store_transcript(instance, transcript)
        
        # PDF自動生成が有効で、PDFファイルがある場合
        if generate_from_pdf and instance.slide_file:
            # ここでPDF処理タスクをトリガー（後で実装）
            pass
            
        return instance

    @staticmethod
    def _special_theme(h1):
        """特別企画のテーマ。画面と同じく、タイトルを切り詰めて使い、空なら固定の名前にする。"""
        title = (h1 or '').strip()
        return title[:EventDetail._meta.get_field('theme').max_length] or 'Special Event'

    @staticmethod
    def _store_transcript(instance, transcript):
        """字幕を今の動画 ID と組で保存する。post_save のシグナルを起こさないよう update() で書く。"""
        if not transcript:
            return
        video_id = instance.video_id or ''
        changed = (instance.cached_transcript, instance.cached_transcript_video_id) != (transcript, video_id)
        values = {'cached_transcript': transcript, 'cached_transcript_video_id': video_id}
        # 記事化 OK の自動生成の対象で、記事が未生成か自動生成のままなら、字幕で作り直すよう生成待ちに入れる。
        # 生成元の動画 ID を空にして、同じ動画でも「入力が変わった」とキューに見せる（record_generated_body と同じ扱い）
        if changed and instance.can_auto_generate_article and instance.article_state() != EventDetail.ArticleState.MANUAL:
            values.update(article_generation_request_values())
            values['article_source_video_id'] = ''
        EventDetail.all_objects.filter(pk=instance.pk).update(**values)
        for field_name, value in values.items():
            setattr(instance, field_name, value)


class EventDetailMyEventsSerializer(VketCollabFieldsMixin, EventDetailWriteSerializer):
    status = serializers.ChoiceField(
        choices=[c for c in EventDetail.STATUS_CHOICES if c[0] != 'draft'], read_only=True,
    )

    class Meta(EventDetailWriteSerializer.Meta):
        fields = EventDetailWriteSerializer.Meta.fields + ['is_vket_collab', 'vket_collaboration_slug']


class RecurrenceRuleSerializer(serializers.ModelSerializer):
    """RecurrenceRuleのシリアライザー"""
    future_events_count = serializers.SerializerMethodField()
    
    class Meta:
        model = RecurrenceRule
        fields = [
            'id', 'frequency', 'interval', 'week_of_month', 'custom_rule',
            'start_date', 'end_date', 'created_at', 'updated_at', 'future_events_count'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'future_events_count']
    
    def get_future_events_count(self, obj):
        """未来のイベント数を取得"""
        from django.utils import timezone
        today = timezone.now().date()
        count = Event.objects.filter(
            recurrence_rule=obj,
            date__gte=today
        ).count()
        
        # インスタンスイベントも含める
        master_events = Event.objects.filter(
            recurrence_rule=obj,
            is_recurring_master=True
        )
        for master in master_events:
            count += master.recurring_instances.filter(date__gte=today).count()
        
        return count


class RecurrenceRuleDeleteSerializer(serializers.Serializer):
    """RecurrenceRule削除用のシリアライザー"""
    delete_from_date = serializers.DateField(
        required=False,
        help_text="この日付以降のイベントを削除（指定しない場合は今日以降）"
    )
    delete_rule = serializers.BooleanField(
        default=True,
        help_text="定期ルール自体も削除するか"
    )
