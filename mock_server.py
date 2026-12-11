#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mock_server.py — 假 OpenAI 兼容服务端，用来在没有模型/显卡的情况下验证 driver。

三种形状（第二个参数）：
  basalt    （默认）content + reasoning_content 分离，thinking 单独字段
  lmstudio  思考写进 content 的 <think> 里，不返回 reasoning_content
  strict    只认 OpenAI 基础字段，未知字段直接 400（验证 driver 的降级重试）

用法：python mock_server.py 8199 [basalt|lmstudio|strict]
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BT = chr(96)
FENCE = BT * 3
BUGGY = "def solve(n):\n    total = 0\n    for i in range(1, n):\n        total += i\n    return total\n"
FIXED = "def solve(n):\n    if n <= 0:\n        return 0\n    return sum(range(1, n + 1))\n"
REPO_BUGGY = "def add(a, b):\n    \"\"\"Return the sum of a and b.\"\"\"\n    return a - b\n"
REPO_FIXED = "def add(a, b):\n    \"\"\"Return the sum of a and b.\"\"\"\n    return a + b\n"


def pick(text):
    """按请求内容决定给哪份代码：修复轮给正确版，其余给有 bug 的版本。"""
    repair = ("未通过测试" in text) or ("测试仍然失败" in text)
    if "src/calc.py" in text:
        return (REPO_FIXED if repair else REPO_BUGGY), "python src/calc.py"
    return (FIXED if repair else BUGGY), "python solution.py"


class Handler(BaseHTTPRequestHandler):
    shape = "basalt"
    post_count = 0
    lock = threading.Lock()

    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/v1/models"):
            self._send({"object": "list", "data": [{"id": "mock-flash-next"}]})
        elif self.path.startswith("/_count"):
            # 给回归测试用：统计收到了多少次生成请求（验证断点续跑确实没重新请求）
            self._send({"post_count": Handler.post_count})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            req = json.loads(raw)
        except Exception:
            req = {}
        with Handler.lock:
            Handler.post_count += 1
        self.handle_request(req)

    def handle_request(self, req):
        text = " ".join(str(m.get("content", "")) for m in req.get("messages") or [])
        body, tag = pick(text)
        content = "思考过程省略。\n\n" + FENCE + tag + "\n" + body + FENCE + "\n"
        self._send({
            "id": "mock",
            "object": "chat.completion",
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": content,
                    "reasoning_content": "（mock reasoning）",
                },
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 128,
                "completion_tokens": 64,
                "total_tokens": 192,
                "completion_tokens_details": {"reasoning_tokens": 32},
            },
        })


class LMStudioHandler(Handler):
    """思考写进 content 的 <think> 里，不返回 reasoning_content。"""

    def handle_request(self, req):
        text = " ".join(str(m.get("content", "")) for m in req.get("messages") or [])
        body, tag = pick(text)
        content = "<think>先定位问题……</think>\n\n" + FENCE + tag + "\n" + body + FENCE + "\n"
        self._send({
            "id": "mock",
            "object": "chat.completion",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 128, "completion_tokens": 64, "total_tokens": 192},
        })


class StrictHandler(Handler):
    """只认 OpenAI 基础字段，未知字段直接 400（部分 llama.cpp server 的行为）。"""

    ALLOWED = {"messages", "model", "temperature", "top_p", "max_tokens"}

    def handle_request(self, req):
        unknown = sorted(k for k in req if k not in self.ALLOWED)
        if unknown:
            self._send({"error": {"message": "unknown field: %s" % ", ".join(unknown)}}, 400)
            return
        Handler.handle_request(self, req)


ADD_GOOD = "def add(a, b):\n    return a + b\n"
ADD_BAD = "def add(a, b):\n    return a - b\n"


class AddHandler(Handler):
    """给「实现 add(a, b)」这道题用的形状。

    add   ：每次都给正确代码（验证早停：一份通过就不再发剩下的）
    mixed ：按 seed 奇偶交替给对/错代码（验证「有通过也继续修」的 --repair-always）
    """

    mixed = False

    def handle_request(self, req):
        seed = int(req.get("seed") or 0)
        body = ADD_BAD if (self.mixed and seed % 2) else ADD_GOOD
        content = "思考过程省略。\n\n" + FENCE + "python solution.py\n" + body + FENCE + "\n"
        self._send({
            "id": "mock",
            "object": "chat.completion",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": content,
                            "reasoning_content": "（mock reasoning）"},
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 128,
                "completion_tokens": 64,
                "total_tokens": 192,
                "completion_tokens_details": {"reasoning_tokens": 32},
            },
        })


class MixedAddHandler(AddHandler):
    mixed = True


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8199
    shape = sys.argv[2] if len(sys.argv) > 2 else "basalt"
    handler = {
        "lmstudio": LMStudioHandler,
        "strict": StrictHandler,
        "add": AddHandler,
        "mixed": MixedAddHandler,
    }.get(shape, Handler)
    print("mock server on %d shape=%s" % (port, shape), file=sys.stderr)
    ThreadingHTTPServer(("127.0.0.1", port), handler).serve_forever()
