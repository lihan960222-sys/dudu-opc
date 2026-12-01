"""Resolve owner messages against durable cards before an employee job is committed."""
from dataclasses import dataclass
import re

from sqlalchemy import and_, case, or_, select

from app.db.models import (Agent, AgentJob, AgentJobEvent, DirectTurnReceipt, Event, FeatureMessage,
                           FeatureScope, FeatureSession, FeishuLeadChat, Person, Thread, Turn, WorkItem)
from app.team import service


@dataclass(frozen=True)
class AssignmentContext:
    turn_id: int
    thread_id: int
    event_key: str
    original_text: str
    attachments: tuple[dict, ...]
    project: str | None
    reference_task_ids: tuple[int, ...]
    named_agent_ids: tuple[int, ...]
    reference_epochs: dict[str, int]
    reply_to_turn_id: int | None
    reference_event_key: str | None
    quoted_owner: dict | None
    receipt_task_id: int | None = None


def status_only(text):
    token = re.sub(r"(?:任务|工单|task)?\s*#\s*\d+", "", text or "", flags=re.I).strip()
    return bool(re.fullmatch(
        r"(?:请|帮我|麻烦)?(?:查一下|查查|看看|问一下)?(?:这项|这个|当前|最新|本次)?(?:任务|工单)?的?"
        r"(?:进展|进度|状态|怎么样了|到哪一步了|什么进度)(?:如何|怎么样|是什么)?[？?。！!\s]*"
        r"|(?:status|progress)(?:\s+update)?[?.!\s]*",token,re.I))


def steward_task_scope(owner, project, thread_id):
    """A channel has a default project and can also continue work it actually assigned."""
    project_scope = FeatureScope.project == project
    if thread_id is None:
        return project_scope
    channel = select(FeishuLeadChat.channel).where(FeishuLeadChat.thread_id == thread_id).correlate(None).scalar_subquery()
    assigned = (select(AgentJob.task_id).join(Thread, Thread.id == AgentJob.requester_thread_id)
                .join(FeishuLeadChat, FeishuLeadChat.thread_id == Thread.id)
                .where(AgentJob.owner_id == owner, Thread.owner_id == owner, Thread.kind == 'chat',
                       Thread.agent_id == AgentJob.requester_agent_id, FeishuLeadChat.channel == channel,
                       AgentJob.origin_kind == 'person', AgentJob.kind == 'job', AgentJob.mode == 'work'))
    return or_(project_scope, WorkItem.id.in_(assigned))


async def status_text(db, owner, context):
    from app.db.models import WorkColumn
    query = select(WorkItem.id, WorkItem.title, WorkColumn.key).join(FeatureScope,FeatureScope.task_id==WorkItem.id
        ).join(WorkColumn,WorkColumn.id==WorkItem.column_id).where(WorkItem.owner_id==owner)
    if context.reference_task_ids:
        query = query.where(WorkItem.id.in_(context.reference_task_ids))
    elif context.project:
        query = query.where(steward_task_scope(owner, context.project, context.thread_id), WorkItem.archived.is_(False))
    else:
        query = query.where(WorkItem.id.in_(select(AgentJob.task_id).where(
            AgentJob.owner_id==owner, AgentJob.requester_thread_id==context.thread_id)))
    rows = (await db.execute(query.order_by(WorkItem.id.desc()).limit(12))).all()
    return "\n".join(f"#{row.id} {row.title} · {row.key}" for row in rows) or "这段对话还没有可查询的项目工单。"


async def _tasks_for_turn(db, owner, turn):
    # A quote can point to the request, or to the steward's subsequent report.
    roots = select(AgentJob.id).where(
        AgentJob.owner_id == owner, AgentJob.kind == "root", AgentJob.requester_thread_id == turn.thread_id,
        or_(AgentJob.requester_turn_id == turn.id, AgentJob.current_turn_id == turn.id,
            AgentJob.id.in_(select(AgentJobEvent.job_id).where(
                AgentJobEvent.kind == "resumed", AgentJobEvent.detail["turn_id"].as_integer() == turn.id))))
    return list(await db.scalars(select(AgentJob.task_id).where(
        AgentJob.owner_id == owner, AgentJob.kind == "job", AgentJob.mode == "work",
        AgentJob.requester_thread_id == turn.thread_id, AgentJob.task_id.is_not(None),
        or_(AgentJob.requester_turn_id == turn.id, AgentJob.parent_id.in_(roots))).distinct()))


async def _owner_chat(db, owner, thread_id):
    thread = await db.get(Thread, thread_id)
    team = await service.team_for(db, owner)
    if (not thread or thread.owner_id != owner or thread.kind != "chat" or thread.job_id or thread.room_id
            or not team or team.lead_agent_id != thread.agent_id):
        raise ValueError("引用不属于这位老板与管家的对话。")
    return thread, team


def _attachments(thread_id, started):
    return tuple({"thread_id":thread_id, "id":a["id"], "name":a.get("name", ""), "kind":a.get("kind", "")}
                 for a in (started or {}).get("attachments", []) if a.get("id"))


async def _quoted_turn(db, owner, cited, thread, binding, before_turn_id=None):
    prior = await db.get(Turn, cited)
    if not prior or (before_turn_id is not None and prior.id >= before_turn_id):
        raise ValueError("原消息已不可用。")
    if prior.thread_id != thread.id:
        await _owner_chat(db, owner, prior.thread_id)
        other = await db.get(FeishuLeadChat, prior.thread_id)
        if not binding or not other or (binding.channel, binding.project) != (other.channel, other.project):
            raise ValueError("这条引用来自另一段对话。")
    return prior


