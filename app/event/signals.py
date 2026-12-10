"""発表（EventDetail）の保存に合わせた記事まわりの後処理。

- 記事の自動生成の対象になった・動画や PDF が変わった・記事を空にした時に、記事の生成待ちの印を付ける
  （生成そのものは Cloud Scheduler から呼ぶ event.services.article_generation が行う）
- 記事のタイトル（h1）か記事化の同意が変わった時に、関連一覧のキャッシュを消す
- 動画と記事の告知に関係する列の保存で、コミット後に集会への告知を試みる（同じ動画は 1 回だけ）

フォーム・API・管理画面のどこから保存しても拾えるよう、保存のシグナルで判定する。
保存前の値は ta_hub・twitter のシグナルと共有する（``EventDetail.previous_values``。保存ごとに 1 回だけ読む）。
"""

from functools import partial

from django.core.cache import cache
from django.db import transaction
from django.db.models.signals import post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.utils import timezone

from community.constants import RecordingPolicy
from community.models import Community
from event.models import (
    Event,
    EventDetail,
    RecordingReviewItem,
    article_generation_request_values,
    article_is_empty,
    related_event_details_cache_key,
    speaker_event_details_cache_key,
    recent_event_details_cache_key,
)
from event.youtube_urls import youtube_video_id

# これらの列を含む保存だけ、保存前の値を退避して判定する。
# status / detail_type / deleted_at は、却下からの承認・種別の変更・論理削除からの復元で後から対象になるため。
# h1 / contents は、記事を空にした時に作り直すため（h1 は関連一覧のキャッシュの判定にも使う）
WATCHED_FIELDS = frozenset({
    'slide_file', 'slide_source_file', 'youtube_url', 'article_consent', 'status', 'detail_type', 'deleted_at', 'h1', 'contents',
    'article_source_video_id', 'speaker', 'theme', 'thumbnail_image', 'event',
})
# これらの列を含む保存の時に、動画と記事の告知を試みる
VIDEO_ARTICLE_FIELDS = frozenset({
    'youtube_url', 'article_source_video_id', 'h1', 'contents', 'status', 'article_consent', 'detail_type',
    'deleted_at',
})


@receiver(pre_save, sender=EventDetail)
def remember_article_previous_values(sender, instance, raw=False, update_fields=None, **kwargs):
    """保存前の値を退避する（保存の後では DB が新しい値になるため、ここで読む）。"""
    instance._article_previous = None
    if raw:
        return
    if update_fields is not None and not WATCHED_FIELDS & set(update_fields):
        return
    instance._article_previous = instance.previous_values()


@receiver(post_save, sender=EventDetail)
def handle_article_changes(sender, instance, created=False, raw=False, update_fields=None, **kwargs):
    """関連一覧のキャッシュを消し、必要なら記事の生成待ちの印を付ける。"""
    old = getattr(instance, '_article_previous', None)
    instance._article_previous = None
    if raw or old is None:
        return
    _clear_related_cache_if_changed(instance, old, created)
    _request_article_generation_if_needed(instance, old, update_fields)
    _schedule_video_article_notification(instance, old, update_fields)


def _schedule_video_article_notification(instance: EventDetail, old: dict, update_fields=None) -> None:
    """告知に関係する値が本当に変わった保存なら、コミット後に動画と記事の告知を試みる。

    フォームの保存は関係する列を毎回書くため、列の有無ではなく保存前の値との差で判定する
    （関係しない編集で、告知の列が空の昔の発表を流さない）。送るかどうかは読み直した行で決める。
    """
    if update_fields is not None and not VIDEO_ARTICLE_FIELDS & set(update_fields):
        return
    if not _video_article_values_changed(instance, old):
        return
    from event.notifications import announce_video_article_if_ready

    transaction.on_commit(partial(announce_video_article_if_ready, instance.pk))


def _video_article_values_changed(instance: EventDetail, old: dict) -> bool:
    """告知の条件に関わる値（動画 ID・生成元の動画・状態・同意・種別・削除・記事の有無）が変わったか。"""
    if youtube_video_id(old.get('youtube_url')) != instance.video_id:
        return True
    if (old.get('article_source_video_id') or '') != (instance.article_source_video_id or ''):
        return True
    for field in ('status', 'article_consent', 'detail_type', 'deleted_at'):
        if old.get(field) != getattr(instance, field):
            return True
    return article_is_empty(old.get('h1'), old.get('contents')) != article_is_empty(instance.h1, instance.contents)


