"""Create a new Job from a visible user message and preserve the old suffix for audit."""

from hashlib import sha256
from uuid import uuid4

import mysql.connector
from mysql.connector import errorcode

from app.agent import job_service as jobs
from app.agent.message_edit_sources import EDIT_INPUT_COLUMNS, EditSources
from app.chat.session_title import build_session_title
from app.db import get_write_connection
from Database.analysis_contexts import (
    capture_context_version,
    create_or_reuse_context_for_frozen_file,
    restore_context_version,
)


class EditConflict(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _replay(cursor, *, user_id: int, key: str, fingerprint: str):
    cursor.execute(
        """
        SELECT j.job_id, j.status, i.chat_message_id, i.conversation_version, i.fork_from
        FROM analysis_jobs j JOIN analysis_job_inputs i ON i.job_id = j.job_id AND i.sequence = 0
        WHERE j.user_id = %s AND j.idempotency_key = %s AND j.request_fingerprint = %s
        """,
        (user_id, key, fingerprint),
    )
    row = cursor.fetchone()
    if row:
        return _result(row, existing=True)
    cursor.execute(
        "SELECT 1 FROM analysis_jobs WHERE user_id = %s AND idempotency_key = %s", (user_id, key)
    )
    if cursor.fetchone():
        raise EditConflict("idempotency_conflict", "幂等键已用于其他请求")
    return None


def _result(row, *, existing):
    return {
        "success": True,
        "job_id": str(row["job_id"]),
        "status": row["status"],
        "message_id": int(row["chat_message_id"]),
        "conversation_version": int(row["conversation_version"]),
        "execution_mode": "resume_checkpoint" if row["fork_from"] else "reanalyze",
        "existing": existing,
    }


def _freeze_file(cursor, *, user_id, target):
    original = jobs._json_loads(target["file_at_submit"]) or {}
    user_file_id = original.get("input_user_file_id")
    if user_file_id is None:
        return dict.fromkeys(jobs.FILE_SNAPSHOT_COLUMNS)
    try:
        snapshot = jobs._load_file_snapshot(cursor, user_id, user_file_id)
    except PermissionError:
        snapshot = None
    if (
        not snapshot
        or snapshot["input_object_id"] != original["input_object_id"]
        or snapshot["input_file_hash"] != original["input_file_hash"]
    ):
        raise EditConflict("edit_file_unavailable", "原消息的冻结文件已不可用，请通过普通发送选择新文件")
    return {column: original[column] for column in jobs.FILE_SNAPSHOT_COLUMNS}


def edit_message(
    *, user_id: int, session_id: str, message_id: int, message: str,
    version: int,
    idempotency_key: str, request_id: str,
) -> dict:
    normalized = jobs._validate_input_text(message)
    key = jobs.normalize_idempotency_key(idempotency_key)
    request_id = jobs._validate_request_id(request_id)
    if not 0 < message_id < 2**63:
        raise ValueError("消息 ID 无效")
    if type(version) is not int or not 0 <= version < 2**64:
        raise ValueError("会话版本无效")
    fingerprint = sha256(jobs._json_dumps([
        "edit", session_id, message_id, normalized, version, None, False,
    ]).encode("utf-8")).hexdigest()
    for attempt in range(3):
        with get_write_connection() as connection:
            try:
                connection.start_transaction(isolation_level="READ COMMITTED")
                result = _edit_in_transaction(
                    connection.cursor(dictionary=True), user_id=user_id, session_id=session_id,
                    message_id=message_id, message=normalized, version=version,
                    key=key,
                    fingerprint=fingerprint, request_id=request_id,
                )
                connection.commit()
                return result
            except mysql.connector.Error as exc:
                connection.rollback()
                if attempt == 2 or exc.errno not in {
                    errorcode.ER_LOCK_DEADLOCK, errorcode.ER_LOCK_WAIT_TIMEOUT, errorcode.ER_DUP_ENTRY,
                }:
                    raise
            except Exception:
                connection.rollback()
                raise


def _edit_in_transaction(
    cursor, *, user_id, session_id, message_id, message, version,
    key, fingerprint, request_id,
):
    cursor.execute(
        """
        SELECT * FROM analysis_jobs
        WHERE active_session_key = %s AND user_id = %s AND session_id = %s
        FOR UPDATE
        """,
        (f"{user_id}:{session_id}", user_id, session_id),
    )
    active = cursor.fetchone()
    cursor.execute(
        "SELECT conversation_version, title FROM sessions WHERE user_id = %s AND id = %s FOR UPDATE",
        (user_id, session_id),
    )
    session = cursor.fetchone()
    if session is None:
        raise PermissionError("会话不存在或无权访问")
    if replay := _replay(cursor, user_id=user_id, key=key, fingerprint=fingerprint):
        return replay
    if session["conversation_version"] != version:
        raise EditConflict("conversation_version_conflict", "会话已更新，请刷新后核对修改")
    cursor.execute(
        """
        SELECT m.content, j.job_id, j.web_search_enabled
        FROM chat_messages m
        LEFT JOIN analysis_jobs j ON j.job_id = m.analysis_job_id
            AND j.user_id = m.user_id AND j.session_id = m.session_id
        WHERE m.id = %s AND m.user_id = %s AND m.session_id = %s
          AND m.message_type = 'user' AND m.replaced_by_job_id IS NULL
        """,
        (message_id, user_id, session_id),
    )
    target = cursor.fetchone()
    if target is None:
        raise PermissionError("消息不存在或无权访问")
    source = _load_edit_source(cursor, user_id, session_id, target["job_id"], message_id)
    if source is None:
        raise EditConflict("message_read_only", "此消息为只读：来源不是手动发送的文本，或缺少可验证的历史记录")
    snapshot = _freeze_file(cursor, user_id=user_id, target=source.entry)

    job_id = str(uuid4())
    replaced_context = capture_context_version(cursor, user_id=user_id, session_id=session_id)
    if active:
        jobs.cancel_active_job_in_transaction(cursor, active)
    restore_context_version(cursor, user_id=user_id, session_id=session_id, version=source.entry["context_before"])
    context_before = capture_context_version(cursor, user_id=user_id, session_id=session_id)
    context_id = create_or_reuse_context_for_frozen_file(
        cursor, user_id=user_id, session_id=session_id, snapshot=snapshot,
    )
    cursor.execute(
        """
        UPDATE chat_messages SET replaced_by_job_id = %s
        WHERE user_id = %s AND session_id = %s AND id >= %s AND replaced_by_job_id IS NULL
        """,
        (job_id, user_id, session_id, message_id),
    )
    cursor.execute(
        """
        UPDATE sessions SET message_count = (
            SELECT COUNT(*) FROM chat_messages
            WHERE user_id = %s AND session_id = %s AND replaced_by_job_id IS NULL
        ) WHERE user_id = %s AND id = %s
        """,
        (user_id, session_id, user_id, session_id),
    )
    input_id, replacement = jobs.insert_queued_job(
        cursor, job_id=job_id, user_id=user_id, session_id=session_id, request_id=request_id,
        normalized_message=message, idempotency_key=key, fingerprint=fingerprint,
        snapshot_values=snapshot, web_search_enabled=bool(target["web_search_enabled"]),
        analysis_context_id=context_id, context_before=context_before,
        update_initial_title=session["title"] == build_session_title(target["content"]),
    )
    cursor.execute(
        """
        UPDATE analysis_job_inputs
        SET replaces_message_id = %s, replaced_context = %s, research_edit_context = %s
        WHERE input_id = %s
        """,
        (message_id, replaced_context, jobs._json_dumps(source.research) if source.research else None, input_id),
    )
    cursor.execute("SELECT conversation_version FROM analysis_job_inputs WHERE input_id = %s", (input_id,))
    return _result({
        "job_id": job_id, "status": "queued", "chat_message_id": replacement,
        "conversation_version": cursor.fetchone()["conversation_version"], "fork_from": None,
    }, existing=False)


def _load_edit_source(cursor, user_id, session_id, job_id, message_id):
    if not job_id:
        return None
    cursor.execute(
        """
        SELECT id, content, message_type, analysis_job_id, analysis_job_input_id, source_event_id
        FROM chat_messages
        WHERE user_id = %s AND session_id = %s AND analysis_job_id = %s
          AND replaced_by_job_id IS NULL AND id <= %s
        """,
        (user_id, session_id, job_id, message_id),
    )
    messages = cursor.fetchall()
    cursor.execute(
        f"""
        SELECT {EDIT_INPUT_COLUMNS} FROM analysis_job_inputs i
        WHERE i.job_id = %s AND i.chat_message_id <= %s
        """,
        (job_id, message_id),
    )
    inputs = cursor.fetchall()
    cursor.execute(
        "SELECT id, job_id, event_type, payload_json FROM analysis_job_events "
        "WHERE job_id = %s AND event_type = 'interrupt'",
        (job_id,),
    )
    return EditSources(messages, inputs, cursor.fetchall()).resolve(message_id)
