from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from adl_lite.metering import _meter_singletons


def release_meter(path: str) -> None:
    meter = _meter_singletons.pop(path, None)
    if meter is not None:
        meter.conn.close()


@contextmanager
def temporary_meter() -> Iterator[str]:
    with TemporaryDirectory() as directory:
        path = str(Path(directory) / "meter.db")
        try:
            yield path
        finally:
            release_meter(path)