def _check_reference_epoch(task_id, expected, scope):
    if expected is not None and expected != scope.assignment_epoch:
        raise ValueError(f"任务 #{task_id} 在这条消息送达后已改派，请按当前负责人核对。")


async def dispatch_receipt_reference(db, owner, thread_id, ref_key, *, before_turn_id=None, current_epoch=False):
    """Verify the persisted receipt event, its employee job and the quoting chat's scope."""
    receipt = re.fullmatch(r"dispatch-receipt:([1-9]\d*)", ref_key or "")
    if not receipt:
        return None
    thread, team = await _owner_chat(db, owner, thread_id)
    binding = await db.get(FeishuLeadChat, thread.id)
    record = await db.get(AgentJobEvent, int(receipt[1]))
    job = await db.get(AgentJob, record.job_id) if record and record.kind == "dispatch_content" else None
    employee = await db.get(Agent, job.assignee_agent_id) if job else None
    if (not job or job.owner_id != owner or job.kind != "job" or job.mode != "work"
            or job.origin_kind != "person" or not job.task_id or not job.requester_turn_id
            or not employee or employee.owner_id != owner or employee.team_id != team.id):
        raise ValueError("这条派工回执找不到当前老板团队的原工单。")
    prior = await _quoted_turn(db, owner, job.requester_turn_id, thread, binding, before_turn_id)
    source_thread = await db.get(Thread, prior.thread_id)
    if job.requester_thread_id != prior.thread_id or job.requester_agent_id != source_thread.agent_id:
        raise ValueError("这条派工回执与原对话不一致。")
    query = select(FeatureScope).join(WorkItem, WorkItem.id == FeatureScope.task_id).where(
        WorkItem.owner_id == owner, WorkItem.id == job.task_id, FeatureScope.project == job.project)
    if binding and binding.project:
        query = query.where(steward_task_scope(owner, binding.project, thread.id))
    scope = await db.scalar(query)
    if not scope:
        raise service.TeamError("assignment_reference_scope", "任务编号不属于当前老板或项目。")
    if current_epoch:
        _check_reference_epoch(job.task_id, job.assignment_epoch, scope)
    return job, scope, prior


_TASK_REFERENCE = r"(?:任务\s*#?\s*|工单\s*#?\s*|\btask\s*#\s*|(?<![a-z0-9_/.:?&=-])#)(\d+)(?![\da-z_])"


def _text_task_references(text):
    # A URL fragment, issue number or quoted history is not an owner-supplied task number.
    first = text.strip().splitlines()[0] if text.strip() else ""
    first = re.sub(r"https?://[^\s<>，。；、！]+", "", first, flags=re.I)
    ids, excluded = [], set()
    for match in re.finditer(_TASK_REFERENCE, first, re.I):
        before, after = first[max(0,match.start()-24):match.start()], first[match.end():]
        unrelated = (re.search(r"(?:与|和|跟)[^，。；;]{0,8}$", before)
                     and re.match(r"\s*(?:完全)?(?:无关|不相关|没关系)", after))
        negative = re.search(r"(?:(?:不要|别)[^，。；;]{0,8}(?:并到|并入|合并到|沿用|继续|续办)"
                             r"|独立于|(?:不是|并非)(?:要)?(?:继续|续办)?)\s*$", before)
        if unrelated or negative:
            excluded.add(int(match[1]))
        else:
            ids.append(int(match[1]))
    return [task_id for task_id in ids if task_id not in excluded], excluded


