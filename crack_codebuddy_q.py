#!/usr/bin/env python3
"""crack_codebuddy_q.py — CodeBuddy 额度查询 + 签到（成长计划）模块。

数据来源（全部经本机 token 实测通过）：
- 额度：POST /billing/meter/get-user-resource  → 返回各资源包（credits）的容量/已用/剩余/周期
- 用量通知：POST /v2/billing/meter/get-dosage-notify → dosageNotifyCode（0=无告警，无明细字段）
- 请求级用量：POST /billing/meter/get-user-request-usage → 每次请求扣费明细
- 账号：GET /v2/accounts → uid / nickname
- 签到（Buddy加油站，每日 100 积分，2026-10-10 本机实测）：
    POST /v2/billing/meter/checkin-activity-status → 签到状态（连续天数/当日积分/赛季）
    POST /v2/billing/meter/checkin-status          → 旧部署兜底（active=false 表示非本端点）
    POST /v2/billing/meter/daily-checkin          → 领取当日签到积分
- 成长计划：
    GET  /v2/activity/growth/profile            → 成长等级/完成数
    GET  /v2/activity/growth/tasks              → 任务列表（reward_credit / accept_status）
    GET  /activity/growth/streak                → 连续打卡天数（7/14/28 天档位）
    GET  /activity/growth/energy                → 能量余额
    POST /activity/growth/tasks/accept          → 接受任务 {task_codes:[...]}
    POST /activity/growth/tasks/{code}/claim    → 领取任务奖励

**WorkBuddy / CodeBuddy 共用同一套用户体系**：`codebuddy_token` 这一个 accessToken 在
copilot.tencent.com / www.workbuddy.cn / www.codebuddy.cn 三个域上都能直接调签到接口，
返回同一份 uid/积分数据（已实测三者响应完全一致），无需另存 WorkBuddy 凭据。

**`User-Agent: WorkBuddy` 是必需头**：额度类接口（`/billing/meter/get-user-resource` 等）
缺失该头时返回 403 `code=10085 请求不合法`；签到/账号/成长类裸 Bearer 也能通。
故 `_call()` 统一带上 UA（对其他端点无害，已逐个实测）。

endpoint：默认 https://copilot.tencent.com（本机 CLI endpoint），失败自动换 https://www.codebuddy.ai。
依赖：标准库 + httpx（trust_env=False）。
"""
from __future__ import annotations

import base64
import datetime
import json
import logging
from pathlib import Path

import httpx

logger = logging.getLogger("crack_codebuddy_q")

# ── endpoint 候选（本机 local_storage 确认 CLI 用 copilot.tencent.com）──
BASE_URLS = ["https://copilot.tencent.com", "https://www.codebuddy.ai"]

# 复用本模块已确认可用的路径
API_ACCOUNTS = "/v2/accounts"
API_DOSAGE_NOTIFY = "/v2/billing/meter/get-dosage-notify"
API_USER_RESOURCE = "/billing/meter/get-user-resource"
API_USER_REQUEST_USAGE = "/billing/meter/get-user-request-usage"
API_GROWTH_PROFILE = "/v2/activity/growth/profile"
API_GROWTH_TASKS = "/v2/activity/growth/tasks"
API_GROWTH_TASKS_ACCEPT = "/activity/growth/tasks/accept"
API_GROWTH_STREAK = "/activity/growth/streak"
API_GROWTH_ENERGY = "/activity/growth/energy"

# ── 签到（Buddy加油站）───────────────────────────────────────────────────────
# 与 WorkBuddy 共用用户体系：同一个 accessToken 在三个域上都能用（已实测响应一致）。
# 与上面的额度接口分开定义 base 列表：签到只在国内三域上验证过，不去打扰国际站。
CHECKIN_BASE_URLS = ["https://copilot.tencent.com",
                     "https://www.workbuddy.cn",
                     "https://www.codebuddy.cn"]
