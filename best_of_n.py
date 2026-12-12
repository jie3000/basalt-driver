#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
best_of_n.py — Basalt 本地模型的「并发采样 → 跑测试 → 排序 → 拿失败回灌修」driver

对接 Basalt 的 OpenAI 兼容 API：POST {base_url}/v1/chat/completions
只依赖 Python 标准库（3.9+），不需要 pip install 任何东西。

设计要点（对应「loop 训出来的 gate 用外部工具替代」）：
  1. 每路采样都是**独立请求**，不共享对话历史 —— 避免同一会话里的锚定效应；
  2. 测试就是客观裁判：先按通过率排序，而不是按模型自己的信心；
  3. 修复轮同样开**新请求**（只喂题目 + 当前代码 + 失败摘要），不喂之前的对话；
  4. 每路用不同 seed，保证候选之间有真正的多样性；temperature / top_p **默认不传**，
     沿用服务端默认（实测：显式 temperature=0.8 与服务端默认的丰富度差异很小，
     默认不传是为了消除口径不一致，见 README）。
  5. 门禁只管「对不对」，质量外挂只管「好不好」：质量分**不参与 PASS/FAIL**，
     只作次级排序键 —— 全过时分数相同时，best-of-n 才有「谁更好」的信号。
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:  # Windows 控制台默认不是 UTF-8，输出中文表格会炸
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


# --------------------------------------------------------------------------------------
# 配置与数据结构
# --------------------------------------------------------------------------------------

DEFAULT_INSTRUCTION = """请解决下面这个问题。

要求：
- 先在思考里把推导做完整，再给最终答案。
- 最终答案里必须包含**一份完整可运行的代码**，放在一个 ``` 代码块里，代码块的语言标记后写上目标文件名（例如 ```python {target}）。
- 代码要完整：包含所有 import、函数定义和必要的入口，不要用「...」省略任何实现。
- 不要在代码块外重复贴一遍代码。"""

REPAIR_INSTRUCTION = """下面是一个未通过测试的解答和它的失败摘要（只列出没过的检查项）。

请重新给出一份**完整修正版**代码。

要求：
- 只针对失败原因修改，保持原来正确的部分不变。
- 按需求本身修，不要为了通过检查而写特例/硬编码（例如把期望值直接塞进代码）。
- 最终答案里必须包含**一份完整可运行的代码**，放在一个 ``` 代码块里，语言标记后写上目标文件名（例如 ```python {target}）。
- 代码要完整，不要省略任何实现。
- 可以在思考里先定位失败原因。"""

REPO_INSTRUCTION = """下面是仓库里与本问题相关的文件。

要求：
- 先在思考里定位问题出在哪个文件、哪几行，并说明修法。
- 最终答案里，**每个你修改过的文件**都要给出一份**完整的新内容**，放在独立的 ``` 代码块里，
  代码块的语言标记后写上**仓库内的相对路径**（例如 ```python src/calc.py）。
- 一个文件一个代码块；没有修改过的文件不要输出。
- 代码块外不要重复贴代码。"""

REPO_REPAIR_INSTRUCTION = """上面是你上一轮改完后的文件，以及测试的失败摘要。

请重新给出修改后的文件。

要求：
- 先在思考里说明这次改了什么、为什么能修掉失败。
- 最终答案里，**每个你修改过的文件**都要给出一份**完整的新内容**，放在独立的 ``` 代码块里，
  代码块的语言标记后写上**仓库内的相对路径**（例如 ```python src/calc.py）。
- 只改必要的文件，保持其他部分不变。"""


@dataclass
class Task:
    prompt: str
    target: str = "solution.py"
    files: Dict[str, str] = field(default_factory=dict)
    test_cmd: str = ""
    timeout: int = 180
    mode: str = "code"  # code | reason | repo
    instruction: str = ""
    system: str = ""
    repo: str = ""
    repo_context: Dict[str, str] = field(default_factory=dict)
    repo_tree: str = ""
    allowed_paths: List[str] = field(default_factory=list)
    repo_copy_skip: List[str] = field(default_factory=list)
    # 门禁标记：判据输出不是 pytest 风格时，用它俩做权威判定，不再靠正则猜。
    # 实测踩过坑：输出里写着 "0 failed" 却被当成失败，所以允许任务自己声明。
    pass_regex: str = ""
    fail_regex: str = ""
    # 采样轮的附加要求（只加在采样轮，不加在修复轮——修复轮只该盯着失败原因改）。
    # 实测依据：Driver 产出的 Mario 29~32 KB / 画布 63~202 色，而同一模型单次直出的版本
    # 68.7 KB / 423 色；driver 的输出格式约束可能压抑了内容丰富度，需要一个钩子把要求补回去。
    extra_instruction: str = ""
    # 质量分外挂：命令在候选目录里跑，输出 "QUALITY <数字>"（或最后一行的数字）。
    # 它**不参与 PASS/FAIL**，只作次级排序键（门禁只测「对不对」）。
    quality_cmd: str = ""
    quality_timeout: int = 180


@dataclass
class ChatResult:
    content: str = ""
    reasoning: str = ""
    finish_reason: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    elapsed: float = 0.0
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error

    @property
    def truncated(self) -> bool:
        """被 max_tokens 截断：这一路候选很可能不完整。"""
        return self.finish_reason == "length"


@dataclass
class TestResult:
    passed: bool = False
    exit_code: int = -1
    output: str = ""
    duration: float = 0.0
    passed_count: int = 0
    failed_count: int = 0
    error_count: int = 0
    skipped: bool = False  # 没有 test_cmd，没真正跑过测试


@dataclass
class Candidate:
    idx: int
    seed: int
    round: int = 0
    fix: bool = False  # True = 修复轮产物（标签用 f，和采样轮的 c 区分）
    content: str = ""
    reasoning: str = ""
    code: str = ""
    test: Optional[TestResult] = None
    score: float = -1.0
    dir: str = ""
    parent: int = -1
    parent_label: str = ""
    tokens: int = 0
    prompt_tokens: int = 0
    reasoning_tokens: int = 0
    finish_reason: str = ""
    elapsed: float = 0.0
    reused: bool = False  # True = 断点续跑时直接从 raw/ 记录复用，没有重新生成
    scored: bool = False  # True = 已经跑过门禁（早停模式下会在生成途中就地评分）
    truncated: bool = False
    chat_error: str = ""
    files: Dict[str, str] = field(default_factory=dict)
    diff: str = ""
    quality: Optional[float] = None   # 质量分（None = 没跑或没解析出来）
    quality_raw: str = ""             # 质量命令的原始输出（截断，便于排查）
    output_tokens: int = 0            # 产出 token（completion 扣掉思考）
    reasoning_share: float = 0.0      # 思考占比 = reasoning / completion

    @property
    def label(self) -> str:
        return ("r%df%d" if self.fix else "r%dc%d") % (self.round, self.idx)


# --------------------------------------------------------------------------------------
# 预算 / 心跳 / 断点续跑
# --------------------------------------------------------------------------------------


class Budget:
    """token 与墙钟双护栏：超了就不再**发起**新请求，已经在跑的让它跑完。

    实测依据：Qwen4 那轮 Mario（effort=max 那一轮，runs/mario-driver2）共 10 次生成烧掉
    628,359 completion token，而真正采用的优胜候选只用 17k/27k —— 没有护栏时，采样是纯烧钱。
    （别和 QWEN4-DRIVER2.md 那轮的 480,895 混：那是 effort=high 那一轮，runs/mario-qwen4-driver2。）
    """

    def __init__(self, max_tokens: int = 0, time_limit: float = 0.0) -> None:
        self.max_tokens = int(max_tokens or 0)
        self.time_limit = float(time_limit or 0.0)
        self.tokens = 0
        self.started = time.time()
        self.tripped = ""

    def allow(self) -> bool:
        if not self.tripped:
            if self.max_tokens and self.tokens >= self.max_tokens:
                self.tripped = "token 预算用尽（%d ≥ %d）" % (self.tokens, self.max_tokens)
            elif self.time_limit and (time.time() - self.started) >= self.time_limit:
                self.tripped = "时间预算用尽（%.0fs ≥ %.0fs）" % (
                    time.time() - self.started, self.time_limit)
            if self.tripped:
                print("[budget] %s：不再发起新采样，已在跑的会跑完" % self.tripped,
                      file=sys.stderr, flush=True)
        return not self.tripped

    def add(self, tokens: int) -> None:
        self.tokens += max(0, int(tokens or 0))

    def snapshot(self) -> Dict[str, Any]:
        return {
            "max_tokens": self.max_tokens,
            "time_limit": self.time_limit,
            "tokens_used": self.tokens,
            "elapsed": round(time.time() - self.started, 1),
            "tripped": self.tripped,
        }


