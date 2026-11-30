"""Atomic channel/model binding. Only task identifiers and their assignees cross model boundaries."""
import hashlib
import json
from pathlib import Path

from sqlalchemy import select

from app.db.models import Agent,FeishuLeadChat,Thread,Turn,WorkItem
from app.db.models.feature import FeatureScope
from app.db.transactions import begin_write
from app.services import thread_store,role_workspace
from app.team.service import team_for


def signature(*fields):
    return hashlib.sha256(json.dumps(fields,ensure_ascii=False).encode()).hexdigest()


async def select_thread(cfg,*,with_model=False):
    from app.db.session import AsyncSessionLocal
    from app.services.thread_runtime import runtime
    anchor=cfg['steward_thread']
    owner=cfg['owner_id']
    identity=cfg['steward']
    project=cfg.get('project','')
    channel=signature(owner,identity['app_id'],identity['tenant_key'],identity['open_id'],project,anchor)
    async with AsyncSessionLocal() as db:
        await begin_write(db)
        team=await team_for(db,owner,lock=True)
        base=await db.get(Thread,anchor)
        lead=await db.get(Agent,identity['agent_id'])
        if not (team and lead and base and team.lead_agent_id==lead.id==base.agent_id
                and lead.owner_id==base.owner_id==owner and not lead.archived_at and base.kind=='chat'
                and not base.archived_at and not base.job_id and not base.room_id):
            raise ValueError('绑定的管家、老板或原会话已变更，请重新核对。')
        model=role_workspace.load(Path(lead.role_path), lead.model).model if lead.role_path else lead.model
        desired=signature(lead.provider,model)
        original=await db.get(FeishuLeadChat,anchor)
        if not original:
            # A previous reply may give the actual vendor even when this old thread
            # used an unpinned engine default. Never assign another vendor to it.
            last=await db.scalar(select(Turn.model).where(Turn.thread_id==anchor,Turn.model.is_not(None))
                                 .order_by(Turn.seq.desc()).limit(1))
            previous=last or base.model
            if not model and not base.model and not (last or '').startswith('deepseek'):
                previous=None
            original=FeishuLeadChat(thread_id=anchor,channel=channel,selection=signature(base.provider,previous),
                                    model=previous,project=project,isolated=False)
            db.add(original)
            await db.flush()
        elif original.channel!=channel:
            raise ValueError('此聊天已由另一飞书配置绑定。')
        binding=await db.scalar(select(FeishuLeadChat).where(FeishuLeadChat.channel==channel,FeishuLeadChat.selection==desired))
        if binding:
            existing=await db.get(Thread,binding.thread_id)
            if not existing or existing.owner_id!=owner or existing.agent_id!=lead.id or existing.archived_at or existing.kind!='chat':
                raise ValueError('对应模型的管家会话已归档或变更，请在本机核对绑定。')
            await db.commit()
            return (existing.id,binding.model) if with_model else existing.id
        adapter=runtime.adapters.get(lead.provider)
        if not adapter:
            raise ValueError('管家所选引擎不可用。')
        native=adapter.new_session_id()
        original.isolated=True
        thread=await thread_store.create_thread(db,owner_id=owner,agent_id=lead.id,provider=lead.provider,
            model=model,effort=lead.effort,workspace_path=base.workspace_path,provider_session_id=native,
            session_state='new' if native else 'none',title=f'{lead.name} · 飞书 · {model or lead.provider}',commit=False)
        db.add(FeishuLeadChat(thread_id=thread.id,channel=channel,selection=desired,model=model,project=project,isolated=True))
        await db.commit()
        return (thread.id,model) if with_model else thread.id


async def project_context(db,owner,project,thread_id=None):
    from app.services.assignment_context import steward_task_scope
    rows=(await db.execute(select(WorkItem.id,WorkItem.agent_id).join(FeatureScope,FeatureScope.task_id==WorkItem.id)
         .where(WorkItem.owner_id==owner,steward_task_scope(owner, project, thread_id)).order_by(WorkItem.id.desc()).limit(24))).all()
    if not rows:
        return ''
    return '现有项目任务（任务编号、经办角色编号）：'+json.dumps([[a,b] for a,b in rows])


