"""Owner-facing copies of the task instructions actually saved for employees."""
from sqlalchemy import select

from app.db.models import Agent, AgentJob, AgentJobEvent
from app.services.assignment_dispatch import content, render


async def describe(db, owner, root_id):
    rows = (await db.execute(select(AgentJob, Agent.name).join(Agent, Agent.id == AgentJob.assignee_agent_id)
        .where(AgentJob.owner_id == owner, Agent.owner_id == owner,
               AgentJob.parent_id == root_id, AgentJob.kind == "job").order_by(AgentJob.id))).all()
    sections = []
    for job, name in rows:
        await content(db, job)
        title = f"交给 {name}" + (f" · 工单 #{job.task_id}" if job.task_id else "")
        records = await db.scalars(select(AgentJobEvent).where(AgentJobEvent.job_id == job.id,
            AgentJobEvent.kind == "dispatch_content").order_by(AgentJobEvent.id))
        sections.extend({"version":record.id, "text":title + "\n" + render(record.detail)} for record in records)
    return sections


def enqueue_notices(worker, row, records):
    from .routing import enqueue
    for record in records:
        added = worker.db.execute("insert or ignore into dispatch_receipt_notices(app,event,version) values(?,?,?)",
                                  (row["app"],row["event"],record["version"]))
        if added.rowcount:
            outgoing = enqueue(worker.db, None, "steward", {
                "text":"老板，派工已登记。以下是实际传给员工的任务内容。\n\n" + record["text"],
                "reply_to":row["message"], "verbatim":True})
            worker.db.execute("update dispatch_receipt_notices set outgoing=? where app=? and event=? and version=?",
                              (outgoing,row["app"],row["event"],record["version"]))
