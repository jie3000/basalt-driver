#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""针对复核发现的 P0/P1/P2 问题的守卫回归（不需要模型、不需要显卡）。"""
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import best_of_n as B  # noqa: E402

try:  # CI 机器的控制台默认是 cp1252，直接 print 中文会 UnicodeEncodeError
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

FAILS = []


def check(name, cond, detail=""):
    if cond:
        print("PASS %s" % name)
    else:
        FAILS.append(name)
        print("FAIL %s %s" % (name, detail))


def t_extract_final_answer():
    text = "前面是废话\n<think>\n推理 1+1\n</think>\n\n最终答案是 2"
    out = B.extract_final_answer(text)
    check("P1-5 think 标签能剥掉", out.strip() == "最终答案是 2", repr(out))


def t_extract_code_truncated():
    text = "这是答案：\n```python solution.py\ndef add(a, b):\n    return a + b\n"
    out = B.extract_code(text, "solution.py")
    check("P1-6 围栏未闭合仍能取出代码", "return a + b" in out, repr(out))


def t_answer_key():
    a = B.answer_key("答案是 \\boxed{7/12}，过程略。")
    b = B.answer_key("我觉得概率是 7/12 左右。")
    check("P2-10 投票键能合并同答案", a == b == "7/12", "%r vs %r" % (a, b))


def t_expand_python():
    q = B._expand_python('"{python}" -m pytest -q')
    plain = B._expand_python("{python} -m pytest -q")
    check("P2-19 已加引号时不重复加", '""' not in q, q)
    check("P2-19 未加引号时补引号", plain.count('"') == 2, plain)


def t_safe_join():
    root = Path(tempfile.mkdtemp())
    try:
        B._safe_join(root, "src/calc.py")
        ok = True
    except ValueError:
        ok = False
    check("P0-3 正常路径放行", ok)
    try:
        B._safe_join(root, "../../escaped.py")
        escaped = False
    except ValueError:
        escaped = True
    check("P0-3 越界路径被拒", escaped)


def t_token_not_double_counted():
    data = {
        "choices": [{"message": {"content": "x"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 500,
            "completion_tokens_details": {"reasoning_tokens": 400},
        },
    }
    r = B.BasaltClient._parse(data, 0.1)
    check("P2-8 token 不重复计", r.completion_tokens == 500 and r.reasoning_tokens == 400,
          "%s/%s" % (r.completion_tokens, r.reasoning_tokens))


def t_truncated_flag():
    data = {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}], "usage": {}}
    r = B.BasaltClient._parse(data, 0.1)
    check("P0-1 截断可识别", r.truncated is True)


def t_labels_unique():
    c1 = B.Candidate(idx=0, seed=1000, round=1)
    c2 = B.Candidate(idx=0, seed=1500, round=1, fix=True)
    check("P1-4 修复轮标签不撞车", c1.label != c2.label, "%s/%s" % (c1.label, c2.label))


def t_fence_for():
    text = "```python\nx=1\n```"
    f = B._fence_for(text)
    check("P2-11 围栏比内部反引号长", len(f) > 3, f)


def t_answer_key_latex_frac():
    k = B.answer_key("推导略，最终 $P=\\dfrac{1}{8}$。")
    check("P2-10 LaTeX 分数不抽成分母", k == "1/8", k)


def t_vote_value_merge():
    cands = []
    for raw in ["答案是 $\\dfrac{1}{8}$。", "概率为 0.125。"]:
        c = B.Candidate(idx=0, seed=0)
        c.test = B.TestResult(passed=True, output=raw)
        cands.append(c)
    key, counts, _ = B.vote(cands)
    check("P2-10 1/8 与 0.125 归并成一票", sum(counts.values()) == 2 and len(counts) == 1,
          "%s %s" % (key, counts))


def t_extract_files_heading_fallback():
    text = (
        "下面是修改后的文件：\n\n#### 文件：src/words.py\n"
        "```python\nimport re\n\n\ndef count_words(t):\n    return 0\n```\n"
    )
    out = B.extract_files(text, ["src/words.py", "tests/test_words.py"])
    check("repo 抽取：围栏前标题里的路径", out.get("src/words.py", "").startswith("import re"),
          repr(out))


