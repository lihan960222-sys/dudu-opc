"""One durable business payload for employee dispatch and the owner's receipt."""
import json

from sqlalchemy import select

from app.db.models import AgentJob, AgentJobEvent, Event, Person, Thread


async def _owner_material(db, turn):
    """Read the direct clarification itself, without interpreting it as a new assignment."""
    from app.services.assignment_context import _attachments

    thread = await db.get(Thread, turn.thread_id)
    if turn.origin not in (None, "person") or thread.kind != "chat" or thread.room_id or thread.job_id:
        return None
    if turn.person_id is not None:
        person = await db.get(Person, turn.person_id)
        if not person or person.role != "owner" or person.status != "active":
            return None
    started = await db.scalar(select(Event.data).where(Event.turn_id == turn.id, Event.type == "turn.started"))
    if not started or started.get("internal") or started.get("team_generated"):
        return None
    text = (started.get("assignment_source") or {}).get("owner_text", turn.prompt_text)
    return {"turn_id":turn.id, "text":text}, _attachments(thread.id, started)


async def content(db, job, *, clarification=None, owner_turn=None):
    # Gateway readers can race a worker start, or arrive with a detached job from
    # an earlier transaction. Read the current answer under the same lock as the version.
    job = await db.get(AgentJob, job.id, with_for_update=True, populate_existing=True)
    previous = await db.scalar(select(AgentJobEvent).where(
        AgentJobEvent.job_id == job.id, AgentJobEvent.kind == "dispatch_content")
        .order_by(AgentJobEvent.id.desc()).limit(1))
    if previous:
        payload = previous.detail
        if payload.get("answer") == job.answer and (
                clarification is None or payload.get("clarification_event_id") == clarification.id):
            return previous
        payload = {**payload, "answer":job.answer}
        payload.pop("clarification_event_id", None)
    else:
        from app.services.assignment_context import employee_input, handoff_progress
        messages, attachments = await employee_input(db, job) if job.task_id else ([], [])
        if not messages:
            original = await db.scalar(select(AgentJobEvent.detail).where(
                AgentJobEvent.job_id == job.id, AgentJobEvent.kind == "owner_request"))
            if original:
                messages = [{"turn_id":original["turn_id"], "text":original["text"]}]
                attachments = original.get("attachments", [])
        check = await db.scalar(select(AgentJobEvent.detail).where(
            AgentJobEvent.job_id == job.id, AgentJobEvent.kind == "completion_check"))
        payload = {"messages":messages, "attachments":attachments, "brief":job.brief,
                   "done_when":job.done_when, "check":check, "answer":job.answer,
                   "handoff":await handoff_progress(db, job) if job.task_id else None}
    if clarification is not None:
        payload["clarification_event_id"] = clarification.id
        if owner_turn is not None and (material := await _owner_material(db, owner_turn)):
            message, attachments = material
            db.add(AgentJobEvent(job_id=job.id, kind="owner_amendment",
                detail={**message, "thread_id":owner_turn.thread_id, "attachments":list(attachments)}))
            if all(prior["turn_id"] != message["turn_id"] for prior in payload["messages"]):
                payload["messages"] = [*payload["messages"], message]
            files = {(ref["thread_id"], ref["id"]):ref for ref in (*payload["attachments"], *attachments)}
            payload["attachments"] = list(files.values())
    record = AgentJobEvent(job_id=job.id, kind="dispatch_content", detail=payload)
    db.add(record)
    await db.flush()
    return record


def render(payload):
    sections = []
    for message in payload["messages"]:
        sections.extend(["老板原话：", message["text"]])
    sections.extend(["大嘴补充或转述（实际派工内容；具体方法由员工选择）：", payload["brief"]])
    if payload.get("done_when"):
        sections.extend(["交付要求：", payload["done_when"]])
    if payload.get("answer"):
        sections.extend(["后续补充：", payload["answer"]])
    for key, title in (("attachments","随任务转交的附件"), ("check","系统核对的交付项"),
                       ("handoff","前次执行的已知结果")):
        if payload.get(key):
            sections.extend([title + "：", json.dumps(payload[key], ensure_ascii=False)])
    return "\n".join(sections)