def _request_article_generation_if_needed(instance: EventDetail, old: dict, update_fields=None) -> None:
    """対象外から対象になった・動画や PDF が新しくなった・記事を空にした時に、記事が未生成か
    自動生成のままなら印を付ける。

    ``save(update_fields=...)`` でも確実に残るよう、印は別の UPDATE で書き込む。
    """
    if not instance.can_auto_generate_article:
        return
    if (
        _was_auto_generation_target(old)
        and not _article_inputs_changed(instance, old)
        and not _article_emptied(instance, old, update_fields)
    ):
        return
    if instance.article_state() == EventDetail.ArticleState.MANUAL:
        return

    marked = article_generation_request_values(timezone.now())
    EventDetail.all_objects.filter(pk=instance.pk).update(**marked)
    # 同じインスタンスをもう一度 save() しても印が消えないよう、メモリ上の値も揃える
    for field_name, value in marked.items():
        setattr(instance, field_name, value)


def _was_auto_generation_target(old: dict) -> bool:
    """保存前に自動生成の対象だったか。新規・論理削除からの復元（旧値が無い）は対象外だったとみなす。"""
    if not old:
        return False
    return EventDetail.is_auto_generation_target(
        detail_type=old.get('detail_type'),
        article_consent=old.get('article_consent'),
        status=old.get('status'),
        deleted_at=None,  # 旧値は論理削除されていない行からだけ読む
        has_slide=bool(old.get('slide_source_file') or old.get('slide_file')),
        youtube_url=old.get('youtube_url'),
    )


def _article_inputs_changed(instance: EventDetail, old: dict) -> bool:
    """YouTube 動画・PDF が新しく入った・変わったか。外しただけの時は含めない。

    動画は URL ではなく動画 ID で比べる（再生位置 ?t= の付け替えや Discord のリンクでは作り直さない）。
    """
    slide_name = instance.article_pdf.name if instance.article_pdf else ''
    if slide_name and slide_name != (old.get('slide_source_file') or old.get('slide_file') or ''):
        return True
    video_id = instance.video_id
    return bool(video_id) and video_id != youtube_video_id(old.get('youtube_url'))


def _article_emptied(instance: EventDetail, old: dict, update_fields=None) -> bool:
    """この保存で記事のタイトルと本文を両方空にしたか。

    空にした記事は、自動生成した記事でも手で書いた記事でも未作成と同じに扱い、作り直す
    （``article_state`` の判定と揃える）。空のまま保存し直しただけでは印を付けない
    （諦めた生成を保存のたびに数え直さないため）。
    書かなかった列は保存前の値で見る（読み込んだ後に作られた記事を、書いていない古い値で
    空にしたと誤って判定しないため。フル保存も変えていない記事の列は書かない）。
    """
    if article_is_empty(old.get('h1'), old.get('contents')):
        return False
    saved = {
        name: getattr(instance, name) if update_fields is None or name in update_fields else old.get(name)
        for name in ('h1', 'contents')
    }
    return article_is_empty(saved['h1'], saved['contents'])


def _related_list_changed(instance: EventDetail, old: dict, created: bool) -> bool:
    """関連一覧に出る内容が変わりうる保存か（h1・記事化の同意・承認状態・論理削除と復元）。

    旧値は論理削除されていない行からだけ読むので、既存の行で旧値が無いのは論理削除からの復元。
    """
    if created:
        return bool(instance.h1)
    if not old:
        return True
    return (
        (old.get('h1') or '') != (instance.h1 or '')
        or old.get('article_consent') != instance.article_consent
        or old.get('status') != instance.status
        or instance.deleted_at is not None
        or old.get('speaker') != instance.speaker
        or old.get('theme') != instance.theme
        or old.get('thumbnail_image', '') != instance.thumbnail_image.name
        or old.get('youtube_url') != instance.youtube_url
        or old.get('event_id') != instance.event_id
    )


def _clear_related_cache_if_changed(instance: EventDetail, old: dict, created: bool) -> None:
    """関連一覧に出る内容が変わったら、集会・発表者・サイト全体のキャッシュを消す。

    NG に変えた発表の h1 や、却下・論理削除した発表を、キャッシュの寿命（1 時間）の間
    ほかの発表のページに出し続けないため。
    消すのはコミットの後（ta_hub のトップページのキャッシュと同じ）。コミット前に消すと、その間に
    別のリクエストが古い内容でキャッシュを作り直すことがある。
    """
    if not _related_list_changed(instance, old, created):
        return
    community_ids = {old.get('event__community_id')}
    if old.get('event_id') != instance.event_id:
        community_ids.add(
            Event.objects.filter(pk=instance.event_id).values_list('community_id', flat=True).first()
        )
    keys = [related_event_details_cache_key(community_id) for community_id in community_ids if community_id]
    keys.append(recent_event_details_cache_key())
    keys.extend(speaker_event_details_cache_key(speaker) for speaker in
                {old.get('speaker'), instance.speaker} if speaker)
    transaction.on_commit(lambda: cache.delete_many(keys))