def t_extract_files_ambiguous():
    text = "#### 文件：src/a.py 和 src/b.py\n```python\nx = 1\n```\n"
    out = B.extract_files(text, ["src/a.py", "src/b.py"])
    check("repo 抽取：多个路径不瞎猜", out == {}, repr(out))


def t_zero_counts_not_failure():
    """判据输出形如 "3 passed, 0 failed" 且退出码 0 —— 零失败必须算通过。"""
    import tempfile
    d = Path(tempfile.mkdtemp())
    (d / "judge.cmd").write_text(
        "@echo off\r\necho MECHANICS: 3 passed, 0 failed\r\necho page errors: 0\r\nexit /b 0\r\n",
        encoding="utf-8")
    task = B.Task(prompt="x", target="solution.py", test_cmd="judge.cmd", timeout=60)
    r = B.run_tests(task, {}, d)
    check("判分：0 failed 不算失败", r.passed is True,
          "passed=%s exit=%s out=%r" % (r.passed, r.exit_code, r.output[:120]))


def t_nonzero_counts_still_fail():
    import tempfile
    d = Path(tempfile.mkdtemp())
    (d / "judge.cmd").write_text(
        "@echo off\r\necho MECHANICS: 1 passed, 2 failed\r\nexit /b 0\r\n", encoding="utf-8")
    task = B.Task(prompt="x", target="solution.py", test_cmd="judge.cmd", timeout=60)
    r = B.run_tests(task, {}, d)
    check("判分：真的失败仍然算失败", r.passed is False,
          "passed=%s out=%r" % (r.passed, r.output[:120]))


