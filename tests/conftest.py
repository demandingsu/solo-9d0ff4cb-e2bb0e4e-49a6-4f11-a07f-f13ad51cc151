from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.clock import FakeClock
from app.main import create_app
from app.manifest import new_keypair

START = 1_800_000_000.0


PRIV, PUB = new_keypair()


def make_client(db_path, clock: FakeClock, auto_backfill: bool = False) -> TestClient:
    app = create_app(
        db_path=str(db_path),
        clock=clock,
        private_key_hex=PRIV,
        public_key_hex=PUB,
        auto_backfill=auto_backfill,
    )
    return TestClient(app)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(START)


@pytest.fixture
def client(tmp_path, clock):
    with make_client(tmp_path / "state.db", clock) as c:
        yield c


@pytest.fixture
def new_client(tmp_path):
    def factory(at: float = START, auto_backfill: bool = False):
        return make_client(
            tmp_path / "state.db", FakeClock(at), auto_backfill=auto_backfill
        )

    return factory
