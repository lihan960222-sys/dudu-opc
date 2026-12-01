"""Keep a platform error code without recording its message or request credentials."""
from contextlib import closing

import httpx
import pytest

from app.feishu.publisher import Publisher
from app.feishu.routing import journal


@pytest.mark.parametrize("code", [234003, 234009, 99991672, "private diagnostic text", None])
def test_download_keeps_numeric_platform_error_and_http_status(tmp_path, code):
    with closing(journal(tmp_path / "channel.sqlite3")) as db:
        publisher = Publisher({"steward":{"app_id":"test"}}, db, tmp_path)
        publisher.http.close()
        publisher.headers = lambda _: {"Authorization":"Bearer private-test-value"}
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
            400, json={"code":code, "msg":"private error details must not be saved", "error":{
                "permission_violations":[{"type":"action_scope_required", "subject":"im:message:readonly"},
                    {"type":"action_scope_required", "subject":"private diagnostic text"},
                    {"type":"other", "subject":"contact:user:readonly"}]}}))) as publisher.http:
            with pytest.raises(httpx.HTTPStatusError) as failure:
                publisher.download(55, "om-test", {"kind":"file","key":"file-test","name":"order.txt"})
        assert failure.value.response.status_code == 400
        assert getattr(failure.value, "feishu_code", None) == (code if type(code) is int else None)
        if code == 99991672:
            assert getattr(failure.value, "feishu_scopes", ()) == ("im:message:readonly",)
        assert db.execute("select count(*) from resources").fetchone()[0] == 0
        assert not list((tmp_path / "attachments" / "55").iterdir())