async def resolve_assignment_context(db, owner_id, turn_id):
    turn = await db.get(Turn, turn_id)
    if not turn or turn.origin not in (None, "person"):
        raise ValueError("需要老板发给管家的原始消息。")
    thread, team = await _owner_chat(db, owner_id, turn.thread_id)
    if turn.person_id is not None:
        person = await db.get(Person, turn.person_id)
        if not person or person.role != "owner" or person.status != "active":
            raise ValueError("只有老板能修改派工归属。")
    started = await db.scalar(select(Event.data).where(Event.turn_id == turn.id, Event.type == "turn.started"))
    if (started or {}).get("internal") or (started or {}).get("team_generated"):
        raise ValueError("团队回执不能作为老板发出的指令。")
    source = (started or {}).get("assignment_source") or {}
    text = source.get("owner_text", turn.prompt_text)
    binding = await db.get(FeishuLeadChat, thread.id)
    project = binding.project if binding and binding.project else None
    direct = await db.scalar(select(DirectTurnReceipt).where(
        DirectTurnReceipt.owner_id == owner_id, DirectTurnReceipt.turn_id == turn.id))
    ids = []
    quoted_owner = None
    reference_epochs = dict((started or {}).get("reference_epochs") or {})
    receipt_job = None
    receipt_prior = None
    cited = source.get("reply_to_turn_id")
    if ref_key := source.get("reference_event_key"):
        if receipt := await dispatch_receipt_reference(db, owner_id, thread.id, ref_key, before_turn_id=turn.id):
            receipt_job, _, receipt_prior = receipt
            cited = receipt_job.requester_turn_id
            ids.append(receipt_job.task_id)
            reference_epochs[str(receipt_job.task_id)] = receipt_job.assignment_epoch
        else:
            prior = await db.get(DirectTurnReceipt, (owner_id, ref_key))
            legacy = await db.get(FeatureMessage, (owner_id, ref_key))
            if prior:
                cited = prior.turn_id
            elif legacy and legacy.result.get("task_id"):
                # The common card check below also validates the task's channel or default project.
                ids.append(legacy.result["task_id"])
            else:
                raise ValueError("这条引用找不到原工单，请核对任务编号。")
    if cited:
        prior = receipt_prior or await _quoted_turn(db, owner_id, cited, thread, binding, turn.id)
        related = [receipt_job.task_id] if receipt_job else await _tasks_for_turn(db, owner_id, prior)
        ids.extend(related)
        if not related and prior.origin in (None, "person"):
            original = await db.scalar(select(Event.data).where(Event.turn_id==prior.id, Event.type=="turn.started"))
            person = await db.get(Person, prior.person_id) if prior.person_id is not None else None
            if (original is not None and not original.get("internal") and not original.get("team_generated")
                    and (prior.person_id is None or (person and person.role=="owner" and person.status=="active"))):
                quoted_owner = {"turn_id":prior.id, "thread_id":prior.thread_id,
                    "text":(original.get("assignment_source") or {}).get("owner_text", prior.prompt_text),
                    "attachments":list(_attachments(prior.thread_id, original))}
    if source.get("reference_task_id"):
        ids.append(source["reference_task_id"])
    text_ids, excluded = _text_task_references(text)
    # A verified quote can supply background without making its old card the target.
    ids = [task_id for task_id in ids if task_id not in excluded]
    first = text.strip().partition("\n")[0]
    transfer_from_text = receipt_job and any(i != receipt_job.task_id for i in text_ids) and _TRANSFER.search(first)
    if transfer_from_text:
        directed = _transfer_references(first).intersection(text_ids)
        ids = [i for i in text_ids if i in directed] if directed else [*ids, *text_ids]
    elif not ids:
        ids.extend(text_ids)
    holders = {}
    if ids:
        query = (select(WorkItem.id, Agent.name)
                 .join(FeatureScope, FeatureScope.task_id == WorkItem.id)
                 .outerjoin(Agent, Agent.id == WorkItem.agent_id)
                 .where(WorkItem.owner_id == owner_id, WorkItem.id.in_(ids)))
        if project:
            query = query.where(steward_task_scope(owner_id, project, thread.id))
        elif transfer_from_text:
            query = query.where(WorkItem.id.in_(_chat_tasks(owner_id, thread.id)))
        holders = dict((await db.execute(query)).all())
        if holders.keys() != set(ids):
            raise service.TeamError("assignment_reference_scope", "任务编号不属于当前老板或项目。")
    # Bind both ends of an explicit from/to instruction to its numbered card.
    # The former holder can have left the team. Only the recipient must be an active member.
    recipient_phrases = []
    for task_id, clause in _transfer_clauses(first):
        if former := holders.get(task_id):
            instruction = rf"从\s*{re.escape(former)}\s*(?:改派|转交|交接|改交)给\s*"
            if match := re.search(instruction, clause, re.I):
                recipient_phrases.append(clause[match.end():])
    members = await db.execute(select(Agent.id, Agent.name).where(Agent.owner_id == owner_id,
        Agent.team_id == team.id, Agent.id != team.lead_agent_id, Agent.archived_at.is_(None)))
    named = []
    for agent_id, name in members:
        # Only a directly addressed employee may replace an existing assignee.
        # Merely mentioning a colleague or quoting their output does not name a recipient.
        who = re.escape(name)
        directed = (rf"(?:^|[，。；,;！!\s])(?:这单|这项任务|这件事|这份工作)?(?:请|麻烦)?(?:让|叫|(?:改派|转交|交接|改交|交|分配|转|派)给|换成|由)\s*{who}(?![a-zA-Z0-9_])"
                    rf"|{_TASK_REFERENCE}\s*(?:改派|转交|交接|改交)给\s*{who}(?![a-zA-Z0-9_])"
                    rf"|(?:^|[，。；,;！!\s]){who}\s*(?:接手|接办|负责)"
                    rf"|\b(?:assign|reassign|hand|give)\b[^.?!\n]{{0,60}}?\bto\s+{who}\b|\bask\s+{who}\s+to\b")
        if re.search(directed, first, re.I) or any(
                re.match(rf"{who}(?![a-zA-Z0-9_])", phrase, re.I) for phrase in recipient_phrases):
            named.append(agent_id)
    attachments = _attachments(thread.id, started)
    return AssignmentContext(turn.id, thread.id, direct.event_key if direct else f"owner-turn-{turn.id}",
                             text, attachments, project, tuple(dict.fromkeys(ids)), tuple(named),
                             reference_epochs, cited, source.get("reference_event_key"), quoted_owner,
                             receipt_job.task_id if receipt_job else None)


def _chat_tasks(owner, thread_id):
    return select(AgentJob.task_id).where(AgentJob.owner_id == owner, AgentJob.requester_thread_id == thread_id)


def owner_supplied_check(check, text):
    # A generated acceptance contract can contain filenames, command output or other private text.
    return all(value in (None, "", ".") or value in text
               for entry in [*check.get("commands", []), *check.get("files", [])]
               for key, value in entry.items() if key not in ("scope", "kind"))


