"""LLMClient.chat 的健壮性回归：空响应 / 瞬时限流的重试，不依赖外网。"""
from __future__ import annotations

import io
import json
import unittest
import urllib.error
from unittest import mock

from apps.api.services.llm import LLMClient, LLMError


def _response(content) -> io.BytesIO:
    payload = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
    return io.BytesIO(json.dumps(payload).encode("utf-8"))


class _CM:
    def __init__(self, obj):
        self.obj = obj

    def __enter__(self):
        return self.obj

    def __exit__(self, *a):
        return False


class RetryTest(unittest.TestCase):
    def setUp(self):
        self.client = LLMClient("https://example.invalid/v1", "k", "m", timeout=5)

    def test_01_recovers_from_empty_content(self):
        # 第一次返回空内容，第二次正常
        with mock.patch("urllib.request.urlopen", side_effect=[
            _CM(_response("")), _CM(_response("OK")),
        ]) as u, mock.patch("time.sleep"):
            out = self.client.chat([{"role": "user", "content": "hi"}], max_tokens=100)
        self.assertEqual(out, "OK")
        self.assertEqual(u.call_count, 2)

    def test_02_recovers_from_transient_403(self):
        err = urllib.error.HTTPError("https://example.invalid/v1", 403,
                                     "Forbidden", {}, io.BytesIO(b"rate limited"))
        with mock.patch("urllib.request.urlopen", side_effect=[
            err, _CM(_response("OK")),
        ]) as u, mock.patch("time.sleep"):
            out = self.client.chat([{"role": "user", "content": "hi"}], max_tokens=100)
        self.assertEqual(out, "OK")
        self.assertEqual(u.call_count, 2)

    def test_03_none_content_is_tolerated(self):
        with mock.patch("urllib.request.urlopen", side_effect=[
            _CM(_response(None)), _CM(_response("OK")),
        ]), mock.patch("time.sleep"):
            out = self.client.chat([{"role": "user", "content": "hi"}], max_tokens=100)
        self.assertEqual(out, "OK")

    def test_04_auth_error_fails_fast(self):
        err = urllib.error.HTTPError("https://example.invalid/v1", 401,
                                     "Unauthorized", {}, io.BytesIO(b"bad key"))
        with mock.patch("urllib.request.urlopen", side_effect=err) as u:
            with self.assertRaises(LLMError) as ctx:
                self.client.chat([{"role": "user", "content": "hi"}], max_tokens=100)
        self.assertIn("401", str(ctx.exception))
        self.assertEqual(u.call_count, 1)   # 认证错误不重试

    def test_05_all_empty_raises_after_retries(self):
        with mock.patch("urllib.request.urlopen", side_effect=[
            _CM(_response("")), _CM(_response("")), _CM(_response("")),
        ]) as u, mock.patch("time.sleep"):
            with self.assertRaises(LLMError):
                self.client.chat([{"role": "user", "content": "hi"}], max_tokens=100)
        self.assertEqual(u.call_count, 3)

    def test_06_no_thinking_sends_chat_template_kwargs(self):
        """重推理模型需关思维链：no_thinking=True 时请求体必须带 enable_thinking=false。"""
        client = LLMClient("https://example.invalid/v1", "k", "m", timeout=5, no_thinking=True)
        with mock.patch("urllib.request.urlopen",
                        side_effect=[_CM(_response("OK"))]) as u, mock.patch("time.sleep"):
            out = client.chat([{"role": "user", "content": "hi"}], max_tokens=100)
        self.assertEqual(out, "OK")
        body = json.loads(u.call_args_list[0].args[0].data.decode("utf-8"))
        self.assertEqual(body.get("chat_template_kwargs"), {"enable_thinking": False})

    def test_07_no_thinking_rejected_400_falls_back(self):
        """服务端不认 chat_template_kwargs 返回 400 时，应去掉该字段重试成功。"""
        client = LLMClient("https://example.invalid/v1", "k", "m", timeout=5, no_thinking=True)
        err = urllib.error.HTTPError("https://example.invalid/v1", 400, "Bad Request", {},
                                     io.BytesIO(b"unknown field chat_template_kwargs"))
        with mock.patch("urllib.request.urlopen",
                        side_effect=[err, _CM(_response("OK"))]) as u, mock.patch("time.sleep"):
            out = client.chat([{"role": "user", "content": "hi"}], max_tokens=100)
        self.assertEqual(out, "OK")
        first = json.loads(u.call_args_list[0].args[0].data.decode("utf-8"))
        second = json.loads(u.call_args_list[1].args[0].data.decode("utf-8"))
        self.assertIn("chat_template_kwargs", first)
        self.assertNotIn("chat_template_kwargs", second)


if __name__ == "__main__":
    unittest.main()
