import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def controller(tmp_path, monkeypatch):
    """A controller with an empty database, open all day."""
    monkeypatch.setenv("NIGHTSHIFT_API_TOKEN", "test-token")
    monkeypatch.setenv("NIGHTSHIFT_ENFORCE_NIGHT_WINDOW", "0")
    c = load("controller_under_test", ROOT / "controller" / "controller.py")
    c.DATA_DIR = tmp_path / "data"
    c.JOBS_DIR = c.DATA_DIR / "jobs"
    c.DB_PATH = c.DATA_DIR / "nightshift.db"
    c.RESULTS_DIR = tmp_path / "results"
    return c
