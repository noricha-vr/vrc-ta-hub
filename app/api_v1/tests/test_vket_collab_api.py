from datetime import date, time, timedelta

from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from api_v1.serializers import EventSerializer
from api_v1.views import EventViewSet, EventDetailViewSet, EventDetailAPIViewSet
from event.models import Event
from tests.factories import make_community, make_event, make_event_detail, make_user
from vket.models import VketCollaboration, VketParticipation
from vket.services import annotate_vket_collab, get_vket_lock_info


class VketCollabAPITest(TestCase):
    def setUp(self):
        self.user = make_user()
        self.community = make_community(owner=self.user)
        self.other = make_community(name='Other')
        self.community.refresh_from_db()
        self.start = date.today() + timedelta(days=10)
        self.end = self.start + timedelta(days=5)
        self.collab = VketCollaboration.objects.create(
            slug='collab', name='Collab', phase=VketCollaboration.Phase.LOCKED,
            period_start=self.start, period_end=self.end,
            registration_deadline=self.start, lt_deadline=self.start,
        )
        self.event = make_event(self.community, self.start, start_time=time(20))
        self.participation = VketParticipation.objects.create(
            community=self.community, collaboration=self.collab, published_event=self.event,
            confirmed_date=self.start, confirmed_start_time=time(20),
        )
        self.detail = make_event_detail(self.event, status='approved')

    def assert_event(self, event, expected):
        annotated = annotate_vket_collab(Event.objects.filter(pk=event.pk)).get()
        data = EventSerializer(annotated).data
        self.assertEqual(data['is_vket_collab'], expected)
        self.assertEqual(data['vket_collaboration_slug'], self.collab.slug if expected else None)
        self.assertEqual(get_vket_lock_info(event)[0], expected)

    def test_direct_fallback_and_boundaries(self):
        self.assert_event(self.event, True)
        with self.assertNumQueries(1):
            data = EventSerializer(self.event).data
        self.assertEqual((data['is_vket_collab'], data['vket_collaboration_slug']), (True, 'collab'))
        self.participation.published_event = None
        self.participation.save(update_fields=['published_event'])
        self.assert_event(self.event, True)
        self.assert_event(make_event(self.community, self.start, start_time=time(21)), False)
        self.assert_event(make_event(self.other, self.start, start_time=time(20)), False)
        for day, expected in [(self.start - timedelta(days=1), False), (self.start, True),
                              (self.end, True), (self.end + timedelta(days=1), False)]:
            self.event.date = day
            self.event.save(update_fields=['date'])
            self.participation.confirmed_date = day
            self.participation.save(update_fields=['confirmed_date'])
            self.assert_event(self.event, expected)
            self.participation.published_event = self.event
            self.participation.save(update_fields=['published_event'])
            self.assert_event(self.event, expected)
            self.participation.published_event = None
            self.participation.save(update_fields=['published_event'])
        for state in ('declined', 'withdrawn'):
            self.participation.lifecycle = state
            self.participation.confirmed_date = self.event.date = self.start
            self.event.save(update_fields=['date'])
            self.participation.save(update_fields=['lifecycle', 'confirmed_date'])
            self.assert_event(self.event, False)
            self.participation.published_event = self.event
            self.participation.save(update_fields=['published_event'])
            self.assert_event(self.event, False)
            self.participation.published_event = None
            self.participation.save(update_fields=['published_event'])

    def test_unsaved_and_deterministic_match(self):
        unsaved = Event(community=self.community, date=self.start, start_time=time(20))
        with self.assertNumQueries(0):
            data = EventSerializer(unsaved).data
        self.assertFalse(data['is_vket_collab'])
        self.assertIsNone(data['vket_collaboration_slug'])
        newer = VketCollaboration.objects.create(
            slug='newer', name='Newer', phase=VketCollaboration.Phase.LOCKED,
            period_start=self.start, period_end=self.end,
            registration_deadline=self.start, lt_deadline=self.start,
        )
        VketParticipation.objects.create(community=self.community, collaboration=newer, published_event=self.event)
        event = annotate_vket_collab(Event.objects.filter(pk=self.event.pk)).get()
        self.assertEqual(EventSerializer(event).data['vket_collaboration_slug'], 'newer')
        self.assertEqual(EventSerializer(self.event).data['vket_collaboration_slug'], 'newer')
        newest = VketCollaboration.objects.create(
            slug='latest', name='Latest', phase=VketCollaboration.Phase.LOCKED,
            period_start=self.start + timedelta(days=1), period_end=self.end,
            registration_deadline=self.start, lt_deadline=self.start,
        )
        VketParticipation.objects.create(community=self.community, collaboration=newest, published_event=self.event)
        self.event.date = self.start + timedelta(days=1)
        self.event.save(update_fields=['date'])
        event = annotate_vket_collab(Event.objects.filter(pk=self.event.pk)).get()
        self.assertEqual(EventSerializer(event).data['vket_collaboration_slug'], 'latest')

    def test_draft_collaboration_is_excluded_from_api(self):
        self.collab.phase = VketCollaboration.Phase.DRAFT
        self.collab.save(update_fields=['phase'])
        annotated = annotate_vket_collab(Event.objects.filter(pk=self.event.pk)).get()
        for data in (EventSerializer(annotated).data, EventSerializer(self.event).data):
            self.assertFalse(data['is_vket_collab'])
            self.assertIsNone(data['vket_collaboration_slug'])
        client = APIClient()
        detail_res = client.get(f'/api/v1/event_detail/{self.detail.pk}/')
        self.assertEqual(detail_res.status_code, 200)
        self.assertFalse(detail_res.data['event']['is_vket_collab'])
        self.assertIsNone(detail_res.data['event']['vket_collaboration_slug'])
        # Lock check keeps working even on draft collaborations.
        self.assertTrue(get_vket_lock_info(self.event)[0])

    def test_schema_types(self):
        response = APIClient().get('/api/schema/?format=json')
        self.assertEqual(response.status_code, 200)
        schemas = response.data['components']['schemas']
        for name in ('Event', 'EventDetailMyEvents'):
            properties = schemas[name]['properties']
            self.assertEqual(properties['is_vket_collab']['type'], 'boolean')
            self.assertEqual(properties['vket_collaboration_slug']['type'], 'string')
            self.assertTrue(properties['vket_collaboration_slug']['nullable'])

    def test_public_details_and_retrieve(self):
        second = make_event_detail(self.event, status='approved', start_time=time(21))
        client = APIClient()
        response = client.get('/api/v1/event_detail/')
        self.assertEqual(response.status_code, 200)
        items = response.data.get('results', response.data) if isinstance(response.data, dict) else response.data
        for item in items:
            if item['id'] in (self.detail.pk, second.pk):
                self.assertTrue(item['event']['is_vket_collab'])
                self.assertEqual(item['event']['vket_collaboration_slug'], 'collab')
        self.assertEqual(sum(item['id'] in (self.detail.pk, second.pk) for item in items), 2)
        response = client.get(f'/api/v1/event_detail/{self.detail.pk}/')
        self.assertTrue(response.data['event']['is_vket_collab'])
        response = client.get(f'/api/v1/event/{self.event.pk}/')
        self.assertEqual(response.data['vket_collaboration_slug'], 'collab')
        client.force_authenticate(self.user)
        response = client.get(f'/api/v1/event-details/{self.detail.pk}/')
        self.assertTrue(response.data['event']['is_vket_collab'])

    def test_list_query_count_does_not_grow(self):
        factory = APIRequestFactory()
        cases = [(EventViewSet, 'list'), (EventDetailViewSet, 'list'),
                 (EventDetailAPIViewSet, 'list'), (EventDetailAPIViewSet, 'my_events')]
        def call(view, action):
            request = factory.get('/')
            force_authenticate(request, user=self.user)
            response = view.as_view({'get': action})(request)
            self.assertEqual(response.status_code, 200)
            return response
        for view, action in cases:
            with self.subTest(view=view.__name__, action=action):
                with CaptureQueriesContext(connection) as queries:
                    call(view, action)
                count = len(queries)
                other = make_event(self.community, self.start + timedelta(days=1), start_time=time(21))
                extra = make_event_detail(other, status='approved')
                with self.assertNumQueries(count):
                    response = call(view, action)
                items = response.data.get('results', response.data) if isinstance(response.data, dict) else response.data
                self.assertGreaterEqual(len(items), 2)
                if action == 'my_events':
                    self.assertEqual({item['is_vket_collab'] for item in items}, {True, False})
                elif view is EventViewSet:
                    self.assertEqual({item['is_vket_collab'] for item in items}, {True, False})
                else:
                    self.assertEqual({item['event']['is_vket_collab'] for item in items}, {True, False})
                extra.delete()
                other.delete()
