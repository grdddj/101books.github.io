import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from reader.migrate import migrate_progress

IDS = {"new-part-1:1/2@1", "kept:3/4@1"}
ALIASES = {"old-1": "new-part-1"}


def document(problems: dict[str, str]) -> dict[str, Any]:
    return {
        "user": "Karel",
        "problems": {
            pid: {"status": "solved", "updated_at": stamp} for pid, stamp in problems.items()
        },
        "events": [
            {"problem_id": pid, "status": "solved", "timestamp": stamp}
            for pid, stamp in problems.items()
        ],
    }


class MigrateProgressTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "users").mkdir()
        self.path = self.root / "users" / "a.json"

    def write(self, data: dict[str, Any]) -> None:
        self.path.write_text(json.dumps(data))

    def read(self) -> dict[str, Any]:
        return json.loads(self.path.read_text())

    def test_renamed_booklet_keeps_its_progress(self) -> None:
        self.write(document({"old-1:1/2@1": "2026-01-01T00:00:00Z"}))

        migrate_progress(self.root, IDS, ALIASES, apply=True)

        self.assertEqual(list(self.read()["problems"]), ["new-part-1:1/2@1"])
        self.assertEqual(self.read()["events"][0]["problem_id"], "new-part-1:1/2@1")

    def test_retired_problem_is_set_aside_not_deleted(self) -> None:
        self.write(
            document({"gone:9/9@1": "2026-01-01T00:00:00Z", "kept:3/4@1": "2026-01-02T00:00:00Z"})
        )

        report = migrate_progress(self.root, IDS, ALIASES, apply=True)

        self.assertEqual(list(self.read()["problems"]), ["kept:3/4@1"])
        retired = json.loads((self.root / "retired" / "a.json").read_text())
        self.assertIn("gone:9/9@1", retired["problems"])
        self.assertEqual(report.retired, 1)

    def test_newer_record_wins_when_old_and_new_ids_collide(self) -> None:
        self.write(
            document(
                {"old-1:1/2@1": "2026-02-01T00:00:00Z", "new-part-1:1/2@1": "2026-01-01T00:00:00Z"}
            )
        )

        migrate_progress(self.root, IDS, ALIASES, apply=True)

        record = self.read()["problems"]["new-part-1:1/2@1"]
        self.assertEqual(record["updated_at"], "2026-02-01T00:00:00Z")

    def test_dry_run_changes_nothing(self) -> None:
        self.write(document({"old-1:1/2@1": "2026-01-01T00:00:00Z"}))
        before = self.path.read_text()

        report = migrate_progress(self.root, IDS, ALIASES, apply=False)

        self.assertEqual(self.path.read_text(), before)
        self.assertEqual(report.renamed, 1)

    def test_apply_keeps_a_backup_of_the_original(self) -> None:
        self.write(document({"old-1:1/2@1": "2026-01-01T00:00:00Z"}))
        before = self.path.read_text()

        migrate_progress(self.root, IDS, ALIASES, apply=True)

        backups = list((self.root / "backups").glob("*/a.json"))
        self.assertEqual([b.read_text() for b in backups], [before])
