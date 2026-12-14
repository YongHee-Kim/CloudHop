from __future__ import annotations

import pytest

from cloudhop.core.demo import create_demo_sandbox


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Every test gets its own ~/.cloudhop (sessions, reports, rules)."""
    home = tmp_path / "cloudhop_home"
    monkeypatch.setenv("CLOUDHOP_HOME", str(home))
    return home


@pytest.fixture
def sandbox(tmp_path):
    od, gd = create_demo_sandbox(tmp_path / "sandbox")
    return od, gd
