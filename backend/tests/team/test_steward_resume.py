from uuid import uuid4
from types import SimpleNamespace
import hashlib

import pytest
from sqlalchemy import select

from app.db.models import Thread
from app.services import agent_store, feature_tasks
from app.team import service
from tests.services.thread_harness import owner, sessions  # noqa: F401
from tests.team.test_negative_task_references import existing_assignment  # noqa: F401


@pytest.mark.parametrize("pin,activity,private", [
    ({}, None, False), ({}, "feishu_tool_started", True), ({}, "feishu_delivered", True),
    ({"contact":"private"}, None, True), ({"document_urls":["https://example.test/private"]}, None, True),
    ({"action":"read_document"}, None, True), ({"unknown_private_field":"private"}, None, True),
])
async def test_workspace_capabilities_only_hide_cards_with_private_material(existing_assignment, owner, pin, activity, private):
    import json
    from app.db.models import AgentJob, AgentJobEvent, FeatureScope
    from app.services.assignment_context import steward_context
    db, chat, original, employee, task = existing_assignment
    job = await db.scalar(select(AgentJob).where(AgentJob.task_id == task))
    stamp = {"action":"workspace", "owner_turn_id":original.id, "employee":employee.id,
             "app":"fixture", "event":"workspace", "original":"会议记录", "contact":None, "document_urls":[]}
    db.add(AgentJobEvent(job_id=job.id, kind="feishu_assignment", detail={**stamp, **pin}))
    if activity:
        db.add(AgentJobEvent(job_id=job.id, kind=activity, detail={"tool":"feishu_read_document"}))
    (await db.get(FeatureScope, task)).assignment_epoch = 2
    await db.commit()
    assert await feature_tasks.private_handoff(db, task) == private
    from app.services import thread_store
    turn = await thread_store.start_turn(db, chat.id, f"查看工单 #{task}", origin="person")
    listing = json.loads(await steward_context(db, owner, turn))
    assert ("topic" in listing["tasks"][0]) == (not private)


async def test_malformed_feishu_capabilities_stay_private(existing_assignment, owner):
    from sqlalchemy import JSON
    from app.db.models import AgentJob, AgentJobEvent, FeatureScope
    db, _, original, employee, task = existing_assignment
    job = await db.scalar(select(AgentJob).where(AgentJob.task_id == task))
    (await db.get(FeatureScope, task)).assignment_epoch = 2
    stamp = {"action":"workspace", "owner_turn_id":original.id, "employee":employee.id, "app":"fixture",
             "event":"workspace", "original":"会议记录", "contact":None, "document_urls":[]}
    record = AgentJobEvent(job_id=job.id, kind="feishu_assignment", detail=stamp)
    db.add(record)
    await db.flush()
    assert not await feature_tasks.private_handoff(db, task)
    malformed = [[], ["workspace"], "legacy", False, 2, JSON.NULL]
    for key, values in {
        "employee":[False, "2", 2.5, {}, 0], "owner_turn_id":[True, "1", 2.5, []],
        "document_urls":["[]", {}, None], "app":[1, True, {}], "event":[1, []], "original":[False, {}],
    }.items():
        malformed.extend({**stamp, key:value} for value in values)
    malformed.extend({key:value for key,value in stamp.items() if key != missing} for missing in stamp)
    public = []
    for value in malformed:
        record.detail = value
        await db.flush()
        if not await feature_tasks.private_handoff(db, task):
            public.append(value)
    assert not public


