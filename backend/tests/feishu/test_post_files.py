"""Mixed Feishu posts retain their text and real file resources exactly once."""
from contextlib import closing
from email import policy
from email.parser import BytesParser
import json

import httpx
import pytest

from app.feishu import ingress
from app.feishu.publisher import Publisher
from app.feishu.routing import journal, parts
from app.feishu.worker import Worker


OWNER_TEXT = "补充工单 #55 的 C17 实际数据：数量和单价都在这条消息的 C17-order-data.txt 附件里，请把我的原话和这份附件一起交给焊sir，让他在原工单继续计算并定稿 C17.txt，不另建工单。"
FILE = {"file_key":"file-C17", "file_name":"C17-order-data.txt", "is_folder":False}


def test_post_top_level_files_and_content_v2_do_not_duplicate_text():
    nodes = [[{"tag":"text", "text":OWNER_TEXT}]]
    assert parts("post", {"content":nodes, "content_v2":nodes, "files":[FILE]}) == [
        {"kind":"text", "text":OWNER_TEXT}, {"kind":"file", "key":"file-C17", "name":"C17-order-data.txt"}]


def test_post_file_keys_are_deduplicated_across_inline_and_top_level_only():
    content = {"content":[[{"tag":"file", **FILE}]], "files":[FILE, {**FILE, "file_key":"other-key"}]}
    assert parts("post", content) == [
        {"kind":"file", "key":"file-C17", "name":"C17-order-data.txt"},
        {"kind":"file", "key":"other-key", "name":"C17-order-data.txt"}]


def test_top_level_file_name_completes_an_inline_key_without_a_name():
    content = {"content":[[{"tag":"file", "file_key":"file-C17"}]], "files":[FILE]}
    assert parts("post", content) == [{"kind":"file", "key":"file-C17", "name":"C17-order-data.txt"}]


@pytest.mark.parametrize("inline", [False, True])
def test_post_folders_are_explicitly_unsupported(inline):
    folder = {**FILE, "is_folder":True}
    content = {"content":[[{"tag":"file", **folder}]] if inline else [], "files":[] if inline else [folder]}
    assert parts("post", content) == [{"kind":"text", "text":"尚未支持的消息类型（folder）"}]


def test_post_locale_wrapper_keeps_outer_files():
    assert parts("post", {"zh_cn":{"title":"原始标题", "content":[[{"tag":"text", "text":OWNER_TEXT}]]}, "files":[FILE]}) == [
        {"kind":"text", "text":"原始标题"}, {"kind":"text", "text":OWNER_TEXT},
        {"kind":"file", "key":"file-C17", "name":"C17-order-data.txt"}]


@pytest.mark.parametrize("with_route_hint", [False, True])
def test_post_file_bytes_reach_steward_attachment_and_direct_request(tmp_path, with_route_hint):
    identity = {"app_id":"app", "tenant_key":"tenant", "open_id":"owner"}
    payload = "数量：9件\n单价：8.25元\n标记：C17\n".encode("utf-8")
    body = {"content":[[{"tag":"text", "text":OWNER_TEXT}]],
            "content_v2":[[{"tag":"text", "text":OWNER_TEXT}]], "files":[FILE]}
    message = {"message_id":"om-C17", "message_type":"post", "chat_type":"p2p", "chat_id":"owner-chat",
               "content":json.dumps(body, ensure_ascii=False)}
    event = {"header":{"app_id":"app", "tenant_key":"tenant", "event_id":"event-C17"},
             "event":{"sender":{"sender_type":"user", "sender_id":{"open_id":"owner"}}, "message":message}}
    downloads, uploads, submitted = [], [], []

    def platform(request):
        if "/resources/" in request.url.path:
            assert request.url.path.endswith("/messages/om-C17/resources/file-C17")
            assert request.url.params["type"] == "file"
            downloads.append(request.url.path)
            return httpx.Response(200, content=payload, headers={"Content-Type":"application/octet-stream"})
        return httpx.Response(200, json={"code":0, "data":{"message_id":"om-thinking"}})

    def backend(request):
        if request.url.path.endswith("/attachments"):
            multipart = BytesParser(policy=policy.default).parsebytes(
                b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + request.content)
            files = [part for part in multipart.iter_parts() if part.get_param("name", header="content-disposition") == "file"]
            assert len(files) == 1 and files[0].get_filename() == "C17-order-data.txt"
            assert files[0].get_payload(decode=True) == payload
            uploads.append(request.url.path)
            return httpx.Response(201, json={"id":"actual-C17-attachment"})
        submitted.append(json.loads(request.content))
        return httpx.Response(202, json={"id":445})

    with closing(journal(tmp_path / "channel.sqlite3")) as db:
        assert ingress.receive(db, identity, event)
        row = db.execute("select * from inbox").fetchone()
        cfg = {"steward_thread":3, "steward":identity}
        publisher = Publisher(cfg, db, tmp_path)
        publisher.http.close()
        publisher.headers = lambda _: {}
        worker = Worker(cfg, publisher)
        worker.api.close()
        text = "管家路由提示\n" + OWNER_TEXT if with_route_hint else OWNER_TEXT
        with httpx.Client(transport=httpx.MockTransport(platform)) as publisher.http, \
                httpx.Client(base_url="http://localhost/", transport=httpx.MockTransport(backend)) as worker.api:
            worker.direct_chat(row, message, text)
        assert len(downloads) == len(uploads) == len(submitted) == 1
        assert submitted[0]["prompt_text"] == text
        assert submitted[0]["attachment_ids"] == ["actual-C17-attachment"]
        assert submitted[0].get("owner_text", submitted[0]["prompt_text"]) == OWNER_TEXT
        resource = db.execute("select path from resources").fetchone()
        assert resource is not None
        from pathlib import Path
        assert Path(resource[0]).read_bytes() == payload
        assert db.execute("select state from inbox").fetchone()[0] == "direct_running"
