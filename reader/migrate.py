"""Bring stored progress in line with the booklets that exist now.

A profile document is refused as corrupted when it names a problem the catalog
no longer has, so a renamed or trimmed booklet would lock its owners out
entirely. Renames are followed; what no longer exists is moved to
`retired/` rather than deleted, so nothing a reader solved is ever lost.
Run it with the service stopped: the process holds each document in memory and
would overwrite the result on its next save.
"""

import json
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# Booklet slugs that were renamed upstream; the problem inside is unchanged.
RENAMED_BOOKLETS: dict[str, str] = {
    **{
        f"specialized-training-in-{kind}-{n}": f"specialized-training-in-{kind}-part-{n}"
        for kind in ("tesuji", "tsumego")
        for n in range(1, 7)
    },
    "the-great-tesuji-encyclopedia-1": "the-great-tesuji-encyclopedia-part-1",
    "the-great-tesuji-encyclopedia-2": "the-great-tesuji-encyclopedia-part-2",
    "the-great-tesuji-encyclopedia-3": "the-great-tesuji-encyclopedia-part-3",
    "the-great-tesuji-encyclopedia-4": "the-great-tesuji-encyclopedia-part-5",
    "the-great-tesuji-encyclopedia-5": "the-great-tesuji-encyclopedia-part-6",
}


@dataclass
class MigrationReport:
    renamed: int = 0
    retired: int = 0
    profiles_changed: int = 0


def migrate_progress(
    data_directory: Path,
    problem_ids: set[str],
    aliases: dict[str, str] = RENAMED_BOOKLETS,
    apply: bool = False,
) -> MigrationReport:
    report = MigrationReport()
    users = data_directory / "users"
    backup = data_directory / "backups" / f"pre-migrate-{datetime.now():%Y%m%d-%H%M%S}"
    for path in sorted(users.glob("*.json")):
        original = path.read_text(encoding="utf-8")
        document = json.loads(original)
        migrated, retired = _migrate_document(document, problem_ids, aliases, report)
        if migrated == document:
            continue
        report.profiles_changed += 1
        if not apply:
            continue
        backup.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backup / path.name)
        if retired["problems"] or retired["events"]:
            _write(data_directory / "retired" / path.name, retired)
        _write(path, migrated)
    return report


def _resolve(problem_id: str, problem_ids: set[str], aliases: dict[str, str]) -> str | None:
    if problem_id in problem_ids:
        return problem_id
    slug, _, rest = problem_id.partition(":")
    renamed = f"{aliases.get(slug, slug)}:{rest}"
    return renamed if renamed in problem_ids else None


def _migrate_document(
    document: dict[str, object],
    problem_ids: set[str],
    aliases: dict[str, str],
    report: MigrationReport,
) -> tuple[dict[str, object], dict[str, object]]:
    problems: dict[str, dict[str, str]] = {}
    retired_problems: dict[str, dict[str, str]] = {}
    for problem_id, record in document["problems"].items():  # type: ignore[union-attr]
        target = _resolve(problem_id, problem_ids, aliases)
        if target is None:
            retired_problems[problem_id] = record
            report.retired += 1
            continue
        if target != problem_id:
            report.renamed += 1
        if target not in problems or record["updated_at"] > problems[target]["updated_at"]:
            problems[target] = record

    events: list[dict[str, object]] = []
    retired_events: list[dict[str, object]] = []
    for event in document["events"]:  # type: ignore[union-attr]
        target = _resolve(event["problem_id"], problem_ids, aliases)
        if target is None:
            retired_events.append(event)
        else:
            events.append({**event, "problem_id": target})

    migrated = {**document, "problems": problems, "events": events}
    retired = {"user": document["user"], "problems": retired_problems, "events": retired_events}
    return migrated, retired


def _write(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
