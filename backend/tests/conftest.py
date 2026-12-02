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

import pytest

from app.config import settings

# Never run API tests against the developer's configured SQLite database. The
# current working tree's .env may point at real Nova conversation/task data.
_test_database_dir = tempfile.TemporaryDirectory(prefix="nova-backend-tests-")
_test_database_path = Path(_test_database_dir.name) / "nova-tests.db"
settings.database_url = f"sqlite:///{_test_database_path.as_posix()}"

from app.database import ensure_schema

# On Windows the default ProactorEventLoop used by asyncio.run() does not
# support all selector operations (e.g. pipe reads required by httpx/anyio
# in-process transports). The SelectorEventLoop does, so switch to it for the
# test suite so that asyncio.run() calls in test functions resolve cleanly.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


@pytest.fixture(scope="session", autouse=True)
def prepared_database():
    ensure_schema(settings.database_url)
    yield


def pytest_sessionfinish(session, exitstatus):
    # Close SQLite handles before TemporaryDirectory removes the disposable DB.
    from app.database import engine

    engine.dispose()
    _test_database_dir.cleanup()