API_CHECKIN_STATUS = "/v2/billing/meter/checkin-activity-status"
API_CHECKIN_STATUS_LEGACY = "/v2/billing/meter/checkin-status"
API_DAILY_CHECKIN = "/v2/billing/meter/daily-checkin"
# 重复签到的业务码：实测 HTTP 400 + {"code":10001,"msg":"今天已签到，请明天再来"}
CHECKIN_ALREADY_CODE = 10001


def _jwt_exp(token: str):
    """解析 JWT payload 的 exp，返回 datetime 或 None（参考 crack_common._jwt_exp）。"""
    try:
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        exp = json.loads(base64.urlsafe_b64decode(p)).get("exp")
        return datetime.datetime.fromtimestamp(exp) if exp else None
    except Exception:
        logger.debug("crack_codebuddy_q: 无法解析 JWT exp", exc_info=True)
        return None


def _fmt(dt) -> str | None:
    """datetime -> 'YYYY-MM-DD HH:MM:SS'（与后端字段格式一致），None 保持 None。"""
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None


_DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


def _new_client() -> httpx.Client:
    return httpx.Client(trust_env=False, timeout=_DEFAULT_TIMEOUT)


def _call(method: str, path: str, token: str, body: dict | None = None,
          params: dict | None = None,
          bases: list[str] | None = None) -> tuple[str, dict, int]:
    """按 bases 顺序尝试调用，返回 (base_url, json, http_status)。

    首 base 若连接失败/401/404/超时则换下一个；全部失败抛异常。
    bases 缺省用 BASE_URLS（额度类）；签到类传 CHECKIN_BASE_URLS。
    """
    # ⚠️ User-Agent 必须发：`/billing/meter/get-user-resource` 等额度类接口缺失该头时
    # 返回 403 {"code":10085,"msg":"请求不合法"}（实测：其他端点裸 Bearer 也能通，
    # 唯独额度类要 UA）。缺它会让 dashboard 额度区一直报错。
    errors: list[str] = []
    with _new_client() as client:
        for base in (bases or BASE_URLS):
            try:
                headers = {"Authorization": f"Bearer {token}",
                           "User-Agent": "WorkBuddy"}
                kwargs = {"params": params, "headers": headers}
                if body is not None:
                    headers["Content-Type"] = "application/json"
                    kwargs["json"] = body
                resp = getattr(client, method.lower())(base + path, **kwargs)
                try:
                    data = resp.json()
                except Exception:
                    logger.debug("crack_codebuddy_q: 非 JSON 响应，回退 raw 文本", exc_info=True)
                    data = {"raw": resp.text[:200]}
                if resp.status_code in (401, 403, 404) or isinstance(data, dict) and data.get("code") in (401, 404, 12403):
                    # 该 base 不认此 token（如 www.codebuddy.ai 对 IOA token 直接 401）
                    errors.append(f"{base}{path} -> HTTP {resp.status_code}: {str(data)[:120]}")
                    continue
                return base, data, resp.status_code
            except Exception as e:  # 网络/DNS/超时等
                errors.append(f"{base}{path} -> {type(e).__name__}: {str(e)[:120]}")
                continue
    # 汇总每个 base 的失败原因而不是只报最后一个：曾出现"最后一个 base 超时"把
    # 前面 base 的 403 code=10085（缺 UA 的真因）整个盖掉，排查时被误导成网络问题。
    raise RuntimeError(f"all endpoints failed for {path}: " + " | ".join(errors))


