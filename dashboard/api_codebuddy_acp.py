"""CodeBuddy ACP 模型档位配置 API（GET/PUT /api/codebuddy-acp/config）。

配置文件：~/.config/opencode/codebuddy-acp-config.json
- 消费方：opencode 的 codebuddy-acp MCP server（~/.config/opencode/mcp/codebuddy_acp_server.py）
- 语义：两档能力（pro=大任务能力档 / flash=简单任务速度档），每档一个默认免费模型 + 一个收费降级模型
- MCP server 启动及每次调用时热读该文件（mtime 缓存），dashboard 保存即生效，无需重启任何进程

不依赖 server.py 任何符号（纯文件读写），避免热重载快照问题。
"""

import asyncio
import json
import os
import time
from datetime import datetime
from typing import Optional

from fastapi import HTTPException

from dashboard.routes import dashboard_router
from dashboard.schemas import CodebuddyAcpConfigUpdate, CodebuddyAcpAgent

# 与 MCP server 端共用同一固定路径（server 端 CODEBUDDY_ACP_CONFIG 同款，改一处需同步另一处）
CONFIG_PATH = os.path.expanduser("~/.config/opencode/codebuddy-acp-config.json")

# CodeBuddy CLI 模型池（CLI 2.187.0 缓存目录；缓存读不到时作兜底）
# billing: free=登录态额度内 / paid=收费。标注以官方计费为准。
# 注意：缓存才是实时事实源（read_models），此表只在缓存缺失时兜底，新增模型时同步更新。
MODEL_META = [
    {"id": "hy4flash-free",       "vendor": "混元",   "billing": "free", "note": "Hy4 闪模型·真免费(x0.00)"},
    {"id": "hy4flash",            "vendor": "混元",   "billing": "free", "note": "Hy4 闪模型·倍率 x0.03"},
    {"id": "hy4std",              "vendor": "混元",   "billing": "free", "note": "Hy4 标准版·倍率 x0.29"},
    {"id": "hy4-preview",         "vendor": "混元",   "billing": "free", "note": "大任务主力"},
    {"id": "hy4-preview-x",       "vendor": "混元",   "billing": "paid", "note": "收费版（-x 后缀），勿选"},
    {"id": "hy3",                 "vendor": "混元",   "billing": "free", "note": "简单任务主力·真免费"},
    {"id": "hy3-x",               "vendor": "混元",   "billing": "paid", "note": "收费版（-x 后缀），勿选"},
    {"id": "glm-5.4",             "vendor": "智谱",   "billing": "free", "note": "登录态额度·倍率 x0.69"},
    {"id": "glm-5.3",             "vendor": "智谱",   "billing": "free", "note": "登录态额度"},
    {"id": "glm-5.3-flash",       "vendor": "智谱",   "billing": "paid", "note": "收费兜底（次选）"},
    {"id": "glm-5.2",             "vendor": "智谱",   "billing": "free", "note": "登录态额度"},
    {"id": "glm-5.1",             "vendor": "智谱",   "billing": "free", "note": "登录态额度"},
    {"id": "glm-5v-turbo",        "vendor": "智谱",   "billing": "free", "note": "视觉模型"},
    {"id": "minimax-m3.1-flash",  "vendor": "MiniMax", "billing": "free", "note": "闪模型·倍率 x0.08"},
    {"id": "minimax-m3",          "vendor": "MiniMax", "billing": "free", "note": "登录态额度"},
    {"id": "minimax-m2.7",        "vendor": "MiniMax", "billing": "free", "note": "登录态额度"},
    {"id": "kimi-k3.1-pro",       "vendor": "Kimi",   "billing": "free", "note": "倍率 x0.97"},
    {"id": "kimi-k3-1",           "vendor": "Kimi",   "billing": "free", "note": "登录态额度"},
    {"id": "kimi-k2.8-preview",   "vendor": "Kimi",   "billing": "free", "note": "预览版·倍率 x0.77"},
    {"id": "kimi-k2.7",           "vendor": "Kimi",   "billing": "free", "note": "登录态额度"},
    {"id": "kimi-k2.6",           "vendor": "Kimi",   "billing": "free", "note": "登录态额度"},
    {"id": "deepseek-v4-pro",     "vendor": "DeepSeek", "billing": "free", "note": "登录态额度"},
    {"id": "deepseek-v4-flash",   "vendor": "DeepSeek", "billing": "free", "note": "闪模型·倍率 x0.17"},
    {"id": "deepseek-v4.1-flash", "vendor": "DeepSeek", "billing": "paid", "note": "收费兜底（优先）"},
]

