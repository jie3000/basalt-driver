#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 driver 自己的判分逻辑，重新给一次运行的全部候选打分（不重新生成）。

判分逻辑修好之后，把上一轮已经生成的产物重新判一遍，看真正的名次——
省掉重新采样那几十分钟的生成时间。

实现已经内置进 best_of_n.py（`--rejudge`），本脚本只是同一入口的薄封装，
保留是为了兼容以前写的命令与已经产出的 rejudge.json。

用法：python rejudge.py <运行目录> <任务 JSON>
"""
import argparse
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import best_of_n as B  # noqa: E402

try:  # 控制台不是 UTF-8 时（比如 CI 的 cp1252）print 中文会炸
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


def main() -> int:
    run_dir = Path(sys.argv[1])
    task = B.load_task(sys.argv[2])
    cands = B.rejudge_run(run_dir, task)
    if not cands:
        print("没有找到可重判的候选目录。")
        return 1
    path = B.write_rejudge_json(run_dir, cands)
    B.write_report(run_dir, task, cands, argparse.Namespace(), stem="rejudge")
    print("\n=== 重新判分（用当前判分逻辑）===")
    for c in sorted(cands, key=lambda x: x.score, reverse=True):
        print("%-8s %-6s score=%-10.3f 通过/失败=%s/%s  exit=%s"
              % (c.label, "PASS" if c.test and c.test.passed else "FAIL", c.score,
                 c.test.passed_count if c.test else "-",
                 (c.test.failed_count + c.test.error_count) if c.test else "-",
                 c.test.exit_code if c.test else "-"))
    print("\n写入 %s" % path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
