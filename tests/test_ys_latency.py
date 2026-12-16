"""Offline checks for the YS Dify 1.13.3 worker overlay."""

import json
import re
from pathlib import Path


def test_workflow_queue_is_exclusive_and_other_queues_are_unchanged():
    path = Path(__file__).parents[1] / "deploy" / "ys" / "compose.latency.json"
    services = json.loads(path.read_bytes())["services"]
    assert set(services) == {"worker", "worker-qa"}
    background = services["worker"]
    assert set(background) == {"environment"}
    assert set(background["environment"]) == {"CELERY_WORKER_QUEUES"}
    other = background["environment"]["CELERY_WORKER_QUEUES"].split(",")
    assert len(other) == len(set(other)) == 18
    assert set(other) == {
        "api_token",
        "dataset",
        "dataset_summary",
        "priority_dataset",
        "priority_pipeline",
        "pipeline",
        "mail",
        "ops_trace",
        "app_deletion",
        "plugin",
        "workflow_storage",
        "conversation",
        "workflow",
        "schedule_poller",
        "schedule_executor",
        "triggered_workflow_dispatcher",
        "trigger_refresh_executor",
        "retention",
    }
    qa = services["worker-qa"]
    assert set(qa) == {"extends", "environment", "image"}
    assert qa["extends"] == {"file": "/opt/dify/docker/docker-compose.yaml", "service": "worker"}
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", qa["image"])
    assert qa["environment"] == {
        "CELERY_WORKER_QUEUES": "workflow_based_app_execution",
        "CELERY_WORKER_CONCURRENCY": "3",
    }
    assert qa["environment"]["CELERY_WORKER_QUEUES"] not in other
