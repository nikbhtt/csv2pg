import os

import pytest


def pytest_generate_tests(metafunc):
    """Run `db_url` tests on SQLite always, and on PostgreSQL when CSV2PG_PG_URL is set (CI does)."""
    if "db_url" in metafunc.fixturenames:
        params = ["sqlite"]
        if os.environ.get("CSV2PG_PG_URL"):
            params.append("postgresql")
        metafunc.parametrize("db_url", params, indirect=True)


@pytest.fixture
def db_url(request, tmp_path):
    if request.param == "sqlite":
        return f"sqlite:///{tmp_path / 'test.db'}"
    return os.environ["CSV2PG_PG_URL"]


@pytest.fixture
def write_csv(tmp_path):
    def _w(text: str, name: str = "data.csv", encoding: str = "utf-8") -> str:
        p = tmp_path / name
        p.write_bytes(text.encode(encoding))
        return str(p)
    return _w
