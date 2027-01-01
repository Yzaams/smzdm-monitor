import pytest
import requests

from smzdm_watch.notify import TelegramError, chunk_message, send_tg_message, send_tg_photo


class _Resp:
    def __init__(self, ok=True, status_code=200, text=""):
        self.ok = ok
        self.status_code = status_code
        self.text = text


class _Http:
    def __init__(self, responses=None, exc=None):
        self.calls = []
        self.responses = list(responses or [])
        self.exc = exc

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.exc:
            raise self.exc
        return self.responses.pop(0) if self.responses else _Resp()


def test_chunk_message_short():
    assert chunk_message("你好") == ["你好"]
    assert chunk_message("") == []


def test_chunk_message_splits_long_text_without_losing_lines():
    lines = [f"第{i}条：这是一个很长的商品标题内容" for i in range(400)]
    text = "\n".join(lines)
    chunks = chunk_message(text, limit=500)
    assert len(chunks) > 1
    assert all(len(c) <= 500 for c in chunks)
    joined = "\n".join(chunks)
    for line in lines:
        assert line in joined


def test_chunk_message_hard_splits_single_overlong_line():
    chunks = chunk_message("x" * 1200, limit=500)
    assert [len(c) for c in chunks] == [500, 500, 200]
    assert "".join(chunks) == "x" * 1200


def test_send_tg_message_noop_without_credentials():
    http = _Http()
    assert send_tg_message("", "1", "hello", http=http) == 0
    assert send_tg_message("t", "", "hello", http=http) == 0
    assert send_tg_message("t", "1", "   ", http=http) == 0
    assert http.calls == []


def test_send_tg_message_splits_and_posts_each_chunk():
    http = _Http()
    text = "\n".join(f"条目 {i} " + "内容" * 50 for i in range(100))
    count = send_tg_message("token", "123", text, disable_preview=False, http=http)
    assert count == len(http.calls) > 1
    for url, kwargs in http.calls:
        assert "bottoken/sendMessage" in url
        assert len(kwargs["json"]["text"]) <= 3800
        assert kwargs["json"]["disable_web_page_preview"] is False


def test_send_tg_message_raises_on_http_failure():
    http = _Http(responses=[_Resp(ok=False, status_code=400, text="bad request")])
    with pytest.raises(TelegramError, match="400"):
        send_tg_message("token", "123", "hello", http=http)


def test_send_tg_message_wraps_request_exception():
    http = _Http(exc=requests.ConnectionError("offline"))
    with pytest.raises(TelegramError, match="发送异常"):
        send_tg_message("token", "123", "hello", http=http)

def test_send_tg_message_optional_parse_mode():
    http = _Http()
    send_tg_message("token", "123", "plain", http=http)
    assert "parse_mode" not in http.calls[-1][1]["json"]
    send_tg_message("token", "123", "<b>bold</b>", parse_mode="HTML", http=http)
    assert http.calls[-1][1]["json"]["parse_mode"] == "HTML"

def test_send_tg_photo_success_and_fallback():
    http = _Http()
    assert send_tg_photo("token", "123", "https://y.zdmimg.com/a.jpg", "<b>hi</b>", parse_mode="HTML", http=http) is True
    url, kwargs = http.calls[-1]
    assert "bottoken/sendPhoto" in url
    assert kwargs["json"]["photo"] == "https://y.zdmimg.com/a.jpg"
    assert kwargs["json"]["parse_mode"] == "HTML"

    assert send_tg_photo("token", "123", "not-a-url", "hi", http=http) is False
    bad_http = _Http(responses=[_Resp(ok=False, status_code=400, text="bad image")])
    assert send_tg_photo("token", "123", "https://y.zdmimg.com/a.jpg", "hi", http=bad_http) is False
