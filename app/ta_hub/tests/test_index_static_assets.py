"""index.html / weekly_timetable.html から外部化した純粋 CSS/JS の契約テスト。"""
from __future__ import annotations

import re
from pathlib import Path

from django.test import SimpleTestCase

from website.storage import is_versioned_app_asset

APP_DIR = Path(__file__).resolve().parents[2]
TA_HUB_DIR = APP_DIR / "ta_hub"
INDEX_TEMPLATE = TA_HUB_DIR / "templates" / "ta_hub" / "index.html"
WEEKLY_TIMETABLE_TEMPLATE = TA_HUB_DIR / "templates" / "ta_hub" / "includes" / "weekly_timetable.html"

EXTRACTED_ASSETS = (
    "ta_hub/css/index.css",
    "ta_hub/js/index.js",
    "ta_hub/js/index_page.js",
    "ta_hub/css/weekly_timetable.css",
    "ta_hub/js/weekly_timetable.js",
)


class IndexAndWeeklyTimetableStaticAssetsTest(SimpleTestCase):
    def test_extracted_assets_exist_are_pure_and_versioned(self):
        for rel_path in EXTRACTED_ASSETS:
            with self.subTest(asset=rel_path):
                file_path = TA_HUB_DIR / "static" / rel_path
                self.assertTrue(file_path.is_file(), f"Missing static asset: {file_path}")
                content = file_path.read_text(encoding="utf-8")
                self.assertTrue(content.strip(), f"Empty static asset: {file_path}")
                self.assertIsNone(
                    re.search(r"\{\{|\{%|\{#", content),
                    f"Django template syntax must not remain in {rel_path}",
                )
                self.assertTrue(
                    is_versioned_app_asset(rel_path),
                    f"{rel_path} must be covered by _APP_STATIC_PREFIXES",
                )

    def test_index_template_preserves_css_cascade_and_script_order(self):
        html = INDEX_TEMPLATE.read_text(encoding="utf-8")
        index_css_tag = "<link rel=\"stylesheet\" href=\"{% static 'ta_hub/css/index.css' %}\">"
        petipeti_css_tag = '<link rel="stylesheet" href="https://petipeti-object-storage.work/dist/style.css">'
        wt_include = '{% include "ta_hub/includes/weekly_timetable.html" %}'

        self.assertIn(index_css_tag, html)
        self.assertLess(html.index(index_css_tag), html.index(petipeti_css_tag))
        self.assertLess(html.index(petipeti_css_tag), html.index(wt_include))

        index_js_tag = "<script src=\"{% static 'ta_hub/js/index.js' %}\"></script>"
        calendar_js_tag = '<script type="text/javascript" src="https://petipeti-object-storage.work/dist/pp-calendar.umd.js"></script>'
        index_page_js_tag = "<script src=\"{% static 'ta_hub/js/index_page.js' %}\"></script>"

        self.assertIn(index_page_js_tag, html)
        self.assertLess(html.index(index_js_tag), html.index(calendar_js_tag))
        self.assertLess(html.index(calendar_js_tag), html.index(index_page_js_tag))
        self.assertNotIn("<style>", html)
        self.assertNotIn("<script>", html)

    def test_weekly_timetable_template_loads_static_and_preserves_order(self):
        html = WEEKLY_TIMETABLE_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("{% load static %}", html)
        wt_css_tag = "<link rel=\"stylesheet\" href=\"{% static 'ta_hub/css/weekly_timetable.css' %}\">"
        wt_data_tag = '{{ weekly_timetable.events_payload|json_script:"wt-events-data" }}'
        wt_js_tag = "<script src=\"{% static 'ta_hub/js/weekly_timetable.js' %}\"></script>"

        self.assertIn(wt_css_tag, html)
        self.assertIn(wt_js_tag, html)
        self.assertLess(html.index("{% load static %}"), html.index(wt_css_tag))
        self.assertLess(html.index(wt_data_tag), html.index(wt_js_tag))
        self.assertNotIn("<style>", html)
        self.assertNotIn("<script>", html)

    def test_dead_event_form_template_is_removed(self):
        self.assertFalse((APP_DIR / "event" / "templates" / "event" / "form.html").exists())
