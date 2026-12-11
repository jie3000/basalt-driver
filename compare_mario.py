#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mario 产物对比：用同一套判据给多个 HTML 打分。

判据链（同一把尺子量不同批次）：
  1. check_mario_html.py        静态 10 条硬性要求
  2. mario-mechanics-generic.js 真浏览器机制（stomp / coin / goal）
  3. mario_botplay.js           机器人真玩 ~60s（可玩性）
  4. mario_restart_test.js      用游戏自己的状态变量验证重开
  5. node --check               每个 <script> 块的语法

判据脚本（上面 4 个）属于本机 Basalt 部署的一部分，**不随本仓库分发**。
用环境变量指过去：

    set MARIO_JUDGE_DIR=<判据脚本所在目录>
    set NODE_PATH=<全局 node_modules 目录>

判据脚本必须传**绝对路径**：它们会在 html 同目录生成 instrumented 副本并拼 file:// URL。

用法：python compare_mario.py <输出前缀> "标签=路径" "标签=路径" ...
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

DEPLOY = os.environ.get("MARIO_JUDGE_DIR", "judges")
NODE_PATH = os.environ.get("NODE_PATH", "")

try:  # 控制台不是 UTF-8 时（比如 CI 的 cp1252）print 中文会炸
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


def run(cmd, timeout=600, cwd=None):
    env = dict(os.environ)
    if NODE_PATH:
        env["NODE_PATH"] = NODE_PATH
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", env=env, cwd=cwd)
        return p.stdout + p.stderr, p.returncode
    except Exception as exc:
        return "ERROR %s" % exc, -1


def js_syntax(html_path, workdir):
    html = Path(html_path).read_text(encoding="utf-8", errors="replace")
    blocks = list(re.finditer(r"(<script\b[^>]*>)(.*?)(</script>)", html, re.S | re.I))
    bad = []
    for i, b in enumerate(blocks):
        p = os.path.join(workdir, "_cmp_chk%d.js" % i)
        Path(p).write_text(b.group(2), encoding="utf-8")
        r = subprocess.run(["node", "--check", p], capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if r.returncode != 0:
            bad.append((i, (r.stderr or "")[:300]))
    return {"blocks": len(blocks), "syntax_ok": not bad, "errors": bad}


def evaluate(label, html_path, outdir):
    html_path = str(Path(html_path).resolve())
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    prefix = str(outdir / label)
    res = {"label": label, "html": html_path,
           "bytes": Path(html_path).stat().st_size}

    # 1) 静态清单
    out, rc = run(["py", "-3", os.path.join(DEPLOY, "check_mario_html.py"),
                   html_path, prefix + ".check.json"])
    m = re.search(r"(\d+)/10 requirements traced", out)
    res["static_passed"] = int(m.group(1)) if m else 0
    res["static_raw"] = out[-1500:]
    try:
        cj = json.load(open(prefix + ".check.json", encoding="utf-8"))
        res["static_failed_reqs"] = [r["name"] for r in cj["requirements"] if not r["ok"]]
        res["levels"] = cj.get("levels")
        res["enemy_types"] = cj.get("enemy_types")
    except Exception:
        res["static_failed_reqs"] = []
        res["levels"] = None
        res["enemy_types"] = []

    # 2) 机制
    out, rc = run(["node", os.path.join(DEPLOY, "mario-mechanics-generic.js"),
                   html_path, prefix + ".mech"])
    res["mech_raw"] = out[-1200:]
    res["mech_rc"] = rc
    try:
        mj = json.load(open(prefix + ".mech.json", encoding="utf-8"))
        res["mech_passed"] = mj.get("mechanics", {}).get("passed")
        res["mech_failed"] = mj.get("mechanics", {}).get("failed")
        res["mech_cases"] = [{"name": c["name"], "pass": c["pass"], "detail": c.get("detail", "")[:160]}
                              for c in mj.get("cases", [])]
    except Exception:
        res["mech_passed"] = res["mech_failed"] = None
        res["mech_cases"] = []

    # 3) 机器人试玩
    out, rc = run(["node", os.path.join(DEPLOY, "mario_botplay.js"),
                   html_path, prefix + ".bot"], timeout=900)
    res["bot_raw"] = out[-1200:]
    res["bot_rc"] = rc
    for key, pat in (("bot_started", r"STARTED\s*:\s*true"),
                     ("bot_advanced", r"ADVANCED\s*:\s*true"),
                     ("bot_playable", r"PLAYABLE\s*:\s*true"),
                     ("bot_score_up", r"SCORE UP\s*:\s*true"),
                     ("bot_coins_up", r"COINS UP\s*:\s*true"),
                     ("bot_level_up", r"LEVEL UP\s*:\s*true"),
                     ("bot_over", r"GAME OVER\s*:\s*true"),
                     ("bot_restart_ok", r"RESTART OK\s*:\s*true")):
        res[key] = bool(re.search(pat, out))
    m = re.search(r"max canvas colours (\d+)", out)
    res["bot_max_colors"] = int(m.group(1)) if m else None
    m = re.search(r"FATAL ERR\s*:\s*(\d+)", out)
    res["bot_fatal_errors"] = int(m.group(1)) if m else None

    # 4) 重开
    out, rc = run(["node", os.path.join(DEPLOY, "mario_restart_test.js"),
                   html_path, prefix + ".restart"], timeout=900)
    res["restart_raw"] = out[-800:]
    res["restart_rc"] = rc
    res["restart_ok"] = bool(re.search(r"RESTART WORKS\s*:\s*true", out))

    # 5) JS 语法
    res["syntax"] = js_syntax(html_path, str(outdir))
    return res


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 1
    outdir = sys.argv[1]
    items = []
    for arg in sys.argv[2:]:
        label, _, path = arg.partition("=")
        items.append((label, path))
    results = []
    for label, path in items:
        print("\n########## %s ##########" % label, flush=True)
        r = evaluate(label, path, outdir)
        results.append(r)
        print("static %s/10 | mech %s/%s | playable %s | score_up %s | coins_up %s | level_up %s | restart %s | %d bytes"
              % (r["static_passed"], r.get("mech_passed"), r.get("mech_failed"),
                 r.get("bot_playable"), r.get("bot_score_up"), r.get("bot_coins_up"),
                 r.get("bot_level_up"), r.get("restart_ok"), r["bytes"]), flush=True)
    # 与上一次的结果合并（同一把尺子量不同批次，表格要能放在一起看）
    cpath = os.path.join(outdir, "_compare.json")
    if os.path.exists(cpath):
        try:
            old = json.load(open(cpath, encoding="utf-8"))
            old = [o for o in old if o.get("label") not in {r["label"] for r in results}]
            results = old + results
        except Exception:
            pass
    with open(cpath, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)

    hdr = ("产物", "静态/10", "机制", "可玩", "分数涨", "金币涨", "过关", "重开", "字节")
    print("\n" + "=" * 96)
    print("%-26s%-9s%-8s%-7s%-9s%-9s%-7s%-7s%s" % hdr)
    for r in results:
        print("%-26s%-9s%-8s%-7s%-9s%-9s%-7s%-7s%d" % (
            r["label"], "%d/10" % r["static_passed"],
            "%s/%s" % (r.get("mech_passed"), r.get("mech_failed")),
            "是" if r.get("bot_playable") else "否",
            "是" if r.get("bot_score_up") else "否",
            "是" if r.get("bot_coins_up") else "否",
            "是" if r.get("bot_level_up") else "否",
            "是" if r.get("restart_ok") else "否",
            r["bytes"]))
    print("=" * 96)
    return 0


if __name__ == "__main__":
    sys.exit(main())