async def assignment_status(worker, row, message):
    from app.db.session import AsyncSessionLocal
    from app.db.models import DirectTurnReceipt, FeatureMessage, WorkColumn
    from app.services.assignment_context import _tasks_for_turn, dispatch_receipt_reference, steward_task_scope
    from .direct_requests import source_reference
    owner = worker.cfg.get("owner_id")
    project = worker.cfg.get("project")
    if not owner or not project:
        return None
    reference = source_reference(worker.db, row["app"], message)
    async with AsyncSessionLocal() as db:
        query = select(WorkItem.id, WorkItem.title, Agent.name, WorkColumn.key).join(
            FeatureScope, FeatureScope.task_id==WorkItem.id).join(Agent,Agent.id==WorkItem.agent_id).join(
                WorkColumn, WorkColumn.id==WorkItem.column_id).where(WorkItem.owner_id==owner,
                    steward_task_scope(owner, project, worker.cfg.get('steward_thread')), Agent.owner_id==owner)
        if "reference_event_key" in reference:
            key = reference["reference_event_key"]
            try:
                receipt = await dispatch_receipt_reference(db, owner, worker.cfg.get('steward_thread'), key, current_epoch=True)
            except ValueError as error:
                return str(error)
            prior = await db.get(DirectTurnReceipt,(owner,key)) if not receipt else None
            if receipt:
                ids = [receipt[0].task_id]
            elif prior and (turn := await db.get(Turn,prior.turn_id)):
                ids = await _tasks_for_turn(db, owner, turn)
            else:
                old = await db.get(FeatureMessage,(owner,key))
                ids = [old.result["task_id"]] if old and old.result.get("task_id") else []
            query = query.where(WorkItem.id.in_(ids))
        elif "reference_task_id" in reference:
            query = query.where(WorkItem.id==reference["reference_task_id"])
        elif message.get("parent_id") or message.get("root_id"):
            return None
        else:
            query = query.where(WorkItem.archived.is_(False), WorkItem.completed_at.is_(None))
        cards = (await db.execute(query.order_by(WorkItem.id.desc()).limit(12))).all()
    if not cards:
        return None
    status = {"ready":"等待执行","doing":"正在执行","waiting":"等待补充或核对","review":"等待验收","done":"已完成"}
    return "\n".join(f"#{card.id} {card.title} · {card.name} · {status.get(card.key, card.key)}" for card in cards)


async def register_report(worker,row,turn):
    """Record only live Feishu arrivals whose native lead actually delegated."""
    from app.db import session
    from app.db.models import AgentJob
    from .routing import enqueue
    cfg=worker.cfg
    actor=cfg['steward'].get('agent_id')
    if not cfg.get('owner_id') or not actor:
        return False
    async with session.AsyncSessionLocal() as db:
        await begin_write(db)
        root=await db.scalar(select(AgentJob).where(AgentJob.owner_id==cfg['owner_id'],AgentJob.kind=='root',
            AgentJob.requester_agent_id==actor,AgentJob.assignee_agent_id==actor,AgentJob.requester_thread_id==row['thread'],
            AgentJob.requester_turn_id==row['turn']))
        if not root:
            return False
        from .dispatch_receipt import describe, enqueue_notices
        instructions = await describe(db, cfg['owner_id'], root.id)
        if not instructions:
            return False
        await db.commit()
    key=row['app'],row['event']
    with worker.db:
        worker.db.execute('insert or ignore into direct_team_reports(app,event,job) values(?,?,?)',(*key,root.id))
        enqueue_notices(worker, row, instructions)
        worker.db.execute("update inbox set state='done' where app=? and event=?",key)
    return True


