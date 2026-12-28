"""CodeBuddy CLI 凭据只读同步模块。

- 仅保留 CodeBuddy CLI 凭据只读同步（sync_codebuddy_token / codebuddy_sync_loop），
  model-proxy 转发逻辑已下线。
- codebuddy_logger 按 name 全局单例（root-propagating logger），写入主日志。
"""

import asyncio
import base64
import json
import logging
import os
import time
from pathlib import Path

codebuddy_logger = logging.getLogger("gateway.codebuddy")


# ── CodeBuddy CLI 凭据只读同步（secrets.json 槽1）───────────────────────────
# 背景（2026-10-25 事故）：8084 全线 401，但 secrets.json 槽1 的 codebuddy_token
# JWT `exp` 还剩 32 天。根因是**凭据来源分裂**：CodeBuddy 账号的现役 accessToken /
# refreshToken 由 CodeBuddy CLI 持有并回写它自己的 auth 文件；secrets.json 里那份
# 是**被 CLI 登录轮换掉的旧凭据**——JWT 的 `exp` 未过期 ≠ 上游仍接受。
# crack_daily 只按 JWT `exp` 判定"无需刷新"，所以故障静默持续。
#
# 铁律（与 gateways/nous.py 同构，勿改成"代理自己刷新"）：
# - CodeBuddy 的 refreshToken 是**单次使用 + 轮换**的（见 docs/codebuddy.md §6）。
#   代理若自己去调刷新端点，等于和 CLI 抢同一条刷新链：任一侧消费后另一侧立即作废，
#   结果是 8084 与 CLI 谁后谁坏，故障更难查。
# - 因此这里**只读同步**：CLI auth 文件 → secrets.json 槽1，永不触发刷新、
#   永不写 CLI 的 auth 文件（CLI 是该文件唯一写入者）。
#
# 同步策略：60s 一轮；token 变化才写 secrets.json（避免无谓热重载）；
# token 已过期则不写（保留最后有效值）并告警"续期归 CLI"。

CODEBUDDY_AUTH_FILE_ENV = "CODEBUDDY_AUTH_FILE"        # 显式覆盖路径（调试/异机部署）
CODEBUDDY_SYNC_INTERVAL_SECONDS = 60                   # 同步周期
CODEBUDDY_TOKEN_WARN_SECONDS = 24 * 3600               # 剩余 < 1 天 → 提醒（续期归 CLI）

# Linux LXC（本机）与 Windows Server 两套部署的 CodeBuddy CLI 凭据落点。
_CODEBUDDY_AUTH_FILE_CANDIDATES = (
    "/root/.local/share/CodeBuddyExtension/Data/Public/auth/Tencent-Cloud.coding-copilot.info",
    ".local/share/CodeBuddyExtension/Data/Public/auth/Tencent-Cloud.coding-copilot.info",
    "AppData/Local/CodeBuddyExtension/Data/Public/auth/Tencent-Cloud.coding-copilot.info",
)

# 同一类告警只说一次，避免 60s 一轮刷满日志（nous 同步器没做，这里补上）。
_CODEBUDDY_SYNC_LAST_NOTICE = {"key": ""}


def _codebuddy_notice(key: str, message: str) -> None:
    """同类告警去重：key 变化才写日志。"""
    if _CODEBUDDY_SYNC_LAST_NOTICE["key"] == key:
        return
    _CODEBUDDY_SYNC_LAST_NOTICE["key"] = key
    codebuddy_logger.warning(message)


def _codebuddy_auth_file() -> Path | None:
    """定位 CodeBuddy CLI 凭据文件；显式 env 优先，其次候选路径探测。"""
    env_path = os.environ.get(CODEBUDDY_AUTH_FILE_ENV, "").strip()
    if env_path:
        p = Path(env_path)
        return p if p.is_file() else None
    for rel in _CODEBUDDY_AUTH_FILE_CANDIDATES:
        for base in (Path.home(), Path("/root")):
            p = base / rel
            if p.is_file():
                return p
    return None


def _jwt_claims(token: str) -> dict:
    """解 JWT payload（不校验签名，只读元数据）；失败返回 {}。"""
    try:
        parts = (token or "").split(".")
        if len(parts) < 2:
            return {}
        pad = "=" * (-len(parts[1]) % 4)
        raw = base64.urlsafe_b64decode(parts[1] + pad)
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _jwt_exp(token: str) -> float:
    """JWT exp（epoch 秒）；无法解析返回 -1。"""
    exp = _jwt_claims(token).get("exp")
    try:
        return float(exp)
    except (TypeError, ValueError):
        return -1.0