async def test_file_location_does_not_follow_the_newer_sibling_with_the_same_filename(existing_assignment, owner):
    from app.db.models import AgentJob, AgentJobEvent
    from app.services.assignment_context import steward_output_check
    db, chat, original, employee, selected_task = existing_assignment
    first = await db.scalar(select(AgentJob).where(AgentJob.task_id == selected_task))
    sibling = await feature_tasks.route(db, owner_id=owner, agent_id=employee.id, project="P",
        event_key="sibling", title="独立工单", text="继续写同名文件。", intent="independent")
    later = AgentJob(owner_id=owner, requester_agent_id=chat.agent_id, requester_thread_id=chat.id,
        requester_turn_id=original.id, assignee_agent_id=employee.id, task_id=sibling["task_id"], project="P",
        origin_kind="person", kind="job", mode="work", brief="同名文件", brief_hash="sibling", status="completed")
    db.add(later)
    await db.flush()
    def check(scope):
        return {"kind":"files", "files":[{"scope":scope, "path":"result.txt"}]}
    for job, location in ((first, "role"), (later, "task")):
        db.add(AgentJobEvent(job_id=job.id, kind="completion_check", detail=check(location)))
        await db.flush()
    current = SimpleNamespace(original_text="继续交付 result.txt。", quoted_owner=None)
    assert await steward_output_check(db, owner, current, employee.id, selected_task, check("task")) == check("role")
    assert await steward_output_check(db, owner, current, employee.id, sibling["task_id"], check("role")) == check("task")


@pytest.mark.parametrize("private,where,expected", [
    (False, "在他自己的工作目录下写", "role"),
    (False, "继续交付", "role"),
    (True, "继续交付", "role"),
    (True, "改为写入任务目录下的", "task"),
])
async def test_reassigned_file_keeps_its_contract_at_the_new_employees_root(sessions, owner, tmp_path, monkeypatch,
                                                                            private, where, expected):
    from app.core.config import settings
    from app.db.models import AgentJob, AgentJobEvent
    from app.feishu.dispatch_receipt import describe
    from app.services import assignment_dispatch, thread_store
    from app.services.codex_adapter import CodexAdapter
    from app.services.thread_hub import ThreadHub
    from app.team import feishu_assignment, work_verification
    from app.team.jobs import Jobs

    monkeypatch.setattr(settings, "STEWARD_STRICT_OWNER", owner)
    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="大嘴", make_lead=True)
        staff = []
        for name in ("Jensen", "焊sir"):
            employee = await agent_store.create_agent(db, owner_id=owner, name=name, provider="codex")
            await service.change_member(db, owner, employee.id)
            folder = tmp_path / name
            folder.mkdir()
            employee.role_path = str(folder)
            staff.append(employee)
        chat = await thread_store.create_thread(db, owner_id=owner, agent_id=lead.id, provider="codex")
    jobs = Jobs(SimpleNamespace(session=sessions, owner_id=owner, hub=ThreadHub(), adapters={"codex":CodexAdapter()}))
    async def workspace_pin(db, owner, lead, thread, turn, employee, **kwargs):
        return {"action":"workspace", "employee":employee, "app":"fixture", "event":str(turn),
                "owner_turn_id":turn, "original":kwargs["original"], "contact":None, "document_urls":[]}
    monkeypatch.setattr(feishu_assignment, "resolve", workspace_pin)
    name = "Dudu实机测试/C18-J.txt"
    async def assign(text, employee, task=None):
        async with sessions() as db:
            turn = await thread_store.start_turn(db, chat.id, text, origin="person")
        run = SimpleNamespace(agent_id=lead.id, thread_id=chat.id, turn_id=turn.id, owner_token=turn.owner_token,
            ctx=SimpleNamespace(approval_mode="ask", team=SimpleNamespace(team_id=lead.team_id, origin="person")))
        job = await jobs.enqueue(run, {"agent_id":employee.id, "brief":"大嘴补充：计算 12*13 并回报全文。", "project":"P",
            **({"task_id":task} if task else {}),
            "completion_check":{"kind":"files", "files":[{"scope":"task","path":name}]}}, reply="resume")
        async with sessions() as db:
            await thread_store.finish_turn(db, turn.id, turn.owner_token, status="succeeded")
        return turn, job
    old_turn, old = await assign(f"让 Jensen 写入自己工作目录下的 {name}。", staff[0])
    async with sessions() as db:
        assert (await assignment_dispatch.content(db, old)).detail["check"]["files"][0]["scope"] == "role"
        if private:
            db.add(AgentJobEvent(job_id=old.id, kind="feishu_tool_started", detail={"tool":"feishu_read_history"}))
        (await db.get(AgentJob, old.id)).status = "completed"
        await db.commit()
    text = f"把工单 #{old.task_id} 从 Jensen 改派给焊sir。由焊sir {where} {name}，内容为 12*13 的结果和 C18-J。"
    new_turn, new = await assign(text, staff[1], old.task_id)
    assert (new.task_id, new.assignment_epoch, new.assignee_agent_id) == (old.task_id, 2, staff[1].id)
    async with sessions() as db:
        payload = (await assignment_dispatch.content(db, new)).detail
        assert [m["turn_id"] for m in payload["messages"]] == ([new_turn.id] if private else [old_turn.id, new_turn.id])
        assert (payload["brief"] == "大嘴补充：计算 12*13 并回报全文。") == (not private)
        assert payload["check"] == {"kind":"files","files":[{"scope":expected,"path":name}]}
        assert assignment_dispatch.render(payload) in (await describe(db, owner, new.root_id))[0]["text"]
        role = tmp_path / "焊sir"
        dest = role / name if expected == "role" else role / "任务" / str(new.task_id) / name
        baseline = work_verification.capture_outputs(role, new.task_id, payload["check"])
        assert baseline["files"] == [{"scope":expected,"path":name,"exists":False,"sha256":None}]
        db.add(AgentJobEvent(job_id=new.id, kind="output_baseline", detail=baseline))
        worker = await thread_store.create_thread(db, owner_id=owner, agent_id=staff[1].id, provider="codex",
                                                  workspace_path=str(role))
        job = await db.get(AgentJob, new.id)
        job.assignee_thread_id = worker.id
        execution = await thread_store.start_turn(db, worker.id, assignment_dispatch.render(payload), internal=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"156 C18-J")
        await thread_store.finish_turn(db, execution.id, execution.owner_token, status="succeeded", result="156 C18-J")
        await db.refresh(execution)
        result = await work_verification.assess(db, job, execution, payload["check"])
        assert result["state"] == "files_verified"
        actual = result["evidence"][0]
        assert (actual["root"], actual["scope"], actual["sha256"]) == (str(role), expected, hashlib.sha256(b"156 C18-J").hexdigest())


