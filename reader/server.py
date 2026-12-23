import hashlib
import json
import logging
import os
import re
import socket
import tempfile
import threading
from _thread import LockType
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, ClassVar

import typer
import uvicorn
from starlette.types import ASGIApp

from reader.admins import AdminStore
from reader.auth import AuthStore
from reader.logs import configure_logging
from reader.metrics import EventLog

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
MAX_PROGRESS_REQUEST_BODY_BYTES = 16 * 1024
# A problem left open overnight says nothing about how long it was worked on,
# so anything beyond an hour is rejected rather than recorded.
MAX_PROBLEM_DURATION_SECONDS = 3600
BASE_PATH_PATTERN = re.compile(r"(?:/[A-Za-z0-9._~-]+)+")

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Move:
    color: str
    at: str


@dataclass(frozen=True)
class Position:
    """A problem's opening position and the solution that follows it."""

    black: list[str]
    white: list[str]
    solution: list[Move]


@dataclass(frozen=True)
class Problem:
    number: int
    problem_id: str
    black: list[str]
    white: list[str]
    solution: list[Move]


@dataclass(frozen=True)
class Collection:
    slug: str
    title: str
    category: str
    level: str
    rank: int
    problems: list[Problem]


class StorageCorruptionError(Exception):
    """Raised when the persisted progress document does not match its schema."""


class ReportStore:
    """Append-only problem reports kept separate from progress documents.

    Resolving one never rewrites `reports.jsonl`: what a reader said is the
    record, and `reports-resolved.json` only says which of those entries have
    been dealt with. That is also why a report's identity is derived from its
    own fields rather than stored alongside them - the entries written before
    this existed have to be resolvable too, and a migration of an append-only
    log is a worse trade than a hash.
    """

    def __init__(self, data_directory: Path) -> None:
        self.path = data_directory / "reports.jsonl"
        self.resolutions_path = data_directory / "reports-resolved.json"
        self._lock = threading.Lock()

    def record(self, user: str, problem_id: str, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "user": user,
            "problem_id": problem_id,
            "text": text,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        with self._lock, self.path.open("a", encoding="utf-8") as output:
            json.dump(entry, output)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())

    def entries(self) -> list[dict[str, object]]:
        """Every report, newest first, each carrying its resolution."""
        with self._lock:
            reports = self._read_reports()
            resolutions = self._read_resolutions()
        reports.reverse()
        for report in reports:
            resolution = resolutions.get(str(report["id"]))
            report["resolved"] = resolution is not None
            if resolution is not None:
                report["resolved_by"] = resolution.get("by", "")
                report["resolved_at"] = resolution.get("at", "")
        return reports

    def set_resolved(self, report_id: str, resolved: bool, by: str) -> bool:
        """Mark one report handled, or put it back. False if there is no such id."""
        with self._lock:
            if not any(report["id"] == report_id for report in self._read_reports()):
                return False
            resolutions = self._read_resolutions()
            if resolved:
                resolutions[report_id] = {"by": by, "at": datetime.now(UTC).isoformat()}
            elif resolutions.pop(report_id, None) is None:
                return True
            self._write_resolutions(resolutions)
            return True

    def _read_reports(self) -> list[dict[str, object]]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError):
            logger.warning("Reports at %s could not be read", self.path)
            return []
        return [report for report in map(self._parse, lines) if report is not None]

    @staticmethod
    def _parse(line: str) -> dict[str, object] | None:
        """One damaged line must not cost us the rest of the log."""
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(entry, dict):
            return None
        fields = {name: entry.get(name) for name in ("user", "problem_id", "text", "timestamp")}
        if not all(isinstance(value, str) for value in fields.values()):
            return None
        return {"id": ReportStore.report_id(entry), **fields}

    @staticmethod
    def report_id(entry: dict[str, object]) -> str:
        source = f"{entry['timestamp']}|{entry['user']}|{entry['problem_id']}"
        return hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]

    def _read_resolutions(self) -> dict[str, dict[str, str]]:
        try:
            document = json.loads(self.resolutions_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            logger.warning("Resolutions at %s could not be read", self.resolutions_path)
            return {}
        if not isinstance(document, dict):
            return {}
        resolved = document.get("resolved")
        if not isinstance(resolved, dict):
            return {}
        return {key: value for key, value in resolved.items() if isinstance(value, dict) and key}

    def _write_resolutions(self, resolutions: dict[str, dict[str, str]]) -> None:
        self.resolutions_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.resolutions_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"resolved": resolutions}, indent=2) + "\n", encoding="utf-8"
        )
        temporary.replace(self.resolutions_path)


