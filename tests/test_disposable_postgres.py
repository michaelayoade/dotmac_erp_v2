import os

import disposable_postgres
import pytest
import sqlalchemy as sa
from disposable_postgres import DISPOSABLE_CLUSTER, require_disposable_postgres

URL = sa.make_url("postgresql+psycopg://postgres@127.0.0.1:1/postgres")


class _Server:
    def __init__(self, name):
        self.name = name

    def connect(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def scalar(self, _statement):
        return self.name

    def dispose(self):
        pass


@pytest.fixture
def local(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return lambda name: monkeypatch.setattr(disposable_postgres.sa, "create_engine", lambda *_a, **_k: _Server(name))


def test_a_marked_local_server_is_allowed(local):
    local(DISPOSABLE_CLUSTER)
    require_disposable_postgres(URL)


@pytest.mark.parametrize("name", ["", None, "main", DISPOSABLE_CLUSTER + "x"])
def test_an_unmarked_server_is_refused(local, name):
    local(name)
    with pytest.raises(AssertionError, match="not marked as a disposable"):
        require_disposable_postgres(URL)


@pytest.mark.parametrize(
    "url",
    ["postgresql+psycopg://postgres@db.example/postgres", "postgresql+psycopg://postgres@127.0.0.1/postgres?host=x"],
)
def test_a_remote_server_is_refused_before_connecting(local, monkeypatch, url):
    monkeypatch.setattr(disposable_postgres.sa, "create_engine", lambda *_a, **_k: pytest.fail("connected"))
    with pytest.raises(AssertionError):
        require_disposable_postgres(sa.make_url(url))


def test_hosted_ci_needs_no_marker(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(disposable_postgres.sa, "create_engine", lambda *_a, **_k: pytest.fail("connected"))
    require_disposable_postgres(URL)


def test_the_gate_is_the_only_place_that_decides():
    here = os.path.dirname(__file__)
    for name in sorted(os.listdir(here)):
        if name.endswith(".py") and name not in {"disposable_postgres.py", "test_disposable_postgres.py"}:
            with open(os.path.join(here, name), encoding="utf-8") as handle:
                assert "GITHUB_ACTIONS" not in handle.read(), name
