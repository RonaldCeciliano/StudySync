import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import Mock, patch

import dashboard
import google_calendar
import main
import sync_state
from models import Assignment


class DashboardTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(sync_state, "DATABASE_PATH", Path(directory) / "dashboard.sqlite3"))

    def test_empty_dashboard_does_not_create_database(self):
        self.assertIn("Waiting for first sync", dashboard.render_dashboard())
        self.assertFalse(sync_state.DATABASE_PATH.exists())

    def test_failed_sync_preserves_previous_deadlines_and_counts(self):
        future = datetime.now(timezone.utc) + timedelta(days=1)
        assignments = [
            Assignment("mapped", "<Project>", future, course_name="Course A"),
            Assignment("unknown", "Unmapped homework", future),
            Assignment("past", "Previous deadline", future - timedelta(days=2)),
        ]
        self.enterContext(patch.object(main, "get_assignments", return_value=assignments))
        self.enterContext(patch.object(main, "get_calendar_service"))
        self.enterContext(patch.object(main, "sync_assignments", return_value={
            "created": 2, "updated": 0, "skipped": 1,
        }))
        self.enterContext(patch.object(main, "report_orphaned_events", return_value=[]))
        main.main()

        with patch.object(main, "get_assignments", side_effect=TimeoutError("private feed URL")):
            with self.assertRaises(TimeoutError):
                main.main()

        page = dashboard.render_dashboard()
        for expected in ("Latest sync failed", "Blackboard feed", "TimeoutError",
                         "Last successful sync", "<dt>Added</dt><dd>2</dd>",
                         "Course A", "&lt;Project&gt;", "Unmapped homework"):
            self.assertIn(expected, page)
        for unexpected in ("private feed URL", "<Project>", "Previous deadline"):
            self.assertNotIn(unexpected, page)

    def test_older_run_cannot_replace_newer_snapshot(self):
        earlier = sync_state.start_run()
        later = sync_state.start_run()
        future = datetime.now(timezone.utc) + timedelta(days=1)
        sync_state.finish_run(later, assignments=[Assignment("a", "New", future)], counts={})
        sync_state.finish_run(earlier, assignments=[Assignment("a", "Old", future)], counts={})
        latest, _, assignments = sync_state.read_dashboard()
        self.assertEqual(latest["id"], later)
        self.assertEqual(assignments[0]["title"], "New")

    def test_database_failure_does_not_stop_calendar_sync(self):
        self.enterContext(patch.object(main, "start_run", side_effect=PermissionError))
        self.enterContext(patch.object(main, "get_assignments", return_value=[]))
        service = self.enterContext(patch.object(main, "get_calendar_service")).return_value
        sync = self.enterContext(patch.object(main, "sync_assignments", return_value={}))
        self.enterContext(patch.object(main, "report_orphaned_events", return_value=[]))
        with self.assertLogs("main", level="ERROR"):
            main.main()
        sync.assert_called_once_with(service, [])

    def test_course_choice_is_visible_immediately_and_applied_on_next_sync(self):
        future = datetime.now(timezone.utc) + timedelta(days=1)
        item = Assignment("unmapped", "Homework", future)
        counts = {"created": 0, "updated": 0, "skipped": 1, "orphans": 0}
        sync_state.finish_run(sync_state.start_run(), assignments=[item], counts=counts)
        self.assertIn("Save course", dashboard.render_dashboard())

        def submit(action, token):
            payload = urlencode({
                "token": token, "assignment_id": "unmapped",
                "course_name": "  Web   Development ", "action": action,
            }).encode()
            statuses = []
            dashboard.application({
                "HTTP_HOST": "localhost:8765", "PATH_INFO": "/course", "REQUEST_METHOD": "POST",
                "CONTENT_LENGTH": str(len(payload)), "wsgi.input": BytesIO(payload),
            }, lambda status, headers: statuses.append(status))
            return statuses[0]

        self.assertEqual(submit("save", "wrong-token"), "400 Bad Request")
        self.assertEqual(sync_state.read_course_overrides(), {})
        self.assertEqual(submit("save", dashboard.FORM_TOKEN), "303 See Other")
        self.assertIn("<h3>Web Development</h3>", dashboard.render_dashboard())

        self.enterContext(patch.object(main, "get_assignments", return_value=[item]))
        self.enterContext(patch.object(main, "get_calendar_service"))
        sync = self.enterContext(patch.object(main, "sync_assignments", return_value=counts))
        self.enterContext(patch.object(main, "report_orphaned_events", return_value=[]))
        main.main()
        self.assertEqual(sync.call_args.args[1][0].course_name, "Web Development")
        self.assertIsNone(item.course_name)

        self.assertEqual(submit("reset", dashboard.FORM_TOKEN), "303 See Other")
        page = dashboard.render_dashboard()
        self.assertNotIn("<h3>Web Development</h3>", page)
        self.assertIn("Save course", page)

    def test_completion_updates_calendar_and_can_be_undone(self):
        future = datetime.now(timezone.utc) + timedelta(days=1)
        item = Assignment("due", "Homework", future)
        counts = {"created": 0, "updated": 0, "skipped": 1, "orphans": 0}
        sync_state.finish_run(sync_state.start_run(), assignments=[item], counts=counts)
        self.assertIn("Mark complete", dashboard.render_dashboard())

        payload = urlencode({
            "token": dashboard.FORM_TOKEN, "assignment_id": "due", "action": "complete",
        }).encode()
        statuses = []
        dashboard.application({
            "HTTP_HOST": "localhost:8765", "PATH_INFO": "/completion", "REQUEST_METHOD": "POST",
            "CONTENT_LENGTH": str(len(payload)), "wsgi.input": BytesIO(payload),
        }, lambda status, headers: statuses.append(status))
        self.assertEqual(statuses, ["303 See Other"])
        self.assertIn("✓ Done", dashboard.render_dashboard())
        self.assertIn("Waiting for calendar sync", dashboard.render_dashboard())

        service = Mock()
        events = service.events.return_value
        events.list.return_value.execute.return_value = {"items": [{"id": "event", "summary": "Homework"}]}
        self.enterContext(patch.object(main, "get_assignments", return_value=[item]))
        self.enterContext(patch.object(main, "get_calendar_service", return_value=service))
        self.enterContext(patch.object(main, "report_orphaned_events", return_value=[]))
        main.main()
        self.assertEqual(events.patch.call_args.kwargs["body"]["summary"], "✓ Homework")
        self.assertNotIn("Waiting for calendar sync", dashboard.render_dashboard())

        self.assertTrue(sync_state.save_completion("due", False))
        events.list.return_value.execute.return_value = {"items": [{"id": "event", "summary": "✓ Homework"}]}
        with patch.object(main, "get_assignments", return_value=[]):
            main.main()
        self.assertEqual(events.patch.call_args.kwargs["body"], {"summary": "Homework"})
        self.assertEqual(sync_state.read_completions()["due"][2:], (2, 2))

    def test_completion_without_existing_calendar_event_does_not_create_one(self):
        service = Mock()
        events = service.events.return_value
        events.list.return_value.execute.return_value = {"items": []}
        self.assertFalse(google_calendar.sync_existing_completion(service, "expired", "Homework", True))
        events.insert.assert_not_called()
        events.patch.assert_not_called()