class Heartbeat:
    """生成期间的进度心跳。

    实测依据：Flash-Next 上一份采样要跑 20~40 分钟，driver 期间**一行输出都没有**，
    只能去翻引擎日志才知道还活着。现在固定间隔打印「已完成/总数/已用时间/ETA」，
    并在引擎提供 /api/logs 时把最后一行 live 进度带上（Basalt 专有，纯 GET 不占槽）。
    """

    def __init__(self, total: int, interval: float = 60.0, probe: Optional[Any] = None,
                 title: str = "") -> None:
        self.total = total
        self.interval = float(interval or 0)
        self.probe = probe
        self.title = title
        self.done = 0
        self.started = time.time()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def bump(self) -> None:
        self.done += 1

    def _line(self) -> str:
        elapsed = time.time() - self.started
        eta = ""
        if self.done:
            per = elapsed / self.done
            eta = " | ETA ~%.0f 分钟" % (per * max(0, self.total - self.done) / 60.0)
        extra = ""
        if self.probe:
            try:
                msg = (self.probe() or "").strip()
                if msg:
                    extra = " | 引擎: %s" % msg
            except Exception:
                extra = ""
        return "[心跳] %s已完成 %d/%d | 已用 %.0f 分钟%s%s" % (
            (self.title + " ") if self.title else "", self.done, self.total,
            elapsed / 60.0, eta, extra)

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            print(self._line(), flush=True)

    def __enter__(self) -> "Heartbeat":
        if self.interval > 0:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _fingerprint(task: Task, instruction: str, params: Dict[str, Any], seed: int,
                 extra: Optional[Dict[str, Any]] = None) -> str:
    """生成参数指纹：题面/指令/参数/seed 任一变化，旧记录就作废，避免续跑时串口径。"""
    blob = json.dumps({
        "prompt": task.prompt,
        "instruction": instruction,
        "system": task.system,
        "target": task.target,
        "mode": task.mode,
        "seed": seed,
        "params": {k: v for k, v in sorted(params.items()) if k != "seed"},
        "extra": extra or {},
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def _record_file(run_dir: Path, label: str) -> Path:
    return run_dir / "raw" / (label + ".json")


def save_record(run_dir: Path, cand: Candidate, fingerprint: str,
                params: Optional[Dict[str, Any]] = None) -> None:
    """**每路一回来就落盘**——实测教训：等 4 路全回来才落盘，被杀就全丢。"""
    path = _record_file(run_dir, cand.label)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "label": cand.label,
        "idx": cand.idx,
        "seed": cand.seed,
        "round": cand.round,
        "fix": cand.fix,
        "parent": cand.parent,
        "parent_label": cand.parent_label,
        "fingerprint": fingerprint,
        # 当时的请求参数：续跑时用来精确比对「哪些参数变了」，
        # 好在提示里说清楚是复用还是重跑，而不是笼统地说「指纹变了会重跑」。
        "params": params or {},
        "content": cand.content,
        "reasoning": cand.reasoning,
        "finish_reason": cand.finish_reason,
        "prompt_tokens": cand.prompt_tokens,
        "completion_tokens": cand.tokens,
        "reasoning_tokens": cand.reasoning_tokens,
        "elapsed": round(cand.elapsed, 2),
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(str(tmp), str(path))


def load_record(run_dir: Path, label: str, fingerprint: str) -> Optional[Dict[str, Any]]:
    path = _record_file(run_dir, label)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if data.get("fingerprint") != fingerprint:
        return None
    return data


def candidate_from_record(data: Dict[str, Any], idx: int, seed: int, round_no: int,
                          fix: bool = False, parent: int = -1,
                          parent_label: str = "") -> Candidate:
    cand = Candidate(idx=idx, seed=seed, round=round_no, fix=fix,
                     parent=parent, parent_label=parent_label)
    cand.content = data.get("content") or ""
    cand.reasoning = data.get("reasoning") or ""
    cand.tokens = int(data.get("completion_tokens") or 0)
    cand.prompt_tokens = int(data.get("prompt_tokens") or 0)
    cand.reasoning_tokens = int(data.get("reasoning_tokens") or 0)
    cand.finish_reason = data.get("finish_reason") or ""
    cand.elapsed = float(data.get("elapsed") or 0.0)
    cand.truncated = cand.finish_reason == "length"
    cand.reused = True
    set_token_split(cand)
    return cand


def fill_from_result(cand: Candidate, res: "ChatResult") -> None:
    cand.content = res.content
    cand.reasoning = res.reasoning
    cand.tokens = res.completion_tokens
    cand.prompt_tokens = res.prompt_tokens
    cand.reasoning_tokens = res.reasoning_tokens
    cand.finish_reason = res.finish_reason
    cand.elapsed = res.elapsed
    cand.truncated = res.truncated
    set_token_split(cand)


# --------------------------------------------------------------------------------------
# Basalt 客户端
# --------------------------------------------------------------------------------------


class BasaltClient:
    """极简 OpenAI 兼容客户端（stdlib urllib，无第三方依赖）。"""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8080",
        model: Optional[str] = None,
        timeout: int = 3600,
        api_key: Optional[str] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.api_key = api_key
        self.max_retries = 3
        self.retry_backoff = 2.0

    # -- HTTP ---------------------------------------------------------------------------
    def _post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = self.base_url + path
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
        return json.loads(body)

    def _get(self, path: str) -> Dict[str, Any]:
        url = self.base_url + path
        req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def list_models(self) -> List[str]:
        try:
            data = self._get("/v1/models")
        except Exception:
            return []
        items = data.get("data") or []
        return [m.get("id", "") for m in items if isinstance(m, dict)]

    def engine_progress(self) -> str:
        """Basalt 的 /api/logs 最后一行 live 进度（形如 "live | s1 tg=13812/128000 53.0t/s"）。

        纯 GET，不占推理槽；别的服务端没有这个端点就返回空串，心跳会自动省掉这一段。
        """
        try:
            data = self._get("/api/logs")
        except Exception:
            return ""
        lines = data.get("lines") or []
        for item in reversed(lines[-40:]):
            msg = item.get("msg") if isinstance(item, dict) else str(item)
            if msg and ("tg=" in msg or "live" in msg):
                return str(msg).strip()
        return ""

    # -- Chat ---------------------------------------------------------------------------
    def chat(self, messages: Sequence[Dict[str, str]], **params: Any) -> ChatResult:
        payload: Dict[str, Any] = {"messages": list(messages)}
        if self.model:
            payload["model"] = self.model
        for key, value in params.items():
            if value is not None:
                payload[key] = value
        started = time.time()
        # 有些服务端（LM Studio / llama.cpp server）不认识 reasoning_effort，
        # 遇到 400/422 就把非必需字段逐个摘掉重试。
        droppable = ["reasoning_effort", "seed"]
        attempts = 0
        while True:
            try:
                data = self._post("/v1/chat/completions", payload)
                break
            except urllib.error.HTTPError as exc:  # 服务端 4xx/5xx 时把 body 带回来
                body = exc.read().decode("utf-8", errors="replace")[:2000]
                err = "HTTP %s: %s" % (exc.code, body)
                if exc.code in (429, 500, 502, 503, 504) and attempts < self.max_retries:
                    attempts += 1
                    delay = min(60.0, self.retry_backoff * (2 ** (attempts - 1)))
                    print("[retry] HTTP %s，%.1fs 后重试（%d/%d）"
                          % (exc.code, delay, attempts, self.max_retries), file=sys.stderr)
                    time.sleep(delay)
                    continue
                if exc.code not in (400, 422):
                    return ChatResult(error=err, elapsed=time.time() - started)
                drop = next((k for k in droppable if k in payload), None)
                if drop is None:
                    return ChatResult(error=err, elapsed=time.time() - started)
                payload.pop(drop)
                droppable.remove(drop)
                continue
            except Exception as exc:  # 连不上 / 超时
                transient = isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError, OSError))
                if transient and attempts < self.max_retries:
                    attempts += 1
                    delay = min(60.0, self.retry_backoff * (2 ** (attempts - 1)))
                    print("[retry] %s，%.1fs 后重试（%d/%d）"
                          % (type(exc).__name__, delay, attempts, self.max_retries), file=sys.stderr)
                    time.sleep(delay)
                    continue
                return ChatResult(error="%s: %s" % (type(exc).__name__, exc), elapsed=time.time() - started)
        res = self._parse(data, time.time() - started)
        if res.truncated:
            print("[warn] 回复被 max_tokens 截断（finish_reason=length），该候选可能不完整", file=sys.stderr)
        return res

    @staticmethod
    def _parse(data: Dict[str, Any], elapsed: float) -> ChatResult:
        choices = data.get("choices") or []
        if not choices:
            return ChatResult(error="no choices: " + json.dumps(data)[:500], elapsed=elapsed)
        msg = choices[0].get("message") or {}
        usage = data.get("usage") or {}
        details = usage.get("completion_tokens_details") or {}
        return ChatResult(
            content=msg.get("content") or "",
            reasoning=msg.get("reasoning_content") or "",
            finish_reason=choices[0].get("finish_reason") or "",
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            # OpenAI 语义下 completion_tokens 已含 reasoning_tokens，不能再加一遍
            completion_tokens=int(usage.get("completion_tokens") or 0),
            reasoning_tokens=int(details.get("reasoning_tokens") or 0),
            elapsed=elapsed,
        )

    def chat_batch(
        self,
        items: Sequence[Tuple[Sequence[Dict[str, str]], Dict[str, Any]]],
    ) -> List[ChatResult]:
        """并发发一批请求，每路可以带自己的 seed。"""
        if not items:
            return []
        workers = min(len(items), 32)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self.chat, msgs, **params) for msgs, params in items]
            return [f.result() for f in futures]


# --------------------------------------------------------------------------------------
# 代码抽取
# --------------------------------------------------------------------------------------

FENCE_RE = re.compile(r"```[ \t]*([^\n`]*)\n(.*?)```", re.S)


def extract_code(text: str, target: str) -> str:
    """从回复里取出目标文件的完整代码。

    优先用「代码块的语言标记里带目标文件名」的块；否则取最后一个非空块；
    都没有就把整段文本当代码（模型有时直接贴裸代码）。
    """
    if not text:
        return ""
    blocks = FENCE_RE.findall(text)
    if blocks:
        named = [body for info, body in blocks if target.lower() in (info or "").lower()]
        if named:
            return named[-1].strip("\n")
        non_empty = [body.strip("\n") for _, body in blocks if body.strip()]
        if non_empty:
            return non_empty[-1]
    stripped = text.strip()
    if stripped and "```" not in stripped:
        return stripped
    # 围栏没闭合（多见于被 max_tokens 截断）：取最后一个 ``` 之后的内容兜底
    if "```" in text:
        tail = text.rsplit("```", 1)[1]
        first, _, rest = tail.partition("\n")
        head = first.strip()
        if not head or re.fullmatch(r"[\w./\\-]+(\s+[\w./\\-]+)*", head):
            tail = rest
        return tail.strip("\n")
    return ""


def _match_allowed_path(text: str, allowed_map: Dict[str, str]) -> Optional[str]:
    """在一小段文字里找白名单路径；出现多个不同路径时返回 None（避免猜错）。"""
    norm = text.replace("\\", "/")
    hits = [orig for key, orig in allowed_map.items() if key and key in norm]
    if len(hits) == 1:
        return hits[0]
    return None


def extract_files(text: str, allowed: Sequence[str]) -> Dict[str, str]:
    """repo 模式：抽出模型改动的文件。

    优先用代码块语言标记里的相对路径；标记里没有路径时，看围栏前面几行提到的路径
    （模型常写成「#### 文件：src/x.py」再跟一个 ```python 块，这种写法原来会整条丢掉）。
    只接受白名单里的路径，避免模型凭空造文件。
    """
    out: Dict[str, str] = {}
    if not text:
        return out
    allowed_map = {q.replace("\\", "/"): q for q in allowed}
    for m in FENCE_RE.finditer(text):
        info = (m.group(1) or "").strip()
        body = m.group(2) or ""
        path = None
        if info:
            for tok in info.replace("=", " ").split():
                norm = tok.strip(chr(96)).replace("\\", "/")
                if norm in allowed_map:
                    path = allowed_map[norm]
                    break
        if path is None and info:
            pm = PATH_RE.search(info)
            if pm:
                path = allowed_map.get(pm.group(0).replace("\\", "/"))
        if path is None and info:
            hits = [q for k, q in allowed_map.items() if k.endswith(info.replace("\\", "/"))]
            if len(hits) == 1:
                path = hits[0]
        if path is None:
            before = text[max(0, m.start() - 300):m.start()]
            path = _match_allowed_path("\n".join(before.splitlines()[-4:]), allowed_map)
        if path is not None:
            body = body.strip("\n")
            if body:
                out[path] = body
    return out


def extract_final_answer(text: str) -> str:
    """reason 模式：取最后一段非空内容作为「答案」，用于多数投票。"""
    if not text:
        return ""
    body = text
    if "</think>" in body:
        body = body.rsplit("</think>", 1)[1]
    body = re.sub(r"<think>.*?</think>", " ", body, flags=re.S)
    body = re.sub(r"```.*?```", " ", body, flags=re.S)
    body = body.strip()
    if not body:
        body = text.strip()
    return body[-4000:]


def normalize_answer(text: str) -> str:
    """投票用的归一化：去空白、去句末标点、统一大小写。"""
    t = re.sub(r"\s+", " ", text).strip().rstrip(".").strip()
    return t.lower()


BOXED_RE = re.compile(r"\\boxed\{([^{}]{1,200})\}")
LATEX_FRAC_RE = re.compile(r"\\d?t?frac\{([^{}]{1,40})\}\{([^{}]{1,40})\}")
PLAIN_FRAC_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)")
NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


def answer_key(text: str) -> str:
    """投票键：优先 \\boxed{}，其次结论处的分数（LaTeX 或 a/b），再次数值，最后退回文本尾部。

    整段文本做键会让「措辞不同但答案相同」的两条永远合并不了；
    只抓最后一个数字又会把 \\dfrac{1}{8} 抽成分母 8，所以分数要优先。
    """
    if not text:
        return ""
    boxed = BOXED_RE.findall(text)
    if boxed:
        return normalize_answer(boxed[-1])
    # 结论通常在结尾：先在尾部窗口里找，找不到再扫全文
    for window in (text[-300:], text):
        latex = LATEX_FRAC_RE.findall(window)
        if latex:
            a, b = latex[-1]
            return normalize_answer("%s/%s" % (a.strip(), b.strip()))
        plain = PLAIN_FRAC_RE.findall(window)
        if plain:
            a, b = plain[-1]
            return normalize_answer("%s/%s" % (a, b))
        nums = NUMBER_RE.findall(window.replace(",", ""))
        if nums:
            return normalize_answer(nums[-1])
    return normalize_answer(text)[-200:]