def t_selftest_and_exit_code():
    out = BASE / "runs" / "guard-selftest"
    proc = subprocess.run(
        [sys.executable, str(BASE / "best_of_n.py"), "--selftest", "--out", str(out)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
    )
    check("自检通过", proc.returncode == 0, proc.stdout[-800:] + proc.stderr[-800:])


def t_exit_code_when_all_fail():
    """一轮全挂时应返回非 0（原来恒 0，CI 没法用）。"""
    tmp = Path(tempfile.mkdtemp(prefix="bon-exit-"))
    task = {
        "prompt": "实现 add(a, b)，返回两数之和。",
        "target": "solution.py",
        "files": {
            "test_solution.py": (
                "from solution import add\n"
                "assert add(1, 2) == 3\n"
                'print("1 test passed")\n'
            )
        },
        "test_cmd": '"{python}" test_solution.py',
        "timeout": 60,
    }
    p = tmp / "task.json"
    p.write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    srv = subprocess.Popen(
        [sys.executable, str(BASE / "mock_server.py"), "8197", "strict"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(1.5)
        proc = subprocess.run(
            [sys.executable, str(BASE / "best_of_n.py"), "--task", str(p),
             "--base-url", "http://127.0.0.1:8197", "--n", "1", "--rounds", "1",
             "--out", str(tmp / "runs")],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
        )
        # mock 的 buggy 代码（range(1, n) 少一项）必然挂 → 退出码必须非 0
        check("P2-20 全挂时退出码非 0", proc.returncode != 0,
              "rc=%s\n%s" % (proc.returncode, proc.stdout[-600:]))
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()


def t_no_max_tokens_by_default():
    proc = subprocess.run(
        [sys.executable, str(BASE / "best_of_n.py"), "--help"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    check("P0-1 --max-tokens 默认不传", "default: None" in proc.stdout or "不传则由服务端决定" in proc.stdout)


# ---------------------------------------------------------------------------
# 本机实测（Mario Driver 两轮跑批）暴露出来的运行期问题
# ---------------------------------------------------------------------------


def t_summarize_keeps_tail():
    """门禁把真正原因放在输出末尾，结构化摘要不能把它吃掉。"""
    out = (
        "FAILED tests/test_x.py::test_a - assert 1 == 2\n"
        "3 passed, 1 failed\n"
        "---- MISSING REQUIREMENTS ----\n"
        "[ ] 敌人种类 >= 3\n"
        "CHECKS FAILED\n"
    )
    s = B.summarize_failures(out)
    check("失败摘要保留输出尾部", "MISSING REQUIREMENTS" in s and "敌人种类" in s, s[-300:])


def t_pass_fail_regex():
    d = Path(tempfile.mkdtemp())
    (d / "judge.cmd").write_text(
        "@echo off\r\necho ALL CHECKS PASSED\r\nexit /b 0\r\n", encoding="utf-8")
    task = B.Task(prompt="x", target="solution.py", test_cmd="judge.cmd", timeout=60,
                  pass_regex=r"ALL CHECKS PASSED")
    r = B.run_tests(task, {}, d)
    check("pass_regex 命中 + exit 0 → 通过", r.passed is True, "passed=%s out=%r" % (r.passed, r.output))

    (d / "judge2.cmd").write_text(
        "@echo off\r\necho ALL CHECKS PASSED\r\necho CHECKS FAILED\r\nexit /b 0\r\n",
        encoding="utf-8")
    task2 = B.Task(prompt="x", target="solution.py", test_cmd="judge2.cmd", timeout=60,
                   pass_regex=r"ALL CHECKS PASSED", fail_regex=r"CHECKS FAILED")
    r2 = B.run_tests(task2, {}, d)
    check("fail_regex 优先于 pass_regex", r2.passed is False,
          "passed=%s out=%r" % (r2.passed, r2.output))

    task3 = B.Task(prompt="x", target="solution.py", test_cmd="judge.cmd", timeout=60,
                   pass_regex=r"ALL CHECKS PASSED", fail_regex=r"CHECKS FAILED")
    r3 = B.run_tests(task3, {}, d)
    check("fail_regex 没命中 + pass_regex 命中 → 通过", r3.passed is True, str(r3.passed))


def _mock_count(port):
    import urllib.request
    with urllib.request.urlopen("http://127.0.0.1:%d/_count" % port, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))["post_count"]


def _mock_task(tmp):
    task = {
        "prompt": "实现 add(a, b)，返回两数之和。",
        "target": "solution.py",
        "files": {
            "test_solution.py": (
                "from solution import add\n"
                "assert add(1, 2) == 3\n"
                'print("1 test passed")\n'
            )
        },
        "test_cmd": '"{python}" test_solution.py',
        "timeout": 60,
    }
    p = tmp / "task.json"
    p.write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    return p


def _wait_mock(port, timeout=30.0):
    """等 mock server 真的监听上了再返回。

    固定 sleep(1.5) 在机器忙的时候不够（实测本机有 CUDA 编译任务时会偶发
    "连接被拒绝"），改成轮询就绪端点。
    """
    import urllib.request
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/_count" % port, timeout=5) as resp:
                json.loads(resp.read().decode("utf-8"))
            return True
        except Exception as exc:
            last = exc
            time.sleep(0.3)
    raise RuntimeError("mock server %d 没起来：%s" % (port, last))


def _with_mock(port, fn, shape="basalt"):
    srv = subprocess.Popen(
        [sys.executable, str(BASE / "mock_server.py"), str(port), shape],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        _wait_mock(port)
        return fn()
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()


def _driver(extra, task_path, out, port=8198):
    return subprocess.run(
        [sys.executable, str(BASE / "best_of_n.py"), "--task", str(task_path),
         "--base-url", "http://127.0.0.1:%d" % port, "--out", str(out),
         "--heartbeat", "0", "--no-engine-probe"] + extra,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
    )


def t_resume_fingerprint_covers_instruction():
    """续跑能否复用取决于**完整指纹**：instruction（extra_instruction 也算进去）
    变了，即使请求参数完全一致，记录也不能复用。

    实测教训：新任务 JSON 的 extra_instruction 手打串了旧版，但 params 一致，
    旧提示只比 params 就说「可以复用」，实际 load_record 因指纹不符全部重新生成，
    白烧了一轮生成。续跑提示改用 load_record 判定（ground truth）。
    """
    base = B.make_selftest_task()
    inst_a = B.DEFAULT_INSTRUCTION.format(target="solution.py")
    inst_b = inst_a + "\n\n" + "附加要求：画面尽量丰富"
    fp_a = B._fingerprint(base, inst_a, {}, 1000)
    fp_b = B._fingerprint(base, inst_b, {}, 1000)
    check("指纹随 instruction 变化", fp_a != fp_b, "%s vs %s" % (fp_a, fp_b))
    tmp = Path(tempfile.mkdtemp())
    (tmp / "raw").mkdir()
    (tmp / "raw" / "r0c0.json").write_text(
        json.dumps({"fingerprint": fp_a, "params": {}}), encoding="utf-8")
    check("指纹不符时 load_record 返回 None（= 会重新生成）",
          B.load_record(tmp, "r0c0", fp_b) is None)
    check("指纹一致时 load_record 返回记录",
          B.load_record(tmp, "r0c0", fp_a) is not None)


def t_resume_no_new_requests():
    """断点续跑：raw/ 里有记录时，第二次跑不应该再发任何生成请求。"""
    tmp = Path(tempfile.mkdtemp(prefix="bon-resume-"))
    task_path = _mock_task(tmp)
    out = tmp / "runs"

    def body():
        p1 = _driver(["--n", "2", "--rounds", "1"], task_path, out)
        c1 = _mock_count(8198)
        raw = sorted(p.name for p in (out / "raw").glob("*.json"))
        p2 = _driver(["--n", "2", "--rounds", "1", "--resume"], task_path, out)
        c2 = _mock_count(8198)
        return p1, p2, c1, c2, raw

    p1, p2, c1, c2, raw = _with_mock(8198, body)
    check("首次运行每路都立刻落盘 raw 记录", raw == ["r0c0.json", "r0c1.json"], str(raw))
    check("续跑不重新发请求", c1 == 2 and c2 == c1, "c1=%s c2=%s" % (c1, c2))
    check("续跑输出里写明复用", "复用已落盘的生成结果" in p2.stdout, p2.stdout[-600:])
    check("续跑提示写明会复用", "会直接复用" in p2.stdout, p2.stdout[-600:])


def t_resume_mismatched_fingerprint_reported():
    """指纹对不上的记录必须提示「会重新生成」，不能声称「可以复用」。

    续跑提示用 load_record 做真实判定（题面/指令/参数/seed 任一变化都算不同）。
    实测教训：params 一致但 instruction 变了，旧版提示只比 params 就说「可以复用」，
    实际全部重新生成，白烧一轮生成。
    """
    tmp = Path(tempfile.mkdtemp(prefix="bon-resume-mismatch-"))
    task_path = _mock_task(tmp)
    out = tmp / "runs"

    def body():
        # 先正常跑一轮，产出新记录
        _driver(["--n", "1", "--rounds", "1"], task_path, out)
        # 篡改指纹（模拟题面/指令变了），params 仍然一致
        rec = out / "raw" / "r0c0.json"
        data = json.loads(rec.read_text(encoding="utf-8"))
        data["fingerprint"] = "deadbeefdeadbeef"
        rec.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        p = _driver(["--n", "1", "--rounds", "1", "--resume"], task_path, out)
        return p

    p = _with_mock(8198, body)
    check("指纹不符的记录不会声称「可以复用」",
          "指纹与本次一致，会直接复用" not in p.stdout
          and "r0c0" in p.stdout, p.stdout[-600:])
    check("指纹不符会明确提示重新生成",
          "指纹与本次不同" in p.stdout and "重新生成" in p.stdout,
          p.stdout[-600:])


def t_budget_stops_new_samples():
    """token 预算：超了就不再发起新采样（mock 每次 64 token，上限 100 → 只应生成 2 份）。"""
    tmp = Path(tempfile.mkdtemp(prefix="bon-budget-"))
    task_path = _mock_task(tmp)
    out = tmp / "runs"

    def body():
        p = _driver(["--n", "4", "--rounds", "1", "--concurrency", "1",
                     "--max-total-tokens", "100"], task_path, out)
        return p, _mock_count(8198), sorted(x.name for x in (out / "raw").glob("*.json"))

    p, count, raw = _with_mock(8198, body)
    check("预算用尽后不再发起新采样", count == 2, "count=%s raw=%s\n%s" % (count, raw, p.stdout[-400:]))
    check("预算触发有提示", "预算" in (p.stdout + p.stderr), p.stderr[-300:])


def t_rejudge_builtin():
    """内置 --rejudge：不重新生成，只重判已落盘候选。"""
    tmp = Path(tempfile.mkdtemp(prefix="bon-rejudge-"))
    task_path = _mock_task(tmp)
    out = tmp / "runs"

    def body():
        _driver(["--n", "1", "--rounds", "1"], task_path, out)
        c1 = _mock_count(8198)
        p = _driver(["--rejudge"], task_path, out)
        return p, c1, _mock_count(8198)

    p, c1, c2 = _with_mock(8198, body)
    ok = (out / "rejudge.json").exists() and (out / "rejudge.md").exists()
    check("--rejudge 产出 rejudge.json / rejudge.md", ok, p.stdout[-400:])
    check("--rejudge 不发任何生成请求", c1 == 1 and c2 == c1, "c1=%s c2=%s" % (c1, c2))


def t_extra_instruction():
    """任务里的 extra_instruction 必须进采样轮的提示（不进修复轮）。"""
    seen = {}

    class C(B.BasaltClient):
        def chat(self, messages, **params):
            seen["text"] = " ".join(m.get("content", "") for m in messages)
            return B.ChatResult(content="```python solution.py\nx = 1\n```",
                                finish_reason="stop", completion_tokens=1, elapsed=0.01)

    tmp = Path(tempfile.mkdtemp(prefix="bon-extra-"))
    task = B.make_selftest_task()
    task.extra_instruction = "附加要求：画面尽量丰富，多加几种敌人"
    B.sample_round(C(), task, tmp, 0, 1, 1000, {})
    check("extra_instruction 进入采样轮提示", "画面尽量丰富" in seen.get("text", ""),
          seen.get("text", "")[-200:])


# ---------------------------------------------------------------------------
# 两轮人工 review 反馈 → driver 优化（2026-12-12）
# ---------------------------------------------------------------------------


def t_params_default_no_temperature():
    """温度/top_p 默认不传：沿用服务端默认，别再显式压成 0.8。

    实测依据（Mario 轮，同为 high 档）：显式 temperature=0.8 与服务端默认（1.0）
    的丰富度中位 109 vs 99，差异很小；「0.8 明显更干」的旧判断已被验证推翻。
    """
    import argparse
    ns = argparse.Namespace(temperature=None, top_p=None, max_tokens=None,
                            reasoning_effort=None)
    p = B.build_params(ns)
    check("默认不传 temperature / top_p",
          "temperature" not in p and "top_p" not in p, str(p))
    ns2 = argparse.Namespace(temperature=0.8, top_p=0.95, max_tokens=None,
                             reasoning_effort=None)
    p2 = B.build_params(ns2)
    check("显式给了就带上", p2.get("temperature") == 0.8 and p2.get("top_p") == 0.95,
          str(p2))
    proc = subprocess.run(
        [sys.executable, str(BASE / "best_of_n.py"), "--help"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    check("--temperature 默认是 None（不传）", "default: None" in proc.stdout,
          proc.stdout[-400:])


def t_quality_cmd_parses():
    """质量分外挂：认 'QUALITY <数字>'；不认时退到最后一行的数字。"""
    check("QUALITY 7 → 7.0", B.parse_quality("noise\nQUALITY 7\n") == 7.0)
    check("QUALITY: 91.5 → 91.5", B.parse_quality("QUALITY: 91.5") == 91.5)
    check("没写 QUALITY → 取最后一行的数字",
          B.parse_quality("canvas 3 colors 422\n最终得分 88") == 88.0)
    check("全是文字 → 没有质量分", B.parse_quality("nothing here") is None)
    check("空输出 → 没有质量分", B.parse_quality("") is None)


def t_quality_cmd_does_not_affect_pass():
    """质量分只作次级排序键，绝不参与 PASS/FAIL；命令挂掉也不能改判分。"""
    tmp = Path(tempfile.mkdtemp(prefix="bon-quality-"))
    (tmp / "q.cmd").write_text(
        "@echo off\r\necho QUALITY 87\r\nexit /b 0\r\n", encoding="utf-8")
    (tmp / "q_bad.cmd").write_text(
        "@echo off\r\necho boom\r\nexit /b 1\r\n", encoding="utf-8")
    task = B.make_selftest_task()
    # 质量命令在候选目录里执行，所以这里用绝对路径指到脚本。
    task.quality_cmd = str(tmp / "q.cmd")
    cand = B.Candidate(idx=0, seed=1000, round=0)
    cand.code = "def add(a, b):\n    return a + b\n"
    B.score_candidate(cand, task, tmp)
    check("质量分解析出来了", cand.quality == 87.0, str(cand.quality))
    check("质量分不影响门禁判定", cand.test.passed is True and cand.score > 1000,
          "passed=%s score=%s" % (cand.test.passed, cand.score))

    task2 = B.make_selftest_task()
    task2.quality_cmd = str(tmp / "q_bad.cmd")
    cand2 = B.Candidate(idx=1, seed=1001, round=0)
    cand2.code = "def add(a, b):\n    return a + b\n"
    B.score_candidate(cand2, task2, tmp)
    check("质量命令失败 → 只是没有质量分", cand2.quality is None, str(cand2.quality))
    check("质量命令失败 → 门禁照样过", cand2.test.passed is True, str(cand2.test.passed))


def t_quality_cmd_placeholders():
    """质量命令支持 {dir} / {target} / {python} 占位符。"""
    tmp = Path(tempfile.mkdtemp(prefix="bon-qph-"))
    (tmp / "q.py").write_text(
        "import sys\n"
        "print('QUALITY 5')\n", encoding="utf-8")
    task = B.make_selftest_task()
    task.quality_cmd = '"{python}" "%s" {target}' % (tmp / "q.py")
    cand = B.Candidate(idx=0, seed=1000, round=0)
    cand.code = "def add(a, b):\n    return a + b\n"
    B.score_candidate(cand, task, tmp)
    check("质量命令占位符能跑", cand.quality == 5.0, str(cand.quality))


def t_rank_key_quality_secondary():
    """排序键 = (门禁分, 质量分)：门禁分优先，质量分只打破同分平局。"""
    a = B.Candidate(idx=0, seed=1, round=0)
    a.score = 1000.0
    a.quality = 10.0
    b = B.Candidate(idx=1, seed=2, round=0)
    b.score = 1000.0
    b.quality = 99.0
    c = B.Candidate(idx=2, seed=3, round=0)
    c.score = 1001.0
    c.quality = 1.0
    d = B.Candidate(idx=3, seed=4, round=0)
    d.score = 1000.0
    d.quality = None
    ranked = sorted([a, b, c, d], key=B.rank_key, reverse=True)
    check("门禁分优先于质量分", ranked[0] is c, [x.label for x in ranked])
    check("同分时质量高的在前", ranked[1] is b, [x.label for x in ranked])
    check("没有质量分的排在最后", ranked[-1] is d, [x.label for x in ranked])


def t_ranker_output_tiebreak():
    """产出量作破平手：门禁分优先 → 质量分 → 产出 token。

    实测依据：产出量与产物大小相关性近 1.0（年报 +0.989 / Mario +1.000），
    思考量只有 +0.11~+0.18 —— 所以破平手该用产出量，不是思考量。
    """
    r = B.Ranker()
    x = B.Candidate(idx=0, seed=1, round=0)
    x.score, x.quality, x.output_tokens = 1000.0, 50.0, 100
    y = B.Candidate(idx=1, seed=2, round=0)
    y.score, y.quality, y.output_tokens = 1000.0, 50.0, 900
    check("同分同质量 → 产出多的排前面", r(y) > r(x), "%s vs %s" % (r(y), r(x)))
    z = B.Candidate(idx=2, seed=3, round=0)
    z.score, z.quality, z.output_tokens = -1.0, 50.0, 99999
    check("门禁分是主键，产出量不能翻盘", r(z) < r(x), "%s vs %s" % (r(z), r(x)))
    r_off = B.Ranker(use_output=False)
    check("--no-rank-by-output 时两者平手",
          r_off(y)[:2] == r_off(x)[:2], "%s vs %s" % (r_off(y), r_off(x)))
    check("排行榜与最佳候选用同一个排序器",
          sorted([x, y, z], key=r, reverse=True)[0] is y, "排序器不一致")


def t_failure_brief_keeps_items_not_log():
    """失败摘要只留「哪几条没过」，不倒整段判据日志（防模型逆向判据正则）。"""
    out = (
        "前置噪声\n"
        "  [ ] 月度明细表格\n"
        "  [ ] 达成率算对\n"
        "  [x] 单文件无外链\n"
        + "日志噪音 " * 800 + "\n"
    )
    brief = B.failure_brief(out)
    check("失败项被保留", "月度明细表格" in brief and "达成率算对" in brief, brief[:300])
    check("判据日志没被整段倒出来", len(brief) < 1500 and "日志噪音" not in brief,
          "len=%d" % len(brief))
    check("通过项不喂给模型", "单文件无外链" not in brief, brief[:300])

    # 认不出失败项时退回尾部（真正的错误原因常常在末尾）
    plain = "3 passed, 1 failed\nAssertionError: expected 5268 got 5000\n"
    brief2 = B.failure_brief(plain)
    check("认不出失败项时保留尾部原因", "AssertionError" in brief2, brief2[-300:])


def t_failure_brief_keeps_tail_reason_with_items():
    """有 `[ ]` 失败项时，末尾真正的失败原因也不能丢。

    门禁常把原因放在最后（Mario 门禁的 `---- MISSING REQUIREMENTS ----`）。
    之前只留失败项名字会把原因一起丢掉 —— 现在额外保留「没被列进失败项」的
    实质尾部行。
    """
    out = (
        "  [x] 单文件无外链\n"
        "  [ ] 月度明细表格\n"
        "---- MISSING REQUIREMENTS ----\n"
        "  [ ] 月度明细表格\n"
        "CHECKS FAILED\n"
        "TypeError: Cannot read properties of undefined (reading 'length')\n"
    )
    brief = B.failure_brief(out)
    check("失败项被保留", "月度明细表格" in brief, brief[:300])
    check("末尾的真正原因没丢", "TypeError" in brief, brief[-300:])
    check("判据的结构噪音不喂给模型",
          "MISSING REQUIREMENTS" not in brief and "CHECKS FAILED" not in brief,
          brief[:300])

    # 中文原因也要留（本机判据的失败原因大多是中文）
    cn = (
        "  [x] 单文件无外链\n"
        "  [ ] 月度明细表格\n"
        "缺少 12 个月份标签\n"
        "年度总计与明细不一致\n"
    )
    brief_cn = B.failure_brief(cn)
    check("中文失败原因没丢",
          "缺少 12 个月份标签" in brief_cn and "年度总计与明细不一致" in brief_cn,
          brief_cn[-300:])


def t_output_ratio_split():
    """思考/产出拆分：产出 token = completion - reasoning，占比 = reasoning / completion。"""
    c = B.Candidate(idx=0, seed=1, round=0)
    c.tokens = 1000
    c.reasoning_tokens = 250
    B.set_token_split(c)
    check("产出 token 算对", c.output_tokens == 750, str(c.output_tokens))
    check("思考占比算对", abs(c.reasoning_share - 0.25) < 1e-6, str(c.reasoning_share))
    c2 = B.Candidate(idx=1, seed=2, round=0)
    c2.tokens = 0
    c2.reasoning_tokens = 0
    B.set_token_split(c2)
    check("没有 token 也不炸", c2.output_tokens == 0 and c2.reasoning_share == 0.0,
          "%s/%s" % (c2.output_tokens, c2.reasoning_share))
    c3 = B.Candidate(idx=2, seed=3, round=0)
    c3.tokens = 100
    c3.reasoning_tokens = 999
    B.set_token_split(c3)
    check("reasoning 超过 completion 时不越界", c3.output_tokens == 0, str(c3.output_tokens))


def t_early_stop_quality_counts():
    """--early-stop-quality：质量分达标的候选也计入早停计数。"""
    tmp = Path(tempfile.mkdtemp(prefix="bon-esq-"))
    (tmp / "q.cmd").write_text(
        "@echo off\r\necho QUALITY 95\r\nexit /b 0\r\n", encoding="utf-8")

    class C(B.BasaltClient):
        def chat(self, messages, **params):
            return B.ChatResult(
                content="```python solution.py\ndef add(a, b):\n    return a - b\n```",
                finish_reason="stop", completion_tokens=1, elapsed=0.01)

    task = B.make_selftest_task()
    task.quality_cmd = str(tmp / "q.cmd")
    cands = B.sample_round(C(), task, tmp, 0, 4, 1000, {}, concurrency=1,
                            early_stop=1, early_stop_quality=90.0)
    check("门禁没过但质量分达标 → 早停计数 +1",
          len(cands) == 1, "cands=%d" % len(cands))
    check("质量分被记到候选上", cands and cands[0].quality == 95.0,
          str(cands[0].quality if cands else None))


def t_early_stop():
    """早停：一份通过之后就不再发起新的采样（mock 的 add 形状每次都给正确代码）。"""
    tmp = Path(tempfile.mkdtemp(prefix="bon-early-"))
    task_path = _mock_task(tmp)
    out = tmp / "runs"

    def body():
        p = _driver(["--n", "4", "--rounds", "1", "--concurrency", "1",
                     "--early-stop", "1"], task_path, out)
        return p, _mock_count(8198), sorted(x.name for x in (out / "raw").glob("*.json"))

    p, count, raw = _with_mock(8198, body, shape="add")
    check("早停：达标后不再发新请求", count == 1 and raw == ["r0c0.json"],
          "count=%s raw=%s\n%s" % (count, raw, p.stdout[-500:]))
    check("早停有提示", "早停" in p.stdout, p.stdout[-300:])
    check("早停后仍然有通过候选（退出码 0）", p.returncode == 0, "rc=%s" % p.returncode)


def t_repair_always():
    """--repair-always：首轮已有通过也继续修失败候选（mock 的 mixed 形状按 seed 奇偶给对/错）。"""
    tmp = Path(tempfile.mkdtemp(prefix="bon-repalways-"))
    task_path = _mock_task(tmp)

    def body():
        p1 = _driver(["--n", "2", "--rounds", "2", "--concurrency", "1"], task_path, tmp / "a")
        c1 = _mock_count(8198)
        p2 = _driver(["--n", "2", "--rounds", "2", "--concurrency", "1", "--repair-always"],
                     task_path, tmp / "b")
        c2 = _mock_count(8198)
        return p1, p2, c1, c2

    p1, p2, c1, c2 = _with_mock(8198, body, shape="mixed")
    # 采样 2 份：seed 1000（对）/ 1001（错）→ 默认在首轮就停；加 flag 后多一次修复请求。
    # 注意 mock 的计数器是累计的，两次跑共用一个服务端，所以看增量。
    check("默认：首轮有通过就停", c1 == 2, "c1=%s\n%s" % (c1, p1.stdout[-400:]))
    check("--repair-always：继续修失败候选", c2 - c1 == 3, "c1=%s c2=%s\n%s" % (c1, c2, p2.stdout[-600:]))


def main() -> int:
    for fn in [
        t_extract_final_answer, t_extract_code_truncated, t_answer_key, t_answer_key_latex_frac,
        t_vote_value_merge, t_extract_files_heading_fallback, t_extract_files_ambiguous,
        t_expand_python,
        t_safe_join, t_token_not_double_counted, t_truncated_flag, t_labels_unique,
        t_fence_for, t_no_max_tokens_by_default, t_zero_counts_not_failure,
        t_nonzero_counts_still_fail, t_selftest_and_exit_code,
        t_exit_code_when_all_fail,
        t_summarize_keeps_tail, t_pass_fail_regex,
        t_resume_fingerprint_covers_instruction, t_resume_no_new_requests,
        t_resume_mismatched_fingerprint_reported,
        t_budget_stops_new_samples, t_rejudge_builtin,
        t_extra_instruction, t_early_stop, t_repair_always,
        t_params_default_no_temperature, t_quality_cmd_parses,
        t_quality_cmd_does_not_affect_pass, t_quality_cmd_placeholders,
        t_rank_key_quality_secondary, t_ranker_output_tiebreak,
        t_failure_brief_keeps_items_not_log, t_failure_brief_keeps_tail_reason_with_items,
        t_output_ratio_split,
        t_early_stop_quality_counts,
    ]:
        try:
            fn()
        except Exception as exc:  # 任何异常都算这一项失败
            FAILS.append(fn.__name__)
            print("FAIL %s 异常：%s: %s" % (fn.__name__, type(exc).__name__, exc))
    print()
    if FAILS:
        print("守卫回归失败：%s" % FAILS)
        return 1
    print("守卫回归全部通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