async def test_reply_keeps_original_task_and_owner_words(sessions, owner, tmp_path, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "STEWARD_STRICT_OWNER", owner)
    monkeypatch.setenv("FEISHU_CONFIG", str(tmp_path / "no-feishu.json"))
    from types import SimpleNamespace
    from app.db.models import AgentJob, AgentJobEvent, WorkItem
    from app.services import attachments, thread_store
    from app.services.codex_adapter import CodexAdapter
    from app.services.thread_hub import ThreadHub
    from app.team.jobs import Jobs

    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="大嘴", make_lead=True)
        staff = await agent_store.create_agent(db, owner_id=owner, name="Jensen", provider="codex")
        await service.change_member(db, owner, staff.id)
        successor = await agent_store.create_agent(db, owner_id=owner, name="二狗", provider="codex")
        await service.change_member(db, owner, successor.id)
        successor.role_path = str(tmp_path)
        staff.role_path = str(tmp_path)
        await db.commit()
        chat = await thread_store.create_thread(db, owner_id=owner, provider="codex", agent_id=lead.id,
                                               workspace_path=str(tmp_path))
    jobs = Jobs(SimpleNamespace(session=sessions, owner_id=owner, adapters={"codex": CodexAdapter()}, hub=ThreadHub()))

    async def assign(text, title, *, source=None, files=(), employee=None, retry=False, brief="精简过的摘要", project="P", check=None):
        async with sessions() as db:
            turn = await thread_store.start_turn(db, chat.id, text, origin="person",
                attachments=[a.public() for a in files], **({"assignment_source": source} if source else {}))
        run = SimpleNamespace(agent_id=lead.id, thread_id=chat.id, turn_id=turn.id, owner_token=turn.owner_token,
            ctx=SimpleNamespace(approval_mode="ask", team=SimpleNamespace(team_id=lead.team_id, origin="person")))
        args = {"project":project, "task_title":title, "agent_id":(employee or staff).id,
                "brief":brief, "done_when":"跑完测试"}
        if check:
            args["completion_check"] = check
        job = await jobs.enqueue(run, args, reply="resume")
        if retry:
            retried = await jobs.enqueue(run, {**args, "brief":"重试过程中重新生成的摘要"}, reply="resume")
            assert retried.id == job.id
        async with sessions() as db:
            await thread_store.finish_turn(db, turn.id, turn.owner_token, status="succeeded")
        return turn, job

    words = "让 Jensen 检查导入。" + "范围请保持原样。" * 65 + "修完后跑测试，附上失败样例。"
    file = attachments.save(chat.id, "样例.md", "text/markdown", b"original fixture")
    first, older = await assign(words, "导入", files=[file])
    calendar = attachments.save(chat.id, "日历.md", "text/markdown", b"owner calendar")
    later_turn, later = await assign("让 Jensen 更新日历。", "日历", files=[calendar], project="Q")
    async with sessions() as db:
        employee = await db.get(type(staff), staff.id)
        employee.name = "工程师小林"
        await db.commit()
    followup, resumed = await assign("继续，先测 Windows。", "勿使用重新概括的标题", source={"reply_to_turn_id": first.id},project="Q")
    assert resumed.task_id == older.task_id != later.task_id and resumed.project == "P"
    async with sessions() as db:
        from app.services.assignment_context import employee_input, steward_context
        requests, references = await employee_input(db, resumed)
        assert [r["text"] for r in requests] == [words, "继续，先测 Windows。"]
        assert [(r["thread_id"], r["id"]) for r in references] == [(chat.id, file.id)]
        assert resumed.assignee_agent_id == staff.id and resumed.brief == "精简过的摘要"
        assert (await db.get(WorkItem, older.task_id)).agent_id == staff.id
        candidates = await steward_context(db, owner, followup)
        assert "导入" in candidates and words not in candidates
        db.add(AgentJobEvent(job_id=older.id,kind="feishu_assignment",detail={"original":"PRIVATE_CHAT_WORDS"}))
        db.add(AgentJobEvent(job_id=older.id,kind="feishu_tool_started",detail={"tool":"feishu_publish_knowledge"}))
        for tool, stage, details in [
            ("feishu_edit_document", "feishu_tool_failed", {"category":"ReadTimeout"}),
            ("feishu_create_document", "feishu_tool_failed", {"category":"invalid_input"}),
            ("feishu_delete_document", "feishu_superseded", {"result":{"deleted":True}}),
        ]:
            db.add(AgentJobEvent(job_id=older.id, kind="feishu_tool_started", detail={"tool":tool}))
            db.add(AgentJobEvent(job_id=older.id, kind=stage, detail={"tool":tool, **details}))
        await db.commit()
    correction = "这单给错人了，交给二狗。已经做的别做第二遍。"
    _, changed = await assign(correction,"新标题",source={"reply_to_turn_id":first.id},employee=successor,retry=True,
                              brief="PRIVATE_CHAT_WORDS copied into the proposed handoff", check={"kind":"inspection"})
    async with sessions() as db:
        import pytest
        from app.services.assignment_context import handoff_progress, resolve_assignment_context, resolve_card
        assert changed.task_id == older.task_id and changed.assignment_epoch == 2
        assert "PRIVATE_CHAT_WORDS" not in changed.brief
        assert (await db.get(AgentJob, older.id)).status == (await db.get(AgentJob, resumed.id)).status == "cancelled"
        assert (await db.get(AgentJob, later.id)).status == "queued"
        new_messages, refs = await employee_input(db, changed)
        assert [r["text"] for r in new_messages] == [correction] and not refs
        assert await feature_tasks.private_handoff(db,changed.task_id)
        assert await db.scalar(select(AgentJobEvent.detail).where(
            AgentJobEvent.job_id == changed.id, AgentJobEvent.kind == "completion_check")) == {"kind":"report"}
        progress = await handoff_progress(db, changed)
        assert progress["remote_write_receipts"] == 1 and progress["remote_writes_to_reconcile"] == 2
        assert "PRIVATE_CHAT_WORDS" not in str(progress) and not progress["accessible_files"]
        stale = await resolve_assignment_context(db, owner, followup.id)
        with pytest.raises(ValueError,match="已改派"):
            await resolve_card(db, owner, stale, staff.id, {})
    _, open_handoff = await assign("改派给二狗，按原要求跟进。","日历",source={"reply_to_turn_id":later_turn.id},employee=successor)
    async with sessions() as db:
        messages, refs = await employee_input(db, open_handoff)
        assert [m["text"] for m in messages] == ["让 Jensen 更新日历。", "改派给二狗，按原要求跟进。"]
        assert [(r["thread_id"], r["id"]) for r in refs] == [(chat.id, calendar.id)]
        empty = await thread_store.create_thread(db,owner_id=owner,provider="codex",agent_id=lead.id,
                                                 workspace_path=str(tmp_path))
        stray = await thread_store.start_turn(db,empty.id,"请处理这个。",origin="person")
        other = await resolve_assignment_context(db, owner, stray.id)
        with pytest.raises(ValueError,match="不属于"):
            await resolve_card(db, owner, other, successor.id, {"project":"Q","task_id":open_handoff.task_id})
    separate_run = SimpleNamespace(agent_id=lead.id, thread_id=empty.id, turn_id=stray.id, owner_token=stray.owner_token,
        ctx=SimpleNamespace(approval_mode="ask", team=SimpleNamespace(team_id=lead.team_id, origin="person")))
    separate = await jobs.enqueue(separate_run, {"project":"Q","agent_id":successor.id,"task_title":"日历",
        "brief":"独立的日历工作","done_when":"跑完测试"}, reply="resume")
    assert separate.task_id != open_handoff.task_id
    async with sessions() as db:
        material = attachments.save(chat.id,"要求.md","text/markdown",b"original requirements")
        source = await thread_store.start_turn(db,chat.id,"这里是正式验收要求。",origin="person",attachments=[material.public()])
        await thread_store.finish_turn(db,source.id,source.owner_token,status="succeeded")
    _, quoted = await assign("让二狗处理这份材料。","材料核对",source={"reply_to_turn_id":source.id},employee=successor)
    async with sessions() as db:
        messages, refs = await employee_input(db, quoted)
        assert [m["text"] for m in messages] == ["这里是正式验收要求。", "让二狗处理这份材料。"]
        assert [(r["thread_id"], r["id"]) for r in refs] == [(chat.id, material.id)]
    _, numbered = await assign(f"请继续 #{open_handoff.task_id}，按原要求跟进。","旧日历",employee=successor,project="wrong")
    assert numbered.task_id == open_handoff.task_id and numbered.project == "Q"



