"""Require an explicit port for the disposable local GreptimeDB stack."""

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.getgroup("greptimedb").addoption("--greptimedb-port", type=int, default=None)


@pytest.fixture(scope="session")
def endpoint(pytestconfig: pytest.Config) -> str:
    port = pytestconfig.getoption("--greptimedb-port")
    if port is None:
        pytest.skip("Requires a seeded local GreptimeDB stack and --greptimedb-port")
    if not 1 <= port <= 65535:
        pytest.fail("--greptimedb-port must be between 1 and 65535")
    return f"http://127.0.0.1:{port}"
