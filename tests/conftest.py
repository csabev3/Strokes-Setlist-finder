import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from setlist_finder.models import Base

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def page1() -> dict:
    return json.loads((FIXTURES / "setlists_page1.json").read_text(encoding="utf-8"))


@pytest.fixture
def session():
    # In-memory SQLite keeps tests fast and offline; the models are portable.
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