def key_value(key: str) -> Optional[float]:
    """把投票键解析成数值（1/8 与 0.125 应当算同一个答案）；解析不了返回 None。"""
    try:
        if "/" in key:
            a, b = key.split("/", 1)
            return float(a) / float(b)
        return float(key)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


# --------------------------------------------------------------------------------------
# 测试执行
# --------------------------------------------------------------------------------------

PYTEST_PASS = re.compile(r"(\d+) passed")
PYTEST_FAIL = re.compile(r"(\d+) failed")
PYTEST_ERR = re.compile(r"(\d+) error")
UNIFIED_PASS = re.compile(r"PASSED", re.I)
PYTEST_SHORT = re.compile(r"^FAILED\s+(\S+)\s*(?:-\s*(.*))?$", re.M)
PYTEST_SECTION = re.compile(r"^_{3,}\s*(.+?)\s*_{3,}$", re.M)
UNIT_FAIL = re.compile(r"^(FAIL|ERROR):\s*(.+)$", re.M)
PATH_RE = re.compile(r"[\w./\\-]+\.[A-Za-z0-9_]+")


def _tail_of_block(text: str, limit: int = 6) -> str:
    lines = [ln.rstrip() for ln in text.strip().splitlines() if ln.strip()]
    return "\n".join(lines[-limit:])