def _owner_file_locations(files, text):
    """Only return locations actually associated with a named file in this message."""
    # Shared locations apply to a connected file list, including files belonging
    # to another employee and therefore absent from this completion check.
    file_token = r'''(?:`[^`\r\n]+`|"[^"\r\n]+"|'[^'\r\n]+'|[^\s，、,；;。!?！？`"'<>|]+\.[A-Za-z0-9]{1,16})'''
    separator = r"\s*(?:、|，|,|和|或|以及|与|及|\band\b|\bor\b)\s*"
    directory = r"(?P<directory>工作目录|岗位目录|项目根目录|任务目录)"

    def positive_location(match):
        before = re.split(r"[，。；,;！!？?\n]|而是|改为|改成", text[:match.start()])[-1]
        relation = match.groupdict().get("relation") or ""
        if not relation and re.search(r"(?:工作目录|岗位目录|项目根目录|任务目录)(?:下|里|的)",
                                      text[match.start()+len(match["directory"]):match.start("target")]):
            return False
        if not relation and re.search(r"[,，]", match[0]):
            # A comma may separate list items or independent instructions. A
            # predicate after the complete following list belongs to that new
            # clause; checking only the immediate conjunction would miss it.
            after = re.sub(r'''^[`"']?\s*''', "", text[match.end():])
            following = re.match(r"(?:" + separator + file_token + r")*", after)
            after = after[following.end():].lstrip()
            if not re.match(r"$|[，、,。；;！!？?\n]", after):
                return False
        return not re.search(r"(?:不要|别|不用|不必|无需|禁止|不)(?:再)?(?:把|将|写|存|移|放|另存|保存|复制|拷贝|在)",
                             before + relation)

    located = {}
    for entry in files:
        path = re.escape(entry["path"]).replace("/", r"[/\\]")
        locations = [(match.end(), match["directory"]) for match in re.finditer(
            directory + r"(?:下|里)?(?:的)?\s*(?:(?:写入?|保存|放置)\s*)?(?:" + file_token + separator + r")*[`\"']?(?P<target>" + path + ")", text)
            if positive_location(match)]
        # A destination may follow one file or the whole coordinated list.
        locations.extend((match.end(), match["directory"]) for match in re.finditer(
            path + r"[`\"']?(?:" + separator + file_token + r")*\s*"
            r"(?P<relation>[\u4e00-\u9fff]{0,12}?(?:到|在|入|至))\s*" + directory, text)
            if positive_location(match))
        if locations:
            located[entry["path"]] = "task" if max(locations)[1] == "任务目录" else "role"
    return located


def requested_output_check(check, text, *, prior_locations=None, history=""):
    """Ground checks in owner input; retain a matching card destination unless the owner changes it."""
    if check["kind"] == "inspection":
        return {"kind": "report"}
    if check["kind"] not in ("commands", "files"):
        return check
    supplied = history + "\n" + text if history else text
    commands = []
    for entry in check.get("commands", []):
        command = {key: value for key, value in entry.items() if key != "contains"}
        if owner_supplied_check({"commands": [command]}, supplied):
            if entry.get("contains") and entry["contains"] in supplied:
                command["contains"] = entry["contains"]
            commands.append(command)
    files = [entry for entry in check.get("files", []) if entry["path"] in supplied
             or entry["path"].replace("/", "\\") in supplied]
    locations = _owner_file_locations(files, history) if history else {}
    locations.update(prior_locations or {})
    locations.update(_owner_file_locations(files, text))
    files = [{**entry, "scope":locations.get(entry["path"], entry["scope"])} for entry in files]
    if commands:
        return {"kind": "commands", "commands": commands, **({"files": files} if files else {})}
    return {"kind": "files", "files": files} if files else {"kind": "report"}


async def steward_output_check(db, owner, context, target, task_id, check, *, restricted=False):
    if check["kind"] not in ("commands", "files", "inspection"):
        return check
    text = context.original_text
    if not restricted and context.quoted_owner:
        text = context.quoted_owner["text"] + "\n" + text
    if not task_id:
        return requested_output_check(check, text)
    work = (AgentJob.owner_id == owner, AgentJob.task_id == task_id, AgentJob.kind == "job", AgentJob.mode == "work")
    prior_locations = {}
    if check.get("files"):
        # Only use a matching relative destination. A previous employee's roots,
        # commands, receipts and hashes do not describe the successor's environment.
        prior_check = await db.scalar(select(AgentJobEvent.detail).join(AgentJob, AgentJob.id == AgentJobEvent.job_id)
            .where(*work, AgentJobEvent.kind == "completion_check").order_by(AgentJob.id.desc(), AgentJobEvent.id.desc()).limit(1))
        prior_locations = {entry["path"]:entry["scope"] for entry in (prior_check or {}).get("files", [])}
    history = ""
    if not restricted:
        prior = await db.scalar(select(AgentJob).join(FeatureScope, FeatureScope.task_id == AgentJob.task_id).where(
            *work, AgentJob.assignee_agent_id == target, AgentJob.assignment_epoch == FeatureScope.assignment_epoch
        ).order_by(AgentJob.id.desc()).limit(1))
        if prior:
            messages, _ = await employee_input(db, prior)
            history = "\n".join(m["text"] for m in messages)
    return requested_output_check(check, text, prior_locations=prior_locations, history=history)


