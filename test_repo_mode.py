#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""repo 模式端到端测试：假服务端 + 真实仓库副本 + 真实测试。

可移植：BASE 取脚本所在目录，演示仓库建在临时目录，不碰随包发的 examples/。
"""
import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
PORT = 8198

try:  # CI 机器的控制台默认是 cp1252，直接 print 中文会 UnicodeEncodeError
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

BROKEN = 'def add(a, b):\n    """Return the sum of a and b."""\n    return a - b\n'


def build_repo(repo: Path) -> None:
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "calc.py").write_text(BROKEN, encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "import os, sys\n"
        'sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))\n'
        "from calc import add\n"
        "assert add(1, 2) == 3\n"
        "assert add(0, 0) == 0\n"
        'print("2 tests passed")\n',
        encoding="utf-8",
    )
    # README 里故意放一个三反引号围栏，用来验证外层围栏不会被提前闭合
    (repo / "README.md").write_text(
        "# demo repo\n\n用法：\n\n```python\nprint('hi')\n```\n", encoding="utf-8"
    )


def build_task(repo: Path, tmp: Path, test_cmd: str) -> Path:
    task = {
        "mode": "repo",
        "repo": str(repo),
        "prompt": "src/calc.py 里的 add 函数把两个数相加却返回了差，请修好它。",
        "target": "src/calc.py",
        "test_cmd": test_cmd,
        "timeout": 60,
    }
    p = tmp / "task_repo_tmp.json"
    p.write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def run_driver(task_path: Path, out: Path, extra=None):
    cmd = [
        sys.executable, str(BASE / "best_of_n.py"),
        "--task", str(task_path),
        "--base-url", "http://127.0.0.1:%d" % PORT,
        "--n", "2", "--rounds", "2",
        "--out", str(out),
    ]
    if extra:
        cmd += extra
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=300)
    print(proc.stdout[-3000:])
    if proc.returncode != 0:
        print("STDERR:", proc.stderr[-2000:])
    return proc


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="bon-repo-"))
    repo = tmp / "repo_demo"
    build_repo(repo)
    test_cmd = '"{python}" tests/test_calc.py'
    task_path = build_task(repo, tmp, test_cmd)
    original = (repo / "src" / "calc.py").read_text(encoding="utf-8")

    srv = subprocess.Popen(
        [sys.executable, str(BASE / "mock_server.py"), str(PORT)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    failures = []
    try:
        time.sleep(1.5)
        models = json.loads(
            urllib.request.urlopen("http://127.0.0.1:%d/v1/models" % PORT, timeout=5).read()
        )
        print("mock /v1/models ok:", [m["id"] for m in models["data"]])

        # ---- 1. 不带 --apply-to-repo：原仓库不能被动 ----
        out = tmp / "runs" / "repo1"
        proc = run_driver(task_path, out)
        assert proc.returncode == 0, "应有候选通过，退出码应为 0"
        after = (repo / "src" / "calc.py").read_text(encoding="utf-8")
        assert after == original, "原仓库不应该被改动！"
        print("PASS 原仓库未被改动 ✓")

        rep = json.loads((out / "report.json").read_text(encoding="utf-8"))
        best = rep["candidates"][0]
        assert best["passed"], "应有通过的候选"
        assert "src/calc.py" in best["files"], "改动文件应包含 src/calc.py"
        assert best["diff"], "应有 diff"
        assert best["failure_summary"] is not None
        labels = [c["label"] for c in rep["candidates"]]
        assert len(labels) == len(set(labels)), "候选标签必须唯一：%s" % labels
        assert any(c["fix"] for c in rep["candidates"]), "应有修复轮候选"
        seeds = [c["seed"] for c in rep["candidates"]]
        assert len(seeds) == len(set(seeds)), "seed 不能撞车：%s" % seeds
        print("PASS 报告含改动文件/diff/失败摘要，标签与 seed 唯一 ✓")
        print("--- diff ---")
        print(best["diff"])

        # ---- 2. 缺 test_cmd 时拒绝写回 ----
        no_test = build_task(repo, tmp, "")
        p2 = no_test.parent / "task_no_test.json"
        no_test.rename(p2)
        out_guard = tmp / "runs" / "guard"
        proc = run_driver(p2, out_guard, extra=["--apply-to-repo"])
        assert proc.returncode != 0, "缺 test_cmd 时必须拒绝写回"
        assert (repo / "src" / "calc.py").read_text(encoding="utf-8") == original
        print("PASS 缺 test_cmd 拒绝写回 ✓")

        # ---- 3. 带 --apply-to-repo：写回成功 + 有备份 ----
        task_path = build_task(repo, tmp, test_cmd)  # 上一步把原任务文件改名了，重建一份
        out2 = tmp / "runs" / "repo2"
        proc = run_driver(task_path, out2, extra=["--apply-to-repo"])
        assert proc.returncode == 0
        after2 = (repo / "src" / "calc.py").read_text(encoding="utf-8")
        assert "a + b" in after2, "写回后原仓库应被修好"
        backup = out2 / "backup" / "src" / "calc.py"
        assert backup.exists() and backup.read_text(encoding="utf-8") == original, "应备份原文件"
        print("PASS --apply-to-repo 写回成功且有备份 ✓")

        # ---- 4. 质量分外挂：必须在 repo 副本目录里跑（能看到被改过的文件）----
        q = tmp / "quality.py"
        q.write_text(
            "import pathlib, sys\n"
            "target = sys.argv[1] if len(sys.argv) > 1 else 'src/calc.py'\n"
            "p = pathlib.Path(target)\n"
            "t = p.read_text(encoding='utf-8') if p.exists() else ''\n"
            "print('QUALITY %d' % (100 if 'a + b' in t else 1))\n",
            encoding="utf-8")
        qtask = build_task(repo, tmp, test_cmd)
        qdata = json.loads(qtask.read_text(encoding="utf-8"))
        qdata["quality_cmd"] = '"{python}" "%s" {target}' % q
        qtask.write_text(json.dumps(qdata, ensure_ascii=False, indent=2), encoding="utf-8")
        out3 = tmp / "runs" / "repo3"
        proc = run_driver(qtask, out3)
        assert proc.returncode == 0, proc.stdout[-800:]
        rep3 = json.loads((out3 / "report.json").read_text(encoding="utf-8"))
        quals = [c["quality"] for c in rep3["candidates"]]
        assert all(q is not None for q in quals), "每个候选都该有质量分：%s" % quals
        assert max(quals) == 100, (
            "质量命令必须跑在 repo 副本目录里（能看到改过的 src/calc.py），"
            "否则它读不到修复后的文件：%s" % quals)
        assert any(c["quality"] == 100 for c in rep3["candidates"]), \
            "修复轮修好的那份质量分应该是 100：%s" % [
                (c["label"], c["quality"], c["passed"]) for c in rep3["candidates"]]
        print("PASS repo 模式质量分外挂跑在副本目录里 ✓")
    except AssertionError as exc:
        failures.append(str(exc))
        print("FAIL:", exc)
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()
    if failures:
        print("\nrepo 模式端到端测试失败：%s" % failures)
        return 1
    print("\nrepo 模式端到端测试全部通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