async def test_steward_resume_uses_recorded_provider_and_authorized_thread(sessions, owner, tmp_path):
    native_id = str(uuid4())
    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="lead", provider="codex")
        await service.set_lead(db, owner, lead.id)
        thread = Thread(owner_id=owner, agent_id=lead.id, provider="codex", kind="chat",
                        workspace_path=str(tmp_path), session_state="active",
                        provider_state={"codex_thread_id":native_id, "steward_deepseek": True})
        db.add(thread)
        await db.commit()
        result = await feature_tasks.thread_handoff(db, owner, thread.id)
        assert result == {"mode":"workbench", "thread_id":thread.id}
        assert await feature_tasks.thread_handoff(db, "foreign", thread.id) is None
        assert await feature_tasks.thread_handoff(db, owner, thread.id, task_id=42) is None
        thread.provider_state = {"codex_thread_id":native_id}
        await db.commit()
        assert (await feature_tasks.thread_handoff(db, owner, thread.id))["resume_command"] == "codex resume " + native_id
        replacement = await agent_store.create_agent(db, owner_id=owner, name="new lead", provider="codex")
        await service.set_lead(db, owner, replacement.id)
        thread.provider_state = {"codex_thread_id":native_id, "steward_deepseek":True}
        await db.commit()
        assert await feature_tasks.thread_handoff(db, owner, thread.id) is None
