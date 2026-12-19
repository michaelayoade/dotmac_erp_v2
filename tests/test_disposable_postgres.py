import ast
import re
from pathlib import Path

import disposable_postgres
import pytest
import sqlalchemy as sa
from disposable_postgres import DISPOSABLE_CLUSTER, require_disposable_postgres

TESTS = Path(__file__).parent
OWN = {"disposable_postgres.py", "test_disposable_postgres.py"}
URL = sa.make_url("postgresql+psycopg://postgres@127.0.0.1:1/postgres")

# Read the URL again without the gate, only after a gated fixture has run. A new one needs a decision.
REREADS = {
    "test_ar_opening_pg.py": 2,
    "test_ar_producer_pg.py": 3,
    "test_b3_supplier_payments_pg.py": 1,
    "test_b5_payroll_payout_pg.py": 1,
    "test_bank_recon_pg.py": 1,
    "test_billing_gl_vat_extract_pg.py": 1,
    "test_customers_web_pg.py": 1,
    "test_governance_policy_pg.py": 1,
    "test_importer_fresh_destination_pg.py": 1,
    "test_payee_bank_pg.py": 1,
}


class _Server:
    """Answers only the one question the gate may ask, and only on the URL it was given."""

    def __init__(self, name):
        self.name = name
        self.urls = []
        self.statements = []

    def create_engine(self, url, **_options):
        self.urls.append(url)
        return self

    def connect(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def scalar(self, statement):
        self.statements.append(str(statement))
        return self.name

    def dispose(self):
        pass


def _serve(monkeypatch, name):
    server = _Server(name)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(disposable_postgres.sa, "create_engine", server.create_engine)
    return server


def _no_connection(monkeypatch):
    monkeypatch.setattr(disposable_postgres.sa, "create_engine", lambda *_a, **_k: pytest.fail("connected"))


def test_a_marked_local_server_is_allowed_by_its_own_cluster_name(monkeypatch):
    server = _serve(monkeypatch, DISPOSABLE_CLUSTER)
    require_disposable_postgres(URL)
    assert server.urls == [URL]
    assert server.statements == ["SELECT current_setting('cluster_name')"]


@pytest.mark.parametrize("name", ["", None, "main", DISPOSABLE_CLUSTER + "x"])
def test_an_unmarked_server_is_refused(monkeypatch, name):
    _serve(monkeypatch, name)
    with pytest.raises(AssertionError, match="not marked as a disposable"):
        require_disposable_postgres(URL)


@pytest.mark.parametrize(
    "url",
    ["postgresql+psycopg://postgres@db.example/postgres", "postgresql+psycopg://postgres@127.0.0.1/postgres?host=x"],
)
def test_a_remote_server_is_refused_before_connecting(monkeypatch, url):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    _no_connection(monkeypatch)
    with pytest.raises(AssertionError, match="plain loopback"):
        require_disposable_postgres(sa.make_url(url))


def test_hosted_ci_needs_no_marker(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _no_connection(monkeypatch)
    require_disposable_postgres(URL)


@pytest.mark.parametrize("value", ["false", "", "1", "True"])
def test_only_the_exact_ci_value_skips_the_marker(monkeypatch, value):
    _serve(monkeypatch, "main")
    monkeypatch.setenv("GITHUB_ACTIONS", value)
    with pytest.raises(AssertionError, match="not marked as a disposable"):
        require_disposable_postgres(URL)


def test_the_gate_survives_python_optimisation():
    tree = ast.parse((TESTS / "disposable_postgres.py").read_text(encoding="utf-8"))
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.Assert)]


def test_every_file_that_takes_the_url_goes_through_the_gate():
    gated, rereads = set(), {}
    for path in sorted(TESTS.glob("**/*.py")):
        if path.name in OWN:
            continue
        source = path.read_text(encoding="utf-8")
        assert "GITHUB_ACTIONS" not in source, path.name
        takes = len(
            re.findall(r"""environ\.get\(\s*["']ERP_TEST_POSTGRES_URL|getenv\(\s*["']ERP_TEST_POSTGRES_URL""", source)
        )
        calls = len(re.findall(r"^\s+require_disposable_postgres\(", source, re.MULTILINE))
        assert takes == calls, f"{path.name}: {takes} reads of the URL, {calls} gate calls"
        if takes:
            gated.add(path.name)
        if again := len(re.findall(r"""environ\[\s*["']ERP_TEST_POSTGRES_URL""", source)):
            rereads[path.name] = again
        constants = [node.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Constant)]
        named = constants.count("ERP_TEST_POSTGRES_URL")
        assert named == takes + again, f"{path.name}: the URL is read in a form this test does not know"
    assert len(gated) == 10
    assert rereads == REREADS
