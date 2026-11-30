import json
import sqlite3

import httpx
import pytest

from app.feishu import document_access as access
from app.team.feishu_assignment import delivery_contract
from app.team.service import TeamError


def test_document_actions_and_original_link_only():
    url="https://demo.feishu.cn/docx/doc"
    assert access.request("让二狗修改文档 "+url)==("二狗","edit_document",url,"")
    assert access.request("不要删除 "+url) is None
    assert access.request("如果我说删除 "+url+" 会怎么样？") is None
    assert access.request("删除 "+url+"\n但是先别动") is None
    assert access.request("删除 "+url)==("二狗","delete_document",url,"")
    assert delivery_contract({},"edit_document","让二狗把第二段写清楚一点 "+url)["target_url"]==url
    with pytest.raises(TeamError):
        delivery_contract({},"edit_document","改一下这个")
    assert access.message_urls({"body":{"content":json.dumps({"content":[[{"tag":"a","href":url}]]})}})==[url]


@pytest.mark.asyncio
async def test_read_wiki_docx_and_reject_skipped_pages(monkeypatch):
    db=sqlite3.connect(":memory:")
    identity={"steward":{"app_id":"employee"}}
    url="https://demo.feishu.cn/wiki/node"
    scopes=[]
    def headers(_,*,required):
        scopes.extend(required)
        return {}
    monkeypatch.setattr(access.documents,"user_headers",headers)
    def send(req):
        data={"node":{"obj_type":"docx","obj_token":"doc"}} if req.url.path.endswith("get_node") else {"content":"甲"*8001}
        return httpx.Response(200,json={"code":0,"data":data})
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        async def read(offset):
            return await access.read_page(client,identity,db,4,"job",url,offset)
        with pytest.raises(ValueError,match="顺序"):
            await read(8000)
        first=await read(0)
        assert first["next_offset"]==8000 and not first["complete"]
        last=await read(first["next_offset"])
        assert last["complete"] and last["text"]=="甲"
    assert set(scopes)=={"wiki:node:read","docx:document:readonly"}


@pytest.mark.parametrize("present",[True,False,"moved_after_write"])
def test_scoped_replace_and_readback(monkeypatch,present):
    db=sqlite3.connect(":memory:")
    identity={"steward":{"app_id":"employee"}}
    url="https://demo.feishu.cn/docx/doc"
    dest={"folder_token":"folder","tenant_origin":"https://demo.feishu.cn"}
    monkeypatch.setattr(access.knowledge_document,"target",lambda *_:(dest,"知识库"))
    monkeypatch.setattr(access.documents,"user_headers",lambda *_a,**_kw:{})
    state={"block_id":"b","parent_id":"doc","block_type":2,"text":{"elements":[{"text_run":{"content":"旧内容"}}]}}
    writes=[]
    def send(req):
        if req.url.path.endswith("/files"):
            visible = present is True or present=="moved_after_write" and not writes
            data={"files":[{"type":"docx","token":"doc","parent_token":"folder"}] if visible else [],"has_more":False}
        elif req.method=="PATCH":
            assert req.url.params["document_revision_id"]=="7"
            writes.append(req)
            state["text"]["elements"]=json.loads(req.content)["update_text_elements"]["elements"]
            data={"block":state}
        elif req.url.path.endswith("/doc"):
            data={"document":{"revision_id":7}}
        elif req.url.path.endswith("/children"):
            data={"items":[state]}
        else:
            data={"block":state}
        return httpx.Response(200,json={"code":0,"data":data})
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        def run():
            return access.append({},4,identity,db,client,"job",url,"原文：旧内容\n改为：新内容")
        if not present:
            with pytest.raises(ValueError,match="文件夹内"):
                run()
            assert not writes
        elif present=="moved_after_write":
            with pytest.raises(ValueError,match="文件夹"):
                run()
            assert len(writes)==1
        else:
            assert run()["confirmed"] and run()["confirmed"] and len(writes)==1


