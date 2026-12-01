"""A bound lead owns prose and card references; legacy role/title commands remain explicit."""
from contextlib import closing
import json
from types import SimpleNamespace

import httpx
import pytest

from app.db import session
from app.feishu import ingress, lead_chat, submissions
from app.feishu.routing import journal
from app.feishu.worker import Worker
from app.services import feature_tasks
from tests.services.thread_harness import owner, sessions  # noqa: F401


@pytest.fixture
async def gateway(tmp_path, monkeypatch, sessions, owner):
    monkeypatch.setattr(session, "AsyncSessionLocal", sessions)
    async def bound_thread(*_):
        return 31
    monkeypatch.setattr(lead_chat, "select_thread", bound_thread)
    identity = {"app_id":"lead", "tenant_key":"tenant", "open_id":"owner", "agent_id":1}
    cfg = {"steward":identity, "owner_id":owner, "steward_thread":31, "project":"P",
           "isolated_runner_enabled":False, "roles":{"焊接":{"agent_id":2}}}
    direct, legacy, uploaded = [], [], []
    async def old_route(db, **args):
        legacy.append(args)
        return {"task_id":58, "status":"doing"}
    monkeypatch.setattr(feature_tasks, "route", old_route)
    content = "数量9件，单价8.25元。".encode("utf-8")
    resource = tmp_path / "order-data.txt"
    resource.write_bytes(content)
    def download(task, message, part):
        assert task == -31 and part["key"] == "file-C19"
        return resource
    def backend(request):
        if request.url.path.endswith("/attachments"):
            assert content in request.content
            uploaded.append(request.url.path)
            return httpx.Response(201, json={"id":"attachment-C19"})
        assert request.url.path == "/threads/31/direct-turns"
        direct.append(json.loads(request.content))
        return httpx.Response(202, json={"id":90})
    with closing(journal(tmp_path / "journal.sqlite3")) as db:
        worker = Worker(cfg, SimpleNamespace(db=db, download=download, deliver=lambda _:"om-thinking"))
        worker.api.close()
        with httpx.Client(base_url="http://localhost/", transport=httpx.MockTransport(backend)) as worker.api:
            def receive(text, *, event="new", parent=None, attachment=False):
                body = {"content":[[{"tag":"text", "text":text}]], "files":[
                    {"file_key":"file-C19", "file_name":"order-data.txt", "is_folder":False}]} if attachment else {"text":text}
                message = {"message_id":"om-"+event, "chat_type":"p2p", "chat_id":"dm",
                           "message_type":"post" if attachment else "text", "content":json.dumps(body, ensure_ascii=False)}
                if parent:
                    message["parent_id"] = parent
                assert ingress.receive(db, identity, {"header":{"app_id":"lead", "tenant_key":"tenant", "event_id":event},
                    "event":{"sender":{"sender_type":"user", "sender_id":{"open_id":"owner"}}, "message":message}})
                return db.execute("select * from inbox where event=?", (event,)).fetchone()
            yield SimpleNamespace(worker=worker, db=db, receive=receive, direct=direct, legacy=legacy, uploaded=uploaded)


PROSE = [
    "查询 C19 的工单 #58 和 #59：分别告诉我当前负责人、实际状态和正在执行的最新要求。只查询，不重新派工，也不要改方向。",
    "新建 C19 两张独立工单，请分别交给员工处理。",
    "续接 C19 的工单 #58，按老板原话补充要求。",
    "查询 焊接 的工单 #58 和 #59 当前状态。",
    "新建 焊接 与工单 #47 无关的任务，独立执行。",
    "续接 焊接 工单 #58，继续原任务。",
    "查询 当前项目 各项工作的状态。",
    "新建 一个 独立的检查任务。",
    "续接 昨天的 那项工作并保留原要求。",
]


@pytest.mark.parametrize("text", PROSE)
@pytest.mark.parametrize("quoted", [False, True])
async def test_bound_lead_receives_command_shaped_prose_and_its_reference(gateway, text, quoted):
    if quoted:
        gateway.receive("原工单的老板要求。", event="original")
        gateway.db.execute("update inbox set state='done' where event='original'")
        gateway.db.execute("insert into direct_turns values('lead','original',31,5)")
        gateway.db.commit()
    row = gateway.receive(text, parent="om-original" if quoted else None)
    await gateway.worker.process(row)
    assert len(gateway.direct) == 1 and gateway.direct[0]["prompt_text"] == text
    assert gateway.legacy == []
    assert gateway.db.execute("select state from inbox where event='new'").fetchone()[0] == "direct_running"
    if quoted:
        assert gateway.direct[0]["reference_event_key"] == submissions.event_key({"app":"lead", "event":"original"})


async def test_command_shaped_owner_prose_keeps_its_actual_attachment(gateway):
    row = gateway.receive(PROSE[0], attachment=True)
    await gateway.worker.process(row)
    assert len(gateway.direct) == 1 and gateway.direct[0]["prompt_text"] == PROSE[0]
    assert gateway.direct[0]["attachment_ids"] == ["attachment-C19"]
    assert len(gateway.uploaded) == 1 and gateway.legacy == []


@pytest.mark.parametrize("verb,intent", [("新建", "independent"), ("续接", "append"), ("查询", "query")])
async def test_complete_configured_role_and_title_remains_a_legacy_command(gateway, verb, intent):
    await gateway.worker.process(gateway.receive(f"{verb} 焊接 正式旧任务"))
    assert gateway.direct == [] and len(gateway.legacy) == 1
    assert gateway.legacy[0]["intent"] == intent and gateway.legacy[0]["title"] == "正式旧任务"


async def test_url_fragment_in_legacy_title_does_not_become_a_card_reference(gateway):
    title = "https://example.test/reports#59"
    await gateway.worker.process(gateway.receive("查询 焊接 " + title))
    assert gateway.direct == [] and gateway.legacy[0]["title"] == title


@pytest.mark.parametrize("verb", ["新建", "续接", "查询"])
async def test_unbound_unknown_role_keeps_legacy_clarification(gateway, verb):
    gateway.worker.cfg.pop("steward_thread")
    await gateway.worker.process(gateway.receive(f"{verb} C19 原来的任务"))
    assert gateway.direct == gateway.legacy == []
    assert gateway.db.execute("select state from inbox").fetchone()[0] == "clarify"


async def test_number_reply_to_old_menu_keeps_the_old_record(gateway):
    old = gateway.receive("查询 焊接 正式旧任务", event="old")
    gateway.worker.respond(old, "clarify", "请选择 #58。")
    gateway.db.execute("insert into bindings values(58,'焊接','正式旧任务')")
    gateway.db.execute("update outbox set state='sent',remote='om-menu'")
    gateway.db.commit()
    await gateway.worker.process(gateway.receive("#58", parent="om-menu"))
    assert gateway.direct == [] and len(gateway.legacy) == 1
    assert gateway.legacy[0]["intent"] == "query" and gateway.legacy[0]["reference_id"] == 58
