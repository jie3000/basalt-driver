#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 Mario 产物拍几张图（真实 Chrome），用来肉眼比质量。

用法：python shot_mario.py <html> <输出前缀>

依赖 playwright（pip install playwright）与本机已装的 Chrome/Chromium。
node 版见 shot_mario.js（用 playwright 的 node 包，需要 NODE_PATH 指向全局 node_modules）。
"""
import os
import sys
import time

# 需要 node 版判据/截图脚本时，用环境变量指到全局 node_modules；不设就留空。
os.environ.setdefault("NODE_PATH", "")

from playwright.sync_api import sync_playwright  # noqa: E402


def main():
    html = os.path.abspath(sys.argv[1])
    prefix = sys.argv[2] if len(sys.argv) > 2 else os.path.splitext(html)[0]
    url = "file:///" + html.replace("\\", "/")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1000, "height": 700})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append("console:" + m.text) if m.type == "error" else None)
        page.goto(url, wait_until="load", timeout=30000)
        time.sleep(2.5)
        page.screenshot(path=prefix + "-t0.png")
        # 点一下开始（如果有开始按钮），再玩几秒
        for sel in ("#start", "button", "#overlay button"):
            try:
                el = page.query_selector(sel)
                if el:
                    el.click()
                    break
            except Exception:
                pass
        for _ in range(6):
            page.keyboard.down("ArrowRight")
            time.sleep(0.6)
            page.keyboard.press("Space")
            time.sleep(0.4)
        page.keyboard.up("ArrowRight")
        time.sleep(1.0)
        page.screenshot(path=prefix + "-played.png")
        # 文本（分数/生命/关卡 HUD）
        try:
            txt = page.evaluate("document.body.innerText")
        except Exception:
            txt = ""
        print("TEXT:", " ".join(txt.split())[:400])
        print("ERRORS:", len(errors))
        for e in errors[:5]:
            print("  ", e[:200])
        browser.close()


if __name__ == "__main__":
    main()