def test_bound_employee_can_use_designated_document_folder_without_knowledge_task(tmp_path):
    dest={"tenant_origin":"https://demo.feishu.cn","folder_token":"reports"}
    cfg={"_access_config_path":str(tmp_path/"feishu.json"),"state_dir":"journal",
         "roles":{"writer":{"agent_id":4,"app_id":"writer","owner_open_id":"user"}},
         "document_target":dest,"steward":{"agent_id":1,"tenant_key":"demo"}}
    assert access.employee_destination(cfg,4)==dest
    with pytest.raises(ValueError):
        access.employee_destination(cfg,5)
    cfg["document_target"]={}
    with pytest.raises(ValueError,match="写入文件夹"):
        access.employee_destination(cfg,4)


@pytest.mark.asyncio
async def test_read_witness_tied_to_app_employee_task_and_url(monkeypatch):
    db=sqlite3.connect(":memory:")
    identity={"steward":{"app_id":"writer"}}
    url="https://demo.feishu.cn/docx/report"
    async def empty(*_):
        return {"text":"","next_offset":None,"complete":True}
    monkeypatch.setattr(access,"read",empty)
    await access.read_page(None,identity,db,4,"job1",url,0)
    access.require_read(db,identity,4,"job1",url)
    for app, employee, job, doc in [("other",4,"job1",url),("writer",5,"job1",url),
                                   ("writer",4,"job2",url),("writer",4,"job1",url+"2")]:
        with pytest.raises(ValueError,match="请先"):
            access.require_read(db,{"steward":{"app_id":app}},employee,job,doc)


def test_edit_report_in_place_preserves_heading_and_formatting(monkeypatch):
    db=sqlite3.connect(":memory:")
    identity={"steward":{"app_id":"writer"}}
    url="https://demo.feishu.cn/docx/doc"
    dest={"folder_token":"folder","tenant_origin":"https://demo.feishu.cn"}
    monkeypatch.setattr(access.knowledge_document,"target",lambda *_:(dest,"知识库"))
    monkeypatch.setattr(access.documents,"user_headers",lambda *_a,**_kw:{})
    def run_text(text,style):
        return {"text_run":{"content":text,"text_element_style":style}}
    heading={"block_id":"h","parent_id":"doc","block_type":5,"heading3":{"elements":[run_text("实现",{"bold":True})]}}
    source=run_text("来源",{"link":{"url":"https://example.org"}})
    item={"block_id":"l","parent_id":"doc","block_type":12,"bullet":{"elements":[run_text("旧原理",{"italic":True}),source]}}
    blocks={"h":heading,"l":item}
    writes=[]
    def send(req):
        last=req.url.path.split("/")[-1]
        if last=="files":
            data={"files":[{"type":"docx","token":"doc","parent_token":"folder"}]}
        elif last=="doc":
            data={"document":{"revision_id":3+len(writes)}}
        elif last=="children":
            data={"items":list(blocks.values())}
        else:
            block=blocks[last]
            if req.method=="PATCH":
                assert int(req.url.params["document_revision_id"])==3+len(writes)
                writes.append(last)
                block["heading3" if last=="h" else "bullet"]["elements"]=json.loads(req.content)["update_text_elements"]["elements"]
            data={"block":block}
        return httpx.Response(200,json={"code":0,"data":data})
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        def edit(old,new):
            return access.append({},4,identity,db,client,"job",url,f"原文：{old}\n改为：{new}")
        for old,new in [("实现","计算方法"),("旧原理来源","新原理来源")]:
            assert edit(old,new)["confirmed"] and edit(old,new)["confirmed"]
        assert writes==["h","l"]
        assert heading["heading3"]["elements"]==[run_text("计算方法",{"bold":True})]
        assert item["bullet"]["elements"]==[run_text("新原理",{"italic":True}),source]
        item["bullet"]["elements"][0]["text_run"]["content"]="他人修改"
        with pytest.raises(ValueError,match="他人修改"):
            edit("旧原理来源","新原理来源")
        heading["heading3"]["elements"][0]["text_run"]["text_element_style"]={}
        with pytest.raises(ValueError,match="样式"):
            edit("实现","计算方法")
