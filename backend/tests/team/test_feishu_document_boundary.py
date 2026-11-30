from types import SimpleNamespace

import pytest

from app.team import feishu_assignment


def test_optional_feishu_configuration_does_not_block_plain_owner_chat(monkeypatch):
    def unavailable():
        raise ValueError("Optional employee configuration unavailable")
    monkeypatch.setattr(feishu_assignment, "configuration", unavailable)
    assert feishu_assignment.owner_choices("owner", 1) == ((), None)


def test_rework_keeps_the_existing_delivery_and_cannot_downgrade_it_to_a_local_report():
    from app.team.service import TeamError
    import pytest
    previous={"action":"employee","employee":4,"contact":"联系人","event":"old"}
    current={"action":"employee","employee":4,"contact":"联系人","event":"new"}
    assert feishu_assignment.rework_contract(previous,current,"feishu_publish_knowledge",None)==previous
    with pytest.raises(TeamError):
        feishu_assignment.rework_contract(previous,None,"feishu_publish_knowledge","none")
    with pytest.raises(TeamError):
        feishu_assignment.rework_contract(previous,{**current,"employee":5},"feishu_publish_knowledge","restructure")


@pytest.mark.asyncio
async def test_ordinary_person_delegation_gets_only_its_own_employee_capability(monkeypatch):
    cfg = {"owner_id":"owner","steward":{"agent_id":1,"app_id":"boss"},
           "roles":{"worker":{"agent_id":4,"app_id":"worker-app"}}}
    monkeypatch.setattr(feishu_assignment,"configuration",lambda: cfg)
    policies = {"history_sources":{"contact":{"agent_id":4,"oauth_app":"worker-app"}}}
    monkeypatch.setattr(feishu_assignment.workspace_access,"settings_for",lambda _:policies)
    class Session:
        async def scalar(self,statement):
            return None
    db=Session()
    pin=await feishu_assignment.resolve(db,"owner",1,10,20,4)
    assert pin["employee"]==4 and pin["contact"] is None and pin["action"]=="workspace"
    assert await feishu_assignment.resolve(db,"owner",1,10,20,2) is None
    assert await feishu_assignment.resolve(db,"owner",2,10,20,4) is None
    policies["history_sources"]["other"]={"agent_id":4,"oauth_app":"worker-app"}
    assert (await feishu_assignment.resolve(db,"owner",1,10,20,4))["contact"] is None


def test_employee_delivery_uses_the_owner_goal_without_keyword_matching():
    pin={"action":"employee","contact":"bound","employee":4}
    request="这几块合在一处，以后我想按主题找。"
    explicit=feishu_assignment.delivery_contract(pin,"restructure",request)
    assert explicit["original"]==request
    assert explicit["expected_tool"]=="feishu_publish_knowledge"
    assert feishu_assignment.delivery_contract(pin,"read",request)["expected_tool"]=="feishu_read_history"
    assert feishu_assignment.delivery_contract(pin,None,request)==pin


async def test_cloud_document_work_does_not_require_or_inherit_an_unrelated_contact(monkeypatch):
    cfg={"owner_id":"owner","steward":{"agent_id":1,"app_id":"lead"},
         "roles":{"editor":{"agent_id":4,"app_id":"employee"}}}
    monkeypatch.setattr(feishu_assignment,"configuration",lambda:cfg)
    sources={}
    monkeypatch.setattr(feishu_assignment.workspace_access,"settings_for",lambda _:{"history_sources":sources})
    class Session:
        async def scalar(self,_): return None
    for assigned in (False,True):
        if assigned:
            sources["联系人"]={"agent_id":4,"oauth_app":"employee"}
        scope=await feishu_assignment.resolve(Session(),"owner",1,10,20,4,delivery="create_document",original="把这份报告存成云文档")
        assert scope["employee"]==4 and scope["contact"] is None
    assert (await feishu_assignment.resolve(Session(),"owner",1,10,20,4,delivery="create_document",original="把我和联系人的沟通整理成文档"))["contact"]=="联系人"
    assert await feishu_assignment.resolve(Session(),"owner",1,10,20,5,delivery="create_document",original="写文档") is None


async def test_owner_quote_can_disambiguate_only_a_current_employee_contact(monkeypatch):
    from unittest.mock import AsyncMock

    cfg = {"owner_id":"owner", "steward":{"agent_id":1,"app_id":"boss"}, "roles":{"文员":{"agent_id":4,"app_id":"employee"}}}
    grant = {"agent_id":4,"oauth_app":"employee"}
    grants = {"甲":grant,"乙":grant}
    monkeypatch.setattr(feishu_assignment, "configuration", lambda:cfg)
    monkeypatch.setattr(feishu_assignment.workspace_access, "settings_for", lambda _: {"history_sources":grants})
    monkeypatch.setattr(feishu_assignment, "gateway_pin", lambda _, key: {"employee":4,"contact":"乙"} if key=="cited" else None)
    prior = SimpleNamespace(thread_id=10, turn_id=11)
    db = SimpleNamespace(scalar=AsyncMock(return_value=None), get=AsyncMock(return_value=prior))

    async def select_scope(text):
        return await feishu_assignment.resolve(db,"owner",1,10,20,4,delivery="restructure",original=text,reference="cited")

    assert (await select_scope("第三部分放在一起"))["contact"] == "乙"
    assert (await select_scope("整理甲的记录"))["contact"] == "甲"
    assert (await select_scope("整理甲和乙的记录"))["contact"] is None
    async def quoted(text, quote):
        return (await feishu_assignment.resolve(db, "owner", 1, 10, 20, 4, original=text, quoted_owner=quote))["contact"]
    assert await quoted("接着整理", "整理乙的记录") == "乙"
    assert await quoted("这次只看甲", "整理乙的记录") == "甲"
    assert await quoted("接着整理", "整理甲和乙的记录") is None
    prior.thread_id = 99
    assert (await select_scope("第三部分放在一起"))["contact"] is None
    prior.thread_id = 10
    grants.pop("乙")
    assert (await select_scope("第三部分放在一起"))["contact"] is None

def test_owner_choices_only_lists_employees_authorized_for_documents(monkeypatch):
    cfg = {"owner_id": "owner", "steward": {"agent_id": 1, "app_id": "lead"},
           "roles": {"二狗": {"agent_id": 4, "app_id": "employee"},
                     "Jensen": {"agent_id": 2, "app_id": "other"}}}
    monkeypatch.setattr(feishu_assignment, "configuration", lambda: cfg)
    monkeypatch.setattr(feishu_assignment.workspace_access, "settings_for", lambda _: {
        "history_sources": {"李晗": {"agent_id": 4, "oauth_app": "employee"}}})
    assert feishu_assignment.owner_choices("owner", 1) == ((4,), None)
    cfg["roles"]["writer"] = {"agent_id": 5, "app_id": "writer", "feishu_documents": True}
    assert feishu_assignment.owner_choices("owner", 1) == ((4, 5), None)