async def pending_owner_question(db, root):
    """A business question the steward handled but left for the owner to answer."""
    from app.db.models import AgentJob, AgentJobEvent, AgentJobInbox
    from app.services.feature_tasks import assignment_current
    from app.team import fence
    if (root.status != "waiting" or not root.assignee_turn_id
            or root.current_turn_id not in (None, root.assignee_turn_id)):
        return None
    turn = await db.get(Turn, root.assignee_turn_id)
    thread = await db.get(Thread, root.assignee_thread_id)
    team = await team_for(db, root.owner_id)
    if (not turn or turn.status != "succeeded" or not turn.finished_at or not turn.started_at
            or turn.thread_id != root.assignee_thread_id or not thread or thread.owner_id != root.owner_id
            or not team or team.lead_agent_id != root.assignee_agent_id or thread.agent_id != root.assignee_agent_id):
        return None
    if await db.scalar(select(Turn.id).where(Turn.thread_id == thread.id, Turn.status == "running").limit(1)):
        return None
    children = await db.scalars(select(AgentJob).where(AgentJob.owner_id == root.owner_id,
        AgentJob.parent_id == root.id, AgentJob.root_id == root.id, AgentJob.kind == "job", AgentJob.reply == "resume",
        AgentJob.requester_agent_id == root.assignee_agent_id, AgentJob.requester_thread_id == root.assignee_thread_id).order_by(AgentJob.id))
    questions, use_lead_text = [], True
    for child in children:
        current = await assignment_current(db, child, lock=True)
        if (child.status != "needs_input" or child.current_turn_id is not None or not child.question
                or child.outcome == "awaiting_native_review" or not current):
            previously_handled = await db.scalar(select(AgentJobInbox.id).where(AgentJobInbox.owner_id == root.owner_id,
                AgentJobInbox.holder_id == root.id, AgentJobInbox.job_id == child.id, AgentJobInbox.kind == "needs_input",
                AgentJobInbox.delivered_at <= turn.started_at).limit(1))
            if previously_handled:
                # A handled sibling was answered or withdrawn after the aggregate
                # response. Its old question must not survive inside that prose.
                use_lead_text = False
            continue
        employee = await db.get(Agent, child.assignee_agent_id)
        question_turn = await db.get(Turn, child.assignee_turn_id) if child.assignee_turn_id else None
        if (not employee or employee.owner_id != root.owner_id or employee.team_id != team.id or employee.archived_at
                or not question_turn or question_turn.thread_id != child.assignee_thread_id
                or question_turn.status != "succeeded" or not question_turn.finished_at
                or question_turn.finished_at > turn.started_at):
            # A newer question has not been handled by this turn; the old
            # aggregate can still contain the employee's already-answered one.
            use_lead_text = False
            continue
        # Native review/preflight questions have their own approval path. Only a
        # genuine employee question event, consumed by this steward wake, qualifies.
        asked = await db.scalar(select(AgentJobEvent.id).where(AgentJobEvent.job_id == child.id,
            AgentJobEvent.kind == "question", AgentJobEvent.detail["turn_id"].as_integer() == question_turn.id).limit(1))
        handled = await db.scalar(select(AgentJobInbox.id).where(AgentJobInbox.owner_id == root.owner_id,
            AgentJobInbox.holder_id == root.id, AgentJobInbox.job_id == child.id, AgentJobInbox.kind == "needs_input",
            AgentJobInbox.delivered_at >= question_turn.finished_at, AgentJobInbox.delivered_at <= turn.started_at).limit(1))
        if asked and handled:
            questions.append({"job_id":child.id, "question_turn_id":question_turn.id, "epoch":child.assignment_epoch,
                              "question":child.question, "employee":fence.line(employee.name)})
    if not questions:
        return None
    for question in questions:
        question["key"] = signature("owner-question", question["job_id"], question["question_turn_id"],
                                    question["epoch"], question["question"])
    text = (turn.result or "").strip() if use_lead_text else ""
    lines = [text] if text else []
    lines.extend(f"{question['employee']}待确认：{fence.text(question['question'],2000)}"
                 for question in questions if question["question"] not in text)
    key = signature("pending-owner-question", [question["key"] for question in questions])
    return {"text":"\n\n".join(lines), "root_id":root.id, "key":key,
            "questions":questions}


async def owner_question_current(db, owner, notice):
    """Recheck queued questions with the same rules used to create their notice."""
    from app.db.models import AgentJob
    root = await db.get(AgentJob, notice.get("root_id"), with_for_update=True)
    if not root or root.owner_id != owner or root.kind != "root":
        return False
    current = await pending_owner_question(db, root)
    return bool(current and notice.get("questions") and
                set(notice["questions"]).issubset(question["key"] for question in current["questions"]))


