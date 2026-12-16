import logging
import sqlite3
from dataclasses import replace

from blackboard import get_assignments
from google_calendar import (
    get_calendar_service,
    sync_assignments,
    sync_existing_completion,
    report_orphaned_events,
)
from sync_state import (
    acknowledge_completions,
    finish_run,
    read_completions,
    read_course_overrides,
    start_run,
)

logger = logging.getLogger(__name__)


def record_result(run_id, **result):
    if run_id is not None:
        try:
            finish_run(run_id, **result)
        except (OSError, sqlite3.Error):
            logger.exception("Could not save StudySync dashboard results")


def main():
    try:
        run_id = start_run()
    except (OSError, sqlite3.Error):
        logger.exception("Could not start a StudySync dashboard record")
        run_id = None
    stage = "Blackboard feed"

    try:
        assignments = get_assignments()

        stage = "Assignment settings"
        overrides = read_course_overrides()
        completions = read_completions()
        calendar_assignments = [
            replace(
                assignment,
                course_code=None if assignment.id in overrides else assignment.course_code,
                course_name=overrides.get(assignment.id, assignment.course_name),
                completed=assignment.id in completions and completions[assignment.id][1],
            )
            for assignment in assignments
        ]

        stage = "Google Calendar"
        service = get_calendar_service()
        counts = sync_assignments(service, calendar_assignments)
        feed_ids = {assignment.id for assignment in assignments}
        applied = []
        for assignment_id, (title, completed, revision, synced_revision) in completions.items():
            if revision == synced_revision:
                continue
            if assignment_id in feed_ids or sync_existing_completion(service, assignment_id, title, completed):
                applied.append((assignment_id, revision))
        stage = "Assignment settings"
        acknowledge_completions(applied)

        stage = "Orphan check"
        orphans = report_orphaned_events(service, assignments)
    except Exception as error:
        record_result(run_id, failure=(stage, type(error).__name__))
        raise

    record_result(run_id, assignments=assignments, counts=counts | {"orphans": len(orphans)})


if __name__ == "__main__":
    main()
