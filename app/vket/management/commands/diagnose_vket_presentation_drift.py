"""Vket と公開発表の差分を読み取り専用で調べる。"""
from django.core.management.base import BaseCommand

from vket.models import VketParticipation, VketPresentation


class Command(BaseCommand):
    help = 'Vket と公開発表の差分を表示します。'

    def add_arguments(self, parser):
        parser.add_argument('--collaboration-slug')
        parser.add_argument('--active-only', action='store_true')
        parser.add_argument('--all', action='store_true', help='辞退・不参加も含めます。')

    def handle(self, *args, **options):
        presentations = VketPresentation.objects.filter(published_event_detail__isnull=False)
        if options['collaboration_slug']:
            presentations = presentations.filter(participation__collaboration__slug=options['collaboration_slug'])
        if options['active_only'] or not options['all']:
            presentations = presentations.filter(participation__lifecycle=VketParticipation.Lifecycle.ACTIVE)
        presentations = presentations.select_related('participation', 'published_event_detail').order_by('pk')
        counts = dict(total_linked=0, drift_count=0, detail_newer_count=0, presentation_newer_count=0)
        for presentation in presentations.iterator():
            counts['total_linked'] += 1
            detail = presentation.published_event_detail
            fields = []
            for name, left, right in (
                ('theme', presentation.theme, detail.theme),
                ('speaker', presentation.speaker, detail.speaker),
                ('start_time', presentation.confirmed_start_time, detail.start_time),
                ('duration', presentation.duration, detail.duration),
                ('event', presentation.participation.published_event_id, detail.event_id),
                ('deleted_at', None, detail.deleted_at),
                ('status', presentation.status == VketPresentation.Status.CONFIRMED, detail.status == 'approved'),
            ):
                if left != right:
                    fields.append(name)
            if not fields:
                continue
            counts['drift_count'] += 1
            order = ('detail_newer' if detail.updated_at > presentation.updated_at else
                     'presentation_newer' if presentation.updated_at > detail.updated_at else 'same')
            if order != 'same':
                counts[order + '_count'] += 1
            self.stdout.write(
                f'participation_id={presentation.participation_id} presentation_id={presentation.pk} '
                f'event_detail_id={detail.pk} fields={",".join(fields)} '
                f'presentation_updated_at={presentation.updated_at.isoformat()} '
                f'detail_updated_at={detail.updated_at.isoformat()} newer={order}'
            )
        self.stdout.write(' '.join(f'{key}={value}' for key, value in counts.items()))