async def publish_reports(worker):
    from app.db import session
    from app.core.config import settings
    from app.db.models import AgentJob, TeamSetupRequest
    from app.feishu import dispatch_recovery
    from .routing import enqueue
    cfg=worker.cfg
    actor=cfg.get('steward',{}).get('agent_id')
    if not actor or not cfg.get('owner_id'):
        return
    rows=worker.db.execute("""select r.job,r.question,i.*,d.thread,d.turn from direct_team_reports r
        join inbox i using(app,event) join direct_turns d using(app,event)
        where r.finished=0 and i.app=? order by r.checked,r.job limit 30""",(cfg['steward']['app_id'],)).fetchall()
    if not rows:
        return
    async with session.AsyncSessionLocal() as db:
        await begin_write(db)
        jobs={j.id:j for j in await db.scalars(select(AgentJob).where(AgentJob.id.in_([r['job'] for r in rows]),
            AgentJob.kind=='root',AgentJob.owner_id==cfg['owner_id'],AgentJob.requester_agent_id==actor,
            AgentJob.assignee_agent_id==actor))}
        from app.team.document_delivery import owner_report
        confirmed={}
        for job in jobs.values():
            if not dispatch_recovery.is_recovery(job) and (job.status=="completed" or job.outcome=="missing_delivery"):
                report=await owner_report(db,job,job.result or job.outcome_detail)
                if report:
                    confirmed[job.id]=report
        from collections import defaultdict
        dispatches = defaultdict(list)
        superseded_dispatches = set()
        from app.services.feature_tasks import assignment_current
        children = await db.scalars(select(AgentJob).where(
            AgentJob.owner_id==cfg['owner_id'], AgentJob.parent_id.in_(jobs),
            AgentJob.kind=="job", AgentJob.mode.in_(("work", "consult"))))
        for child in children:
            if await assignment_current(db, child, lock=True):
                dispatches[child.parent_id].append(child.id)
            else:
                superseded_dispatches.add(child.parent_id)
        pending_hires = {}
        proposals = await db.execute(select(AgentJob.parent_id, TeamSetupRequest.request_id, TeamSetupRequest.thread_id)
            .join(TeamSetupRequest, TeamSetupRequest.plan['_origin_job'].as_integer() == AgentJob.id)
            .where(AgentJob.parent_id.in_(jobs), AgentJob.owner_id == cfg['owner_id'], AgentJob.kind == 'job',
                   AgentJob.requester_agent_id == actor, AgentJob.requester_thread_id == TeamSetupRequest.thread_id,
                   AgentJob.requester_turn_id == TeamSetupRequest.turn_id,
                   AgentJob.assignee_agent_id == TeamSetupRequest.plan['_manager'].as_integer(),
                   TeamSetupRequest.owner_id == cfg['owner_id'], TeamSetupRequest.lead_agent_id == actor,
                   TeamSetupRequest.kind == 'setup', TeamSetupRequest.state == 'pending',
                   TeamSetupRequest.plan['_owner_review'].as_boolean().is_(True)))
        for parent_id, request_id, thread_id in proposals:
            pending_hires.setdefault(parent_id, []).append((request_id, thread_id))
        owner_questions = {job.id:await pending_owner_question(db, job) for job in jobs.values()
                           if not dispatch_recovery.is_recovery(job)}
        from .dispatch_receipt import describe, enqueue_notices
        instructions = {job.id:await describe(db, cfg['owner_id'], job.id) for job in jobs.values()}
        await db.commit()
    for row in rows:
        job=jobs.get(row['job'])
        with worker.db:
            worker.db.execute('update direct_team_reports set checked=unixepoch() where job=?',(row['job'],))
            if not job or job.outcome=='reassigned' or job.requester_thread_id!=row['thread'] or job.requester_turn_id!=row['turn']:
                worker.db.execute('update direct_team_reports set finished=1 where job=?',(row['job'],))
                continue
            if job.id in superseded_dispatches and not dispatches[job.id]:
                worker.db.execute('update direct_team_reports set finished=1 where job=?',(job.id,))
                continue
            if dispatch_recovery.is_recovery(job) and dispatch_recovery.original_reply(worker.db,cfg,job)!=row["message"]:
                continue
            enqueue_notices(worker, row, instructions.get(job.id, []))
            for request_id, thread_id in pending_hires.get(job.id, []):
                if thread_id != job.requester_thread_id:
                    continue
                notice = worker.db.execute('insert or ignore into direct_hiring_notices values(?,?,?)',
                                           (row['app'], row['event'], request_id))
                if notice.rowcount:
                    origin = settings.PUBLIC_ORIGIN or 'http://127.0.0.1:8000'
                    text = f'老板，这份招人申请需要您决定。您可以在管家会话里看申请，批准或拒绝都可以。\n{origin}/chat?thread={thread_id}'
                    enqueue(worker.db, None, 'steward', {'text': text, 'reply_to': row['message']})
            if job.status=='needs_input' and job.question and signature(job.question)!=row['question']:
                enqueue(worker.db,None,'steward',{'text':job.question,'reply_to':row['message']})
                worker.db.execute('update direct_team_reports set question=? where job=?',(signature(job.question),job.id))
            elif owner_questions.get(job.id):
                question = owner_questions[job.id]
                fresh = []
                for item in question["questions"]:
                    prior = worker.db.execute("""select o.state from owner_question_notices n
                        left join outbox o on o.id=n.outgoing where n.root=? and n.question_key=?""",
                        (job.id,item["key"])).fetchone()
                    # Pending/unknown outcomes remain in flight. Only an explicitly
                    # superseded notice can be rebuilt; sent questions stay delivered.
                    if prior is None or prior["state"] == "superseded":
                        fresh.append(item)
                if fresh:
                    from .routing import bind_outgoing
                    from app.team import fence
                    text = question["text"] if len(fresh) == len(question["questions"]) else "\n\n".join(
                        f"{item['employee']}待确认：{fence.text(item['question'],2000)}" for item in fresh)
                    keys = [item["key"] for item in fresh]
                    outgoing = enqueue(worker.db, None, 'steward', {"text":text, "reply_to":row["message"],
                        "owner_question":{"root_id":job.id, "key":question["key"], "questions":keys}})
                    bind_outgoing(worker.db, outgoing, [item["job_id"] for item in fresh])
                    worker.db.executemany("""insert into owner_question_notices(root,question_key,outgoing) values(?,?,?)
                        on conflict(root,question_key) do update set outgoing=excluded.outgoing""",
                        [(job.id,item["key"],outgoing) for item in fresh])
                    worker.db.execute('update direct_team_reports set question=? where job=?',(question["key"],job.id))
            elif job.status in ('completed','failed','cancelled'):
                from app.services.steward_reply import turn_status
                checked=confirmed.get(job.id)
                if checked and checked.pending:
                    continue
                report=checked.text if checked else (job.result if job.status=='completed' else turn_status(job.status, job.outcome_detail))
                if not report:
                    report=turn_status(job.status)
                worker.db.execute('update direct_team_reports set finished=1 where job=?',(job.id,))
                worker.direct_final(row,'done',report)
                if dispatches[job.id]:
                    from .routing import bind_outgoing
                    outgoing = worker.db.execute("select outgoing from direct_finals where app=? and event=?",
                                                 (row["app"],row["event"])).fetchone()
                    if outgoing:
                        bind_outgoing(worker.db,outgoing[0],dispatches[job.id])


async def heal_after_history_reset(cfg):
    """A cleared history empties the lead thread but leaves its vendor binding behind.

    Leaving the binding in place makes every later message fail the signature check and the
    gateway drops it silently. When the bound chat has no turns at all, remove the binding so
    the next message rebuilds it.
    """
    from sqlalchemy import func, select
    from app.db.models import FeishuLeadChat, Thread, Turn
    from app.db.session import AsyncSessionLocal
    from app.db.transactions import begin_write
    anchor = cfg.get("steward_thread")
    if not anchor:
        return
    async with AsyncSessionLocal() as db:
        await begin_write(db)
        thread = await db.get(Thread, anchor)
        turns = await db.scalar(select(func.count()).select_from(Turn).where(Turn.thread_id == anchor))
        if thread is None or turns:
            return
        bound = await db.get(FeishuLeadChat, anchor)
        if bound is not None:
            await db.delete(bound)
            await db.commit()