def sync_codebuddy_token(secrets_path: Path | None = None) -> bool:
    """只读同步一次：CodeBuddy CLI auth 文件 → secrets.json 槽1。

    返回 True 表示 secrets.json 槽1 当前持有一份未过期的 CLI token。
    永不调用任何刷新端点，永不写 CLI 的 auth 文件。

    secrets_path 可显式指定（测试/异机部署用）；默认走 config_store.SECRETS_PATH。
    注：save_secrets 的路径是定义期绑定的默认参数，故必须显式传路径才能被注入覆盖。
    """
    from config_store import load_secrets, save_secrets  # 延迟导入，避免启动期循环

    auth_file = _codebuddy_auth_file()
    if auth_file is None:
        _codebuddy_notice(
            "no-file",
            f"codebuddy-sync: 未找到 CodeBuddy CLI 凭据文件（候选 {_CODEBUDDY_AUTH_FILE_CANDIDATES}；"
            f"可用 {CODEBUDDY_AUTH_FILE_ENV} 指定）——8084 将继续用 secrets.json 里的旧值",
        )
        return False

    try:
        auth = (json.loads(auth_file.read_text(encoding="utf-8")) or {}).get("auth") or {}
    except Exception as e:
        _codebuddy_notice(f"read-error:{e}", f"codebuddy-sync: 读 CLI 凭据文件失败: {e}")
        return False

    access = auth.get("accessToken") or ""
    refresh = auth.get("refreshToken") or ""
    if not access:
        _codebuddy_notice("no-token", "codebuddy-sync: CLI 凭据文件无 accessToken"
                                      "（CLI 未登录？需重跑 codebuddy 登录）")
        return False

    exp = _jwt_exp(access)
    ttl = exp - time.time()
    if exp <= 0 or ttl <= 0:
        _codebuddy_notice(
            "expired",
            "codebuddy-sync: CLI accessToken 已过期——续期归 CodeBuddy CLI 自身"
            "（代理不刷新，secrets 保留最后有效值）。请在 CLI 侧重跑登录",
        )
        return False
    if ttl < CODEBUDDY_TOKEN_WARN_SECONDS:
        _codebuddy_notice(
            f"soon:{int(ttl // 3600)}",
            f"codebuddy-sync: CLI accessToken 剩余 {int(ttl // 3600)}h，即将到期——"
            f"CLI 会在自己的生命周期里续期；若 CLI 长期不运行，8084 会随之失效",
        )
    r_exp = _jwt_exp(refresh)
    if r_exp > 0 and r_exp - time.time() <= 0:
        _codebuddy_notice("refresh-expired", "codebuddy-sync: CLI refreshToken 已过期——"
                                             "CLI 将无法静默续期，需要人工重跑登录")

    uid = _jwt_claims(access).get("sub") or ""
    secrets = load_secrets(secrets_path) if secrets_path is not None else load_secrets()
    changed = []
    if secrets.get("codebuddy_token") != access:
        secrets["codebuddy_token"] = access
        changed.append("codebuddy_token")
    if refresh and secrets.get("codebuddy_refresh_token") != refresh:
        secrets["codebuddy_refresh_token"] = refresh
        changed.append("codebuddy_refresh_token")
    if uid and secrets.get("codebuddy_uid") != uid:
        old_uid = secrets.get("codebuddy_uid") or ""
        if old_uid:
            _codebuddy_notice(
                f"uid-switch:{uid}",
                f"codebuddy-sync: CLI 登录账号({uid})与 secrets 槽1 原账号({old_uid})不同——"
                f"8084 改用 CLI 现役账号，槽1 的 nickname 标签（{secrets.get('codebuddy_nickname','')}）"
                f"可能已对不上，请到 dashboard 核对",
            )
        secrets["codebuddy_uid"] = uid
        changed.append("codebuddy_uid")

    if changed:
        if secrets_path is not None:
            save_secrets(secrets, secrets_path)
        else:
            save_secrets(secrets)
        _CODEBUDDY_SYNC_LAST_NOTICE["key"] = ""  # 状态变化后允许重新告警
        codebuddy_logger.info(
            f"codebuddy-sync: secrets.json 槽1 已从 CLI 凭据同步 ({', '.join(changed)}) "
            f"| token 剩余 {int(ttl // 3600)}h | 来源 {auth_file}"
        )
    return True


async def codebuddy_sync_loop() -> None:
    """后台定时同步循环（lifespan 注册，60s 周期）。只读，不触发刷新。"""
    while True:
        try:
            await asyncio.to_thread(sync_codebuddy_token)
        except Exception as e:
            codebuddy_logger.warning(f"codebuddy-sync: 同步异常: {e}")
        await asyncio.sleep(CODEBUDDY_SYNC_INTERVAL_SECONDS)
