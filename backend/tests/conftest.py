"""Test-session database setup.

The API creates or migrates its schema in the FastAPI lifespan hook. The
module-level TestClient used by these tests does not run that hook, and the
backend no longer calls Base.metadata.create_all at import, so the suite has to
prepare the database the same way the application does: through Alembic.

Keeping this here means the tests exercise the real migration path instead of a
create_all shortcut that would hide a broken revision.
"""

import asyncio
import tempfile
import sys
from pathlib import Path
from sqlalchemy.engine import make_url

import pytest

from app.config import settings

# Never run API tests against the developer's configured SQLite database. The
# current working tree's .env may point at real Nova conversation/task data.
_test_database_dir = tempfile.TemporaryDirectory(prefix="nova-backend-tests-")
_test_database_path = Path(_test_database_dir.name) / "nova-tests.db"
_test_database_url = f"sqlite:///{_test_database_path.as_posix()}"
settings.database_url = _test_database_url


def assert_test_database_is_isolated(database_url: str | None = None) -> Path:
    """Refuse any integration migration or connection outside our temp directory."""
    url = make_url(database_url or settings.database_url)
    if url.get_backend_name() != "sqlite" or not url.database:
        raise AssertionError("Integration tests require a temporary SQLite database.")
    resolved_path = Path(url.database).resolve()
    test_root = Path(_test_database_dir.name).resolve()
    try:
        resolved_path.relative_to(test_root)
    except ValueError as error:
        raise AssertionError(
            f"Refusing integration database outside temporary test directory: {resolved_path}"
        ) from error
    return resolved_path


assert_test_database_is_isolated(_test_database_url)

from app.database import ensure_schema


def _ensure_isolated_test_schema(database_url: str | None = None) -> None:
    resolved_path = assert_test_database_is_isolated(database_url)
    ensure_schema(database_url or f"sqlite:///{resolved_path.as_posix()}")


# FastAPI's lifespan invokes this function on application startup. Keep the
# same path assertion active there so TestClient cannot migrate a user database.
import app.main as _main  # noqa: E402
_main.ensure_schema = _ensure_isolated_test_schema

# On Windows the default ProactorEventLoop used by asyncio.run() does not
# support all selector operations (e.g. pipe reads required by httpx/anyio
# in-process transports). The SelectorEventLoop does, so switch to it for the
# test suite so that asyncio.run() calls in test functions resolve cleanly.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


@pytest.fixture(scope="session", autouse=True)
def prepared_database():
    _ensure_isolated_test_schema(settings.database_url)
    yield


def pytest_sessionfinish(session, exitstatus):
    # Close SQLite handles before TemporaryDirectory removes the disposable DB.
    from app.database import engine

    engine.dispose()
    _test_database_dir.cleanup()


def pytest_report_header(config):
    return f"Nova integration database: {assert_test_database_is_isolated()}"