# ── 额度 ──
def codebuddy_quota(token: str) -> list:
    """CodeBuddy 资源包额度明细（credits，口径 = **当前计费周期**）。

    响应结构：{data:{Response:{Data:{Accounts:[...]}}}}

    上游每个资源包有两套口径字段，**混用会算出自相矛盾的数字**（已实测踩坑）：
      - `CapacitySize / CapacityRemain / CapacityUsed` —— 资源包**终身**累计
        （例：CapacitySize=500、CapacityUsed=0、CapacityRemain=500，整包没被动过）
      - `CycleCapacitySize / CycleCapacityRemain / CycleCapacityUsed` —— **当前周期**
        （例：Size=500、Used=256、Remain=243.59，本周期已用一半）
    旧实现取 limit/remain 用终身字段、used 用周期字段，dashboard 于是显示
    "256 / 500（剩 500）"——已用量超过剩余量，完全不可读。

    现统一取 Cycle*（配 CycleStartTime/CycleEndTime，正好是 dashboard 算
    "使用速度 / 约 N 天耗尽"所需的同一口径），并优先用 *Precise 变体（浮点精确值，
    UsedPrecise + RemainPrecise = SizePrecise）；缺省才回落到终身字段。
    """
    _, data, _ = _call("POST", API_USER_RESOURCE, token, body={})
    if not data or data.get("code") != 0:
        return [{"error": str(data)[:200]}]
    accounts = (data.get("data", {}).get("Response", {}).get("Data", {})).get("Accounts", []) or []
    packs = []
    for a in accounts:
        # 口径：先周期（含精确变体），再终身兜底。两套字段绝不混用。
        def _pick(*keys):
            for k in keys:
                v = a.get(k)
                if v is not None:
                    return v
            return None
        # 上游把数字当**字符串**下发（"500" / "256.40999988"），且 *Precise 带浮点噪声。
        # 这里转成真数字并抹掉精度毛刺（如 256.40999988 → 256.41），否则
        # used + remain ≠ limit，任何算术校验或跨语言消费都会踩坑。
        def _num(*keys):
            v = _pick(*keys)
            if v is None or v == "":
                return None
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return int(f) if f.is_integer() else round(f, 2)
        packs.append({
            "name": a.get("PackageName") or a.get("ProductName") or "积分包",
            "limit": _num("CycleCapacitySizePrecise", "CycleCapacitySize", "CapacitySizePrecise", "CapacitySize"),
            "used": _num("CycleCapacityUsedPrecise", "CycleCapacityUsed", "CapacityUsedPrecise", "CapacityUsed"),
            "remain": _num("CycleCapacityRemainPrecise", "CycleCapacityRemain", "CapacityRemainPrecise", "CapacityRemain"),
            "unit": a.get("CapacityUnit") or "credits",
            "cycleStart": a.get("CycleStartTime"),
            "expireAt": a.get("CycleEndTime"),
            "product": a.get("SubProductName") or a.get("ProductName"),
            "dealName": a.get("DealName"),
        })
    return packs


# ── 签到 / 成长计划 ──
def codebuddy_checkin_status(token: str) -> dict:
    """Buddy加油站 每日签到状态（纯查询，不产生副作用）。

    端点选择有一个坑：activity-status 与旧版 checkin-status **都返回 HTTP 200 + code=0**，
    区分靠的是 body 里的 data.active（实测旧端点 active=false 且所有数值全 0）。
    所以回退判据必须是 active，不能照抄"仅 404/405 才回退"的通用写法——
    那样会在旧部署上永远读到全 0 的死端点，还以为"今天没签到"从而重复领取。
    """
    errors = []
    for path in (API_CHECKIN_STATUS, API_CHECKIN_STATUS_LEGACY):
        try:
            base, data, http = _call("POST", path, token, body={}, bases=CHECKIN_BASE_URLS)
        except Exception as e:
            errors.append(f"{path}: {e}")
            continue
        d = (data or {}).get("data") or {}
        if not d.get("active"):
            errors.append(f"{path}: active=false")
            continue
        return {
            "endpoint": f"{base}{path}",
            "checkedIn": d.get("today_checked_in") in (True, 1),
            "credits": d.get("today_credit"),       # 当日实际到账
            "dailyCredit": d.get("daily_credit"),   # 当日应得（未签到时也是 100）
            "streakDays": d.get("streak_days"),
            "streakBonusCredit": d.get("streak_bonus_credit"),
            "totalCredits": d.get("total_credits"),  # ⚠️ 赛季内累计，不是终身余额
            "season": d.get("season"),
            "seasonStart": d.get("start_time"),
            "seasonEnd": d.get("end_time"),
            "themeName": d.get("theme_name"),
            "checkinDates": d.get("checkin_dates"),
            "weekCheckinDays": d.get("week_checkin_days"),
            "weekProgress": d.get("week_progress"),
        }
    raise RuntimeError("签到状态查询失败（活动可能已下线）: " + "; ".join(errors))