async def _verified_examples(db, owner, turn, context, private):
    """Recall successful assignments in this lead chat without reading logs or tool arguments."""
    from app.services import memory_recall

    terms = memory_recall.terms_of(context.original_text)
    if not terms:
        return []
    lead = await db.scalar(select(Agent).join(Thread, Thread.agent_id == Agent.id).where(
        Thread.id == turn.thread_id, Thread.owner_id == owner, Agent.owner_id == owner))
    if not lead or not lead.team_id or not (lead.memory_enabled and lead.recall_enabled):
        return []
    score = sum(case((WorkItem.title.icontains(term, autoescape=True), 1), else_=0) for term in terms)
    state = AgentJobEvent.detail["state"].as_string()
    query = (select(WorkItem.id, WorkItem.agent_id, WorkItem.title, state.label("verified"))
             .join(FeatureScope, FeatureScope.task_id == WorkItem.id)
             .join(AgentJob, AgentJob.task_id == WorkItem.id)
             .join(AgentJobEvent, AgentJobEvent.job_id == AgentJob.id)
             .join(Agent, Agent.id == WorkItem.agent_id)
             .where(WorkItem.owner_id == owner, AgentJob.owner_id == owner, Agent.owner_id == owner,
                    Agent.team_id == lead.team_id, Agent.archived_at.is_(None), ~private,
                    AgentJob.requester_thread_id == turn.thread_id, AgentJob.requester_agent_id == lead.id,
                    AgentJob.kind == "job", AgentJob.mode == "work", AgentJob.status == "completed",
                    AgentJob.assignee_agent_id == WorkItem.agent_id, AgentJob.assignment_epoch == FeatureScope.assignment_epoch,
                    AgentJobEvent.kind == "completion_evidence",
                    AgentJobEvent.detail["turn_id"].as_integer() == AgentJob.assignee_turn_id,
                    state.in_(("inspected", "commands_verified", "files_verified")),
                    score >= memory_recall.needed(terms)))
    if context.named_agent_ids:
        query = query.where(WorkItem.agent_id.in_(context.named_agent_ids))
    examples = {}
    for row in await db.execute(query.order_by(score.desc(), AgentJobEvent.id.desc()).limit(24)):
        examples.setdefault(row.id, {"task":row.id, "employee":row.agent_id, "topic":row.title[:80], "verified":row.verified})
        if len(examples) == 3:
            break
    return list(examples.values())


async def steward_context(db, owner, turn):
    """Give the steward candidate IDs without forwarding another conversation's contents."""
    try:
        context = await resolve_assignment_context(db, owner, turn.id)
    except ValueError as exc:
        return str(exc)
    from app.services.feature_tasks import private_feishu_material
    private = select(AgentJobEvent.id).join(AgentJob, AgentJobEvent.job_id == AgentJob.id).where(
        AgentJob.owner_id == owner, AgentJob.task_id == WorkItem.id, private_feishu_material()).correlate(WorkItem).exists()
    query = select(WorkItem.id, WorkItem.agent_id, FeatureScope.project,
                   case((private, None), else_=WorkItem.title).label("topic")).join(
        FeatureScope, FeatureScope.task_id == WorkItem.id).where(WorkItem.owner_id == owner)
    if context.reference_task_ids:
        query = query.where(WorkItem.id.in_(context.reference_task_ids))
    else:
        query = query.where(WorkItem.archived.is_(False))
        if context.project:
            query = query.where(steward_task_scope(owner, context.project, context.thread_id))
        else:
            query = query.where(WorkItem.id.in_(_chat_tasks(owner, turn.thread_id)))
        if context.named_agent_ids:
            query = query.where(WorkItem.agent_id.in_(context.named_agent_ids))
    rows = (await db.execute(query.order_by(WorkItem.id.desc()).limit(24))).all()
    examples = await _verified_examples(db, owner, turn, context, private)
    if not rows and not examples:
        return ""
    import json
    return json.dumps({"referenced":list(context.reference_task_ids), "named_employees":list(context.named_agent_ids),
        **({"verified_examples":examples, "example_use":"Historical routing evidence only. Check the current owner request, team and grants."} if examples else {}),
        "tasks":[{"id":r.id, "project":r.project, "employee":r.agent_id,
                  **({"topic":r.topic[:80]} if r.topic else {})} for r in rows]},ensure_ascii=False)


_TRANSFER = re.compile(r"给错人|派错人|改派|转交给|交接给|改交给|换.{0,20}接手|\breassign\b", re.I)


def _transfer_clauses(text):
    """Yield each affirmative transfer instruction and the card it identifies."""
    for sentence in re.split(r"[。；;！？!?]|\.(?=\s|$)", text):
        topics = set()
        for clause in re.split(r"[，,]", sentence):
            clause = clause.strip()
            if topic := re.fullmatch(_TASK_REFERENCE, clause, re.I):
                topics.add(int(topic[1]))
                continue
            match = _TRANSFER.search(clause)
            if match and not re.search(r"(?:不要|不必|不用|不准|禁止|别|勿|\bnot\b|\bnever\b)", clause[:match.start()], re.I):
                ids, _ = _text_task_references(clause)
                candidates = set(ids)
                if not ids and re.fullmatch(r"(?:请|麻烦|please)?\s*", clause[:match.start()], re.I):
                    candidates = topics
                if len(candidates) == 1:
                    yield next(iter(candidates)), clause
            topics.clear()


def _transfer_references(text):
    return {task_id for task_id, _ in _transfer_clauses(text)}