BILLING_NOTE = (
    "费用说明：免费模型消耗 CodeBuddy 登录态额度；收费模型（hy3-x / deepseek-v4.1-flash / glm-5.3-flash）"
    "按官方计费扣费。降级=切到收费兜底模型重试，仅在额度耗尽时发生。费率以 CodeBuddy 官方当前计费为准。"
)

DEFAULTS = {
    "pro": {"default_model": "hy4-preview", "fallback_model": "deepseek-v4.1-flash"},
    "flash": {"default_model": "hy3", "fallback_model": "deepseek-v4.1-flash"},
}
AGENT_DEFAULT = {"name": "outsourcer", "enabled": True, "prompt": ""}  # prompt 由 MCP server 端内置默认兜底


_CATALOG_READER_PATH = os.path.expanduser("~/.config/opencode/mcp/codebuddy_catalog.py")
_CATALOG_MOD_CACHE: Optional[tuple] = None   # (reader_mtime, mod)
_CATALOG_ROWS_CACHE: Optional[tuple] = None  # (reader_mtime, storage_sig, rows)


def _safe_mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _load_catalog_module(reader: str):
    global _CATALOG_MOD_CACHE
    reader_mtime = _safe_mtime(reader)
    if reader_mtime <= 0:
        return None, 0.0
    if _CATALOG_MOD_CACHE is not None and _CATALOG_MOD_CACHE[0] == reader_mtime:
        return _CATALOG_MOD_CACHE[1], reader_mtime
    import importlib.util
    spec = importlib.util.spec_from_file_location("codebuddy_catalog", reader)
    if spec is None or spec.loader is None:
        return None, 0.0
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _CATALOG_MOD_CACHE = (reader_mtime, mod)
    return mod, reader_mtime


def _catalog_storage_sig(mod) -> tuple:
    local_storage = getattr(mod, "LOCAL_STORAGE", os.path.expanduser("~/.codebuddy/local_storage"))
    if not os.path.isdir(local_storage):
        return ()
    entries = []
    try:
        with os.scandir(local_storage) as it:
            for entry in it:
                if entry.name.startswith("entry_") and entry.name.endswith(".info"):
                    try:
                        entries.append((entry.name, entry.stat().st_mtime_ns))
                    except OSError:
                        pass
    except OSError:
        return ()
    entries.sort()
    return tuple(entries)


def _read_catalog(refresh: bool = False):
    """从 CLI local_storage 缓存读最细模型目录（id/credits 倍率）。
    个人版无实时 API（CLI 对无 enterpriseId 账号 skip 远端调用，走 fallback 组装落盘），
    缓存即最细数据源；refresh=True 跑一次轻量 CLI 触发刷新（慢，20-90s）。
    credits=0 → 真免费（登录态额度内）；>0 → 收费倍率。读不到回落 MODEL_META 硬编码。
    按脚本与 local_storage 文件 mtime 缓存，避免每次 GET 重新 exec_module + 解析 JSON。"""
    global _CATALOG_ROWS_CACHE
    reader = _CATALOG_READER_PATH
    try:
        mod, reader_mtime = _load_catalog_module(reader)
        if mod is None:
            return MODEL_META
        if refresh:
            rows = mod.refresh()
            sig = _catalog_storage_sig(mod)
            result = rows if rows else MODEL_META
            _CATALOG_ROWS_CACHE = (reader_mtime, sig, result)
            return result
        sig = _catalog_storage_sig(mod)
        if (
            _CATALOG_ROWS_CACHE is not None
            and _CATALOG_ROWS_CACHE[0] == reader_mtime
            and _CATALOG_ROWS_CACHE[1] == sig
        ):
            return _CATALOG_ROWS_CACHE[2]
        rows = mod.read_models()
        result = rows if rows else MODEL_META
        _CATALOG_ROWS_CACHE = (reader_mtime, sig, result)
        return result
    except Exception:
        pass
    return MODEL_META


