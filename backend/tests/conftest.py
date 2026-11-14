"""Test-session database setup.

The API creates or migrates its schema in the FastAPI lifespan hook. The
module-level TestClient used by these tests does not run that hook, and the
backend no longer calls Base.metadata.create_all at import, so the suite has to
prepare the database the same way the application does: through Alembic.

Keeping this here means the tests exercise the real migration path instead of a
create_all shortcut that would hide a broken revision.
"""

import pytest

from app.config import settings
from app.database import ensure_schema


@pytest.fixture(scope="session", autouse=True)
def prepared_database():
    ensure_schema(settings.database_url)
    yield