async def resolve_card(db, owner, context, target, args):
    """Bind the lead's selection to a visible card. An owner reference takes precedence."""
    ids = list(context.reference_task_ids)
    if context.named_agent_ids and target not in context.named_agent_ids:
        raise ValueError(f"老板点名的员工编号是 {list(context.named_agent_ids)}，请交给指定员工。")
    claim = args.get("task_id")
    project = context.project or args.get("project")
    if claim is not None and (type(claim) is not int or claim < 1):
        raise ValueError("请使用工单上的正整数编号。")
    if project is not None and (not isinstance(project,str) or not project.strip() or len(project) > 160):
        raise ValueError("请提供有效的项目名称。")
    if args.get("task_title") is not None and not isinstance(args["task_title"],str):
        raise ValueError("请提供简短的任务标题。")
    if not ids and _text_task_references(context.original_text)[1]:
        # Model-selected IDs, continuation hints and matching titles cannot undo
        # the owner's explicit separation from the referenced work.
        return None
    first = context.original_text.partition("\n")[0]
    transfer = bool(context.named_agent_ids and _TRANSFER.search(first))
    query = select(WorkItem, FeatureScope).join(FeatureScope, FeatureScope.task_id == WorkItem.id).where(
        WorkItem.owner_id == owner)
    if not ids:
        if context.project:
            query = query.where(steward_task_scope(owner, context.project, context.thread_id))
        elif project:
            query = query.where(FeatureScope.project == project)
        if not context.project:
            query = query.where(WorkItem.id.in_(_chat_tasks(owner, context.thread_id)))
    if ids:
        rows = (await db.execute(query.where(WorkItem.id.in_(ids)))).all()
        if len(rows) > 1 and transfer:
            # The named recipient may already own a sibling the owner wants to
            # keep. Only narrow to cards explicitly identified for transfer.
            directed = _transfer_references(first)
            rows = [r for r in rows if r[0].id in directed and (claim is None or r[0].id == claim)]
            if not rows:
                raise ValueError("请明确要改派的工单编号；本次选择与老板的改派要求不符。")
        elif len(rows) > 1 and context.named_agent_ids:
            rows = [r for r in rows if r[0].agent_id in context.named_agent_ids]
    else:
        continuing = transfer or args.get("assignment_intent") == "continue"
        if not continuing:
            if claim is None:
                if args.get("assignment_intent") == "independent" or not project:
                    return None
                from app.services.feature_tasks import normalized
                title = (args.get("task_title") or args.get("brief") or "").partition("\n")[0]
                candidates = (await db.execute(query.where(WorkItem.agent_id == target))).all()
                rows = [(card, scope) for card, scope in candidates
                        if normalized(title) in {normalized(label) for label in (card.title, *(scope.aliases or []))}
                        and (not args.get("version") or args["version"] == scope.version)
                        and (not args.get("done_when") or normalized(args["done_when"]) == normalized(scope.acceptance))]
                if not rows:
                    return None
            else:
                rows = (await db.execute(query.where(WorkItem.id == claim))).all()
                if not rows:
                    raise ValueError("所选工单不属于当前项目。")
        else:
            query = query.where(WorkItem.archived.is_(False))
            if not transfer:
                query = query.where(WorkItem.agent_id == target)
            if claim is not None:
                query = query.where(WorkItem.id == claim)
            rows = (await db.execute(query.order_by(WorkItem.id))).all()
            if not rows:
                raise ValueError("这位员工在当前任务范围内没有这项可续办的工单。")
    if len(rows) != 1:
        choices = "、".join(f"#{c.id}" for c, _ in rows[:12])
        raise ValueError("请结合老板的原话和当前对话，从可见工单中选择并传入 task_id。仍无法区分时再询问老板。候选：" + choices)
    card, scope = rows[0]
    expected = context.reference_epochs.get(str(card.id))
    if context.receipt_task_id is not None and card.id != context.receipt_task_id:
        if claim is not None and claim != card.id:
            raise ValueError(f"老板要求改派工单 #{card.id}，请用这个编号重新派工。")
        if expected is None:
            raise ValueError(f"这条消息没有记录工单 #{card.id} 当时的负责人版本，请核对后改派。")
    _check_reference_epoch(card.id, expected, scope)
    if card.agent_id != target and target not in context.named_agent_ids:
        raise ValueError(f"任务 #{card.id} 由员工 {card.agent_id} 经办，请按原负责人续办。")
    if card.agent_id != target and len(context.named_agent_ids) != 1:
        raise ValueError(f"改派任务 #{card.id} 需要明确一位接手的员工。")
    if card.agent_id != target and not ids and not transfer:
        raise ValueError("改派前请确认原任务编号或引用原消息。")
    return card, scope


async def accepted_job(db, owner, requester_turn_id, task_id, target, context):
    return await db.scalar(select(AgentJob).join(FeatureScope, FeatureScope.task_id == AgentJob.task_id)
        .join(AgentJobEvent, AgentJobEvent.job_id == AgentJob.id).where(
            AgentJob.owner_id == owner, AgentJob.task_id == task_id, AgentJob.assignee_agent_id == target,
            AgentJob.assignment_epoch == FeatureScope.assignment_epoch, AgentJob.requester_turn_id == requester_turn_id,
            AgentJob.kind == "job", AgentJob.mode == "work", AgentJob.status.not_in(("failed", "cancelled")),
            AgentJobEvent.kind == "owner_request", AgentJobEvent.detail["turn_id"].as_integer() == context.turn_id)
        .order_by(AgentJob.id).limit(1))