def _read_config() -> dict:
    """读配置并合并默认值（缺档/缺字段自动补默认，永不返回空壳）。"""
    cfg: dict = {"pro": {}, "flash": {}}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw.get("pro"), dict):
            cfg["pro"] = raw["pro"]
        if isinstance(raw.get("flash"), dict):
            cfg["flash"] = raw["flash"]
        if isinstance(raw.get("agent"), dict):
            cfg["agent"] = raw["agent"]
    except FileNotFoundError:
        pass
    except Exception as e:  # 损坏文件不阻断读取，按默认值兜底
        cfg["_error"] = str(e)
    if isinstance(cfg.get("agent"), dict):
        ag = dict(AGENT_DEFAULT)
        ag["name"] = str(cfg["agent"].get("name") or ag["name"])
        ag["enabled"] = bool(cfg["agent"].get("enabled", True))
        if str(cfg["agent"].get("prompt") or "").strip():
            ag["prompt"] = str(cfg["agent"]["prompt"])
        out_agent = ag
    else:
        out_agent = dict(AGENT_DEFAULT)
    out = {"pro": {}, "flash": {}, "agent": out_agent,
           "configPath": CONFIG_PATH, "billingNote": BILLING_NOTE, "models": MODEL_META}
    for tier in ("pro", "flash"):
        out[tier] = {
            "default_model": str(cfg[tier].get("default_model") or DEFAULTS[tier]["default_model"]),
            "fallback_model": str(cfg[tier].get("fallback_model") or DEFAULTS[tier]["fallback_model"]),
        }
    if "_error" in cfg:
        out["warning"] = "配置文件解析失败，已按默认值兜底: %s" % cfg["_error"]
    return out


@dashboard_router.get("/api/codebuddy-acp/config")
async def api_get_codebuddy_acp_config(refresh: bool = False):
    data = _read_config()
    data["updatedAt"] = (datetime.fromtimestamp(os.path.getmtime(CONFIG_PATH)).isoformat(timespec="seconds")
                         if os.path.exists(CONFIG_PATH) else None)
    data["models"] = (await asyncio.to_thread(_read_catalog, True)
                      if refresh else _read_catalog(refresh=False))
    return data


@dashboard_router.put("/api/codebuddy-acp/config")
async def api_put_codebuddy_acp_config(update: CodebuddyAcpConfigUpdate):
    """保存档位配置。校验：模型名非空且为合法 token（无空白），写文件后 MCP server 热读生效。"""
    def _clean(name: str, field: str) -> str:
        name = (name or "").strip()
        if not name:
            raise HTTPException(status_code=422, detail=field + " 不能为空")
        if any(c.isspace() for c in name):
            raise HTTPException(status_code=422, detail=field + " 含非法空白字符: " + name)
        return name

    agent_payload = None
    if update.agent is not None:
        agent_payload = {
            "name": (update.agent.name or "outsourcer").strip() or "outsourcer",
            "enabled": bool(update.agent.enabled),
            "prompt": str(update.agent.prompt or ""),
        }
    payload = {
        "pro": {
            "default_model": _clean(update.pro.default_model, "pro.default_model"),
            "fallback_model": _clean(update.pro.fallback_model, "pro.fallback_model"),
        },
        "flash": {
            "default_model": _clean(update.flash.default_model, "flash.default_model"),
            "fallback_model": _clean(update.flash.fallback_model, "flash.fallback_model"),
        },
        "updatedAt": datetime.now().isoformat(timespec="seconds"),
    }
    if agent_payload is not None:
        payload["agent"] = agent_payload
    tmp = CONFIG_PATH + ".tmp"
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)  # 原子替换，MCP server 热读不会读到半截文件
    return {"ok": True, "path": CONFIG_PATH, "config": payload, "effective": "MCP server 下次调用热读生效（≤2s）"}