_VKET_MIRROR_FIELDS = frozenset({'theme', 'speaker', 'duration', 'start_time', 'event'})


@receiver(pre_save, sender=EventDetail)
def remember_vket_mirror_previous(sender, instance, raw=False, update_fields=None, **kwargs):
    instance._vket_mirror_previous = None
    if raw or getattr(instance, '_vket_publication_sync', False):
        return
    if update_fields is not None and not _VKET_MIRROR_FIELDS.intersection(update_fields):
        return
    instance._vket_mirror_previous = instance.previous_values()


@receiver(post_save, sender=EventDetail)
def mirror_normal_application_to_vket(sender, instance, update_fields=None, **kwargs):
    previous = getattr(instance, '_vket_mirror_previous', None)
    instance._vket_mirror_previous = None
    if kwargs.get('raw') or getattr(instance, '_vket_publication_sync', False):
        return
    from vket.application_link import mirror_linked_detail
    mirror_linked_detail(instance, update_fields, previous=previous)


@receiver(post_save, sender=EventDetail)
def import_approved_detail_to_vket(sender, instance, raw=False, **kwargs):
    """保存側で詳細をロックしたまま、逆順で Vket のロックを取らない。"""
    if (raw or getattr(instance, '_vket_publication_sync', False)
            or instance.detail_type != 'LT' or instance.status != 'approved' or instance.deleted_at):
        return
    from vket.application_link import import_approved_detail
    transaction.on_commit(partial(import_approved_detail, instance.pk, instance.event_id))


@receiver(post_save, sender=EventDetail)
def revoke_recording_on_detail_save(sender, instance, created=False, raw=False, update_fields=None, **kwargs):
    """発表の撮影同意撤回・承認取消・論理削除・非許可集会への所属変更時に公開停止を予約する。"""
    if raw or created:
        return
    if update_fields is not None and not ({'recording_policy', 'status', 'deleted_at', 'event', 'event_id'} & set(update_fields)):
        return
    if (
        instance.status == 'approved'
        and instance.recording_policy == RecordingPolicy.PUBLIC
        and instance.deleted_at is None
        and update_fields is not None
        and not ({'event', 'event_id'} & set(update_fields))
    ):
        return
    if not RecordingReviewItem.objects.filter(event_detail_id=instance.pk).exists():
        return
    from event.services.recording_ops.revocation import revoke_recording_for_detail
    revoke_recording_for_detail(instance.pk)


@receiver(pre_delete, sender=EventDetail)
def preserve_and_revoke_recording_on_detail_delete(sender, instance, **kwargs):
    """イベント・発表の物理削除前に、公開中/撮影済み動画の停止指示を切り離して保全する。"""
    if not RecordingReviewItem.objects.filter(event_detail_id=instance.pk).exists():
        return
    from event.services.recording_ops.revocation import revoke_recording_on_detail_delete
    revoke_recording_on_detail_delete(instance.pk)


@receiver(post_save, sender=Community)
def revoke_recording_on_community_save(sender, instance, created=False, raw=False, update_fields=None, **kwargs):
    """集会の撮影許可 OFF 時に、配下発表の撮影停止を予約する。"""
    if raw or created or instance.recording_allowed:
        return
    if update_fields is not None and 'recording_allowed' not in update_fields:
        return
    if not RecordingReviewItem.objects.filter(event_detail__event__community_id=instance.pk).exists():
        return
    from event.services.recording_ops.revocation import revoke_recording_for_community
    revoke_recording_for_community(instance.pk)


@receiver(post_save, sender=Event)
def revoke_recording_on_event_save(sender, instance, created=False, raw=False, update_fields=None, **kwargs):
    """イベントの所属集会変更時に、配下発表の撮影停止を再判定・予約する。"""
    if raw or created:
        return
    if update_fields is not None and not ({'community', 'community_id'} & set(update_fields)):
        return
    if not RecordingReviewItem.objects.filter(event_detail__event_id=instance.pk).exists():
        return
    from event.services.recording_ops.revocation import revoke_recording_for_event
    revoke_recording_for_event(instance.pk)