async def _legacy_request(db, job):
    # Reconstruct old assignments from the owning turn or the steward's signed
    # intake ledger. A model's short origin_quote cannot replace either one.
    requester = await db.get(Thread, job.requester_thread_id)
    if not requester or requester.owner_id != job.owner_id or requester.agent_id != job.requester_agent_id:
        return None
    if requester.kind == "chat":
        root = await db.get(AgentJob, job.root_id) if job.root_id else None
        source = root.requester_turn_id if root and root.requester_thread_id == requester.id else job.requester_turn_id
        try:
            context = await resolve_assignment_context(db, job.owner_id, source)
        except ValueError:
            return None
        return {"turn_id":source, "text":context.original_text, "attachments":context.attachments}
    if requester.kind == "steward_ledger" and job.origin_ref:
        original = await db.get(FeatureMessage, (job.owner_id, job.origin_ref))
        if not original or original.result.get("job_id") != job.id or original.agent_id != job.assignee_agent_id:
            return None
        started = await db.scalar(select(Event.data).where(Event.turn_id == job.assignee_turn_id,
            Event.thread_id == job.assignee_thread_id, Event.type == "turn.started"))
        files = [{"thread_id":job.assignee_thread_id,"id":a["id"],"name":a.get("name",""),
                  "kind":a.get("kind","")} for a in (started or {}).get("attachments",[]) if a.get("id")]
        return {"turn_id":job.requester_turn_id,"text":original.text,"attachments":files}
    return None


def _requests_amendment(text):
    """A quoted card can also be the subject of a question or a comparison."""
    if re.search(r"(?:^|[，,。；;：:\n])\s*(?:请|麻烦)?(?:另开|另建|新建)[^，,。；;\n]{0,16}(?:任务|工单)", text):
        return False
    for sentence in re.findall(r"[^。？！?!；;\n]+[。？！?!；;]?", text):
        if sentence.rstrip().endswith(("？", "?", "吗", "么", "吗。", "么。")):
            continue
        if re.search(r"(?:^|[，,：:])\s*(?:请|麻烦)?(?:调整|改为|改成|改用|改一下|"
                     r"补充(?:要求|说明)|追加|更改|变更|把[^。；;？！?\n]{1,60}(?:改为|改成|替换))"
                     r"(?!进度|状态|情况)|^\s*(?:please\s+)?(?:change|revise|amend|replace)\b",
                     sentence, re.I):
            return True
    return False


async def owner_amendments(db, previous, before_turn_id):
    """Recover direct changes to this one card that arrived before the steward's rework turn."""
    from app.services.feature_tasks import assignment_current

    if not previous.task_id or not await assignment_current(db, previous):
        return []
    scope = await db.get(FeatureScope, previous.task_id)
    if not scope or scope.project != previous.project:
        return []
    epoch = Event.data["reference_epochs"][str(previous.task_id)].as_integer()
    turns = await db.scalars(select(Event.turn_id).where(
        Event.thread_id == previous.requester_thread_id, Event.type == "turn.started",
        Event.turn_id > previous.requester_turn_id, Event.turn_id < before_turn_id,
        epoch == previous.assignment_epoch).order_by(Event.turn_id))
    amendments = []
    for turn_id in turns:
        try:
            source = await resolve_assignment_context(db, previous.owner_id, turn_id)
        except ValueError:
            continue
        if (source.reference_task_ids != (previous.task_id,)
                or source.reference_epochs.get(str(previous.task_id)) != previous.assignment_epoch
                or source.named_agent_ids and previous.assignee_agent_id not in source.named_agent_ids):
            continue
        if _requests_amendment(source.original_text):
            amendments.append(source)
    return amendments


async def employee_input(db, job):
    """Carry owner-submitted materials with the card, subject to the receiving employee's access."""
    if job.origin_kind == "routine" and (job.origin_ref or "").startswith("knowledge-week-"):
        return [], []
    from app.services.feature_tasks import private_handoff
    tenure = and_(AgentJob.assignee_agent_id == job.assignee_agent_id,
                  AgentJob.assignment_epoch == job.assignment_epoch)
    if job.assignment_epoch > 1 and not await private_handoff(db, job.task_id):
        tenure = or_(tenure, AgentJob.assignment_epoch < job.assignment_epoch)
    rows = await db.execute(select(AgentJob,AgentJobEvent.detail).outerjoin(AgentJobEvent,
        and_(AgentJob.id==AgentJobEvent.job_id, AgentJobEvent.kind=="owner_request"))
        .where(AgentJob.owner_id==job.owner_id, AgentJob.task_id==job.task_id, tenure,
               AgentJob.id<=job.id, AgentJob.kind=="job", AgentJob.mode=="work").order_by(AgentJob.id, AgentJobEvent.id))
    rows = rows.all()
    amendments = {}
    for job_id, detail in await db.execute(select(AgentJobEvent.job_id, AgentJobEvent.detail).where(
            AgentJobEvent.job_id.in_([earlier.id for earlier, _ in rows]),
            AgentJobEvent.kind == "owner_amendment").order_by(AgentJobEvent.id)):
        amendments.setdefault(job_id, []).append(detail)
    messages, files, seen_turns = [], {}, set()
    for earlier, row in rows:
        if earlier.origin_kind == "routine" and (earlier.origin_ref or "").startswith("knowledge-week-"):
            continue
        inherited = earlier.assignment_epoch < job.assignment_epoch
        # Older ledger attachments live in the former employee's private thread.
        # Only replay a request independently traced to the owner's steward chat.
        if inherited:
            try:
                await _owner_chat(db, job.owner_id, earlier.requester_thread_id)
            except ValueError:
                continue
        if not row:
            row = await _legacy_request(db, earlier)
        for request in ((row or {}).get("quoted_owner"), row, *amendments.get(earlier.id, ())):
            if not request or request["turn_id"] in seen_turns:
                continue
            seen_turns.add(request["turn_id"])
            messages.append({"turn_id":request["turn_id"],"text":request["text"]})
            for attachment in request.get("attachments", []):
                if inherited and attachment["thread_id"] != earlier.requester_thread_id:
                    continue
                files[(attachment["thread_id"],attachment["id"])] = attachment
    return sorted(messages, key=lambda message:message["turn_id"]), list(files.values())