@dataclass
class _UserLockEntry:
    lock: LockType
    references: int = 0


class ProgressStore:
    """One JSON document per profile, under `<data-directory>/users/`."""

    _STATUSES: ClassVar[frozenset[str]] = frozenset({"unseen", "solved", "revisit"})

    def __init__(self, data_directory: Path, problem_ids: set[str]) -> None:
        self.data_directory: Path = data_directory
        self.users_directory: Path = data_directory / "users"
        self.problem_ids: set[str] = problem_ids
        self._user_locks: dict[str, _UserLockEntry] = {}
        self._user_locks_guard: LockType = threading.Lock()

    def get_user(self, user: str) -> dict[str, dict[str, str]]:
        user = self._validate_user(user)
        with self._locked_user(user):
            data = self._read_user_document(user)
            problems = data["problems"]
            if not isinstance(problems, dict):
                raise StorageCorruptionError("Progress storage is corrupted")
            return dict(problems)

    def set_status(
        self,
        user: str,
        problem_id: str,
        status: str,
        duration_seconds: int | None = None,
    ) -> dict[str, dict[str, str]]:
        user = self._validate_user(user)
        if status not in self._STATUSES:
            raise ValueError(f"Invalid status: {status}")
        if problem_id not in self.problem_ids:
            raise ValueError(f"Unknown problem: {problem_id}")
        if (
            duration_seconds is not None
            and not 0 <= duration_seconds <= MAX_PROBLEM_DURATION_SECONDS
        ):
            raise ValueError("Invalid duration")

        with self._locked_user(user):
            data = self._read_user_document(user)
            problems = data["problems"]
            events = data["events"]
            if not isinstance(problems, dict) or not isinstance(events, list):
                raise StorageCorruptionError("Progress storage is corrupted")
            if status == "unseen":
                problems.pop(problem_id, None)
            else:
                timestamp = self._utc_now()
                problems[problem_id] = {
                    "status": status,
                    "updated_at": timestamp,
                }
                event: dict[str, str | int] = {
                    "problem_id": problem_id,
                    "status": status,
                    "timestamp": timestamp,
                }
                # Older events predate timing and stay without the key rather
                # than claiming a duration of zero.
                if duration_seconds is not None:
                    event["duration_seconds"] = duration_seconds
                events.append(event)
            self._write_user_document(user, data)
            return dict(problems)

    def get_activity(self, user: str, limit: int) -> list[dict[str, str | int]]:
        user = self._validate_user(user)
        if not 1 <= limit <= 100:
            raise ValueError("Activity limit must be between 1 and 100")
        with self._locked_user(user):
            data = self._read_user_document(user)
            events = data["events"]
            if not isinstance(events, list):
                raise StorageCorruptionError("Progress storage is corrupted")
            return [dict(event) for event in reversed(events[-limit:])]

    def normalize_user(self, user: object) -> str:
        # An empty name is invalid, so a non-string reaches the same rejection.
        return self._validate_user(user if isinstance(user, str) else "")

    def _validate_user(self, user: str) -> str:
        normalized = user.strip()
        if not self._is_valid_persisted_user(normalized):
            raise ValueError("Invalid user")
        return normalized

    @contextmanager
    def _locked_user(self, user: str) -> Generator[None, None, None]:
        with self._user_locks_guard:
            entry = self._user_locks.get(user)
            if entry is None:
                entry = _UserLockEntry(threading.Lock())
                self._user_locks[user] = entry
            entry.references += 1
        try:
            with entry.lock:
                yield
        finally:
            with self._user_locks_guard:
                entry.references -= 1
                if entry.references == 0:
                    del self._user_locks[user]

    def problem(self) -> str | None:
        """What keeps progress from being saved, for `/healthz`."""
        if not os.access(self.data_directory, os.W_OK):
            return "the data folder is not writable"
        if self.users_directory.exists() and not os.access(self.users_directory, os.W_OK):
            return "the progress folder is not writable"
        return None

    def has_user(self, user: str) -> bool:
        return self._user_path(self._validate_user(user)).exists()

    def _user_path(self, user: str) -> Path:
        digest = hashlib.sha256(user.encode("utf-8")).hexdigest()
        return self.users_directory / f"{digest}.json"

    def _read_user_document(self, user: str) -> dict[str, object]:
        path = self._user_path(user)
        if not path.exists():
            return {"user": user, "problems": {}, "events": []}
        data = self._read_json(path)
        self._validate_user_document(data, user)
        if not isinstance(data, dict):
            raise StorageCorruptionError("Progress storage is corrupted")
        return data

    def _read_json(self, path: Path) -> object:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as error:
            raise StorageCorruptionError("Progress storage is corrupted") from error

    def _validate_user_document(self, data: object, expected_user: str) -> None:
        if not isinstance(data, dict) or set(data) != {"user", "problems", "events"}:
            raise StorageCorruptionError("Progress storage is corrupted")
        if data["user"] != expected_user:
            raise StorageCorruptionError("Progress storage is corrupted")
        problems = data["problems"]
        events = data["events"]
        if not isinstance(problems, dict) or not isinstance(events, list):
            raise StorageCorruptionError("Progress storage is corrupted")
        for problem_id, record in problems.items():
            self._validate_record(problem_id, record)
        for event in events:
            self._validate_event(event)

    _REQUIRED_EVENT_KEYS: ClassVar[set[str]] = {"problem_id", "status", "timestamp"}

    def _validate_event(self, event: object) -> None:
        if not isinstance(event, dict):
            raise StorageCorruptionError("Progress storage is corrupted")
        # duration_seconds is optional because events recorded before timing
        # existed do not carry it.
        keys = set(event)
        if (
            not self._REQUIRED_EVENT_KEYS
            <= keys
            <= self._REQUIRED_EVENT_KEYS | {"duration_seconds"}
        ):
            raise StorageCorruptionError("Progress storage is corrupted")
        if "duration_seconds" in event:
            duration = event["duration_seconds"]
            if (
                isinstance(duration, bool)
                or not isinstance(duration, int)
                or not 0 <= duration <= MAX_PROBLEM_DURATION_SECONDS
            ):
                raise StorageCorruptionError("Progress storage is corrupted")
        problem_id = event["problem_id"]
        status = event["status"]
        timestamp = event["timestamp"]
        if not isinstance(problem_id, str) or problem_id not in self.problem_ids:
            raise StorageCorruptionError("Progress storage is corrupted")
        if not isinstance(status, str) or status not in self._STATUSES - {"unseen"}:
            raise StorageCorruptionError("Progress storage is corrupted")
        if not isinstance(timestamp, str) or not self._is_utc_timestamp(timestamp):
            raise StorageCorruptionError("Progress storage is corrupted")

    def _validate_record(self, problem_id: object, record: object) -> None:
        if not isinstance(problem_id, str) or problem_id not in self.problem_ids:
            raise StorageCorruptionError("Progress storage is corrupted")
        self._validate_record_data(record)

    def _validate_record_data(self, record: object) -> None:
        if not isinstance(record, dict) or set(record) != {"status", "updated_at"}:
            raise StorageCorruptionError("Progress storage is corrupted")
        status = record["status"]
        timestamp = record["updated_at"]
        if not isinstance(status, str) or status not in self._STATUSES - {"unseen"}:
            raise StorageCorruptionError("Progress storage is corrupted")
        if not isinstance(timestamp, str) or not self._is_utc_timestamp(timestamp):
            raise StorageCorruptionError("Progress storage is corrupted")

    @staticmethod
    def _is_utc_timestamp(timestamp: str) -> bool:
        if not timestamp.endswith("Z"):
            return False
        try:
            parsed = ProgressStore._parse_utc_timestamp(timestamp)
        except ValueError:
            return False
        return parsed.tzinfo is not None and parsed.utcoffset() == UTC.utcoffset(parsed)

    @staticmethod
    def _parse_utc_timestamp(timestamp: str) -> datetime:
        return datetime.fromisoformat(f"{timestamp[:-1]}+00:00")

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(UTC).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _is_valid_persisted_user(user: str) -> bool:
        if not user or user != user.strip() or len(user) > 80:
            return False
        try:
            user.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True

    def _write_user_document(self, user: str, data: dict[str, object]) -> None:
        self._atomic_write_json(self._user_path(user), data)

    def _atomic_write_json(self, path: Path, data: object) -> None:
        self._ensure_directory(path.parent)
        temporary_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                delete=False,
            ) as temporary_file:
                temporary_path = temporary_file.name
                json.dump(data, temporary_file, indent=2)
                temporary_file.write("\n")
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            Path(temporary_path).replace(path)
            self._sync_directory(path.parent)
        finally:
            if temporary_path is not None:
                temporary_file_path = Path(temporary_path)
                if temporary_file_path.exists():
                    temporary_file_path.unlink()

    def _ensure_directory(self, path: Path) -> None:
        missing_directories: list[Path] = []
        current = path
        while not current.exists():
            missing_directories.append(current)
            current = current.parent
        path.mkdir(parents=True, exist_ok=True)
        for directory in reversed(missing_directories):
            self._sync_directory(directory.parent)

    @staticmethod
    def _sync_directory(path: Path) -> None:
        directory_descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)


