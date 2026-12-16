"""Serve the StudySync dashboard on this computer."""

import argparse
import json
import secrets
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import parse_qs
from wsgiref.simple_server import make_server

from courses import COURSES
from sync_state import read_dashboard, save_completion, save_course_override

PAGE = Template(Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8"))
FORM_TOKEN = secrets.token_urlsafe()


def format_time(value, include_year=False):
    local = datetime.fromisoformat(value).astimezone()
    date = f"{local:%a, %b} {local.day}"
    if include_year:
        date += f", {local.year}"
    return f"{date} at {local.strftime('%I:%M %p').lstrip('0')} {local:%Z}"


def sync_status(latest):
    if latest is None:
        return "waiting", "Waiting for first sync", "Upcoming deadlines will appear after a successful sync."

    started = format_time(latest["started_at"], include_year=True)
    if latest["finished_at"] is None:
        return "waiting", "Sync unfinished", f"The latest sync started {started}."
    if latest["failed_stage"]:
        stage = latest["failed_stage"]
        error = latest["error_type"]
        return "failed", "Latest sync failed", f"{stage} · {error} · Started {started}"
    return "success", "Latest sync succeeded", f"Started {started}"


def course_form(assignment):
    if not assignment.get("id"):
        return '<p class="detail">Course editing becomes available after the next successful sync.</p>'
    assignment_id = escape(assignment["id"])
    course = escape(assignment.get("course_override", ""))
    title = escape(assignment["title"])
    return (
        '<form class="course-form" action="/course" method="post">'
        f'<input type="hidden" name="assignment_id" value="{assignment_id}">'
        f'<input type="hidden" name="token" value="{FORM_TOKEN}">'
        f'<input name="course_name" list="course-names" maxlength="120" value="{course}"'
        f' aria-label="Course for {title}" placeholder="Enter or choose a course" required>'
        '<button name="action" value="save">Save course</button>'
        + ('<button class="secondary" name="action" value="reset" formnovalidate>Reset</button>' if course else '')
        + "</form>"
    )


def completion_form(assignment):
    if not assignment.get("id"):
        return ""
    completed = assignment.get("completed", False)
    assignment_id = escape(assignment["id"])
    title = escape(assignment["title"])
    label = "Mark incomplete" if completed else "Mark complete"
    action = "undo" if completed else "complete"
    pending = '<span class="pending">Waiting for calendar sync</span>' if assignment.get("completion_pending") else ""
    return (
        '<form class="completion-form" action="/completion" method="post">'
        f'<input type="hidden" name="assignment_id" value="{assignment_id}">'
        f'<input type="hidden" name="token" value="{FORM_TOKEN}">'
        f'<button name="action" value="{action}" aria-label="{label}: {title}">{label}</button>'
        f'{pending}</form>'
    )


def assignment_list(assignments, *, allow_mapping=False):
    rows = []
    for assignment in assignments:
        due_date = assignment["due_date"]
        form = course_form(assignment) if allow_mapping or assignment.get("course_override") else ""
        completed = '<span class="completed-badge">✓ Done</span>' if assignment.get("completed") else ""
        rows.append(
            f'<li><span>{escape(assignment["title"])} {completed}</span>'
            f'<time datetime="{escape(due_date)}">{escape(format_time(due_date))}</time>'
            f'{completion_form(assignment)}{form}</li>'
        )
    return '<ul class="assignments">' + "".join(rows) + "</ul>"


def render_dashboard():
    latest, last_success, assignments = read_dashboard()
    now = datetime.now().astimezone()
    upcoming = sorted(
        (item for item in assignments if datetime.fromisoformat(item["due_date"]) >= now),
        key=lambda item: datetime.fromisoformat(item["due_date"]),
    )
    next_seven_days = sum(
        datetime.fromisoformat(item["due_date"]) < now + timedelta(days=7) for item in upcoming
    )
    courses = defaultdict(list)
    needs_review = []
    for item in upcoming:
        if item["course_name"]:
            courses[item["course_name"]].append(item)
        else:
            needs_review.append(item)

    course_list = "".join(
        f'<section class="course"><h3>{escape(name)}</h3>{assignment_list(items)}</section>'
        for name, items in courses.items()
    )
    if not course_list:
        message = "No upcoming deadlines for mapped courses." if last_success else "No deadlines loaded yet."
        course_list = f'<p class="empty">{message}</p>'

    counts = []
    last_synced = "No successful sync recorded."
    if last_success is not None:
        last_synced = "Last successful sync · " + format_time(last_success["finished_at"], include_year=True)
        summary = json.loads(last_success["counts"])
        for key, label in (
            ("created", "Added"), ("updated", "Updated"),
            ("skipped", "Unchanged"), ("orphans", "Possible orphans"),
        ):
            counts.append(f"<div><dt>{label}</dt><dd>{summary[key]}</dd></div>")

    status_class, status, status_detail = sync_status(latest)
    review_list = assignment_list(needs_review, allow_mapping=True)
    if not needs_review:
        message = "No upcoming assignments to review." if last_success else "No assignments loaded yet."
        review_list = f'<p class="empty">{message}</p>'

    course_names = set(COURSES.values()) | {
        item["course_override"] for item in assignments if item.get("course_override")
    }
    return PAGE.substitute(
        status_class=status_class,
        status=escape(status),
        status_detail=escape(status_detail),
        last_synced=escape(last_synced),
        counts='<dl class="counts">' + "".join(counts) + "</dl>" if counts else "",
        upcoming_count=len(upcoming) if last_success else "—",
        week_count=next_seven_days if last_success else "—",
        review_count=len(needs_review) if last_success else "—",
        courses=course_list,
        needs_review=review_list,
        course_options="".join(f'<option value="{escape(name)}">' for name in sorted(course_names)),
    )


def save_assignment_change(environ, start_response):
    is_course = environ["PATH_INFO"] == "/course"
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
        if not 0 < length <= 8192:
            raise ValueError
        form = parse_qs(environ["wsgi.input"].read(length).decode("utf-8"), max_num_fields=8)
        token = form["token"][0].encode()
        assignment_id = form["assignment_id"][0]
        action = form["action"][0]
        course_name = " ".join(form.get("course_name", [""])[0].split())
        allowed_actions = ("save", "reset") if is_course else ("complete", "undo")
        if not secrets.compare_digest(token, FORM_TOKEN.encode()) or action not in allowed_actions:
            raise ValueError
        if action == "save" and not 0 < len(course_name) <= 120:
            raise ValueError
    except (KeyError, ValueError):
        start_response("400 Bad Request", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"Could not save this change. Reload the dashboard and try again."]

    try:
        if is_course:
            saved = save_course_override(assignment_id, course_name if action == "save" else "")
        else:
            saved = save_completion(assignment_id, completed=action == "complete")
    except (OSError, sqlite3.Error):
        start_response("503 Service Unavailable", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"Dashboard storage is unavailable. Try again after the next sync."]
    if not saved:
        start_response("409 Conflict", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"This assignment is no longer in the latest snapshot. Reload the dashboard."]
    start_response("303 See Other", [("Location", "/"), ("Cache-Control", "no-store")])
    return [b""]


def application(environ, start_response):
    host = environ.get("HTTP_HOST", "").split(":", 1)[0]
    if host not in ("127.0.0.1", "localhost"):
        start_response("400 Bad Request", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"Open the dashboard on localhost."]
    path = environ["PATH_INFO"]
    if path in ("/course", "/completion") and environ["REQUEST_METHOD"] == "POST":
        return save_assignment_change(environ, start_response)
    if path != "/":
        start_response("404 Not Found", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"Page not found"]
    if environ["REQUEST_METHOD"] not in ("GET", "HEAD"):
        start_response("405 Method Not Allowed", [("Allow", "GET, HEAD")])
        return [b""]

    page = render_dashboard().encode("utf-8")
    start_response("200 OK", [
        ("Content-Type", "text/html; charset=utf-8"),
        ("Content-Length", str(len(page))),
        ("Cache-Control", "no-store"),
        ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'"),
    ])
    return [page if environ["REQUEST_METHOD"] == "GET" else b""]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with make_server("127.0.0.1", args.port, application) as server:
        print(f"StudySync dashboard at http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()