def codebuddy_claim_checkin(token: str) -> dict:
    """领取当日签到积分。幂等：已签到时返回 ok=True / already=True。

    实测重复领取 = HTTP 400 + {"code":10001,"msg":"今天已签到，请明天再来"}，
    这是成功语义而非错误——crack_daily 重试不会因此判失败。
    """
    base, data, http = _call("POST", API_DAILY_CHECKIN, token, body={}, bases=CHECKIN_BASE_URLS)
    code = (data or {}).get("code")
    msg = str((data or {}).get("msg") or "")
    already = code == CHECKIN_ALREADY_CODE or "已签到" in msg or "already checked" in msg.lower()
    ok = already or (http == 200 and code in (None, 0))
    d = (data or {}).get("data") or {}
    return {"ok": ok, "already": already, "code": code, "msg": msg, "http": http,
            "base": base, "credits": d.get("today_credit") or d.get("credit"),
            "streakDays": d.get("streak_days")}


def codebuddy_checkin(token: str) -> dict:
    """CodeBuddy 签到/成长状态（dashboard 展示用）。

    checkedIn / credits 直接来自真实的签到状态接口（不是成长计划的代理指标），
    成长计划数据作为附加字段带上。
    """
    result = {"enabled": True, "checkedIn": False, "credits": None, "message": ""}
    errors = []

    try:
        result.update(codebuddy_checkin_status(token))
        result["message"] = (
            f"Buddy加油站每日签到（{'已签到' if result['checkedIn'] else '今日未签'}，"
            f"连续 {result.get('streakDays')} 天，当日 {result.get('credits')} 积分，"
            f"赛季 {result.get('season')} {result.get('seasonStart')}~{result.get('seasonEnd')}）。")
    except Exception as e:
        errors.append(f"checkin: {e}")

    # 成长 profile（附加信息，失败不影响签到展示）
    try:
        _, profile, _ = _call("GET", API_GROWTH_PROFILE, token)
        p = (profile or {}).get("data", {}) or {}
        result["level"] = p.get("level_name") or p.get("level")
        result["completedTasks"] = p.get("completed")
        result["totalTasks"] = p.get("total")
    except Exception as e:
        errors.append(f"profile: {e}")

    # streak（连续打卡，成长体系口径）
    try:
        _, streak, _ = _call("GET", API_GROWTH_STREAK, token)
        s = ((streak or {}).get("data", {}) or {}).get("streak", {}) or {}
        result["growthStreakDays"] = s.get("days")
        result["growthStreakNextTier"] = s.get("next_tier")
        result["growthStreakNextTierRemaining"] = s.get("next_tier_remaining")
    except Exception as e:
        errors.append(f"streak: {e}")

    # 任务列表（可领取积分）
    claimable = []
    try:
        _, tasks, _ = _call("GET", API_GROWTH_TASKS, token)
        for t in ((tasks or {}).get("data", {}) or {}).get("tasks", []) or []:
            if t.get("accept_status") in ("accepted", "in_progress", "completed") and t.get("has_reward"):
                claimable.append({"task_code": t.get("task_code"),
                                  "title": t.get("title"),
                                  "reward_credit": t.get("reward_credit"),
                                  "status": t.get("accept_status")})
        result["claimableTasks"] = claimable
        result["claimableCredit"] = sum((c.get("reward_credit") or 0) for c in claimable)
    except Exception as e:
        errors.append(f"tasks: {e}")

    if errors:
        result["message"] += "（部分接口异常：" + "; ".join(errors) + "）"
    return result