def parse_position(source: str) -> Position:
    """Read the opening stones and the main-line solution out of one SGF.

    Only the main line: the variations these files carry are refutations of
    wrong answers, and the reader shows one sequence.
    """
    root_properties, moves = _parse_sgf(source)
    return Position(
        black=list(root_properties.get("AB", [])),
        white=list(root_properties.get("AW", [])),
        solution=moves,
    )


def _parse_sgf(source: str) -> tuple[dict[str, list[str]], list[Move]]:
    index = 0

    def skip_whitespace() -> None:
        nonlocal index
        while index < len(source) and source[index].isspace():
            index += 1

    def read_value() -> str:
        nonlocal index
        value: list[str] = []
        index += 1
        while index < len(source):
            character = source[index]
            if character == "\\":
                if index + 1 == len(source):
                    raise ValueError("Invalid SGF escape")
                value.append(source[index + 1])
                index += 2
                continue
            if character == "]":
                index += 1
                return "".join(value)
            value.append(character)
            index += 1
        raise ValueError("Unterminated SGF property value")

    def validate_coordinates(property_name: str, values: list[str]) -> None:
        if property_name not in {"AB", "AW", "AE", "B", "W"}:
            return
        for value in values:
            if property_name in {"B", "W"} and value in {"", "tt"}:
                continue
            if not re.fullmatch(r"[a-s]{2}", value):
                raise ValueError(f"Invalid SGF coordinate: {value}")

    def parse_node() -> dict[str, list[str]]:
        nonlocal index
        index += 1
        properties: dict[str, list[str]] = {}
        while True:
            skip_whitespace()
            if index == len(source) or source[index] in ";()":
                return properties
            if source[index] not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                raise ValueError("Invalid SGF property identifier")
            property_start = index
            while index < len(source) and source[index] in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                index += 1
            property_name = source[property_start:index]
            skip_whitespace()
            if index == len(source) or source[index] != "[":
                raise ValueError("Missing SGF property value")
            values: list[str] = []
            while index < len(source) and source[index] == "[":
                values.append(read_value())
                skip_whitespace()
            validate_coordinates(property_name, values)
            properties.setdefault(property_name, []).extend(values)

    def parse_game_tree() -> tuple[dict[str, list[str]], list[Move]]:
        nonlocal index
        if index == len(source) or source[index] != "(":
            raise ValueError("Missing SGF game tree")
        index += 1
        skip_whitespace()
        if index == len(source) or source[index] != ";":
            raise ValueError("Missing SGF root node")
        root_properties = parse_node()
        skip_whitespace()
        moves: list[Move] = []
        while index < len(source) and source[index] == ";":
            node = parse_node()
            for color, property_name in (("black", "B"), ("white", "W")):
                # "" and "tt" are both how SGF spells a pass.
                moves.extend(
                    Move(color, value)
                    for value in node.get(property_name, [])
                    if value not in {"", "tt"}
                )
            skip_whitespace()
        while index < len(source) and source[index] == "(":
            # A variation, not the main line: parsed so that a malformed one is
            # still an error, then discarded. The reader shows one sequence.
            parse_game_tree()
            skip_whitespace()
        if index == len(source) or source[index] != ")":
            raise ValueError("Missing SGF closing game tree")
        index += 1
        return root_properties, moves

    skip_whitespace()
    root_properties, moves = parse_game_tree()
    skip_whitespace()
    if index != len(source):
        raise ValueError("Trailing content after SGF game tree")
    return root_properties, moves


