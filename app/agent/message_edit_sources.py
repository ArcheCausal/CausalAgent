"""Resolve editable text and research prompts from visible, linked ledger entries."""

from collections import defaultdict
from dataclasses import dataclass
import json


PROCESSING_QUESTIONS = {"data_processing_question", "data_processing_plan_confirmation"}
EDIT_INPUT_COLUMNS = """i.input_id, i.job_id, i.sequence, i.input_type, i.chat_message_id,
    i.created_at, i.file_at_submit, i.context_before, i.input_text, i.input_format,
    i.question_id, i.research_edit_context"""


def _object(value):
    if isinstance(value, (str, bytes, bytearray)):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def is_control_answer(value):
    parsed = _object(value)
    return isinstance(parsed, dict) and (parsed.get("action") == "confirm" or "option_id" in parsed)


def _is_text(entry):
    text = entry["input_text"]
    if not isinstance(text, str) or not text.strip():
        return False
    if entry["input_type"] == "initial":
        return entry.get("input_format") != "structured"
    return entry.get("input_format") == "text" or (
        entry.get("input_format") is None and not isinstance(_object(text), (dict, list))
    )


def _has_snapshots(entry):
    context = _object(entry.get("context_before"))
    file = _object(entry.get("file_at_submit"))
    return (entry.get("input_text") == entry.get("message_text")
            and isinstance(context, dict) and "active" in context and isinstance(context.get("contexts"), list)
            and isinstance(file, dict)
            and {"input_user_file_id", "input_object_id", "input_file_hash", "input_filename"} <= file.keys())


@dataclass(frozen=True)
class EditSource:
    entry: dict
    research: dict | None = None


class EditSources:
    def __init__(self, messages, inputs, events):
        self.inputs_by_message = {}
        self.inputs_by_job = defaultdict(list)
        self.questions = defaultdict(list)
        inputs_by_id = {row["input_id"]: row for row in inputs}
        events_by_id = {row["id"]: row for row in events if row["event_type"] == "interrupt"}
        for message in messages:
            job_id = message.get("analysis_job_id")
            if not job_id:
                continue
            if message["message_type"] == "user":
                entry = inputs_by_id.get(message.get("analysis_job_input_id"))
                if entry and entry["job_id"] == job_id and entry["chat_message_id"] == message["id"]:
                    entry = {**entry, "message_text": message["content"]}
                    self.inputs_by_message[message["id"]] = entry
                    self.inputs_by_job[job_id].append(entry)
            else:
                event = events_by_id.get(message.get("source_event_id"))
                if not event or event["job_id"] != job_id:
                    continue
                payload = _object(event["payload_json"])
                if not isinstance(payload, dict) or not payload.get("question_id"):
                    continue
                interaction = payload.get("interaction")
                if not isinstance(interaction, dict) or interaction.get("interaction_type") not in PROCESSING_QUESTIONS:
                    continue
                prompt = payload.get("message")
                if isinstance(prompt, str) and prompt.strip():
                    if isinstance(interaction.get("plan"), dict):
                        prompt += "\n当时展示的方案：" + json.dumps(interaction["plan"], ensure_ascii=False)
                    self.questions[job_id, payload["question_id"]].append((message["id"], prompt, interaction))

    def _question(self, entry):
        matches = self.questions[entry["job_id"], entry.get("question_id")]
        if len(matches) == 1 and matches[0][0] < entry["chat_message_id"]:
            return matches[0]
        return None

    def _prior_answer(self, entry):
        question = self._question(entry)
        if not question:
            return None
        _, prompt, interaction = question
        value = entry["input_text"]
        if _is_text(entry):
            return {"question": prompt, "answer": value}
        # Keep the meaning of a selected option. A plan approval cannot authorize a new Job.
        value = _object(value)
        if isinstance(value, dict) and value.get("option_id"):
            for option in interaction.get("options") or []:
                if option.get("option_id") == value["option_id"] and option.get("label"):
                    details = {key: option[key] for key in ("label", "steps", "impact") if option.get(key)}
                    return {"question": prompt, "answer": json.dumps(details, ensure_ascii=False)}
        if isinstance(value, (dict, list)) and not is_control_answer(value):
            return {"question": prompt, "answer": entry["input_text"]}
        return None

    def resolve(self, message_id):
        entry = self.inputs_by_message.get(message_id)
        if not entry or not _has_snapshots(entry) or not _is_text(entry):
            return None
        if entry["input_type"] == "initial":
            return EditSource(entry, _object(entry.get("research_edit_context")))

        question = self._question(entry)
        if not question:
            return None
        previous = [row for row in self.inputs_by_job[entry["job_id"]]
                    if row["sequence"] < entry["sequence"] and row["chat_message_id"] < message_id]
        previous.sort(key=lambda row: row["sequence"])
        if not previous or previous[0]["sequence"] != 0 or previous[0]["input_type"] != "initial":
            return None
        first = previous[0]
        if not _has_snapshots(first) or not _is_text(first):
            return None
        inherited = _object(first.get("research_edit_context"))
        request = first["input_text"]
        answers = []
        if inherited:
            request = inherited["request"]
            answers = [*inherited["prior_answers"], {"question": inherited["question"], "answer": first["input_text"]}]
        for row in previous[1:]:
            answer = self._prior_answer(row)
            if answer is not None:
                answers.append(answer)
            elif _is_text(row):
                # A visible text answer without its original question cannot safely be replayed.
                return None
        return EditSource(entry, {"request": request, "prior_answers": answers, "question": question[1]})
