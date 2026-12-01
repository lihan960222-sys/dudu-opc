"""Optional employee document/history configuration cannot capture ordinary boss chat."""
import json
from contextlib import closing
from types import SimpleNamespace

import pytest

from app.feishu import documents, ingress, workspace_access
from app.feishu.routing import journal
from app.feishu.worker import Worker


@pytest.mark.parametrize("text", ["你好，大嘴。", "让 Jensen 计算 37+58，把结果写进 test.txt。",
                                   "请继续工单 #17，先核对刚才的结果。", "进度如何？"])
@pytest.mark.parametrize("has_employee", [False, True])
async def test_ordinary_chat_does_not_load_optional_employee_configuration(tmp_path, monkeypatch, text, has_employee):
    identity = {"app_id":"lead","tenant_key":"tenant","open_id":"boss"}
    cfg = {"steward":identity,"steward_thread":123,
           "roles":{"二狗":{"agent_id":4,"app_id":"employee"}} if has_employee else {}}
    def unavailable(*args, **kwargs):
        pytest.fail("Ordinary boss chat loaded optional employee settings")
    monkeypatch.setattr(workspace_access, "settings_for", unavailable)
    monkeypatch.setattr(documents, "writer", unavailable)
    with closing(journal(tmp_path / "channel.sqlite3")) as db:
        worker = Worker(cfg, SimpleNamespace(db=db))
        forwarded = []
        async def to_lead(row, msg, prompt):
            forwarded.append(prompt)
        monkeypatch.setattr(worker, "route_direct", to_lead)
        msg = {"message_id":"message","message_type":"text","chat_type":"p2p",
               "content":json.dumps({"text":text})}
        assert ingress.receive(db, identity, {"header":{"app_id":"lead","tenant_key":"tenant","event_id":"event"},
            "event":{"sender":{"sender_type":"user","sender_id":{"open_id":"boss"}},"message":msg}})
        try:
            await worker.process(db.execute("select * from inbox").fetchone())
            assert forwarded == [text]
            assert not db.execute("select * from employee_feishu_assignments").fetchone()
        finally:
            worker.api.close()