def source_collection_slug(booklet_slug: str) -> str:
    return re.sub(r"-part-\d+$", "", booklet_slug)


def collection_problem_id(slug: str, source_id: str, occurrence: int) -> str:
    return f"{slug}:{source_id}@{occurrence}"


def load_collections(repository_root: Path) -> list[Collection]:
    collections = [
        _load_collection(tex_path, repository_root)
        for tex_path in (repository_root / "books").glob("*.tex")
        if tex_path.name != "header.tex"
    ]
    return sorted(
        collections, key=lambda collection: (collection.rank, collection.title, collection.slug)
    )


def _load_collection(tex_path: Path, repository_root: Path) -> Collection:
    source = tex_path.read_text(encoding="utf-8")
    slug = tex_path.stem
    category = _required_tex_value(source, r"^%([a-z]+)\s*$", "category")
    title = _display_tex_value(_required_tex_value(source, r"^\\def\\entitle\{(.+)\}$", "title"))
    level = _display_tex_value(_required_tex_value(source, r"^\\def\\level\{(.+)\}$", "level"))
    rank = _level_rank(level)
    source_slug = source_collection_slug(slug)
    problems: list[Problem] = []
    source_occurrences: dict[str, int] = {}
    uncommented_source = "\n".join(line.split("%", maxsplit=1)[0] for line in source.splitlines())

    for number, (section, problem) in enumerate(
        re.findall(r"\\p\{(\d+)\}\{(\d+)\}", uncommented_source), start=1
    ):
        sgf_path = repository_root / "problems" / source_slug / section / f"{problem}.sgf"
        if not sgf_path.is_file():
            raise ValueError(f"Missing SGF: {sgf_path}")
        try:
            position = parse_position(sgf_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise ValueError(f"Invalid SGF: {sgf_path}") from error
        source_id = f"{section}/{problem}"
        occurrence = source_occurrences.get(source_id, 0) + 1
        source_occurrences[source_id] = occurrence
        problems.append(
            Problem(
                number,
                collection_problem_id(slug, source_id, occurrence),
                position.black,
                position.white,
                position.solution,
            )
        )

    return Collection(slug, title, category, level, rank, problems)


def _required_tex_value(source: str, pattern: str, name: str) -> str:
    match = re.search(pattern, source, flags=re.MULTILINE)
    if match is None:
        raise ValueError(f"Missing collection {name}")
    return match.group(1)


def _display_tex_value(value: str) -> str:
    return value.replace("~", " ").replace(r"\&", "&").replace(r"\=u", "u")


def _level_rank(level: str) -> int:
    match = re.fullmatch(r"(\d+) (kyu|dan)", level)
    if match is None:
        raise ValueError(f"Invalid collection level: {level}")
    value = int(match.group(1))
    return 20 - value if match.group(2) == "kyu" else 20 + value


def normalize_base_path(base_path: str) -> str:
    normalized = base_path.strip()
    if normalized in {"", "/"}:
        return ""
    if not normalized.startswith("/"):
        normalized = f"/{normalized}"
    normalized = normalized.rstrip("/")
    if not BASE_PATH_PATTERN.fullmatch(normalized):
        raise ValueError("Base path must contain only safe URL path segments")
    if any(segment in {".", ".."} for segment in normalized.split("/")):
        raise ValueError("Base path cannot contain dot segments")
    return normalized


class ReaderServer:
    """Uvicorn behind the small server surface the reader was built against.

    The listening socket is bound here rather than by uvicorn so that `port=0`
    still tells the caller which port it was given before anything serves, and
    so `shutdown()` can wait for the loop to actually stop.
    """

    def __init__(
        self,
        app: ASGIApp,
        host: str,
        port: int,
        event_log: EventLog,
        progress_store: "ProgressStore",
    ) -> None:
        # The log and the store are the server's state; everything else about a
        # request lives inside the app.
        self.event_log = event_log
        self.progress_store = progress_store
        self._socket = socket.create_server((host, port))
        self.server_address: tuple[str, int] = self._socket.getsockname()
        # log_config=None: uvicorn's own dictConfig detaches its loggers from
        # the root logger, which writes them to the journal.
        self._server = uvicorn.Server(uvicorn.Config(app, log_level="info", log_config=None))
        self._stopped = threading.Event()

    def serve_forever(self) -> None:
        try:
            self._server.run(sockets=[self._socket])
        finally:
            self._stopped.set()

    def shutdown(self) -> None:
        self._server.should_exit = True
        self._stopped.wait(timeout=30)

    def server_close(self) -> None:
        self._socket.close()


def create_server(
    repository_root: Path,
    data_directory: Path,
    host: str = "127.0.0.1",
    port: int = 0,
    base_path: str = "",
) -> ReaderServer:
    # Imported here because reader.api reads the catalog and storage types out
    # of this module; at module scope the two would import each other.
    from reader.api import create_app

    normalized_base_path = normalize_base_path(base_path)
    collections = load_collections(repository_root)
    progress_store = ProgressStore(
        data_directory,
        {problem.problem_id for collection in collections for problem in collection.problems},
    )
    report_store = ReportStore(data_directory)
    event_log = EventLog(data_directory)

    def usage_report(days: int) -> dict[str, object]:
        # Imported lazily: the report reads the data directory from scratch on
        # every call, which is what keeps it correct while the service writes to
        # the same files, and nothing else in the server needs it.
        from reader.stats import build_report, report_payload

        return report_payload(build_report(data_directory, days=days))

    app = create_app(
        collections=collections,
        activity_context={
            problem.problem_id: (collection.slug, collection.title, problem.number)
            for collection in collections
            for problem in collection.problems
        },
        progress_store=progress_store,
        report_store=report_store,
        auth_store=AuthStore(data_directory),
        admin_store=AdminStore(data_directory),
        usage_report=usage_report,
        event_log=event_log,
        store_problem=progress_store.problem,
        base_path=normalized_base_path,
        static_directory=Path(__file__).parent / "static",
        max_request_body_bytes=MAX_PROGRESS_REQUEST_BODY_BYTES,
    )
    return ReaderServer(app, host, port, event_log, progress_store)


# One command, so typer collapses it: `python -m reader.server --port 8123`
# stays the invocation, with no subcommand to name.
cli = typer.Typer(add_completion=False)


def checked_base_path(value: str) -> str:
    """Reject an unsafe prefix while parsing, rather than after the scan."""
    try:
        return normalize_base_path(value)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error


@cli.command()
def serve(
    host: Annotated[str, typer.Option(help="Address to listen on.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8000,
    data_dir: Annotated[
        Path,
        typer.Option(help="Profiles, credentials and the event log."),
    ] = REPOSITORY_ROOT / "reader-data",
    base_path: Annotated[
        str,
        typer.Option(
            callback=checked_base_path,
            help="URL prefix to serve under, with or without its slashes.",
        ),
    ] = "",
) -> None:
    """Serve the Go problem reader."""
    configure_logging()
    server = create_server(REPOSITORY_ROOT, data_dir, host, port, base_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main() -> None:
    cli()


if __name__ == "__main__":
    main()
