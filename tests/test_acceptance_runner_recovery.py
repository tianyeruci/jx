from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "full_cleaning_acceptance.py"
SPEC = importlib.util.spec_from_file_location("full_cleaning_acceptance", SCRIPT)
assert SPEC and SPEC.loader
runner_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner_module)


class FakeResponse:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class FakeClient:
    def __init__(self, manifest: Path):
        self.manifest = manifest
        self.calls: list[tuple[str, str, dict]] = []
        self.fail_approval = False

    def get(self, path: str, **kwargs):
        self.calls.append(("GET", path, kwargs))
        assert self.manifest.exists()
        return FakeResponse(200, {"items": []})

    def post(self, path: str, **kwargs):
        self.calls.append(("POST", path, kwargs))
        if path.endswith("/approve") and self.fail_approval:
            raise httpx.ReadTimeout("synthetic response loss")
        if path.endswith("/upload-batches"):
            return FakeResponse(200, {"batch_id": "batch-1"})
        return FakeResponse(200, {})

    def close(self):
        return None


class FakeKnowledge:
    def __init__(self, *args, **kwargs):
        self.closed = False

    def close(self):
        self.closed = True


@pytest.fixture
def setup_runner(monkeypatch, tmp_path):
    root = tmp_path / "inputs"
    root.mkdir()
    (root / "sample.md").write_text("synthetic acceptance", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    client = FakeClient(manifest)
    settings = SimpleNamespace(
        build_version="test-build",
        acceptance_cleaning_budget_max_yuan=5.0,
        internal_api_token="internal",
        admin_api_token="admin",
        knowledge_base_url="http://dify",
        dify_knowledge_api_key="key",
        dify_general_dataset_id="general",
        dify_course_dataset_id="course",
    )
    monkeypatch.setattr(runner_module, "get_settings", lambda: settings)
    monkeypatch.setattr(runner_module, "DifyKnowledgeClient", FakeKnowledge)
    monkeypatch.setattr(runner_module.httpx, "Client", lambda **kwargs: client)
    return runner_module, root, manifest, client, settings


def test_cli_resumes_with_identical_generated_inputs(setup_runner, monkeypatch):
    module, root, manifest, _, _ = setup_runner
    monkeypatch.setattr(module, "CASE_SPECS", {})
    monkeypatch.setattr(module, "_acceptance_case_specs", lambda: {})
    monkeypatch.setattr(
        "sys.argv",
        [
            str(SCRIPT), "--base-url", "http://api:8000", "--input-root", str(root),
            "--manifest-path", str(manifest), "--skip-batch-submission",
        ],
    )
    monkeypatch.setattr(module.AcceptanceRunner, "run_multi_case", lambda *args: None)
    monkeypatch.setattr(module.AcceptanceRunner, "run_public_chat_checks", lambda self: None)
    assert module.main() == 0
    original = json.loads(manifest.read_text(encoding="utf-8"))
    fingerprint = module._input_inventory_fingerprint(root)
    assert module.main() == 0
    resumed = json.loads(manifest.read_text(encoding="utf-8"))
    assert resumed["run_id"] == original["run_id"]
    assert module._input_inventory_fingerprint(root) == fingerprint
    (root / "_generated" / "consult-safe.pdf").unlink()
    with pytest.raises(ValueError, match="缺少原始合成样本"):
        module.main()
    assert not (root / "_generated" / "consult-safe.pdf").exists()


def test_manifest_precedes_first_http_and_resumes_identity(setup_runner):
    module, root, manifest, client, _ = setup_runner
    runner = module.AcceptanceRunner(
        base_url="http://api:8000/", input_root=root, manifest_path=manifest
    )
    first = json.loads(manifest.read_text(encoding="utf-8"))
    assert first["schema_version"] == 4
    assert first["run_id"] and first["run_fingerprint"]
    assert client.calls == []
    runner.close()
    resumed = module.AcceptanceRunner(
        base_url="http://api:8000", input_root=root, manifest_path=manifest
    )
    assert resumed.report["run_id"] == first["run_id"]
    assert resumed._manifest["run_fingerprint"] == first["run_fingerprint"]
    resumed.close()


def test_corrupt_manifest_fails_closed_without_overwrite(setup_runner):
    module, root, manifest, _, _ = setup_runner
    manifest.write_text(
        '{"schema_version": 4, "kind": "acceptance_cleanup_manifest"}', encoding="utf-8"
    )
    original = manifest.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError, match="manifest"):
        module.AcceptanceRunner(base_url="http://api:8000", input_root=root, manifest_path=manifest)
    assert manifest.read_text(encoding="utf-8") == original


def test_uploads_forward_run_pair(setup_runner):
    module, root, manifest, client, _ = setup_runner
    runner = module.AcceptanceRunner(
        base_url="http://api:8000", input_root=root, manifest_path=manifest
    )
    runner._upload(
        case_id="sample",
        path=root / "sample.md",
        spec={"strategy": "raw_acceptance", "kb": "general"},
    )
    data = next(
        kwargs["data"]
        for method, path, kwargs in client.calls
        if method == "POST" and path.endswith("/upload-batches")
    )
    assert data["acceptance_run_id"] == runner._manifest["run_id"]
    assert data["acceptance_run_fingerprint"] == runner._manifest["run_fingerprint"]
    runner.close()