async def handoff_progress(db, job):
    """Summarize historical side effects. Expose file names only under a live read grant."""
    if job.assignment_epoch <= 1:
        return None
    import asyncio
    from pathlib import Path
    from app.services import feature_files, feature_tasks
    from app.team.feishu_handoff import previous_writes
    from app.team.work_verification import _content_digest
    worker = await db.get(Agent,job.assignee_agent_id)
    older = list(await db.scalars(select(AgentJob).where(AgentJob.owner_id==job.owner_id,
        AgentJob.task_id==job.task_id, AgentJob.kind=="job", AgentJob.mode=="work",
        AgentJob.assignment_epoch<job.assignment_epoch).order_by(AgentJob.id)))
    writes = await previous_writes(db, job)
    summary = {"previous_jobs":[], "file_receipts":0, "accessible_files":[],
               "remote_write_receipts":sum(s.confirmed for s in writes),
               "remote_writes_to_reconcile":sum(s.pending + int(s.uncertain) for s in writes)}
    restricted = await feature_tasks.private_handoff(db, job.task_id)
    if restricted:
        summary["restricted_materials"] = "原派工的飞书材料及附件需要接手员工自己的授权。请从当前有权访问的来源重新取用。"
    for prior in older:
        prior_worker = await db.get(Agent,prior.assignee_agent_id)
        may_read = bool(not restricted and worker and prior_worker and worker.team_id and worker.team_id == prior_worker.team_id
            and worker.owner_id == prior_worker.owner_id == job.owner_id and not prior_worker.archived_at
            and prior_worker.role_path and worker.team_workspaces_readable)
        files = None
        if may_read:
            try:
                root = feature_files.checked(Path(prior_worker.role_path))
                await feature_tasks.check_employee_root(db, job.owner_id, prior_worker, root)
                files = feature_files.FeatureFiles(root/"任务"/str(job.task_id), writable=False)
            except (OSError, ValueError):
                pass
        summary["previous_jobs"].append({"job_id":prior.id,"assignment_epoch":prior.assignment_epoch,
                                        "status":prior.status,"started":bool(prior.assignee_turn_id)})
        if prior.assignee_turn_id:
            summary["previous_jobs"][-1]["turn_status"] = await db.scalar(select(Turn.status).where(Turn.id==prior.assignee_turn_id))
        verdict = await db.scalar(select(AgentJobEvent.detail).where(AgentJobEvent.job_id==prior.id,
            AgentJobEvent.kind=="completion_evidence").order_by(AgentJobEvent.id.desc()).limit(1))
        if verdict:
            summary["previous_jobs"][-1]["verification"] = verdict.get("state")
        turns = select(Turn.id).join(Thread,Thread.id==Turn.thread_id).join(
            FeatureSession,FeatureSession.thread_id==Thread.id).where(FeatureSession.task_id==job.task_id,
                FeatureSession.assignment_epoch==prior.assignment_epoch, Thread.owner_id==job.owner_id,
                Thread.agent_id==prior.assignee_agent_id, Turn.id==prior.assignee_turn_id)
        outputs = list(await db.scalars(select(Event.data).where(Event.turn_id.in_(turns), Event.type=="tool.completed")))
        if verdict and verdict.get("turn_id") == prior.assignee_turn_id:
            outputs.append({"file_receipts":[entry for entry in verdict.get("evidence", [])
                                            if entry.get("operation") == "host_readback"]})
        seen = set()
        for output in outputs:
            entries = [output["file_receipt"]] if output.get("file_receipt") else output.get("file_receipts",[])
            for receipt in entries:
                if receipt.get("operation") not in ("fileChange","write_text","write","update","add","host_readback") or not receipt.get("path"):
                    continue
                identity = (receipt.get("root"),receipt.get("scope"),receipt["path"],receipt.get("sha256"))
                if identity in seen:
                    continue
                seen.add(identity)
                summary["file_receipts"] += 1
                if not files or len(summary["accessible_files"])>=24:
                    continue
                try:
                    if receipt.get("root") and Path(receipt["root"]) != files.role:
                        continue
                    location = files.path(receipt.get("scope","task"),receipt["path"])
                    current = await asyncio.to_thread(_content_digest, location)
                    recorded = receipt.get("sha256")
                    summary["accessible_files"].append({"employee":prior_worker.id, "path":location.relative_to(files.role).as_posix(),
                        "recorded_sha256":recorded,"current_sha256":current,
                        "status":("verified" if recorded==current else "changed") if recorded else "read_back"})
                except (OSError, ValueError):
                    continue
    return summary
