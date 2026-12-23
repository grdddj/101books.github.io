"""Logs go to stderr. Under systemd each line carries its level, so `journalctl -p err` works."""

import logging
import os

PRIORITIES = {"DEBUG": 7, "INFO": 6, "WARNING": 4, "ERROR": 3, "CRITICAL": 2}


class JournalFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Every line of a traceback is its own journal entry, so each needs the prefix
        prefix = f"<{PRIORITIES.get(record.levelname, 6)}>"
        return "\n".join(prefix + line for line in super().format(record).splitlines())


def is_not_health_check(record: logging.LogRecord) -> bool:
    return "/healthz" not in record.getMessage() or " 200" not in record.getMessage()


def configure_logging() -> None:
    handler = logging.StreamHandler()
    if "JOURNAL_STREAM" in os.environ:
        handler.setFormatter(JournalFormatter("%(levelname)s %(name)s: %(message)s"))
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.getLogger("uvicorn.access").addFilter(is_not_health_check)
    logging.getLogger("httpx").setLevel(logging.WARNING)
