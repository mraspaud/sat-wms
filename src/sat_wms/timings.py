"""Where the time of a request goes: the stages it went through and a few facts about it.

The access log starts a record for each request; the code serving it wraps its stages in
``stage(...)`` and adds facts with ``note(...)``. Outside a request both do nothing.
"""
import contextlib
import contextvars
import time

_record: contextvars.ContextVar["RequestTimings | None"] = contextvars.ContextVar("sat_wms_timings", default=None)


class RequestTimings:
    """Time spent per stage, and facts noted, while serving one request."""

    def __init__(self):
        """Start with nothing recorded."""
        self.stages: dict[str, float] = {}
        self.notes: dict[str, object] = {}

    def summary(self) -> str:
        """Tell the stages with their milliseconds, then the notes, as ``key=value`` words."""
        words = [f"{name}={seconds * 1000:.0f}ms" for name, seconds in self.stages.items()]
        words += [f"{key}={value}" for key, value in self.notes.items()]
        return " ".join(words)


def start() -> RequestTimings:
    """Start the record of the request being served, and return it."""
    record = RequestTimings()
    _record.set(record)
    return record


def current() -> RequestTimings | None:
    """Return the record of the request being served, if any."""
    return _record.get()


@contextlib.contextmanager
def stage(name: str):
    """Count the time spent in the block as stage `name` of the request being served."""
    record = _record.get()
    if record is None:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        record.stages[name] = record.stages.get(name, 0.0) + time.perf_counter() - started


def note(key: str, value) -> None:
    """Note a fact about the request being served."""
    record = _record.get()
    if record is not None:
        record.notes[key] = value