def test_multi_upload_forwards_run_pair(setup_runner):
    module, root, manifest, client, _ = setup_runner
    second = root / "second.md"
    second.write_text("second synthetic acceptance", encoding="utf-8")
    runner = module.AcceptanceRunner(
        base_url="http://api:8000", input_root=root, manifest_path=manifest
    )
    runner._upload_many(
        case_id="multi",
        paths=[root / "sample.md", second],
        spec={"strategy": "raw_acceptance", "kb": "general"},
    )
    data = next(
        kwargs["data"]
        for method, path, kwargs in client.calls
        if method == "POST" and path.endswith("/upload-batches")
    )
    assert data["acceptance_run_id"] == runner._manifest["run_id"]
    assert data["acceptance_run_fingerprint"] == runner._manifest["run_fingerprint"]
    runner.close()


def test_unknown_approval_is_persisted_and_not_retried(setup_runner):
    module, root, manifest, client, _ = setup_runner
    runner = module.AcceptanceRunner(
        base_url="http://api:8000", input_root=root, manifest_path=manifest
    )
    client.fail_approval = True
    task = [
        {
            "mode": "batch",
            "status": "awaiting_approval",
            "task_id": "task-1",
            "candidate_fingerprint": "f" * 64,
            "estimated_cost_high": "0.01",
        }
    ]
    with pytest.raises(RuntimeError, match="unknown"):
        runner._approve_batch_model_tasks(kb="general", batch_id="b", tasks=task)
    persisted = json.loads(manifest.read_text(encoding="utf-8"))
    assert persisted["budget"]["approval_intents"]["task-1"]["status"] == "unknown"
    calls = len(client.calls)
    with pytest.raises(RuntimeError, match="unknown"):
        runner._approve_batch_model_tasks(kb="general", batch_id="b", tasks=task)
    assert len(client.calls) == calls
    runner.close()


def test_second_process_cannot_open_same_manifest(setup_runner):
    module, root, manifest, _, _ = setup_runner
    first = module.AcceptanceRunner(
        base_url="http://api:8000", input_root=root, manifest_path=manifest
    )
    with pytest.raises(RuntimeError, match="另一个验收 runner"):
        module.AcceptanceRunner(base_url="http://api:8000", input_root=root, manifest_path=manifest)
    first.close()


def test_direction_baseline_is_separate_from_cleanup_targets(setup_runner):
    module, root, manifest, _, _ = setup_runner
    first = module.AcceptanceRunner(
        base_url="http://api:8000", input_root=root, manifest_path=manifest
    )
    first._manifest["direction_baseline_codes"] = ["existing"]
    first._manifest["targets"]["direction_codes"] = ["created-by-run"]
    first._write_manifest()
    first.close()
    resumed = module.AcceptanceRunner(
        base_url="http://api:8000", input_root=root, manifest_path=manifest
    )
    assert resumed._initial_direction_codes == {"existing"}
    assert resumed._manifest["targets"]["direction_codes"] == ["created-by-run"]
    resumed.close()


def test_recovered_intent_becomes_unknown_without_second_post(setup_runner):
    module, root, manifest, client, _ = setup_runner
    first = module.AcceptanceRunner(
        base_url="http://api:8000", input_root=root, manifest_path=manifest
    )
    first._manifest["budget"]["approval_intents"]["task-1"] = {
        "fingerprint": "f" * 64,
        "status": "intent",
        "reserved": True,
        "estimated_yuan": "0.01",
    }
    first._manifest["budget"]["spent_yuan"] = "0.01"
    first._write_manifest()
    first.close()
    resumed = module.AcceptanceRunner(
        base_url="http://api:8000", input_root=root, manifest_path=manifest
    )
    calls = len(client.calls)
    with pytest.raises(RuntimeError, match="recovered"):
        resumed._approve_batch_model_tasks(
            kb="general",
            batch_id="b",
            tasks=[
                {
                    "mode": "batch",
                    "status": "awaiting_approval",
                    "task_id": "task-1",
                    "candidate_fingerprint": "f" * 64,
                }
            ],
        )
    assert len(client.calls) == calls
    assert json.loads(manifest.read_text(encoding="utf-8"))["budget"]["unknown_holds"]["task-1"]
    resumed.close()


def test_disabled_course_dataset_skips_direction_endpoint(setup_runner):
    module, root, manifest, client, settings = setup_runner
    settings.dify_course_dataset_id = ""
    settings.course_catalog_auto_publish = False
    runner = module.AcceptanceRunner(
        base_url="http://api:8000", input_root=root, manifest_path=manifest
    )
    assert not any(path.endswith("catalog-directions") for _, path, _ in client.calls)
    assert runner._initial_direction_codes == set()
    runner.close()


def test_new_acceptance_case_set_excludes_retired_course_scope():
    specs = runner_module._acceptance_case_specs()
    assert specs
    assert all(
        not runner_module.is_disabled_course_scope(
            strategy_code=spec.get("strategy"), knowledge_base_code=spec.get("kb")
        )
        for spec in specs.values()
    )
    assert "course_route_catalog_synthetic" not in specs
    assert "consult_safe_docx" in specs
