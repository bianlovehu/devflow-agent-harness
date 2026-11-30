# 文件用途：在隔离PostgreSQL验证复核记录保存、报告绑定及进程恢复。
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
import test_persistence_integration as persistence
from devflow.analysis.fake_model import FixtureModel
from devflow.analysis.pr_report import ACCEPTED_DRAFT, PR_PIPELINE
from devflow.analysis.report_review import digest
from devflow.core.config import PROJECT_ROOT
from devflow.storage.models import RunJournal, RunRecord
from devflow.workflows.schemas import RunBudget
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_week03_integration import agent_run

context = persistence.context
pytestmark = pytest.mark.skipif(
    os.getenv("DEVFLOW_TEST_DATABASE") != "1", reason="isolated PostgreSQL required"
)


def assert_bound(context, run_id):
    run = context.client.get(f"/api/v1/runs/{run_id}").json()
    assert run["status"] == "succeeded", run
    response = context.client.get(f"/api/v1/runs/{run_id}/report")
    assert response.status_code == 200, response.text
    payload = response.json()
    record = payload["review"]
    assert record["output_report_sha256"] == digest(payload["report"])
    assert record["input_report_sha256"] == digest(record["initial_report"])
    assert record["review_calls"] == 1 and record["supplement_rounds"] == 0
    assert payload["report"]["semantic_support"]["status"] == "not_reviewed"
    assert "模型复核意见（辅助）" in payload["markdown"]
    return record


def test_real_worker_persists_review_and_binds_exported_report(context):
    run_id, worker = agent_run(context)
    assert worker.run_once()
    assert assert_bound(context, run_id)["status"] == "completed"


@pytest.mark.parametrize("point", ["request", "reply"])
def test_recovery_of_review_in_real_process_does_not_resend(context, point):
    run_id, worker = agent_run(context)
    child = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("report_review_crash_worker.py")),
            context.database_name,
            str(context.store.root),
            str(run_id),
            point,
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        timeout=50,
    )
    assert child.returncode == 73, child.stderr.decode(errors="replace")
    with Session(context.engine) as session, session.begin():
        run = session.get(RunRecord, UUID(str(run_id)))
        run.lease_expires_at = session.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)
    claimed = worker.claim(run_id)
    assert claimed
    worker.execute(*claimed)
    record = assert_bound(context, run_id)
    assert record["status"] == ("completed" if point == "reply" else "review_unavailable")


def verified_run(context, model_factory=None):
    run_id, worker = agent_run(context, model_factory=model_factory, report_pipeline=PR_PIPELINE)
    with Session(context.engine) as session:
        run = session.get(RunRecord, run_id)
        assert run.configuration["pr_report_pipeline"] == PR_PIPELINE
        assert run.configuration["budget"] == RunBudget().model_dump()
    return run_id, worker


def assert_preserved_draft(context, run_id, reason):
    result = context.client.get(f"/api/v1/runs/{run_id}").json()
    assert result["status"] == "succeeded", result
    assert result["result"]["stop_reason"] == reason
    response = context.client.get(f"/api/v1/runs/{run_id}/report")
    assert response.status_code == 200, response.text
    output = response.json()
    assert output["review"]["status"] == "review_unavailable"
    with Session(context.engine) as session:
        saved = session.get(RunJournal, (run_id, ACCEPTED_DRAFT)).payload
    assert output["review"]["input_report_sha256"] == saved["sha256"]
    assert output["review"]["output_report_sha256"] == digest(output["report"])
    assert output["report"]["findings"] == saved["result"]["report"]["findings"]


def test_verified_pr_keeps_draft_when_optional_review_exceeds_task_deadline(context):
    class ExpiringReview(FixtureModel):
        def complete(self, messages, tools, **kwargs):
            if json.loads(messages[1]["content"]).get("phase") == "review":
                with Session(context.engine) as session, session.begin():
                    row = session.get(RunRecord, run_id)
                    row.started_at -= timedelta(
                        seconds=row.configuration["budget"]["timeout_seconds"] + 1
                    )
            return super().complete(messages, tools, **kwargs)

    run_id, worker = verified_run(context, lambda _: ExpiringReview())
    worker.execute(*worker.claim(run_id))
    assert_preserved_draft(context, run_id, "timeout")


def test_verified_pr_publishes_durable_draft_after_crash_without_new_model_call(context):
    run_id, worker = verified_run(context, lambda _: pytest.fail("恢复不应发送模型请求"))
    child = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("report_review_crash_worker.py")),
            context.database_name,
            str(context.store.root),
            str(run_id),
            "request",
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        timeout=50,
    )
    assert child.returncode == 73, child.stderr.decode(errors="replace")
    with Session(context.engine) as session, session.begin():
        run = session.get(RunRecord, run_id)
        run.lease_expires_at = session.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)
    worker.execute(*worker.claim(run_id))
    assert_preserved_draft(context, run_id, "worker_lost")