# ── 领取任务奖励（签到动作，非 status 必需）──
def codebuddy_claim_task(token: str, task_code: str) -> dict:
    """领取成长计划某个任务的积分奖励。task_code 需先处于可领取状态。"""
    _, data, status = _call("POST", f"/activity/growth/tasks/{task_code}/claim", token, body={})
    return {"task_code": task_code, "http": status, "code": data.get("code"),
            "msg": data.get("msg"), "data": data.get("data")}


# ── 统一状态入口 ──
def codebuddy_status(token: str, refresh_token: str = "") -> dict:
    """CodeBuddy 完整状态：额度 + 签到 + token 有效期 + 账号信息。

    返回结构（与 crack_common.CRACK_STATUS_HANDLERS 兼容）：
      {
        "quota":   [ {"name", "limit", "used", "expireAt", ...} ],
        "checkin": {"enabled", "checkedIn", "credits", "message", ...},
        "refresh": {"tokenExpireAt", "refreshExpireAt"},
        "extra":   {"nickname", "uid", "requestUsageDays", ...}
      }
    """
    result = {"quota": [], "checkin": {}, "refresh": {}, "extra": {}}
    if not token:
        return result

    try:
        result["quota"] = codebuddy_quota(token)
    except Exception as e:
        result["quota"] = [{"error": str(e)[:200]}]

    try:
        result["checkin"] = codebuddy_checkin(token)
    except Exception as e:
        result["checkin"] = {"enabled": False, "checkedIn": False,
                             "message": f"CodeBuddy 签到状态查询失败: {str(e)[:200]}"}

    # token 有效期（JWT exp；本机 auth 文件另有 expiresAt=exp*1000 对齐）
    exp = _jwt_exp(token)
    result["refresh"] = {
        "tokenExpireAt": _fmt(exp),
        "refreshExpireAt": None,   # 刷新接口未实测（避免轮换 token 影响现有登录态）
    }

    # 账号信息
    try:
        _, acct, _ = _call("GET", API_ACCOUNTS, token)
        accts = ((acct or {}).get("data", {}) or {}).get("accounts", []) or []
        if accts:
            a = accts[0]
            result["extra"].update({
                "nickname": a.get("nickname"),
                "uid": a.get("uid"),
                "uin": a.get("uin"),
                "accountType": a.get("type"),
            })
        else:
            result["extra"]["accounts"] = []
    except Exception as e:
        result["extra"]["accountsError"] = str(e)[:200]

    # 用量通知状态（get-dosage-notify：dosageNotifyCode=0 表示无用量告警）
    try:
        _, dn, _ = _call("POST", API_DOSAGE_NOTIFY, token, body={})
        d = (dn or {}).get("data", {}) or {}
        result["extra"]["dosageNotifyCode"] = d.get("dosageNotifyCode")
    except Exception:
        logger.debug("crack_codebuddy_q: 用量通知状态查询失败（可选）", exc_info=True)

    return result


if __name__ == "__main__":
    import sys
    root = Path(__file__).resolve().parent
    secrets_path = root / "secrets.json"
    if not secrets_path.exists():
        print("secrets.json not found:", secrets_path)
        sys.exit(1)
    secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    tk = secrets.get("codebuddy_token", "")
    rk = secrets.get("codebuddy_refresh_token", "")
    if not tk:
        print("codebuddy_token 未配置")
        sys.exit(1)
    print(f"token 前 8 位: {tk[:8]}... (len={len(tk)})")
    out = codebuddy_status(tk, rk)
    print(json.dumps(out, ensure_ascii=False, indent=2))
