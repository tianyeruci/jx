from __future__ import annotations

import runpy
from pathlib import Path

import pytest


def test_reconcile_script_delegates_to_canonical_cli(monkeypatch):
    from ai_management import operation_cli

    called: dict[str, object] = {}

    def fake_main(argv=None):
        called["argv"] = argv
        return 7

    monkeypatch.setattr(operation_cli, "main", fake_main)
    script = Path(__file__).parents[1] / "scripts" / "reconcile_cleaning_operation.py"
    with pytest.raises(SystemExit) as exc_info:
        runpy.run_path(str(script), run_name="__main__")

    assert exc_info.value.code == 7
    assert called == {"argv": None}
