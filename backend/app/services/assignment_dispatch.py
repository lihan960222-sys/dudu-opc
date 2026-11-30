"""One durable business payload for employee dispatch and the owner's receipt."""
import json

from sqlalchemy import select

from app.db.models import AgentJobEvent


async def content(db, job):
    previous = await db.scalar(select(AgentJobEvent).where(
        AgentJobEvent.job_id == job.id, AgentJobEvent.kind == "dispatch_content")
        .order_by(AgentJobEvent.id.desc()).limit(1))
    if previous:
        payload = previous.detail
        if payload.get("answer") == job.answer:
            return previous
        payload = {**payload, "answer":job.answer}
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
