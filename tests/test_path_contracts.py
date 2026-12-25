from pathlib import Path

import pytest

from scripts.lint_path_contracts import ROOT, Project


def scan(root: Path, files: dict[str, str]) -> Project:
    for name, code in files.items():
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(code, encoding="utf-8")
    return Project.scan(root, map(Path, files))


@pytest.mark.parametrize("role", ["render", "worker"])
@pytest.mark.parametrize(
    "statement",
    [
        "import app.ui_main_thread as ui",
        "from .ui_main_thread import show",
        "from app import ui_main_thread as ui",
        "def f():\n    from . import ui_main_thread",
        "from importlib import import_module as load\nload('.ui_main_thread', __package__)",
        "import importlib\nimportlib.import_module(name)",
    ],
)
def test_block_main_thread_dependency(tmp_path: Path, role: str, statement: str) -> None:
    project = scan(
        tmp_path,
        {
            "app/ui_main_thread.py": "def show(): pass",
            f"app/task_{role}_thread.py": statement,
        },
    )
    assert len(project.errors) == 1
    assert project.errors[0].startswith("thread boundary:")


def test_follow_package_initialization_and_cycles(tmp_path: Path) -> None:
    project = scan(
        tmp_path,
        {
            "app/ui_main_thread.py": "",
            "app/bridge/__init__.py": "from app.ui_main_thread import show",
            "app/bridge/shared.py": "import app.draw_render_thread",
            "app/draw_render_thread.py": "import app.bridge.shared",
        },
    )
    assert project.errors == [
        "thread boundary: app.draw_render_thread -> app.bridge -> app.ui_main_thread"
    ]


def test_shared_code_and_nearest_tests(tmp_path: Path) -> None:
    project = scan(
        tmp_path,
        {
            "app/ui_main_thread.py": "from .shared import value",
            "app/shared.py": "value = 1",
            "app/draw_render_thread.py": "from .shared import value",
            "tests/test_direct.py": "import app.shared",
            "tests/test_indirect.py": "import app.draw_render_thread",
        },
    )
    assert not project.errors
    result = project.impact(Path("app/shared.py"), 1)
    assert result["related_test_files"] == 2
    assert result["suggested_tests"] == ["tests/test_direct.py"]


@pytest.mark.parametrize(
    ("name", "source", "error"),
    [
        ("store_hot", "import socket as s", "non-compute"),
        ("store_hot", "def f(): pass", "type annotations"),
        ("store_hot", "open('data')", "blocking operation"),
        ("store", "from experiments import runner", "production code"),
        ("store", "eval('1')", "dynamic evaluation"),
        ("BadName", "", "snake_case"),
    ],
)
def test_lint_rejects_invalid_source(tmp_path: Path, name: str, source: str, error: str) -> None:
    project = scan(tmp_path, {f"adl_lite/{name}.py": source})
    assert any(error in message for message in project.errors)


def test_public_and_concurrent_entrypoints() -> None:
    from adl_lite import Event, EventChain
    from adl_lite.events.chain import EventChain as Chain
    from adl_lite.events.event_hot import Event as HotEvent
    from adl_lite.models import Event as ModelEvent
    from experiments.concurrency.append_events_worker_thread import append_agent_events
    from experiments.e28_10k_concurrency import append_agent_events as worker

    assert Event is ModelEvent is HotEvent
    assert EventChain is Chain
    assert worker is append_agent_events
    assert ROOT.joinpath("dashboard/src/bootstrap_main_thread.tsx").is_file()


def test_definition_lookup_skips_compatibility_exports(tmp_path: Path) -> None:
    project = scan(
        tmp_path,
        {
            "app/api.py": "from .core import Engine as Engine",
            "app/core.py": "class Engine: pass",
            "app/other.py": "async def run(): pass",
        },
    )
    assert project.definitions["Engine"] == ["app/core.py:1"]
    assert project.definitions["run"] == ["app/other.py:1"]
