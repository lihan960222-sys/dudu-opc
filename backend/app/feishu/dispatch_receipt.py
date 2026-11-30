"""Owner-facing copies of the task instructions actually saved for employees."""
from sqlalchemy import select

from app.db.models import Agent, AgentJob, AgentJobEvent


async def describe(db, owner, root_id):
    rows = (await db.execute(select(AgentJob, Agent.name).join(Agent, Agent.id == AgentJob.assignee_agent_id)
        .where(AgentJob.owner_id == owner, Agent.owner_id == owner,
               AgentJob.parent_id == root_id, AgentJob.kind == "job").order_by(AgentJob.id))).all()
    if not rows:
        return ""
    sources = dict((await db.execute(select(AgentJobEvent.job_id, AgentJobEvent.detail).where(
        AgentJobEvent.job_id.in_([job.id for job, _ in rows]), AgentJobEvent.kind == "owner_request"))).all())
    sections = []
    for job, name in rows:
        lines = [f"交给 {name}" + (f" · 工单 #{job.task_id}" if job.task_id else "")]
        original = sources.get(job.id, {}).get("text")
        if original:
            lines.extend(["老板原话：", original])
        lines.extend(["大嘴补充或转述（实际派工内容）：", job.brief])
        if job.done_when:
            lines.extend(["交付要求：", job.done_when])
        sections.append("\n".join(lines))
    return "\n\n".join(sections)