def summarize_failures(output: str, max_chars: int = 2500) -> str:
    """把一整段测试输出压成「哪些用例挂了 + 为什么」——喂给修复轮的最小失败集。

    pytest：抓 FAILED 行和 ____ 段落；unittest：抓 FAIL:/ERROR: 块；
    都识别不了就退回输出尾部。
    """
    if not output:
        return "(没有输出)"
    parts: List[str] = []
    shorts = PYTEST_SHORT.findall(output)
    if shorts:
        parts.append("失败的用例：")
        for name, reason in shorts[:20]:
            parts.append("- %s%s" % (name, (" - " + reason.strip()) if reason else ""))
        sections = PYTEST_SECTION.split(output)
        for i in range(1, len(sections) - 1, 2):
            title = sections[i]
            body = sections[i + 1] if i + 1 < len(sections) else ""
            if not title.upper().startswith("PASSED"):
                for marker in ("short test summary info", "short summary info"):
                    if marker in body:
                        body = body.split(marker)[0]
                parts.append("")
                parts.append("[%s]" % title)
                parts.append(_tail_of_block(body, 10))
    else:
        blocks = UNIT_FAIL.findall(output)
        if blocks:
            parts.append("失败的用例：")
            for kind, name in blocks[:20]:
                parts.append("- %s: %s" % (kind, name.strip()))
            parts.append("")
            parts.append("[错误输出尾部]")
            parts.append(_tail_of_block(output, 12))
    if not parts:
        parts.append(_tail_of_block(output, 25))
    text = "\n".join(parts)
    # 实测教训：门禁把真正的原因（"---- MISSING REQUIREMENTS ----" 那几行）放在输出**末尾**，
    # 结构化摘要只抓 FAILED 行就会把它整个丢掉，修复轮于是瞎修。尾部永远兜底带一份。
    tail = _tail_of_block(output, 12)
    if tail and tail not in text:
        text += "\n\n[原始输出尾部]\n" + tail
    if len(text) > max_chars:
        text = text[: max_chars // 2] + "\n...[截断]...\n" + text[-max_chars // 2 :]
    return text


GATE_ITEM_FAIL = re.compile(r"^\s*\[ \]\s*(.+?)\s*$", re.M)
GATE_ITEM_PASS = re.compile(r"^\s*\[x\]\s*(.+?)\s*$", re.M)
PYTEST_ITEM_FAIL = re.compile(r"^FAILED\s+(\S+)(?:\s+-\s*(.*))?$", re.M)
UNIT_ITEM_FAIL = re.compile(r"^(FAIL|ERROR):\s*(.+)$", re.M)
# 这些行是判据自己的结构噪音，不必回灌给模型
BRIEF_NOISE = re.compile(
    r"^(?:----\s*MISSING\s+REQUIREMENTS\s*----|CHECKS\s+FAILED|ALL\s+CHECKS\s+PASSED"
    r"|\d+\s+(?:passed|failed|error)s?\b.*|[.\s]*)$", re.I)
# 只有「像错误原因」的行才值得回灌（异常 / 断言 / 回溯 / 文件行号）。
# 中英文都要认：本机判据的失败原因常是中文（"缺少 12 个月份"）。
BRIEF_DETAIL = re.compile(
    r"(?:Error|Exception|assert|Traceback|expected|actual|"
    r"File \"|line \d+|\bE\s+\b"
    r"|错误|失败|缺少|没有|不符|不一致|未通过|不合法|超时|异常|断言|应为|实际)",
    re.I)


def failure_brief(output: str, max_chars: int = 1200) -> str:
    """喂给修复轮的失败摘要：**只说「哪几条没过」**，不倒整段判据日志。

    实测教训（Mario 轮）：把整段门禁 stdout 倒给模型，修复轮的思考会整段
    跑去逆向判据正则（"怎么让 findstr 判过"），产出反而更差。所以这里只保留
    失败项的名字，并且优先用判据自己的 `[ ]` 约定（项目判据脚本都按这个输出）。

    **但真正的失败原因常常在输出末尾**（门禁把 `---- MISSING REQUIREMENTS ----`
    放在最后）—— 所以尾部那些**没有出现在失败项里**的实质行（异常、回溯、
    断言信息）仍然要留下，只丢掉判据的结构噪音和已经列过的失败项。
    """
    if not output:
        return "(没有输出)"
    items: List[str] = []
    for m in GATE_ITEM_FAIL.findall(output):
        items.append(m.strip())
    if not items:
        for name, reason in PYTEST_ITEM_FAIL.findall(output):
            items.append(("%s - %s" % (name, (reason or "").strip())).strip(" -"))
    if not items:
        for kind, name in UNIT_ITEM_FAIL.findall(output):
            items.append("%s: %s" % (kind, name.strip()))
    if items:
        uniq: List[str] = []
        for it in items:
            it = it[:160]
            if it and it not in uniq:
                uniq.append(it)
        text = ("未通过的检查项（按需求本身修，不要为了通过检查写特例）：\n"
                + "\n".join("- " + it for it in uniq[:15]))
        # 尾部还可能有没被列进失败项的实质原因（异常 / 断言 / 回溯）—— 要留，
        # 但只留「像错误原因」的行，否则大段日志噪音又会灌进修复轮。
        seen = {it.split(":")[0].strip() for it in uniq}
        extra: List[str] = []
        for ln in [l.rstrip() for l in output.replace("\r", "\n").split("\n") if l.strip()]:
            if GATE_ITEM_FAIL.match(ln) or GATE_ITEM_PASS.match(ln):
                continue
            if BRIEF_NOISE.match(ln.strip()):
                continue
            if not BRIEF_DETAIL.search(ln):
                continue
            if any(s and s in ln for s in seen):
                continue
            extra.append(ln.strip()[:300])
        if extra:
            text += "\n[失败详情]\n" + "\n".join(extra[:8])
    else:
        text = _tail_of_block(output, 15)
    if len(text) > max_chars:
        text = text[: max_chars // 2] + "\n...[截断]...\n" + text[-max_chars // 2 :]
    return text


def _safe_join(root: Path, rel: str) -> Path:
    """把任务/模型给的相对路径安全地落到 root 下，越界直接报错。"""
    root = Path(root).resolve()
    cand = (root / str(rel).replace("\\", "/")).resolve()
    try:
        cand.relative_to(root)
    except ValueError:
        raise ValueError("路径越界：%s 不在 %s 内" % (rel, root))
    return cand


def _expand_python(cmd: str) -> str:
    """把 {python} 展开成当前解释器；已经被引号包住时不再加引号。"""
    py = sys.executable
    token = "{python}"
    out = []
    i = 0
    while True:
        j = cmd.find(token, i)
        if j < 0:
            out.append(cmd[i:])
            break
        out.append(cmd[i:j])
        before = cmd[j - 1] if j > 0 else ""
        after = cmd[j + len(token)] if j + len(token) < len(cmd) else ""
        out.append(py if (before in ('"', "'") or after in ('"', "'")) else '"%s"' % py)
        i = j + len(token)
    return "".join(out)


def _fence_for(text: str) -> str:
    """给文件内容挑一个不会被内部反引号提前闭合的围栏。"""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def run_tests(task: Task, files: Dict[str, str], workdir: Path) -> TestResult:
    """把候选文件落盘后跑 test_cmd。"""
    workdir.mkdir(parents=True, exist_ok=True)
    for name, body in files.items():
        try:
            path = _safe_join(workdir, name)
        except ValueError as exc:
            return TestResult(passed=False, exit_code=-3, output=str(exc))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    if not task.test_cmd:
        return TestResult(
            passed=True, exit_code=0, output="(no test command)", duration=0.0, skipped=True
        )
    cmd = _expand_python(task.test_cmd)
    started = time.time()
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(workdir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=task.timeout,
        )
        output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        code = proc.returncode
    except subprocess.TimeoutExpired:
        return TestResult(
            passed=False,
            exit_code=-9,
            output="TIMEOUT after %ss" % task.timeout,
            duration=time.time() - started,
        )
    except Exception as exc:
        return TestResult(
            passed=False,
            exit_code=-1,
            output="%s: %s" % (type(exc).__name__, exc),
            duration=time.time() - started,
        )
    duration = time.time() - started
    # 任务自己声明了门禁标记时，以标记为准（fail 优先），不再去猜 pytest 计数。
    if task.fail_regex or task.pass_regex:
        if task.fail_regex and re.search(task.fail_regex, output, re.M):
            return TestResult(passed=False, exit_code=code, output=output, duration=duration,
                              passed_count=0, failed_count=1)
        ok = bool(task.pass_regex) and bool(re.search(task.pass_regex, output, re.M)) and code == 0
        return TestResult(passed=ok, exit_code=code, output=output, duration=duration,
                          passed_count=1 if ok else 0, failed_count=0 if ok else 1)
    passed = PYTEST_PASS.findall(output)
    failed = PYTEST_FAIL.findall(output)
    errored = PYTEST_ERR.findall(output)
    if passed or failed or errored:
        # 计数要按数值比较：判据输出里常出现 "3 passed, 0 failed" / "0 errors"，
        # 用列表非空来判断会把「零失败」也当成失败（真判分翻车过一次）。
        n_pass = int(passed[-1]) if passed else 0
        n_fail = int(failed[-1]) if failed else 0
        n_err = int(errored[-1]) if errored else 0
        return TestResult(
            passed=code == 0 and n_fail == 0 and n_err == 0,
            exit_code=code,
            output=output,
            duration=duration,
            passed_count=n_pass,
            failed_count=n_fail,
            error_count=n_err,
        )
    # 非 pytest 风格：退化成「exit 0 = 过」，并数一下 unittest 的 OK 行
    ok_lines = len(UNIFIED_PASS.findall(output))
    return TestResult(
        passed=code == 0,
        exit_code=code,
        output=output,
        duration=duration,
        passed_count=ok_lines if code == 0 else 0,
        failed_count=0 if code == 0 else 1,
    )


def score_of(test: Optional[TestResult]) -> float:
    """排序用分数：通过的用例数（没有用例信息时用 0/1 区分）。"""
    if test is None:
        return -1.0
    if test.passed:
        return 1000.0 + test.passed_count
    return float(test.passed_count) - 0.001 * float(test.failed_count + test.error_count)


def set_token_split(cand: Candidate) -> None:
    """把 completion token 拆成「思考」和「产出」两份。

    实测（销售年报轮）：同一预算下，思考占比 67% 的那份产出 token 多 72%
    —— 少想多做，页面更厚、图表更多。所以这个比值本身就是产出效率的观测量，
    必须记下来（report.json / 排行榜都会展示）。
    """
    total = int(cand.tokens or 0)
    think = int(cand.reasoning_tokens or 0)
    if total <= 0:
        cand.output_tokens = 0
        cand.reasoning_share = 0.0
        return
    think = max(0, min(think, total))
    cand.output_tokens = total - think
    cand.reasoning_share = round(think / float(total), 4)


QUALITY_WORD = re.compile(r"quality", re.I)
NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def parse_quality(output: str) -> Optional[float]:
    """从质量命令的输出里解析一个分数。

    优先认带 QUALITY 字样的行（取该行最后一个数字）；没有就退化到
    「最后一行里的最后一个数字」—— **只扫最后一行，不扫全文**：
    门禁输出里到处是数字（"13 行表格"、"3 个 canvas"），扫全文会把它们
    误当成质量分。
    """
    if not output:
        return None
    lines = [ln.strip() for ln in output.replace("\r", "\n").split("\n") if ln.strip()]
    for ln in reversed(lines):
        if QUALITY_WORD.search(ln):
            nums = NUM_RE.findall(ln)
            if nums:
                try:
                    return float(nums[-1])
                except ValueError:
                    pass
    if lines:
        nums = NUM_RE.findall(lines[-1])
        if nums:
            try:
                return float(nums[-1])
            except ValueError:
                return None
    return None


def run_quality(cmd: str, workdir: Path, timeout: int = 180) -> Tuple[Optional[float], str]:
    """在候选目录里跑质量命令，返回（分数, 原始输出尾部）。

    质量分**不参与 PASS/FAIL**：命令失败 / 超时 / 解析不出来，都只是「没有质量分」。
    """
    if not cmd:
        return None, ""
    full = _expand_python(cmd)
    try:
        proc = subprocess.run(
            full,
            shell=True,
            cwd=str(workdir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        code = proc.returncode
    except subprocess.TimeoutExpired:
        return None, "TIMEOUT after %ss" % timeout
    except Exception as exc:
        return None, "%s: %s" % (type(exc).__name__, exc)
    val = parse_quality(out)
    tail = out[-800:]
    if code != 0:
        tail = "[exit %d]\n" % code + tail
    return val, tail


def apply_quality(cand: Candidate, task: Task, workdir: Path) -> None:
    """跑质量外挂命令，把分数记到候选上（**不影响 PASS/FAIL**）。

    命令在**候选目录**里执行，所以它能直接看到这一份候选的产物。
    支持占位符：``{dir}`` = 候选目录、``{target}`` = 目标文件名、``{python}`` = 当前解释器。
    """
    if not task.quality_cmd:
        return
    cmd = task.quality_cmd.replace("{dir}", str(workdir)).replace("{target}", task.target)
    val, raw = run_quality(cmd, workdir, task.quality_timeout)
    cand.quality = val
    cand.quality_raw = raw


class Ranker:
    """排序器：门禁分 → 质量分 → （可选）产出量。

    默认带上产出量。实测（年报 10 份 + Mario 8 个模型）：产出量与产物大小
    相关性几乎 1.0，思考量却只有 +0.11~+0.18 —— 产出多 = 东西更全。
    但产出量只做**破平手**，绝不当主键：门禁不过的候选不会因为产出多就上位。
    """

    def __init__(self, use_output: bool = True) -> None:
        self.use_output = use_output

    def __call__(self, cand: Candidate) -> Tuple[float, ...]:
        q = cand.quality if cand.quality is not None else float("-inf")
        if self.use_output:
            return (cand.score, q, float(cand.output_tokens))
        return (cand.score, q)


def rank_key(cand: Candidate) -> Tuple[float, float]:
    """统一排序键：(门禁分, 质量分)。保留给只认两元的调用点。

    门禁分优先（对不对），质量分次之（好不好）。没有质量分的候选排在
    有质量分的后面 —— 这样「门禁全过、但质量分能挑出更好的那份」才成立。
    """
    q = cand.quality if cand.quality is not None else float("-inf")
    return (cand.score, q)


def rank_key_with_output(cand: Candidate) -> Tuple[float, float, float]:
    """在 rank_key 之后追加「产出量」（产出 token）作为第三排序键。

    实测依据（年报 10 份 + Mario 8 个模型）：**产出量与产物大小的相关性
    几乎是 1.0**（年报 +0.989、Mario +1.000），而**思考量与产物大小的相关性
    只有 +0.11 ~ +0.18**。产出量与「效果」的相关性（+0.66 ~ +0.74）也明显
    高于思考量（+0.02 ~ +0.37）。

    所以在门禁分相同、质量分也没有（或相同）时，**产出多的那份更值得选**。
    注意这是**同分时的破平手**，不是主键 —— 门禁不过的候选不会因为产出多就上位。
    """
    q = cand.quality if cand.quality is not None else float("-inf")
    return (cand.score, q, float(cand.output_tokens))


# --------------------------------------------------------------------------------------
# 仓库上下文
# --------------------------------------------------------------------------------------

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "dist", "build", "out", "target",
    "__pycache__", ".venv", "venv", "env", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".idea", ".vscode", "vendor", "third_party", ".next",
    ".cache", "coverage", ".tox", "site-packages",
}

# 复制仓库副本时只跳版本库与缓存目录 —— build/out/vendor 之类如果被测试命令依赖，
# 跳掉会在副本里假失败（测试结果以副本为准）。可用 --repo-copy-skip 追加。
COPY_SKIP_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".idea", ".vscode",
}

SOURCE_EXTS = {
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs",
    ".java", ".kt", ".kts", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb",
    ".php", ".pl", ".lua", ".sh", ".bash", ".zsh", ".ps1", ".sql", ".vue", ".svelte",
    ".md", ".rst", ".txt", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".proto", ".gradle", ".cmake", ".mk", ".html", ".css", ".scss",
}


def _is_binary(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            chunk = fh.read(4096)
    except OSError:
        return True
    return b"\x00" in chunk


def collect_repo_context(
    repo: str,
    prompt: str,
    test_cmd: str,
    max_files: int = 40,
    max_file_bytes: int = 60000,
    max_total_chars: int = 120000,
):
    """挑出与问题相关的文件：题面提到的 > 测试命令提到的 > 按新近度。"""
    root = Path(repo).resolve()
    scored = []
    prompt_l = prompt.lower()
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = [x for x in dirnames if x not in SKIP_DIRS and not x.startswith(".")]
        for fn in filenames:
            fp = Path(dirpath) / fn
            rel = fp.relative_to(root).as_posix()
            if fp.suffix.lower() not in SOURCE_EXTS and fn not in ("Makefile", "Dockerfile"):
                continue
            try:
                st = fp.stat()
            except OSError:
                continue
            if st.st_size > max_file_bytes or _is_binary(fp):
                continue
            score = 0.0
            base = fn.lower()
            if base in prompt_l or rel.lower() in prompt_l:
                score += 100
            if rel in test_cmd or fn in test_cmd:
                score += 60
            if "test" in base or "spec" in base:
                score += 25
            score += (st.st_mtime % 100000) / 100000.0
            score -= len(rel.split("/")) * 0.1
            scored.append((score, rel, fp))
    scored.sort(key=lambda x: (-x[0], x[1]))
    files = {}
    order = []
    total = 0
    for _, rel, fp in scored:
        if len(files) >= max_files:
            break
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if total + len(text) > max_total_chars:
            continue
        files[rel] = text
        order.append(rel)
        total += len(text)
    return files, order


def render_repo_context(task: Task) -> str:
    out = ["### 仓库相关文件（路径 + 内容）", ""]
    for rel, text in task.repo_context.items():
        fence = _fence_for(text)
        out.append("#### 文件：" + rel)
        out.append(fence)
        out.append(text.rstrip("\n"))
        out.append(fence)
        out.append("")
    return "\n".join(out)


def _make_writable(root: Path) -> None:
    """副本里的只读文件会让模型改动写不进去（CI 检出的仓库常见）。跳过符号链接。"""
    for dirpath, _dirnames, filenames in os.walk(str(root)):
        for fn in filenames:
            fp = os.path.join(dirpath, fn)
            try:
                if os.path.islink(fp):
                    continue
                os.chmod(fp, os.stat(fp).st_mode | 0o200)
            except OSError:
                pass


def materialize_repo(cand: Candidate, task: Task, run_dir: Path) -> Path:
    """把仓库复制一份，套用候选的改动 —— 绝不碰用户的原仓库。"""
    dst = run_dir / "candidates" / cand.label / "repo"
    if dst.exists():
        shutil.rmtree(str(dst), ignore_errors=True)
    dst.parent.mkdir(parents=True, exist_ok=True)
    skip = set(COPY_SKIP_DIRS) | set(task.repo_copy_skip)
    shutil.copytree(task.repo, str(dst), ignore=shutil.ignore_patterns(*skip))
    _make_writable(dst)
    for rel, body in cand.files.items():
        fp = _safe_join(dst, rel)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(body, encoding="utf-8")
    cand.dir = str(dst)
    return dst


def compute_diff(task: Task, cand: Candidate) -> str:
    chunks = []
    root = Path(task.repo)
    for rel, body in cand.files.items():
        fp = root / rel
        orig = fp.read_text(encoding="utf-8", errors="replace") if fp.exists() else ""
        if orig == body:
            continue
        chunks.append("".join(difflib.unified_diff(
            orig.splitlines(True), body.splitlines(True),
            fromfile="a/" + rel, tofile="b/" + rel)))
    return "".join(chunks)


# --------------------------------------------------------------------------------------
# 流程
# --------------------------------------------------------------------------------------


def build_messages(task: Task, prompt: str, instruction: str) -> List[Dict[str, str]]:
    system = task.system or "你是一个严谨的本地编程助手。思考过程放在 thinking 里，最终答案里给结论。"
    return [{"role": "system", "content": system}, {"role": "user", "content": prompt + "\n\n" + instruction}]


def materialize(cand: Candidate, task: Task, run_dir: Path) -> Path:
    """把候选的代码落成一个可测试的目录（复用 --out 时先清干净，防旧候选残留）。"""
    d = run_dir / "candidates" / cand.label
    if d.exists():
        shutil.rmtree(str(d), ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)
    cand.dir = str(d)
    return d


def score_candidate(cand: Candidate, task: Task, run_dir: Path) -> None:
    """把候选代码落盘 + 跑测试 + 打分（+ 可选的质量分）。"""
    if task.mode == "reason":
        cand.test = TestResult(passed=True, exit_code=0, output=extract_final_answer(cand.content))
        cand.score = 0.0
        return
    if task.mode == "repo":
        if not cand.files:
            cand.test = TestResult(passed=False, exit_code=-2, output="模型没有输出任何被改动的文件")
            cand.score = -1.0
            return
        d = materialize_repo(cand, task, run_dir)
        cand.test = run_tests(task, {}, d)
        cand.score = score_of(cand.test)
        cand.diff = compute_diff(task, cand)
        apply_quality(cand, task, d)
        return
    d = materialize(cand, task, run_dir)
    cand.test = run_tests(task, {**task.files, task.target: cand.code}, d)
    cand.score = score_of(cand.test)
    apply_quality(cand, task, d)


def _finish_candidate(cand: Candidate, task: Task, run_dir: Path) -> Candidate:
    """抽代码 → 落盘 → 跑测试 → 打分（生成结果与续跑记录共用这一条路径）。"""
    cand.scored = True
    if cand.chat_error:
        cand.test = TestResult(passed=False, exit_code=-1, output=cand.chat_error)
        cand.score = -1.0
        return cand
    if task.mode == "repo":
        cand.files = extract_files(cand.content, task.allowed_paths)
    else:
        cand.code = extract_code(cand.content, task.target)
    score_candidate(cand, task, run_dir)
    if cand.truncated and task.mode != "reason" and not cand.code and not cand.files:
        cand.test = TestResult(
            passed=False,
            exit_code=-4,
            output="回复被 max_tokens 截断且没有抽到代码（finish_reason=length）",
        )
        cand.score = -1.0
    return cand


def _run_generation(
    client: BasaltClient,
    jobs: List[Dict[str, Any]],
    run_dir: Path,
    budget: Budget,
    concurrency: int,
    heartbeat: float,
    probe: Optional[Any],
    title: str,
    should_start: Optional[Any] = None,
    on_result: Optional[Any] = None,
) -> Dict[int, Candidate]:
    """并发跑一批生成任务，**每路一回来立刻落盘**。

    实测教训：Flash-Next 上一轮要跑 1 小时以上，而 driver 等 4 路全回来才写任何文件，
    中途被杀（后台任务 90 分钟上限）就一行产物都不剩。

    should_start / on_result 是早停用的：on_result 在主线程里就地评分，
    should_start 返回 False 之后，**还没发出去的**请求就不再发（已经在飞的让它跑完）。
    """
    out: Dict[int, Candidate] = {}
    if not jobs:
        return out
    workers = max(1, min(int(concurrency or len(jobs)), len(jobs)))
    # on_result（就地评分）必须放在**工作线程里**做：放主线程会有滞后，
    # 滞后就意味着「已经达标了却还是多发了一路」（早停测试第一次跑就抓到了这个）。
    # 加锁保证同一时刻只有一个门禁在跑，避免多个浏览器门禁并发互相干扰。
    result_lock = threading.Lock()

    def _one(job: Dict[str, Any]):
        if not budget.allow():
            return job, None, None
        if should_start is not None and not should_start():
            return job, None, None
        p = dict(job["params"])
        p["seed"] = job["seed"]
        res = client.chat(job["messages"], **p)
        cand = job["make"]()
        fill_from_result(cand, res)
        if res.ok:
            # 记账与落盘都放在工作线程里立刻做：主线程消费 as_completed 会有滞后，
            # 滞后就意味着「预算已经超了却还是多发了一路」以及「被杀时丢最后一路的产物」。
            budget.add(res.completion_tokens)
            save_record(run_dir, cand, job["fingerprint"], job.get("params"))
        else:
            cand.chat_error = res.error
        if on_result is not None:
            with result_lock:
                on_result(cand)
        return job, res, cand

    hb = Heartbeat(len(jobs), heartbeat, probe, title=title)
    with hb:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_one, job) for job in jobs]
            for fut in as_completed(futures):
                job, res, cand = fut.result()
                if res is None or cand is None:
                    print("[跳过] %s 未生成（预算用尽或已早停）" % job.get("label", "一路采样"),
                          flush=True)
                    continue
                hb.bump()
                if res.ok:
                    tps = cand.tokens / cand.elapsed if cand.elapsed > 0 else 0.0
                    print("[完成] %s | %d token | %.1f 分钟 | %.1f t/s | finish=%s%s"
                          % (cand.label, cand.tokens, cand.elapsed / 60.0, tps,
                             cand.finish_reason or "?",
                             "（截断）" if cand.truncated else ""), flush=True)
                else:
                    print("[失败] %s | %s" % (cand.label, res.error[:200]), flush=True)
                out[job["key"]] = cand
    return out


def sample_round(
    client: BasaltClient,
    task: Task,
    run_dir: Path,
    round_no: int,
    n: int,
    seed_base: int,
    params: Dict[str, Any],
    concurrency: int = 0,
    budget: Optional[Budget] = None,
    heartbeat: float = 0.0,
    probe: Optional[Any] = None,
    resume: bool = False,
    early_stop: int = 0,
    early_stop_quality: Optional[float] = None,
) -> List[Candidate]:
    """并发采 n 份候选，跑测试，打分。

    early_stop > 0 时启用**就地评分 + 早停**：每路一回来就跑门禁，
    累计通过数达标后不再发起新请求（已在飞的跑完）。默认 0 = 关闭，保持「采满 n 份再判」的旧口径。
    """
    instruction = task.instruction or (
        REPO_INSTRUCTION if task.mode == "repo" else DEFAULT_INSTRUCTION.format(target=task.target)
    )
    if task.extra_instruction:
        instruction = instruction + "\n\n" + task.extra_instruction
    if task.mode == "repo":
        prompt = render_repo_context(task) + "\n\n### 问题\n" + task.prompt
    else:
        prompt = task.prompt
    messages = build_messages(task, prompt, instruction)
    budget = budget or Budget()

    reused: Dict[int, Candidate] = {}
    jobs: List[Dict[str, Any]] = []
    for i in range(n):
        seed = seed_base + i
        fp = _fingerprint(task, instruction, params, seed)
        rec = load_record(run_dir, "r%dc%d" % (round_no, i), fp) if resume else None
        if rec is not None:
            reused[i] = candidate_from_record(rec, i, seed, round_no)
            print("[续跑] r%dc%d 复用已落盘的生成结果（%d token，不重新请求）"
                  % (round_no, i, reused[i].tokens), flush=True)
            continue
        jobs.append({
            "key": i,
            "label": "r%dc%d" % (round_no, i),
            "seed": seed,
            "params": params,
            "messages": messages,
            "fingerprint": fp,
            "make": (lambda i=i, seed=seed: Candidate(idx=i, seed=seed, round=round_no)),
        })

    should_start = None
    on_result = None
    if early_stop and task.mode != "reason":
        state = {"passed": 0, "stopped": False, "gate_passed": 0}

        def _on_result(cand: Candidate) -> None:
            _finish_candidate(cand, task, run_dir)
            passed = bool(cand.test and cand.test.passed and not cand.test.skipped)
            qualified = (
                early_stop_quality is not None
                and cand.quality is not None
                and cand.quality >= early_stop_quality
            )
            if not (passed or qualified):
                return
            state["passed"] += 1
            why = []
            if passed:
                state["gate_passed"] += 1
                why.append("通过门禁")
            if qualified:
                why.append("质量分 %.3f ≥ %.3f" % (cand.quality, early_stop_quality))
            print("[早停] %s %s（累计 %d/%d）" % (cand.label, "，".join(why),
                                                state["passed"], early_stop), flush=True)
            if state["passed"] >= early_stop:
                state["stopped"] = True
                print("[早停] 已达标，不再发起新的采样（已在飞的会跑完）", flush=True)
                if state["gate_passed"] == 0:
                    # 早停是按质量分触发的，没有任何候选通过门禁 —— 这轮不会有「通过」的产物。
                    print("[早停] 注意：目前没有任何候选通过门禁（本轮早停由质量分触发），"
                          "退出码将是 1。", flush=True)

        def _should_start() -> bool:
            return not state["stopped"]

        should_start, on_result = _should_start, _on_result

    generated = _run_generation(client, jobs, run_dir, budget, concurrency, heartbeat, probe,
                                "第 %d 轮采样" % (round_no + 1),
                                should_start=should_start, on_result=on_result)

    cands: List[Candidate] = []
    for i in range(n):
        cand = reused.get(i) or generated.get(i)
        if cand is None:
            continue
        cands.append(cand if cand.scored else _finish_candidate(cand, task, run_dir))
    return cands


def repair_candidates(
    client: BasaltClient,
    task: Task,
    run_dir: Path,
    cands: List[Candidate],
    round_no: int,
    top_k: int,
    seed_base: int,
    params: Dict[str, Any],
    concurrency: int = 0,
    budget: Optional[Budget] = None,
    heartbeat: float = 0.0,
    probe: Optional[Any] = None,
    resume: bool = False,
    ranker: Optional[Any] = None,
) -> List[Candidate]:
    """拿失败候选去修：**开新请求**，只喂题目 + 当前代码 + 失败输出（不喂对话历史）。"""
    ranker = ranker or Ranker()
    # 网络/服务端失败（chat_error）的候选不喂回修复轮 —— 喂空代码只会浪费一轮
    losers = [
        c for c in cands
        if (c.test is None or not c.test.passed) and not c.chat_error
    ]
    losers.sort(key=ranker, reverse=True)
    losers = losers[:top_k]
    if not losers:
        return []
    instruction = (
        REPO_REPAIR_INSTRUCTION if task.mode == "repo" else REPAIR_INSTRUCTION.format(target=task.target)
    )
    budget = budget or Budget()
    reused: Dict[int, Candidate] = {}
    jobs: List[Dict[str, Any]] = []
    for j, parent in enumerate(losers):
        seed = seed_base + j
        fail_out = failure_brief((parent.test.output if parent.test else "") or "(no output)")
        fence = _fence_for(fail_out)
        if task.mode == "repo":
            body = "\n\n".join(
                "#### 文件：%s\n%s\n%s\n%s" % (rel, _fence_for(txt), txt.rstrip(), _fence_for(txt))
                for rel, txt in sorted(parent.files.items())
            )
            prompt = (
                render_repo_context(task)
                + "\n\n### 问题\n"
                + task.prompt
                + "\n\n---\n这是你上一轮改完后的文件：\n"
                + body
                + "\n\n---\n测试仍然失败，失败摘要：\n"
                + fence
                + "\n"
                + fail_out
                + "\n"
                + fence
                + "\n"
            )
        else:
            prompt = (
                task.prompt
                + "\n\n---\n下面是当前的解答（未通过测试）：\n```\n"
                + parent.code
                + "\n```\n\n---\n下面是测试失败摘要：\n```\n"
                + fail_out
                + "\n```\n"
            )
        fp = _fingerprint(task, instruction, params, seed, extra={
            "parent": parent.label,
            "code": hashlib.sha1((parent.code or "").encode("utf-8")).hexdigest()[:16],
            "fail": hashlib.sha1(fail_out.encode("utf-8")).hexdigest()[:16],
        })
        label = "r%df%d" % (round_no, parent.idx)
        rec = load_record(run_dir, label, fp) if resume else None
        if rec is not None:
            reused[parent.idx] = candidate_from_record(
                rec, parent.idx, seed, round_no, fix=True,
                parent=parent.idx, parent_label=parent.label)
            print("[续跑] %s 复用已落盘的修复结果（%d token）" % (label, reused[parent.idx].tokens),
                  flush=True)
            continue
        jobs.append({
            "key": parent.idx,
            "label": label,
            "seed": seed,
            "params": params,
            "messages": build_messages(task, prompt, instruction),
            "fingerprint": fp,
            "make": (lambda parent=parent, seed=seed: Candidate(
                idx=parent.idx, seed=seed, round=round_no, fix=True,
                parent=parent.idx, parent_label=parent.label)),
        })

    generated = _run_generation(client, jobs, run_dir, budget, concurrency, heartbeat, probe,
                                "修复轮")

    repaired: List[Candidate] = []
    for parent in losers:
        cand = reused.get(parent.idx) or generated.get(parent.idx)
        if cand is None:
            continue
        repaired.append(_finish_candidate(cand, task, run_dir))
    return repaired


def vote(cands: List[Candidate]) -> Tuple[str, Dict[str, int], Dict[str, str]]:
    """reason 模式的多数投票。返回（胜出键, 计数, 键→原始答案文本）。

    数值等价的键会并成一组：1/8 与 0.125 算同一个答案。
    """
    counts: Dict[str, int] = {}
    samples: Dict[str, str] = {}
    canon: Dict[float, str] = {}
    for c in cands:
        if c.test is None:
            continue
        raw = c.test.output or c.content
        key = answer_key(raw)
        if not key:
            continue
        val = key_value(key)
        if val is not None:
            key = canon.setdefault(val, key)
        counts[key] = counts.get(key, 0) + 1
        samples.setdefault(key, (raw or "").strip())
    if not counts:
        return "", {}, {}
    best = max(counts.items(), key=lambda kv: kv[1])
    return best[0], counts, samples


# --------------------------------------------------------------------------------------
# 报告
# --------------------------------------------------------------------------------------


def write_report(run_dir: Path, task: Task, all_cands: List[Candidate], args: argparse.Namespace,
                 stem: str = "report", ranker: Optional[Any] = None) -> None:
    ranker = ranker or Ranker()
    ranked = sorted(all_cands, key=ranker, reverse=True)
    payload = {
        "task": {
            "target": task.target,
            "mode": task.mode,
            "test_cmd": task.test_cmd,
            "prompt_chars": len(task.prompt),
        },
        "config": {
            "base_url": getattr(args, "base_url", ""),
            "model": getattr(args, "model", None),
            "n": getattr(args, "n", 0),
            "rounds": getattr(args, "rounds", 0),
            "temperature": getattr(args, "temperature", None),
            "top_p": getattr(args, "top_p", None),
            "temperature_sent": getattr(args, "temperature", None) is not None,
            "quality_cmd": getattr(args, "quality_cmd", "") or getattr(task, "quality_cmd", ""),
            "early_stop_quality": getattr(args, "early_stop_quality", None),
            "max_tokens": getattr(args, "max_tokens", None),
            "reasoning_effort": getattr(args, "reasoning_effort", None),
            "repair_top": getattr(args, "repair_top", 0),
            "concurrency": getattr(args, "concurrency", 0),
            "resume": bool(getattr(args, "resume", False)),
            "early_stop": getattr(args, "early_stop", 0),
            "repair_always": bool(getattr(args, "repair_always", False)),
            "heartbeat": getattr(args, "heartbeat", 0),
            "budget": getattr(args, "budget_snapshot", None),
        },
        "candidates": [
            {
                "label": c.label,
                "round": c.round,
                "idx": c.idx,
                "fix": c.fix,
                "parent": c.parent,
                "parent_label": c.parent_label,
                "truncated": c.truncated,
                "reused": c.reused,
                "chat_error": c.chat_error,
                "seed": c.seed,
                "score": c.score,
                "passed": bool(c.test and c.test.passed and not c.test.skipped),
                "skipped": bool(c.test and c.test.skipped),
                "exit_code": c.test.exit_code if c.test else None,
                "passed_count": c.test.passed_count if c.test else None,
                "failed_count": c.test.failed_count if c.test else None,
                "error_count": c.test.error_count if c.test else None,
                "duration": round(c.test.duration, 2) if c.test else None,
                "tokens": c.tokens,
                "prompt_tokens": c.prompt_tokens,
                "reasoning_tokens": c.reasoning_tokens,
                "output_tokens": c.output_tokens,
                "reasoning_share": c.reasoning_share,
                "quality": c.quality,
                "quality_raw": (c.quality_raw or "")[-400:],
                "finish_reason": c.finish_reason,
                "gen_seconds": round(c.elapsed, 1),
                "gen_tps": round(c.tokens / c.elapsed, 1) if c.elapsed > 0 else None,
                "dir": c.dir,
                "code_chars": len(c.code),
                "files": sorted(c.files.keys()),
                "diff": c.diff,
                "failure_summary": summarize_failures(c.test.output) if c.test else "",
                "output_tail": (c.test.output[-2000:] if c.test else ""),
            }
            for c in ranked
        ],
    }
    (run_dir / (stem + ".json")).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# best_of_n 报告",
        "",
        "- 模式：%s" % task.mode,
        "- 候选总数：%d" % len(ranked),
        "- 仓库：%s" % task.repo if task.mode == "repo" else "- 仓库：(无)",
        "- 上下文文件数：%d" % len(task.repo_context),
        "- 测试命令：%s" % (("`" + task.test_cmd + "`") if task.test_cmd else "(无)"),
        "",
    ]
    if task.mode != "reason":
        lines += ["| 候选 | 轮次 | 分数 | 质量分 | 通过 | 通过/失败 | 耗时(s) | token | 产出token | 思考占比 | 改动文件 |",
                  "|---|---|---|---|---|---|---|---|---|---|---|"]
        for c in ranked:
            t = c.test
            bad = (t.failed_count if t else 0) + (t.error_count if t else 0)
            lines.append(
                "| %s | %d | %.3f | %s | %s | %s/%s | %s | %d | %d | %.1f%% | %s |"
                % (
                    c.label,
                    c.round,
                    c.score,
                    ("%.3f" % c.quality) if c.quality is not None else "-",
                    "PASS" if t and t.passed else "FAIL",
                    t.passed_count if t else "-",
                    bad,
                    round(t.duration, 1) if t else "-",
                    c.tokens,
                    c.output_tokens,
                    c.reasoning_share * 100.0,
                    ", ".join(sorted(c.files.keys())) if c.files else (task.target if c.code else "-"),
                )
            )
        lines += ["", "> 思考占比 = reasoning_tokens / completion_tokens。占比越低说明「少想多做」——"
                      "同预算下产出 token 更多（年报那轮 r0c3 更厚就是这么来的）。"]
    else:
        lines += ["| 候选 | 轮次 | 投票键 | token |", "|---|---|---|---|"]
        for c in ranked:
            summary = answer_key(c.test.output if c.test else "")[:80]
            lines.append("| %s | %d | %s | %d |" % (c.label, c.round, summary, c.tokens))
    if ranked:
        total_tokens = sum(c.tokens for c in ranked)
        best = ranked[0]
        lines += ["", "## token 效率", "",
                  "- 全部候选 completion token：%d" % total_tokens,
                  "- 最佳候选 %s：%d token" % (best.label, best.tokens),
                  "- 烧掉/用上的比例：%s" % (
                      ("%.1fx" % (total_tokens / best.tokens)) if best.tokens else "n/a"),
                  "- 续跑复用的候选：%d / %d" % (sum(1 for c in ranked if c.reused), len(ranked))]
    (run_dir / (stem + ".md")).write_text("\n".join(lines) + "\n", encoding="utf-8")


