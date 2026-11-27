#!/usr/bin/env python3
"""
scripts/search.py — 外网搜索 CLI（借鉴 hermes 的 fusion-search 插件设计）

设计来源（hermes `plugins/web/fusion-search` + `agent/web_search_provider.py`）：
  1. **引擎降级链**：DDGS 主路 → 失败/空结果时逐个回退，绝不因为单引擎被拦就整体失败。
  2. **响应契约**：沿用 hermes 的 `{success, data:{web:[{title,url,description,position}]}}`，
     便于以后接 dashboard 或别的调用方时形状不变。
  3. **反爬靠浏览器 TLS 指纹**（`primp`），不是靠 UA 伪装 —— 普通 curl 爬搜索引擎会被
     202 anomaly / captcha 拦掉，primp 模拟 Chrome 指纹后各引擎都能出结果。

关键结论（实测）：
  - plain curl 爬 DDG / Bing / mojeek / searx → 全部被拦
  - ddgs（走 primp 指纹）→ duckduckgo / google / mojeek / brave / startpage / bing 全通
  - Google CSE JSON API 无 key → 403；CSE 页面需 JS 渲染，所以 Playwright 回退是可选增强
    （未装 playwright 时自动跳过，不影响主路）

用法：
  .venv/bin/python scripts/search.py "查询词"                 # 人类可读（默认引擎取全局配置）
  .venv/bin/python scripts/search.py "查询词" --json          # JSON 契约输出
  .venv/bin/python scripts/search.py "查询词" -n 8 --engine google
  .venv/bin/python scripts/search.py "查询词" --chain         # 打印每个引擎的命中情况
  .venv/bin/python scripts/search.py --config                # 看当前生效的全局配置

全局配置（所有会话共用，优先级：命令行 > 配置文件 > 内置默认）：
  ~/.config/search-cli/config.json   ——  {"default_engine": "google", "limit": 5, "retries": 1}
  可用 SEARCH_CONFIG 环境变量指向别的文件。改默认引擎只改这个 JSON，不动代码。

依赖：pip install primp ddgs（playwright 可选）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Dict, List

# 引擎降级链：主路 + 回退。顺序按"被拦概率 / 结果质量"排，改链只改这一行。
# google 实测命中率最高（走 Google wml 端点 + primp 指纹），所以放链首；它偶发限流/超时，
# 靠下面的重试 + 回退兜。
ENGINE_CHAIN = ["google", "duckduckgo", "mojeek", "brave", "startpage", "bing"]
RETRIES_PER_ENGINE = 1  # 单引擎失败后自动重试一次（幂等，纯读）
RETRY_BACKOFF_SECONDS = 1.5

# 全局配置：所有会话共用同一份默认值（默认引擎 / 条数 / 重试）。
# 优先级：命令行参数 > 全局配置 > 内置默认。改配置只改这个 JSON，不动代码。
GLOBAL_CONFIG_PATH = os.environ.get(
    "SEARCH_CONFIG", os.path.expanduser("~/.config/search-cli/config.json")
)
DEFAULT_CONFIG = {"default_engine": "google", "limit": 5, "retries": RETRIES_PER_ENGINE}


def load_config() -> Dict[str, Any]:
    """读全局配置；缺失或损坏时回落到内置默认，绝不抛异常。"""
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(GLOBAL_CONFIG_PATH, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            cfg.update({k: v for k, v in raw.items() if k in DEFAULT_CONFIG})
    except (OSError, ValueError):
        pass
    return cfg


def _norm(raw: Dict[str, Any], position: int) -> Dict[str, Any]:
    """把引擎原始结果规整成 hermes 响应契约的单条形状。"""
    return {
        "title": raw.get("title", "") or "",
        "url": raw.get("href", "") or raw.get("url", "") or "",
        "description": raw.get("body", "") or raw.get("description", "") or "",
        "position": position,
    }


def search_ddgs(query: str, limit: int, engines: List[str], verbose: bool, retries: int = RETRIES_PER_ENGINE) -> Dict[str, Any]:
    """DDGS 主路 + 引擎降级链（每引擎失败重试一次）。返回 hermes 契约的响应 dict。"""
    try:
        from ddgs import DDGS
    except ImportError:
        return {"success": False, "error": "ddgs not installed (pip install primp ddgs)"}

    attempts: List[Dict[str, Any]] = []

    for engine in engines:
        for attempt in range(retries + 1):
            try:
                with DDGS() as ddgs:
                    rows = list(ddgs.text(query, max_results=limit, engine=engine))
                results = [_norm(r, i + 1) for i, r in enumerate(rows)]
                if results:
                    if verbose:
                        print(f"[search] engine={engine} hit={len(results)} attempt={attempt + 1}", file=sys.stderr)
                    return {
                        "success": True,
                        "engine": engine,
                        "query": query,
                        "data": {"web": results},
                        "attempts": attempts,
                    }
                if verbose:
                    print(f"[search] engine={engine} empty attempt={attempt + 1}", file=sys.stderr)
                attempts.append({"engine": engine, "attempt": attempt + 1, "status": "empty"})
            except Exception as exc:  # 单引擎被拦不能拖垮整条链
                if verbose:
                    print(f"[search] engine={engine} fail attempt={attempt + 1}: {exc}", file=sys.stderr)
                attempts.append({"engine": engine, "attempt": attempt + 1, "status": f"error: {exc}"})
            if attempt < retries:
                time.sleep(RETRY_BACKOFF_SECONDS)

    # 可选回退：Playwright 渲染 Google CSE 页面（hermes playwright-google 插件的同款思路）。
    # 未装 playwright 时静默跳过——主路已经够用。
    try:
        import asyncio

        import playwright.async_api  # noqa: F401
    except ImportError:
        return {"success": False, "error": "all engines failed (playwright fallback not installed)", "attempts": attempts}

    cx_id = "935b3402398cb439e"
    try:
        results = asyncio.run(_playwright_cse(query, limit, cx_id))
        if results:
            if verbose:
                print(f"[search] playwright Google CSE hit={len(results)}", file=sys.stderr)
            return {
                "success": True,
                "engine": "google-cse-playwright",
                "query": query,
                "data": {"web": results},
                "attempts": attempts,
            }
    except Exception as exc:
        if verbose:
            print(f"[search] playwright fallback fail: {exc}", file=sys.stderr)
        attempts.append({"engine": "google-cse-playwright", "status": f"error: {exc}"})

    return {"success": False, "error": "all search backends failed", "attempts": attempts}


async def _playwright_cse(query: str, limit: int, cx_id: str) -> List[Dict[str, Any]]:
    """Playwright 渲染 Google CSE 页面抓结果（CSE JSON API 无 key 会 403，只能走页面）。"""
    from playwright.async_api import async_playwright

    results: List[Dict[str, Any]] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"],
        )
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 800},
        )
        page = await context.new_page()
        try:
            await page.goto(f"https://cse.google.com/cse?cx={cx_id}", wait_until="domcontentloaded", timeout=20000)
            box = page.locator('input[type="text"], input[name="search"], input.gsc-input').first
            await box.fill(query)
            await box.press("Enter")
            await page.wait_for_selector(".gsc-webResult, .gs-result", timeout=12000)
            await asyncio.sleep(1.5)

            for item in await page.query_selector_all(".gs-result"):
                a = await item.query_selector("a")
                if not a:
                    continue
                href = await a.get_attribute("href") or ""
                title = (await a.inner_text()).strip()
                snippet = ""
                desc = await item.query_selector(".gsc-snippet, .gs-snippet")
                if desc:
                    snippet = (await desc.inner_text()).strip()
                results.append({"title": title, "url": href, "description": snippet, "position": len(results) + 1})
                if len(results) >= limit:
                    break
        finally:
            await browser.close()

    return results


def main() -> int:
    cfg = load_config()
    ap = argparse.ArgumentParser(description="外网搜索（DDGS 主路 + 引擎降级链 + 可选 Google CSE 回退）")
    ap.add_argument("query", nargs="?", help="搜索词（--config 时可省略）")
    ap.add_argument("-n", "--limit", type=int, default=cfg["limit"], help=f"结果条数（全局配置默认 {cfg['limit']}）")
    ap.add_argument(
        "--engine",
        default="auto",
        help=f"固定引擎（auto = 走降级链，链首取全局配置 default_engine={cfg['default_engine']}）",
    )
    ap.add_argument("--retries", type=int, default=cfg["retries"], help=f"每引擎重试次数（全局配置默认 {cfg['retries']}）")
    ap.add_argument("--json", action="store_true", help="输出 hermes 响应契约 JSON")
    ap.add_argument("--chain", action="store_true", help="把每个引擎的命中情况打到 stderr")
    ap.add_argument("--config", action="store_true", help="打印当前生效的全局配置后退出")
    args = ap.parse_args()

    if args.config:
        print(json.dumps({"path": GLOBAL_CONFIG_PATH, "config": cfg}, ensure_ascii=False, indent=2))
        return 0

    if not args.query:
        ap.error("需要 query（或用 --config 查看全局配置）")

    # auto = 从全局默认引擎起，再按降级链补齐其余引擎
    if args.engine == "auto":
        head = cfg["default_engine"]
        engines = [head] + [e for e in ENGINE_CHAIN if e != head]
    else:
        engines = [args.engine]

    resp = search_ddgs(args.query, args.limit, engines, verbose=args.chain or args.json, retries=args.retries)

    if args.json:
        print(json.dumps(resp, ensure_ascii=False, indent=2))
    elif not resp.get("success"):
        print(f"搜索失败: {resp.get('error')}", file=sys.stderr)
        for a in resp.get("attempts", []):
            print(f"  {a['engine']}: {a['status']}", file=sys.stderr)
    else:
        print(f"engine={resp['engine']} query={args.query}")
        for r in resp["data"]["web"]:
            print(f"{r['position']}. {r['title']}")
            print(f"   {r['url']}")
            if r["description"]:
                print(f"   {r['description'][:200]}")

    return 0 if resp.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())
