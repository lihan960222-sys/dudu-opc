from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
import hashlib
import multiprocessing
import os
from unittest.mock import patch

import pytest

from app.services import employee_resources as resources


def test_only_source_url_from_owner_message_can_be_fetched():
    source = {"text": "查看 https://docs.example/guide", "quoted_owner": {"text": "参考 https://docs.example/v2"}}
    assert resources.source_url(source, "https://docs.example/v2").endswith("/v2")
    with pytest.raises(ValueError):
        resources.source_url(source, "https://docs.example/guide?q=some-local-data")


def test_delivery_collision_retry_and_concurrency(tmp_path):
    (tmp_path / "report.md").write_bytes(b"previous")
    with ThreadPoolExecutor(2) as pool:
        paths = list(pool.map(lambda _: resources.save_new(tmp_path, "report.md", b"updated"), range(2)))
    assert paths[0] == paths[1] != tmp_path / "report.md"
    assert paths[0].read_bytes() == b"updated"
    assert (tmp_path / "report.md").read_bytes() == b"previous"
    assert len(list(tmp_path.iterdir())) == 2


def _pause_after_delivery_link(folder, linked, observed, result):
    link = os.link

    def publish(staged, target):
        link(staged, target)
        linked.set()
        if not observed.wait(15):
            raise TimeoutError("The second delivery did not open the published file")

    with patch.object(os, "link", publish):
        result.put(resources.save_new(folder, "report.md", b"updated"))


@pytest.mark.skipif(os.name != "posix", reason="Windows publishes with a no-replace rename")
def test_concurrent_process_reuses_delivery_while_staged_link_exists(tmp_path, monkeypatch):
    original = tmp_path / "report.md"
    original.write_bytes(b"previous")
    expected = tmp_path / f"report-{hashlib.sha256(b'updated').hexdigest()[:12]}.md"
    ctx = multiprocessing.get_context("spawn")
    linked, observed, result = ctx.Event(), ctx.Event(), ctx.Queue()
    publisher = ctx.Process(target=_pause_after_delivery_link, args=(tmp_path, linked, observed, result))
    open_confined = resources.workspace_files._open_confined

    def observe_collision(folder, target):
        fd, info, final = open_confined(folder, target)
        if target == expected:
            observed.set()
            assert info.st_nlink == 2
        return fd, info, final

    publisher.start()
    try:
        assert linked.wait(15)
        monkeypatch.setattr(resources.workspace_files, "_open_confined", observe_collision)
        replay = resources.save_new(tmp_path, "report.md", b"updated")
    finally:
        observed.set()
        publisher.join(15)
        if publisher.is_alive():
            publisher.kill()
            publisher.join()
    assert publisher.exitcode == 0
    assert replay == result.get(timeout=1) == expected
    assert expected.read_bytes() == b"updated"
    assert original.read_bytes() == b"previous"
    assert set(tmp_path.iterdir()) == {original, expected}


def test_delivery_never_reuses_an_external_hardlink(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_bytes(b"updated")
    folder = tmp_path / "delivery"
    folder.mkdir()
    linked = folder / "report.md"
    os.link(outside, linked)
    delivered = resources.save_new(folder, "report.md", b"updated")
    assert delivered != linked
    assert delivered.read_bytes() == outside.read_bytes() == b"updated"
    assert linked.samefile(outside)


def test_model_result_masks_file_and_chat_secrets():
    result = {"text": 'config = {"password": "synthetic-only-password"}',
              "message": {"content": "api_key=synthetic-only-key"}, "sha256": "a"*64}
    masked = resources.model_result(result)
    assert "synthetic-only" not in str(masked)
    assert masked["sha256"] == result["sha256"]
    assert "synthetic-only" in result["text"]


def test_delivery_requires_matching_source_and_target_versions(tmp_path):
    root = tmp_path / "project"
    dest = tmp_path / "deliveries"
    root.mkdir()
    dest.mkdir()
    project = SimpleNamespace(root=root, employee_folders=())
    written = root / "result.md"
    original = dest / written.name
    written.write_bytes(b"new")
    original.write_bytes(b"old")
    digest = lambda content: hashlib.sha256(content).hexdigest()
    args = {"source": written.name, "folder": str(dest), "sha256": digest(b"new")}
    # This test's Windows temporary folder lives inside AppData, which is not
    # an external delivery destination. Exercise the publication independently.
    with patch.object(resources, "external_folder", return_value=dest):
        with pytest.raises(ValueError):
            resources.deliver(project, {**args, "sha256": digest(b"changed after review")})
        receipt = resources.deliver(project, args)
        assert receipt["path"] != str(original) and original.read_bytes() == b"old"
        with pytest.raises(ValueError):
            resources.deliver(project, {**args, "previous_sha256": digest(b"stale")})
        for _ in range(2):
            assert resources.deliver(project, {**args, "previous_sha256": digest(b"old")})["path"] == str(original)
        assert original.read_bytes() == b"new"


def test_output_cannot_overwrite_a_colleagues_project(tmp_path):
    own, peer = tmp_path / "p1", tmp_path / "p2"
    own.mkdir()
    peer.mkdir()
    with pytest.raises(ValueError):
        resources.external_folder(SimpleNamespace(root=own, employee_folders=(peer,)), str(peer), "report.txt")


def test_search_separated_from_terminal_network():
    from app.services.feature_files import turn_config
    project = SimpleNamespace(model_vendor="openai")
    assert turn_config({}, None, True, project_runtime=project)["web_search"] == "cached"
    project.native_shell = True
    assert turn_config({}, None, True, project_runtime=project)["web_search"] == "live"
    assert turn_config({}, None, True, project_runtime=project, scheduled_knowledge=True)["web_search"] == "disabled"
    project.model_vendor = "deepseek"
    assert turn_config({}, None, True, project_runtime=project)["web_search"] == "disabled"