def print_leaderboard(cands: List[Candidate], task: Task,
                      ranker: Optional[Any] = None) -> None:
    ranker = ranker or Ranker()
    ranked = sorted(cands, key=ranker, reverse=True)
    print("\n" + "=" * 96)
    print("排行榜")
    print("=" * 96)
    if task.mode != "reason":
        print("%-10s%-6s%-10s%-9s%-8s%-14s%-9s%-9s%-8s%s"
              % ("候选", "轮", "分数", "质量分", "结果", "通过/失败", "耗时s", "产出tok", "思考占比", "改动文件"))
        for c in ranked:
            t = c.test
            res = "PASS" if t and t.passed else "FAIL"
            pc = "%s/%s" % (t.passed_count, t.failed_count + t.error_count) if t else "-"
            dur = round(t.duration, 1) if t else "-"
            q = ("%.3f" % c.quality) if c.quality is not None else "-"
            files = ", ".join(sorted(c.files.keys())) if c.files else (task.target if c.code else "-")
            print("%-10s%-6d%-10.3f%-9s%-8s%-14s%-9s%-9d%-8s%s"
                  % (c.label, c.round, c.score, q, res, pc, dur, c.output_tokens,
                     "%.0f%%" % (c.reasoning_share * 100.0), files))
    else:
        print("%-10s%-6s%-56s" % ("候选", "轮", "投票键"))
        for c in ranked:
            ans = answer_key(c.test.output if c.test else "")[:54]
            print("%-10s%-6d%-56s" % (c.label, c.round, ans))
    print("=" * 72 + "\n")


