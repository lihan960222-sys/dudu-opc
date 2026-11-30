import pytest

from app.feishu import knowledge_revision as revision
from app.team import feishu_tools_bridge as bridge, policy


def test_workspace_capabilities_follow_employee_grants_without_a_contact(monkeypatch):
    from app.feishu import document_access
    monkeypatch.setattr(document_access, "employee_destination", lambda *_: {"folder_token":"folder"})
    monkeypatch.setattr(bridge.owner_oauth, "employee_config", lambda *_: {"_employee_oauth":True,"steward":{"app_id":"bot"}})
    actions = {"doc":True,"folder":True,"history":True,"delete":True}
    monkeypatch.setattr(bridge.owner_oauth, "status", lambda *_: {"actions":actions})
    monkeypatch.setattr(bridge.workspace_access, "settings_for", lambda *_: {"history_sources":{},"allow_codex_summary":True})
    proof = {"employee":4,"action":"workspace","runtime_vendor":"openai"}
    _, names = bridge.configured({},4,proof)
    assert set(names) == {"feishu_list_sources","feishu_read_document","feishu_edit_document","feishu_create_document"}
    actions["folder"] = False
    limited,names = bridge.configured({},4,proof)
    assert set(names) == {"feishu_list_sources","feishu_read_document"}
    assert limited["resource_limits"]
    actions["folder"] = True
    assert set(bridge.configured({},4,{**proof,"read_only":True})[1]) == set(names)


def test_authorized_employee_can_choose_how_to_deliver(monkeypatch):
    identity = {"_employee_oauth": True, "steward": {"app_id": "worker"}}
    monkeypatch.setattr(bridge.owner_oauth, "employee_config", lambda *_: identity)
    monkeypatch.setattr(bridge.owner_oauth, "status", lambda *_: {"actions": {"doc": True, "history": True, "folder": True}})
    monkeypatch.setattr(bridge.workspace_access, "settings_for", lambda *_: {
        "history_sources": {"客户": {"agent_id": 4, "oauth_app": "worker"}}, "allow_codex_summary": True})
    monkeypatch.setattr(bridge.knowledge_document, "target", lambda *_: ({}, "知识库"))
    goal = {"action": "employee", "employee": 4, "contact": "客户"}
    for original in ("把之前的结论按主题归到文档", "把那份再理顺点", "继续我引用的事"):
        _, names = bridge.configured({}, 4, {**goal, "original": original})
        assert "feishu_publish_knowledge" in names
        assert "feishu_read_history" in names
    _, read_only = bridge.configured({}, 4, {**goal, "read_only": True})
    assert "feishu_read_history" in read_only and "feishu_publish_knowledge" not in read_only
    assert bridge.configured({}, 5, goal) is None


def test_read_only_turn_can_actually_use_its_read_tools():
    team = policy.TurnTeam(1, 4, False, False, feature_consult=True,
                           feishu_tools=("feishu_read_history", "feishu_publish_knowledge"))
    assert policy.automatic("mcp__team__feishu_read_history", "plan", team, {})[0] == "allowed"
    assert policy.automatic("mcp__team__feishu_publish_knowledge", "plan", team, {})[0] == "denied"


def test_worker_draft_links_only_to_messages_observed_in_this_task():
    from urllib.parse import unquote
    topics = [{"title": "交付", "summary": "周五核对交付。", "sources": ["m1", "m2"]}]
    records = {"m1": {"message_position": 9}, "m2": {"message_position": 16}}
    blocks = revision.employee_blocks(topics, records, "oc_example")
    assert blocks[-1]["text"]["elements"][0]["text_run"]["content"] == "周五核对交付。"
    source = blocks[-1]["text"]["elements"][-1]["text_run"]
    assert "m2" in source["content"] and unquote(source["text_element_style"]["link"]["url"]).endswith("&position=16")
    for sources in (["m1"], ["m1", "invented"], ["m1", "m1"], [], [True, "m2"]):
        with pytest.raises(ValueError):
            revision.employee_blocks([{**topics[0], "sources": sources}], records, "oc_example")


def test_missing_write_grant_preserves_bound_read_and_blocks_unverifiable_creation(monkeypatch):
    identity = {"_employee_oauth":True,"steward":{"app_id":"employee"}}
    monkeypatch.setattr(bridge.owner_oauth,"employee_config",lambda *_:identity)
    monkeypatch.setattr(bridge.owner_oauth,"status",lambda *_:{
        "actions":{"doc":True,"delete":False,"folder":False,"history":False},"scopes":["docx:document:readonly"]})
    monkeypatch.setattr(bridge.knowledge_document,"target",lambda *_:({"folder_token":"folder"},"Doc"))
    for action in ("edit_document","delete_document"):
        proof,names=bridge.configured({},4,{"action":action,"event_key":"event","target_url":"https://demo.feishu.cn/docx/doc"})
        assert names==("feishu_read_document",) and proof["delivery_blocker"]
    proof,names=bridge.configured({},4,{"action":"create_document","title":"Doc"})
    assert "feishu_create_document" not in names and "space:document:retrieve" in proof["delivery_blocker"]
