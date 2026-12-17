import os
import sys
from logging import ERROR, WARNING, Formatter, Handler, LogRecord, basicConfig, getLogger
from pathlib import Path

from rich.logging import RichHandler

log = getLogger("scverse-eco")


class GitHubAnnotationHandler(Handler):
    """Emit warnings/errors as GitHub Actions annotations, pointing at `extra={"file": ...}` if given."""

    def __init__(self) -> None:
        super().__init__(WARNING)
        self.setFormatter(Formatter())  # keep basicConfig from prefixing level/logger name

    def emit(self, record: LogRecord) -> None:
        kind = "error" if record.levelno >= ERROR else "warning"
        file = getattr(record, "file", None)
        params = f" file={Path(file).absolute().relative_to(Path.cwd(), walk_up=True)}" if file else ""
        msg = self.format(record).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        sys.stdout.write(f"::{kind}{params}::{msg}\n")


def setup_logging() -> None:
    """Set up logging and rich traceback."""
    handlers: list[Handler] = [RichHandler()]
    if os.environ.get("GITHUB_ACTIONS") == "true":
        handlers.append(GitHubAnnotationHandler())
    basicConfig(level="INFO", handlers=handlers)

    # Suppress httpx INFO logs to reduce verbosity
    getLogger("httpx2").setLevel("WARNING")