# --------------------------------------------------------------------------------------
# 任务加载
# --------------------------------------------------------------------------------------


def load_task(
    path: str,
    repo_override: str = "",
    repo_max_files: int = 40,
    repo_copy_skip: Optional[Sequence[str]] = None,
) -> Task:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    files = data.get("files") or {}
    norm: Dict[str, str] = {}
    for k, v in files.items():
        norm[k] = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, indent=2)
    task = Task(
        prompt=data.get("prompt", ""),
        target=data.get("target", "solution.py"),
        files=norm,
        test_cmd=data.get("test_cmd", ""),
        timeout=int(data.get("timeout", 180)),
        mode=data.get("mode", "code"),
        instruction=data.get("instruction", ""),
        system=data.get("system", ""),
        repo=data.get("repo", "") or repo_override,
        pass_regex=data.get("pass_regex", ""),
        fail_regex=data.get("fail_regex", ""),
        extra_instruction=data.get("extra_instruction", ""),
        quality_cmd=data.get("quality_cmd", ""),
        quality_timeout=int(data.get("quality_timeout", 180)),
    )
    if task.mode == "repo":
        if not task.repo:
            raise SystemExit("repo 模式需要 --repo 或任务里的 repo 字段")
        task.repo = str(Path(task.repo).resolve())
        if not Path(task.repo).is_dir():
            raise SystemExit("仓库路径不存在：" + task.repo)
        ctx, paths = collect_repo_context(
            task.repo, task.prompt, task.test_cmd, max_files=repo_max_files
        )
        task.repo_context = ctx
        task.repo_tree = "\n".join(paths)
        task.repo_copy_skip = list(repo_copy_skip or [])
        root = Path(task.repo)
        allowed: List[str] = []
        for rel in paths:
            try:
                _safe_join(root, rel)
            except ValueError:
                continue
            allowed.append(rel)
        if task.target:
            try:
                _safe_join(root, task.target)
            except ValueError as exc:
                raise SystemExit("任务里的 target 越界：%s" % exc)
            if task.target not in allowed:
                allowed.insert(0, task.target)
        task.allowed_paths = allowed
    return task


# --------------------------------------------------------------------------------------
# 自检（不需要模型、不需要服务器）
# --------------------------------------------------------------------------------------


class FakeClient(BasaltClient):
    """自检用的假客户端：第 1 轮给有 bug 的代码，修复轮给正确代码。"""

    BUGGY = "def add(a, b):\n    return a - b\n"
    FIXED = "def add(a, b):\n    return a + b\n"

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def chat(self, messages, **params):
        self.calls += 1
        text = " ".join(m.get("content", "") for m in messages)
        body = self.FIXED if "未通过测试" in text else self.BUGGY
        return ChatResult(
            content="```python solution.py\n" + body + "```",
            reasoning="(fake)",
            finish_reason="stop",
            completion_tokens=10,
            elapsed=0.01,
        )


