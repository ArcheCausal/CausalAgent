"""Check real Flask/MySQL edit transactions, queue handoff and trusted research inputs."""

from concurrent.futures import ThreadPoolExecutor
import asyncio
import json
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pandas as pd

from Agent.Processing.fold_processing import get_data_summary
from Agent.Report.assets import build_chart_assets
from Agent.Report.document import MarkdownBlock, ReportDraft, build_report_document
from Agent.causal_agent.nodes import agent_node
from Agent.data_processing.persistence import read_research_inputs
from Agent.deep_agent.context import TrustedJobIdentity
from app import create_app
from app.agent import job_service as jobs
from app.agent.worker.graph_runner import _initial_graph_input
from app.db import get_read_connection, get_write_connection
from config.database_settings import database_settings
from Database.analysis_contexts import AnalysisContextFencedError, preprocess_version


def test_edit(app, username, password):
    client = app.test_client()
    assert client.post("/api/register", json={"username": username, "password": password}).status_code == 200
    auth = client.post("/api/login", json={"username": username, "password": password}).get_json()
    token = auth["csrf_token"]
    session_id = client.post("/api/new_chat").get_json()["new_session_id"]
    dataset = Path(__file__).resolve().parents[2] / "dataset" / "sachs.csv"
    with dataset.open("rb") as file:
        uploaded = client.post("/api/upload_file", data={"file": (file, dataset.name)})
    assert uploaded.status_code in {200, 201}
    file_id = uploaded.get_json()["file"]["user_file_id"]
    request_headers = {"Idempotency-Key": str(uuid4())}
    created = client.post(
        "/api/agent/jobs",
        json={"session_id": session_id, "message": "要替换的输入", "input_user_file_id": file_id},
        headers=request_headers,
    )
    assert created.status_code == 202
    initial = created.get_json()
    title = "用户自定义标题"
    assert client.post("/api/change_session", json={"session_id": session_id, "title": title}).status_code == 200
    worker = jobs.claim_next_job("edit-acceptance-worker")
    assert worker and worker["job_id"] == initial["job_id"]
    frame = pd.read_csv(dataset)
    parameters = get_data_summary(frame)
    charts = {key: chart.model_dump(mode="json") for key, chart in build_chart_assets(frame, parameters).items()}
    assert charts
    output = {"chart_assets": charts}
    version_options = {
        "job_id": worker["job_id"], "worker_id": worker["worker_id"],
        "attempt_count": worker["attempt_count"], "lease_epoch": worker["lease_epoch"],
        "call_id": str(uuid4()), "source_file_hash": worker["input_file_hash"],
        "recipe": {"pipeline": "csv_profile_charts_summary_v1", "target": None, "treatment": None},
    }
    version = preprocess_version(output=output, **version_options)
    assert version and preprocess_version(output=output, **version_options) == version
    user_id = worker["user_id"]
    edit_url = f"/api/sessions/{session_id}/messages/{initial['message_id']}/edit-resend"
    payload = {"message": "编辑后的输入", "conversation_version": initial["conversation_version"]}
    edit_key = str(uuid4())

    def submit(test_client=client, *, key=edit_key, body=payload, csrf=token):
        return test_client.post(edit_url, json=body, headers={"Idempotency-Key": key, "X-CSRF-Token": csrf})

    assert submit(csrf="").status_code == 403
    history = client.get(f"/api/load_session?session={session_id}").get_json()
    assert len(history["messages"]) == 1 and history["messages"][0]["editable"]
    assert submit(body={**payload, "input_user_file_id": file_id}).status_code == 400

    # Force MySQL to reject the replacement ledger write after the suffix was marked.
    trigger = f"reject_edit_{uuid4().hex}"
    with get_write_connection() as connection:
        cursor = connection.cursor()
        cursor.execute(
            f"CREATE TRIGGER {trigger} BEFORE INSERT ON analysis_job_inputs FOR EACH ROW "
            "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'edit acceptance rollback'"
        )
    try:
        assert submit().status_code == 500
        after = client.get(f"/api/load_session?session={session_id}").get_json()
        assert after["conversation_version"] == history["conversation_version"]
        assert [row["message_id"] for row in after["messages"]] == [initial["message_id"]]
        assert jobs.get_job_by_id(worker["job_id"])["status"] == "running"
    finally:
        with get_write_connection() as connection:
            connection.cursor().execute(f"DROP TRIGGER {trigger}")

    gate = Barrier(2)

    def replay_concurrently(key):
        with app.test_client() as test_client:
            logged_in = test_client.post("/api/login", json={"username": username, "password": password}).get_json()
            gate.wait(timeout=10)
            response = submit(test_client, csrf=logged_in["csrf_token"], key=key)
            return response.status_code, response.get_json()

    with ThreadPoolExecutor(max_workers=2) as executor:
        a, b = executor.map(replay_concurrently, [edit_key, edit_key])
    assert sorted([a[0], b[0]]) == [200, 202]
    assert a[1]["job_id"] == b[1]["job_id"]
    assert a[1]["conversation_version"] == b[1]["conversation_version"] == history["conversation_version"] + 2
    assert submit(body={**payload, "message": "不同请求"}).get_json()["code"] == "idempotency_conflict"
    assert submit(key=str(uuid4())).get_json()["code"] == "conversation_version_conflict"
    old = jobs.get_job_by_id(worker["job_id"])
    assert (old["status"], old["execution_state"]) == ("canceled", "draining")
    assert jobs.claim_next_job("edit-probe") is None

    assert jobs.write_event(
        worker["job_id"], worker["worker_id"], worker["attempt_count"],
        "progress", {"type": "progress", "message": "迟到"}, lease_epoch=worker["lease_epoch"],
    ) is None
    assert not jobs.complete_job_with_chat(
        worker, worker["worker_id"], "final_result", {"type": "final_result"},
        {"type": "text", "summary": "迟到"}, {}, lease_epoch=worker["lease_epoch"],
    )
    try:
        preprocess_version(output=output, **version_options)
    except AnalysisContextFencedError:
        pass
    else:
        raise AssertionError("The old lease was able to submit a preprocessing version")
    foreign = app.test_client()
    other_user = f"foreign_{uuid4().hex[:12]}"
    assert foreign.post("/api/register", json={"username": other_user, "password": password}).status_code == 200
    foreign_auth = foreign.post("/api/login", json={"username": other_user, "password": password}).get_json()
    assert submit(foreign, csrf=foreign_auth["csrf_token"], key=str(uuid4())).status_code == 404
    assert client.get(f"/api/agent/jobs/{worker['job_id']}/events").status_code == 404

    final = client.get(f"/api/load_session?session={session_id}").get_json()
    assert [message["message_id"] for message in final["messages"]] == [a[1]["message_id"]]
    assert final["conversation_version"] == a[1]["conversation_version"]
    sessions = dict(client.get("/api/sessions").get_json())
    assert sessions[session_id]["preview"] == title
    with get_read_connection(consistency="strong") as connection:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT COUNT(*) AS total, SUM(replaced_by_job_id IS NOT NULL) AS replaced
            FROM chat_messages WHERE session_id = %s AND user_id = %s
            """,
            (session_id, user_id),
        )
        assert cursor.fetchone() == {"total": 3, "replaced": 2}
    def edit_again(message_id, version, text):
        response = client.post(
            f"/api/sessions/{session_id}/messages/{message_id}/edit-resend",
            json={"message": text, "conversation_version": version},
            headers={"X-CSRF-Token": token, "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 202
        return response.get_json()

    next_edit = edit_again(a[1]["message_id"], a[1]["conversation_version"], "再次编辑")
    queued = jobs.get_job_by_id(a[1]["job_id"])
    assert (queued["status"], queued["execution_state"]) == ("canceled", None)
    assert jobs.claim_next_job("edit-probe") is None
    assert jobs.release_execution_ownership(
        worker["job_id"], worker["worker_id"], worker["attempt_count"], worker["lease_epoch"],
    )
    replacement = jobs.claim_next_job("edit-probe")
    assert replacement["job_id"] == next_edit["job_id"]
    assert replacement["input_user_file_id"] == file_id
    progress_id = jobs.write_event(
        replacement["job_id"], replacement["worker_id"], replacement["attempt_count"],
        "progress", {"type": "progress", "message": "已开始"}, lease_epoch=replacement["lease_epoch"],
    )
    assert progress_id is not None
    assert jobs.complete_job_with_chat(
        replacement, replacement["worker_id"], "interrupt",
        {"type": "interrupt", "message": "请补充信息", "question_id": "queue-handoff"},
        {"type": "human_input_required", "summary": "请补充信息"}, None,
        question_id="queue-handoff", lease_epoch=replacement["lease_epoch"],
    )
    resumed_stream = client.get(f"/api/agent/jobs/{replacement['job_id']}/events", headers={"Last-Event-ID": str(progress_id)})
    events = resumed_stream.get_data(as_text=True)
    assert resumed_stream.status_code == 200 and "event: interrupt" in events and "event: progress" not in events
    waiting_version = client.get(f"/api/load_session?session={session_id}").get_json()["conversation_version"]
    waiting_edit = edit_again(next_edit["message_id"], waiting_version, "替换正在等待输入的任务")
    waiting = jobs.get_job_by_id(replacement["job_id"])
    assert (waiting["status"], waiting["execution_state"]) == ("canceled", None)
    replacement = jobs.claim_next_job("edit-probe")
    assert replacement["job_id"] == waiting_edit["job_id"]
    jobs.cancel_job(user_id, replacement["job_id"], str(uuid4()))
    assert jobs.release_execution_ownership(
        replacement["job_id"], replacement["worker_id"], replacement["attempt_count"], replacement["lease_epoch"],
    )
    assert client.post("/api/delete_file", json={"file_id": file_id}).status_code == 200
    latest_version = client.get(f"/api/load_session?session={session_id}").get_json()["conversation_version"]
    unavailable = client.post(
        f"/api/sessions/{session_id}/messages/{waiting_edit['message_id']}/edit-resend",
        json={"message": "原文件不可使用", "conversation_version": latest_version},
        headers={"X-CSRF-Token": token, "Idempotency-Key": str(uuid4())},
    )
    assert unavailable.status_code == 409 and unavailable.get_json()["code"] == "edit_file_unavailable"


def test_historical_answer_reanalysis(app, username, password):
    client = app.test_client()
    assert client.post("/api/register", json={"username": username, "password": password}).status_code == 200
    auth = client.post("/api/login", json={"username": username, "password": password}).get_json()
    csrf = auth["csrf_token"]
    session_id = client.post("/api/new_chat").get_json()["new_session_id"]
    dataset = Path(__file__).resolve().parents[2] / "dataset" / "sachs.csv"
    with dataset.open("rb") as file:
        uploaded = client.post("/api/upload_file", data={"file": (file, dataset.name)})
    assert uploaded.status_code in {200, 201}
    file_id = uploaded.get_json()["file"]["user_file_id"]

    def create(message):
        response = client.post(
            "/api/agent/jobs",
            json={"session_id": session_id, "message": message, "input_user_file_id": file_id},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 202
        return response.get_json()["job_id"]

    def claim(job_id):
        job = jobs.claim_next_job("edit-reanalysis-acceptance")
        assert job and job["job_id"] == job_id
        return job

    def interrupt(job_id, question_id, question, *, plan_version=None):
        worker = claim(job_id)
        interaction = {"message": question, "interaction_type": "data_processing_question"}
        if plan_version is not None:
            interaction.update(interaction_type="data_processing_plan_confirmation", plan_version=plan_version)
        assert jobs.complete_job_with_chat(
            worker, worker["worker_id"], "interrupt",
            {"type": "interrupt", "message": question, "question_id": question_id, "interaction": interaction},
            {"type": "human_input_required", "summary": question}, None,
            question_id=question_id, lease_epoch=worker["lease_epoch"],
        )
        return worker["user_id"]

    def resume(job_id, question, answer):
        result = client.post(
            f"/api/agent/jobs/{job_id}/resume", json={"question_id": question, "answer": answer},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert result.status_code == 202 and result.get_json()["job_id"] == job_id
        return result.get_json()["message_id"]

    def finish(job_id, result):
        worker = claim(job_id)
        document = build_report_document(ReportDraft(title=result, blocks=[MarkdownBlock(id="result", content=result)]))
        assert jobs.complete_job_with_chat(
            worker, worker["worker_id"], "final_result", {"type": "final_result"},
            {"type": "report", "document": document.model_dump(mode="json")},
            {}, lease_epoch=worker["lease_epoch"],
        )

    job_id = create("分析改变处理变量后的结果")
    user_id = interrupt(job_id, "units", "观察单位是什么？")
    resume(job_id, "units", "按日")
    plan_version = "f" * 64
    interrupt(job_id, "plan", "请确认处理方案", plan_version=plan_version)
    receipt_id = resume(job_id, "plan", {"action": "confirm", "plan_version": plan_version})
    interrupt(job_id, "dose", "处理变量增加多少？")
    answer_id = resume(job_id, "dose", "增加 5%")
    finish(job_id, "原分析结果")
    later_job = create("独立研究 B")
    finish(later_job, "研究 B 的报告")

    def history():
        response = client.get(f"/api/load_session?session={session_id}")
        assert response.status_code == 200
        return response.get_json()

    def edit(message_id, message, version):
        return client.post(
            f"/api/sessions/{session_id}/messages/{message_id}/edit-resend",
            json={"message": message, "conversation_version": version},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )

    original = history()
    old_messages = {entry["message_id"]: entry for entry in original["messages"]}
    assert old_messages[receipt_id]["editable"] is False
    assert old_messages[answer_id]["editable"] is True
    refused = edit(receipt_id, "不能编辑回执", original["conversation_version"])
    assert refused.status_code == 409 and refused.get_json()["code"] == "message_read_only"
    response = edit(answer_id, "改成 10%", original["conversation_version"])
    assert response.status_code == 202
    replacement = response.get_json()
    assert replacement["execution_mode"] == "reanalyze" and replacement["job_id"] != job_id
    visible = history()["messages"]
    assert [entry["message_id"] for entry in visible] == [
        *[mid for mid in old_messages if mid < answer_id], replacement["message_id"],
    ]
    assert visible[-1]["text"] == "改成 10%" and visible[-1]["editable"] is True
    assert jobs.get_job_by_id(later_job)["status"] == "succeeded"
    assert client.get(f"/api/agent/jobs/{later_job}/events").status_code == 404
    with get_read_connection(consistency="strong") as connection:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT m.content, m.replaced_by_job_id, a.attachment_type FROM chat_messages m "
            "JOIN chat_attachments a ON a.message_id = m.id "
            "WHERE m.analysis_job_id = %s AND m.message_type = 'ai'", (later_job,),
        )
        assert cursor.fetchone() == {
            "content": "研究 B 的报告", "replaced_by_job_id": replacement["job_id"], "attachment_type": "report_document",
        }

    # Another editing pass uses the same original question and keeps only the latest answer.
    repeat = edit(replacement["message_id"], "改成 20%", replacement["conversation_version"])
    assert repeat.status_code == 202
    new_job = repeat.get_json()["job_id"]
    worker = claim(new_job)
    identity = TrustedJobIdentity(
        job_id=new_job, session_id=session_id, user_id=user_id,
        worker_id=worker["worker_id"], attempt_count=worker["attempt_count"], lease_epoch=worker["lease_epoch"],
        input_identity=worker["input_file_hash"],
    )
    source = read_research_inputs(identity)[0]
    assert json.loads(source["text"]) == {
        "原研究需求": "分析改变处理变量后的结果",
        "仍有效的前序问答": [{"question": "观察单位是什么？", "answer": "按日"}],
        "本次澄清问题": "处理变量增加多少？",
        "本次新答复": "改成 20%",
    }
    initial = jobs.get_initial_input_value(new_job)
    assert initial["fork_from"] is None
    state = asyncio.run(_initial_graph_input(
        initial, user_id=user_id, username=username, session_id=session_id, job_id=new_job,
        input_user_file_id=worker["input_user_file_id"], input_object_id=worker["input_object_id"],
        input_file_hash=worker["input_file_hash"], input_filename=worker["input_filename"],
    ))
    assert all(message.content not in {"增加 5%", "改成 10%", "原分析结果", "独立研究 B", "研究 B 的报告"}
               for message in state["messages"])
    assert asyncio.run(agent_node(state, None))["route_decision"] == "data_processing"
    # Keep the edited history and persist a failure under the new Job.
    assert jobs.complete_job_with_chat(
        worker, worker["worker_id"], "error", {"type": "error", "message": "处理失败"},
        {"type": "text", "summary": "处理失败"}, None, lease_epoch=worker["lease_epoch"],
    )
    assert [entry["text"] for entry in history()["messages"][-2:]] == ["改成 20%", "处理失败"]


if __name__ == "__main__":
    if not database_settings.MYSQL_DATABASE.startswith("causalagent_edit"):
        raise SystemExit("This acceptance test requires a disposable causalagent_edit* database.")
    test_edit(create_app(), f"fence_{uuid4().hex[:12]}", f"A3{uuid4()}")
    test_historical_answer_reanalysis(create_app(), f"answer_{uuid4().hex[:12]}", f"A3{uuid4()}")
    print("Flask/MySQL: rollback, permissions, repeat edits, lease handoff, retained records and child research input passed.")
