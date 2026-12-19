from __future__ import annotations

import httpx
import pytest
from slack_sdk.errors import SlackApiError

from conftest import FakeSlack
from hwbot.errors import InvalidFile, ToolError
from hwbot.slack_files import SlackFileFetcher

URL = "https://files.slack.com/files-pri/T1-F1/essay.docx"


def info(**over):
    base = {"id": "F1", "name": "essay.docx", "size": 100, "url_private_download": URL}
    base.update(over)
    return base


def make(blobs, slack, handler, max_bytes=1000):
    slack.files["F1"] = info()
    http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    return SlackFileFetcher(slack, "xoxb-secret", blobs, max_bytes, http)


def ok_handler(request):
    return httpx.Response(200, content=b"PK\x03\x04data", headers={"content-type": "application/octet-stream"})


def test_success_streams_to_store_with_auth_header(blobs, slack):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        seen["url"] = str(request.url)
        return ok_handler(request)

    fetched = make(blobs, slack, handler).fetch("F1")
    assert seen == {"auth": "Bearer xoxb-secret", "url": URL}
    assert fetched.filename == "essay.docx" and fetched.file_id == "F1"
    assert fetched.staged.path.read_bytes() == b"PK\x03\x04data"
    fetched.staged.discard()


def test_falls_back_to_title_and_url_private(blobs, slack):
    f = make(blobs, slack, ok_handler)
    slack.files["F1"] = {"title": "t.pptx", "url_private": URL, "size": "n/a"}
    assert f.fetch("F1").filename == "t.pptx"


@pytest.mark.parametrize("override,message", [
    ({"name": "notes.txt"}, "supported"),
    ({"name": ""}, "supported"),
    ({"size": 10**9}, "too large"),
    ({"mode": "tombstone"}, "deleted"),
    ({"url_private_download": None, "url_private": None}, "deleted"),
    ({"url_private_download": "http://files.slack.com/x"}, "not valid"),
    ({"url_private_download": "https://evil.example.com/x"}, "not valid"),
    ({"url_private_download": "https://files.slack.com.evil.example/x"}, "not valid"),
    ({"url_private_download": "https://user@evil.example.com/x"}, "not valid"),
    ({"url_private_download": "file:///etc/passwd"}, "not valid"),
])
def test_rejects_bad_file_info(blobs, slack, override, message):
    f = make(blobs, slack, lambda r: pytest.fail("must not download"))
    slack.files["F1"] = info(**override)
    with pytest.raises(InvalidFile, match=message):
        f.fetch("F1")


def test_http_errors_and_redirects_are_not_followed(blobs, slack):
    for status in (403, 404, 302, 500):
        f = make(blobs, slack, lambda r, s=status: httpx.Response(s, headers={"location": "https://evil.example/"}))
        with pytest.raises(ToolError, match=f"HTTP {status}"):
            f.fetch("F1")


def test_html_login_page_means_missing_scope(blobs, slack):
    f = make(blobs, slack, lambda r: httpx.Response(200, content=b"<html>", headers={"content-type": "text/html; charset=utf-8"}))
    with pytest.raises(ToolError, match="files:read"):
        f.fetch("F1")


def test_declared_and_streamed_size_limits(blobs, slack):
    f = make(blobs, slack, lambda r: httpx.Response(200, content=b"x" * 10, headers={"content-length": "999999"}))
    with pytest.raises(InvalidFile, match="too large"):
        f.fetch("F1")
    f = make(blobs, slack, lambda r: httpx.Response(200, content=b"x" * 5000), max_bytes=1000)
    slack.files["F1"] = info(size=10)  # Slack under-reports; the stream cap still applies
    with pytest.raises(InvalidFile, match="too large"):
        f.fetch("F1")
    assert list(blobs.tmp_dir().iterdir()) == []


def test_network_failure(blobs, slack):
    def boom(request):
        raise httpx.ConnectError("down")

    with pytest.raises(ToolError, match="while downloading the file"):
        make(blobs, slack, boom).fetch("F1")


def test_files_info_failures(blobs, slack):
    f = make(blobs, slack, ok_handler)
    slack.fail["files_info"] = SlackApiError("x", {"error": "missing_scope"})
    with pytest.raises(ToolError, match="missing_scope"):
        f.fetch("F1")
    slack.fail["files_info"] = SlackApiError("x", None)
    with pytest.raises(ToolError, match="unknown"):
        f.fetch("F1")
    slack.fail.clear()

    class Weird(FakeSlack):
        def files_info(self, **kw):
            return {"file": "not-a-dict"}

    f2 = SlackFileFetcher(Weird(), "t", blobs, 1000, httpx.Client(transport=httpx.MockTransport(ok_handler)))
    with pytest.raises(ToolError, match="Reading the file information failed"):
        f2.fetch("F1")


def test_default_http_client_does_not_follow_redirects(blobs, slack):
    f = SlackFileFetcher(slack, "t", blobs, 10)
    assert f.http.follow_redirects is False
    f.http.close()