def make_selftest_task() -> Task:
    return Task(
        prompt="实现 add(a, b)，返回两数之和。",
        target="solution.py",
        files={
            "solution.py": "",
            "test_solution.py": (
                "from solution import add\n"
                "assert add(1, 2) == 3\n"
                "assert add(-1, 1) == 0\n"
                "print('2 tests passed')\n"
            ),
        },
        test_cmd='"%s" test_solution.py' % sys.executable,
        timeout=60,
    )


def selftest(run_dir: Path) -> int:
    print("== best_of_n 自检（假模型 + 真测试）==")
    task = make_selftest_task()
    client = FakeClient()
    cands = sample_round(client, task, run_dir, 0, 2, 1000, {"temperature": 0.8})
    print_leaderboard(cands, task)
    assert not any(c.test and c.test.passed for c in cands), "第一轮应该全挂（buggy 代码）"
    repaired = repair_candidates(client, task, run_dir, cands, 1, 2, 2000, {"temperature": 0.2})
    print_leaderboard(repaired, task)
    assert any(c.test and c.test.passed for c in repaired), "修复轮应该通过"
    ns = argparse.Namespace(
        base_url="fake", model="fake", n=2, rounds=1, temperature=0.8, top_p=0.95,
        max_tokens=None, reasoning_effort=None, repair_top=2,
        quality_cmd="", early_stop_quality=None,
    )
    write_report(run_dir, task, cands + repaired, ns)

    # 质量分作次级排序键：门禁分相同 → 质量高的排前面
    a = Candidate(idx=0, seed=1, round=0)
    a.score = 1000.0
    a.quality = 10.0
    b = Candidate(idx=1, seed=2, round=0)
    b.score = 1000.0
    b.quality = 99.0
    assert rank_key(b) > rank_key(a), "质量分必须能打破同分的平局"
    c = Candidate(idx=2, seed=3, round=0)
    c.score = 1000.0
    assert rank_key(c) < rank_key(a), "没有质量分的候选要排在有质量分的后面"

    # 失败摘要只保留没过的检查项，不倒整段判据日志
    brief = failure_brief("前置日志\n  [ ] 月度明细表格\n  [ ] 达成率算对\n" + "x" * 5000)
    assert "月度明细表格" in brief and "达成率算对" in brief, brief[:200]
    assert len(brief) < 1500, "失败摘要不该把整段判据日志倒给模型：%d 字" % len(brief)

    # 思考/产出拆分
    t = Candidate(idx=0, seed=1, round=0)
    t.tokens = 1000
    t.reasoning_tokens = 250
    set_token_split(t)
    assert t.output_tokens == 750 and abs(t.reasoning_share - 0.25) < 1e-6, (t.output_tokens, t.reasoning_share)

    # 产出量作破平手：门禁分、质量分都相同 → 产出多的排前面
    r = Ranker()
    x = Candidate(idx=0, seed=1, round=0)
    x.score = 1000.0
    x.quality = 50.0
    x.output_tokens = 100
    y = Candidate(idx=1, seed=2, round=0)
    y.score = 1000.0
    y.quality = 50.0
    y.output_tokens = 900
    assert r(y) > r(x), "同分同质量时，产出多的必须排前面"
    # 关掉产出量破平手后，两者应当平手
    r2 = Ranker(use_output=False)
    assert r2(y)[0] == r2(x)[0] and r2(y)[1] == r2(x)[1]
    # 门禁分永远优先于产出量：门禁不过的不会因为产出多就上位
    z = Candidate(idx=2, seed=3, round=0)
    z.score = -1.0
    z.quality = 50.0
    z.output_tokens = 99999
    assert r(z) < r(x), "门禁分是主键，产出量不能翻盘"
    print("自检通过，报告写在 %s" % (run_dir / "report.md"))
    return 0


# --------------------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------------------


def apply_to_repo(
    task: Task,
    cand: Candidate,
    run_dir: Optional[Path] = None,
    backup: bool = True,
) -> List[str]:
    """把胜出候选的改动写回真实仓库（只写有差异的文件，写之前先备份原文件）。"""
    changed: List[str] = []
    root = Path(task.repo)
    for rel, body in cand.files.items():
        try:
            fp = _safe_join(root, rel)
        except ValueError as exc:
            print("[skip] %s" % exc, file=sys.stderr)
            continue
        old = fp.read_text(encoding="utf-8", errors="replace") if fp.exists() else ""
        if old == body:
            continue
        if backup and run_dir is not None:
            bak = _safe_join(run_dir / "backup", rel)
            bak.parent.mkdir(parents=True, exist_ok=True)
            bak.write_text(old, encoding="utf-8")
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(body, encoding="utf-8")
        changed.append(rel)
    return changed


def rejudge_run(run_dir: Path, task: Task, ranker: Optional[Any] = None) -> List[Candidate]:
    """用**当前**判分逻辑重判一次运行已落盘的候选（不重新生成）。

    实测依据：判分逻辑修好之后（"0 failed" 被当成失败那个 bug），Qwen4 那轮 10 个候选
    全部要重判一遍才拿得到真名次 —— 之前只能临时写外部脚本，现在内置。
    """
    cands: List[Candidate] = []
    base = run_dir / "candidates"
    for d in sorted(base.glob("*")) if base.exists() else []:
        if not d.is_dir():
            continue
        m = re.match(r"r(\d+)([cf])(\d+)$", d.name)
        if not m:
            continue
        cand = Candidate(idx=int(m.group(3)), seed=-1, round=int(m.group(1)),
                         fix=(m.group(2) == "f"))
        cand.dir = str(d)
        rec_path = _record_file(run_dir, cand.label)
        if rec_path.exists():
            try:
                data = json.loads(rec_path.read_text(encoding="utf-8"))
                cand.tokens = int(data.get("completion_tokens") or 0)
                cand.prompt_tokens = int(data.get("prompt_tokens") or 0)
                cand.reasoning_tokens = int(data.get("reasoning_tokens") or 0)
                cand.finish_reason = data.get("finish_reason") or ""
                cand.elapsed = float(data.get("elapsed") or 0.0)
                cand.truncated = cand.finish_reason == "length"
                set_token_split(cand)
            except Exception:
                pass
        started = time.time()
        # repo 模式的候选目录是 candidates/<label>/repo（副本在 repo/ 子目录里），
        # 质量命令要跟测试在同一个目录跑，否则它看不到被改过的文件。
        work = d / "repo" if (task.mode == "repo" and (d / "repo").is_dir()) else d
        cand.test = run_tests(task, {}, d)
        cand.score = score_of(cand.test)
        apply_quality(cand, task, work)
        print("%-8s %-5s score=%-10.3f 通过/失败=%s/%s  %5.1fs"
              % (cand.label, "PASS" if cand.test.passed else "FAIL", cand.score,
                 cand.test.passed_count, cand.test.failed_count + cand.test.error_count,
                 time.time() - started), flush=True)
        cands.append(cand)
    return cands


def write_rejudge_json(run_dir: Path, cands: List[Candidate],
                       ranker: Optional[Any] = None) -> Path:
    ranker = ranker or Ranker()
    rows = [
        {
            "label": c.label,
            "passed": bool(c.test and c.test.passed),
            "score": c.score,
            "passed_count": c.test.passed_count if c.test else None,
            "failed_count": c.test.failed_count if c.test else None,
            "error_count": c.test.error_count if c.test else None,
            "exit_code": c.test.exit_code if c.test else None,
            "tokens": c.tokens,
            "output_tokens": c.output_tokens,
            "reasoning_share": c.reasoning_share,
            "quality": c.quality,
            "output_tail": (c.test.output[-1500:] if c.test else ""),
        }
        for c in sorted(cands, key=ranker, reverse=True)
    ]
    path = run_dir / "rejudge.json"
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def build_params(args: argparse.Namespace) -> Dict[str, Any]:
    """请求参数：**只有显式给了才带上**。

    实测（Mario 轮，同为 high 档）：显式传 temperature=0.8 与不传（服务端默认 1.0）
    的丰富度中位是 109 vs 99，差异很小；早先「0.8 明显更干」的判断已被验证推翻。
    默认不传是为了消除口径不一致，不是为了画质更好。
    """
    params: Dict[str, Any] = {}
    if getattr(args, "temperature", None) is not None:
        params["temperature"] = args.temperature
    if getattr(args, "top_p", None) is not None:
        params["top_p"] = args.top_p
    if getattr(args, "max_tokens", None):
        params["max_tokens"] = args.max_tokens
    if getattr(args, "reasoning_effort", None):
        params["reasoning_effort"] = args.reasoning_effort
    return params


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Basalt 本地模型：并发采样 → 跑测试 → 排序 → 拿失败回灌修",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("--task", help="任务 JSON 文件（prompt/files/target/test_cmd）")
    ap.add_argument("--base-url", default="http://127.0.0.1:8080", help="Basalt 服务地址")
    ap.add_argument("--model", default=None, help="模型名（默认用服务端默认模型）")
    ap.add_argument("--api-key", default=None, help="若服务端设了 api-key")
    ap.add_argument("--n", type=int, default=8, help="每轮并发采样数")
    ap.add_argument("--rounds", type=int, default=2, help="采样轮数（每轮独立重采 + 修复）")
    ap.add_argument("--repair-top", type=int, default=2, help="每轮拿去修复的失败候选数")
    ap.add_argument("--temperature", type=float, default=None,
                    help="采样温度（默认不传 → 沿用服务端默认；显式给值会改变产出风格）")
    ap.add_argument("--top-p", type=float, default=None,
                    help="nucleus 采样阈值（默认不传 → 沿用服务端默认）")
    ap.add_argument("--quality-cmd", default=None,
                    help="质量分外挂命令：在候选目录里执行；输出 'QUALITY <数字>' 或最后一行的数字。"
                         "不参与 PASS/FAIL，只作次级排序键")
    ap.add_argument("--quality-timeout", type=int, default=None, help="质量命令超时秒数（默认 180）")
    ap.add_argument("--early-stop-quality", type=float, default=None,
                    help="质量分 ≥ 该值也算一次早停达标（需配合 --quality-cmd）")
    ap.add_argument("--no-rank-by-output", action="store_true",
                    help="同分时不用「产出 token 数」破平手（默认用）。"
                         "实测产出量与产物大小相关性近 1.0，比思考量可靠得多")
    ap.add_argument(
        "--max-tokens",
        type=int,
        default=None,
        help="不传则由服务端决定（推荐）；传了要 ≥ 思考预算 + answer-room，否则思考会被砍",
    )
    ap.add_argument(
        "--reasoning-effort",
        default=None,
        choices=["none", "low", "medium", "high", "xhigh", "max"],
        help="按请求覆盖服务端默认",
    )
    ap.add_argument("--seed-base", type=int, default=1000)
    ap.add_argument("--out", default=None, help="输出目录（默认 runs/<时间戳>）")
    ap.add_argument("--repo", default="", help="repo 模式：仓库根目录")
    ap.add_argument("--repo-max-files", type=int, default=40, help="repo 模式：最多塞多少个文件进上下文")
    ap.add_argument("--apply-to-repo", action="store_true", help="把通过的候选写回真实仓库（默认只留副本）")
    ap.add_argument("--allow-untested", action="store_true", help="repo 模式没有 test_cmd 时也允许写回（默认拒绝）")
    ap.add_argument("--no-backup", action="store_true", help="写回仓库前不备份原文件")
    ap.add_argument("--repo-copy-skip", default="", help="repo 模式复制副本时额外跳过的目录（逗号分隔）")
    ap.add_argument("--keep-candidates", type=int, default=3, help="repo 模式保留前 N 个候选目录，其余删掉（0 = 全留）")
    ap.add_argument("--selftest", action="store_true", help="跑自检（不需要模型/服务器）")
    ap.add_argument("--concurrency", type=int, default=0,
                    help="同时在飞的请求数上限（0 = 全并发）。引擎 max-running 小于 n 时设成一样，"
                         "避免请求在服务端排队、被杀后还占着槽")
    ap.add_argument("--resume", action="store_true",
                    help="断点续跑：--out 目录里 raw/<标签>.json 已有的生成结果直接复用，不重新请求"
                         "（参数指纹变了会自动作废重跑）")
    ap.add_argument("--rejudge", action="store_true",
                    help="只重判 --out 目录里已落盘的候选（不重新生成），结果写 rejudge.json / rejudge.md")
    ap.add_argument("--max-total-tokens", type=int, default=0,
                    help="completion token 总预算，超了就不再发起新采样（0 = 不限）")
    ap.add_argument("--time-budget", type=float, default=0.0,
                    help="墙钟预算（秒），超了就不再发起新采样（0 = 不限）")
    ap.add_argument("--heartbeat", type=float, default=60.0,
                    help="生成期间的心跳间隔（秒），0 = 关")
    ap.add_argument("--no-engine-probe", action="store_true",
                    help="心跳里不读 Basalt 的 /api/logs 进度行")
    ap.add_argument("--early-stop", type=int, default=0,
                    help="就地评分 + 早停：累计通过数达到这个值就不再发起新采样（0 = 关，采满 n 份再判）。"
                         "注意门禁会和生成并发抢资源，浏览器类门禁要留意假失败")
    ap.add_argument("--repair-always", action="store_true",
                    help="即使首轮已有通过候选，也仍然进修复轮把失败候选修一遍（提高通过数）")
    args = ap.parse_args(argv)

    if args.selftest:
        run_dir = Path(args.out or (Path("runs") / "selftest"))
        run_dir.mkdir(parents=True, exist_ok=True)
        return selftest(run_dir)

    if not args.task:
        ap.error("需要 --task（或用 --selftest）")

    task = load_task(
        args.task,
        args.repo,
        args.repo_max_files,
        repo_copy_skip=[x.strip() for x in args.repo_copy_skip.split(",") if x.strip()],
    )
    if args.quality_cmd:
        task.quality_cmd = args.quality_cmd
    if args.quality_timeout:
        task.quality_timeout = args.quality_timeout
    if args.apply_to_repo and task.mode == "repo" and not task.test_cmd and not args.allow_untested:
        raise SystemExit("repo 模式写回需要 test_cmd；没有测试命令时加 --allow-untested 才会写回")
    run_dir = Path(args.out or (Path("runs") / time.strftime("%Y%m%d-%H%M%S")))
    run_dir.mkdir(parents=True, exist_ok=True)

    # 排序器全局唯一：表格名次、最佳候选、修复轮取谁，全用它，
    # 否则「报表说 A 第一」和「实际选的是 B」会不一致。
    ranker = Ranker(use_output=not getattr(args, "no_rank_by_output", False))

    if args.rejudge:
        print("== 只重判 %s 里已落盘的候选（不重新生成）==" % run_dir.resolve())
        cands = rejudge_run(run_dir, task, ranker)
        if not cands:
            print("没有找到可重判的候选目录。")
            return 1
        write_rejudge_json(run_dir, cands, ranker)
        write_report(run_dir, task, cands, args, stem="rejudge", ranker=ranker)
        print_leaderboard(cands, task, ranker)
        best = max(cands, key=ranker)
        print("重判结果：%s" % (run_dir / "rejudge.json"))
        return 0 if best.test and best.test.passed else 1

    client = BasaltClient(args.base_url, args.model, api_key=args.api_key)
    models = client.list_models()
    print("服务：%s" % args.base_url)
    print("模型：%s | 可用模型：%s" % (args.model or "(服务端默认)", ", ".join(models) if models else "(读取失败)"))
    if task.mode == "repo":
        print("仓库：%s（上下文 %d 个文件：%s）" % (
            task.repo, len(task.repo_context), ", ".join(task.repo_tree.splitlines()[:8])))
    print("输出目录：%s" % run_dir.resolve())
    if task.quality_cmd:
        print("质量分外挂：%s（只作次级排序键，不参与 PASS/FAIL）" % task.quality_cmd)
    budget = Budget(args.max_total_tokens, args.time_budget)
    probe = None if args.no_engine_probe else client.engine_progress
    if args.concurrency:
        print("并发上限：%d（引擎槽位不够时设成 max-running，避免服务端排队）" % args.concurrency)

    params: Dict[str, Any] = build_params(args)
    if args.resume:
        print("断点续跑：已存在的 raw/<标签>.json 会直接复用（参数指纹变了会重跑）")
        # 精确比对：落盘记录里存了当时的请求参数。温度/top_p 的默认值改过（不传），
        # 旧记录的参数跟这次不一样 → 那些候选会**重新生成**而不是复用。
        # 这里要说清楚「哪些会重跑」，不能笼统地讲「指纹变了会重跑」。
        raw_dir = run_dir / "raw"
        # 用 load_record 做真实判定（ground truth）：复不复用取决于**完整指纹**
        # （题面 + instruction（extra_instruction 也算进去）+ 参数 + seed），不是只看
        # 请求参数。实测教训：参数一致但 extra_instruction 不同，字指纹照样对不上，
        # 旧记录会被重新生成 —— 当时提示却写了「可以复用」，白烧了一轮生成。
        instruction = task.instruction or (
            REPO_INSTRUCTION if task.mode == "repo"
            else DEFAULT_INSTRUCTION.format(target=task.target)
        )
        if task.extra_instruction:
            instruction = instruction + "\n\n" + task.extra_instruction
        will_reuse: List[str] = []
        will_regen: List[str] = []
        unknown: List[str] = []
        for r in range(args.rounds):
            for i in range(args.n):
                label = "r%dc%d" % (r, i)
                fp = _fingerprint(task, instruction, params, args.seed_base + r * 1000 + i)
                rec_path = _record_file(run_dir, label)
                if not rec_path.exists():
                    continue
                data = None
                try:
                    data = json.loads(rec_path.read_text(encoding="utf-8"))
                except Exception:
                    pass
                if data is None:
                    unknown.append(label)
                    continue
                if data.get("fingerprint") == fp:
                    will_reuse.append(label)
                else:
                    will_regen.append(label)
        if will_reuse:
            print("提醒：%s 里 %d 条记录指纹与本次一致，会直接复用：%s"
                  % (raw_dir, len(will_reuse), ", ".join(will_reuse[:6])
                     + (" …" if len(will_reuse) > 6 else "")), flush=True)
        if will_regen:
            print("提醒：%s 里 %d 条记录指纹与本次不同（题面/指令/参数任一变化），"
                  "这些会重新生成而不是复用：%s"
                  % (raw_dir, len(will_regen), ", ".join(will_regen[:6])
                     + (" …" if len(will_regen) > 6 else "")), flush=True)
        if unknown:
            print("提醒：%s 里 %d 条记录损坏/读不出来：%s"
                  % (raw_dir, len(unknown), ", ".join(unknown[:6])), flush=True)

    all_cands: List[Candidate] = []
    for r in range(args.rounds):
        print("\n--- 第 %d/%d 轮：并发采样 %d 份 ---" % (r + 1, args.rounds, args.n))
        cands = sample_round(client, task, run_dir, r, args.n, args.seed_base + r * 1000, params,
                             concurrency=args.concurrency, budget=budget,
                             heartbeat=args.heartbeat, probe=probe, resume=args.resume,
                             early_stop=args.early_stop,
                             early_stop_quality=args.early_stop_quality)
        all_cands.extend(cands)
        print_leaderboard(cands, task, ranker)
        write_report(run_dir, task, all_cands, args, ranker=ranker)  # 每轮落一次报告，被杀也不至于两手空空

        if task.mode != "reason" and any(c.test and c.test.passed for c in cands):
            if not args.repair_always:
                print("已有通过测试的候选，停止。")
                break
            print("已有通过测试的候选，但 --repair-always：继续把失败候选修一遍。")
        if budget.tripped:
            print("预算已用尽（%s），不再进入修复轮。" % budget.tripped)
            break
        if r < args.rounds - 1:
            print("--- 修复轮 %d：把失败候选喂回模型 ---" % (r + 1))
            # 修复轮的 seed 落在 r*1000+500 段，与下一轮采样的 (r+1)*1000 段不重叠
            repaired = repair_candidates(
                client, task, run_dir, cands, r + 1, args.repair_top,
                args.seed_base + r * 1000 + 500, params,
                concurrency=args.concurrency, budget=budget,
                heartbeat=args.heartbeat, probe=probe, resume=args.resume,
                ranker=ranker,
            )
            all_cands.extend(repaired)
            print_leaderboard(repaired, task, ranker)
            write_report(run_dir, task, all_cands, args, ranker=ranker)
            if task.mode != "reason" and any(c.test and c.test.passed for c in repaired):
                print("修复成功，停止。")
                break

    args.budget_snapshot = budget.snapshot()
    write_report(run_dir, task, all_cands, args, ranker=ranker)
    if not all_cands:
        print("没有拿到任何候选。")
        return 1
    print_leaderboard(all_cands, task, ranker)
    best = max(all_cands, key=ranker)
    exit_code = 1
    if task.mode == "reason":
        key, counts, samples = vote(all_cands)
        if counts:
            print("多数投票答案（%d/%d）：%s" % (counts[key], sum(counts.values()), key))
            print("投票分布：%s" % ", ".join("%s×%d" % (k, v) for k, v in
                                        sorted(counts.items(), key=lambda kv: -kv[1])))
            tail = samples.get(key, "")
            if tail:
                print("---- 该组代表答案尾部 ----")
                print(tail[-600:])
            exit_code = 0
        else:
            print("没有拿到可投票的答案。")
    elif best.test and best.test.passed and not best.test.skipped:
        print("最佳候选 %s 通过了测试：%s" % (best.label, best.dir))
        if best.diff:
            print("---- diff ----")
            print(best.diff)
        if args.apply_to_repo and task.mode == "repo":
            changed = apply_to_repo(task, best, run_dir, backup=not args.no_backup)
            print("已写回仓库：%s" % (", ".join(changed) if changed else "(无变化)"))
            if not args.no_backup:
                print("原文件备份：%s" % (run_dir / "backup"))
        exit_code = 0
    elif best.test and best.test.passed and best.test.skipped:
        print("最佳候选 %s 没有可用的测试命令（test_cmd 为空），无法判定是否通过。" % best.label)
    else:
        print("没有候选通过测试；最佳是 %s（分数 %.3f）" % (best.label, best.score))
        if best.test:
            print("---- 失败输出尾部 ----")
            print((best.test.output or "")[-1500:])
    if task.mode == "repo" and args.keep_candidates:
        ranked = sorted(all_cands, key=ranker, reverse=True)
        for c in ranked[args.keep_candidates:]:
            d = run_dir / "candidates" / c.label
            if d.exists():
                shutil.rmtree(str(d), ignore_errors=True)
    print("报告：%s" % (run_dir / "report.md"))
    total_tokens = sum(c.tokens for c in all_cands)
    print("token：全部候选 %d | 最佳 %s %d | 续跑复用 %d/%d%s"
          % (total_tokens, best.label, best.tokens,
             sum(1 for c in all_cands if c.reused), len(all_cands),
             (" | 预算触发：%s" % budget.tripped) if budget.tripped else ""))
    return exit_code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n中断。", file=sys.stderr)
        sys.exit(130)
