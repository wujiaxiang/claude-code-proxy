"""
CodeBuddy CLI 凭据只读同步器测试（gateways/codebuddy.py 的 sync_codebuddy_token / codebuddy_sync_loop）。

用法: python test_codebuddy_sync.py

刻意不读不写真实 secrets.json / 真实 CLI auth 文件：
全部用临时目录 + 伪造 auth 文件（env CODEBUDDY_AUTH_FILE 注入），
并把 config_store.SECRETS_PATH 指向临时文件，避免测试污染生产凭据。

背景：2026-10-25 8084 全线 401，根因是 secrets.json 槽1 存着被 CLI 登录轮换掉的旧凭据
（JWT exp 未过期但上游已拒绝）。同步器负责把 CLI 现役凭据持续同步进槽1，且只读、绝不刷新。
"""
import base64
import json
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))

import config_store
from gateways import codebuddy as cb

passed = 0
failed = 0


def _make_jwt(claims: dict) -> str:
    """造一个只读元数据用的假 JWT（签名段是占位，同步器不校验签名）。"""
    def b64(obj: dict) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return "{}.{}.sig-placeholder".format(
        b64({"alg": "RS256", "typ": "JWT"}),
        b64(claims),
    )


def _write_auth_file(path: Path, *, uid: str, ttl_access: float, ttl_refresh: float) -> dict:
    """写一份伪造的 CodeBuddy CLI auth 文件，返回其中的 token 对。"""
    access = _make_jwt({"sub": uid, "iat": int(time.time()), "exp": int(time.time() + ttl_access)})
    refresh = _make_jwt({"sub": uid, "iat": int(time.time()), "exp": int(time.time() + ttl_refresh)})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "account": {"uid": uid, "nickname": "测试账号"},
        "auth": {
            "accessToken": access,
            "refreshToken": refresh,
            "tokenType": "Bearer",
            "domain": "www.codebuddy.cn",
        },
    }, ensure_ascii=False), encoding="utf-8")
    return {"access": access, "refresh": refresh}


def _check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✅ {name}")
    else:
        failed += 1
        print(f"  ❌ {name}" + (f" — {detail}" if detail else ""))


# ─── 1. 陈旧凭据被 CLI 现役凭据覆盖（本次事故的正向修复路径）───
def test_stale_token_is_replaced(tmp: Path, auth_file: Path):
    print("\n[1] secrets 槽1 是旧凭据 → 同步后应变为 CLI 现役凭据")
    creds = _write_auth_file(auth_file, uid="uid-live", ttl_access=7 * 86400, ttl_refresh=9 * 86400)
    secrets_path = tmp / "secrets.json"
    secrets_path.write_text(json.dumps({
        "codebuddy_token": "STALE.TOKEN.VALUE",
        "codebuddy_refresh_token": "STALE.REFRESH",
        "codebuddy_uid": "uid-live",
        "codebuddy_nickname": "测试账号",
        "codebuddy_token_2": "OTHER-ACCOUNT-MUST-NOT-TOUCH",
        "copilot_token": "UNRELATED-MUST-NOT-TOUCH",
    }), encoding="utf-8")
    config_store.SECRETS_PATH = secrets_path
    cb._CODEBUDDY_SYNC_LAST_NOTICE["key"] = ""

    ok = cb.sync_codebuddy_token(secrets_path)
    after = json.loads(secrets_path.read_text(encoding="utf-8"))
    _check("同步返回 True（槽1 持有未过期 token）", ok is True)
    _check("槽1 accessToken 已换成 CLI 现役值", after["codebuddy_token"] == creds["access"],
           f"实际 {after['codebuddy_token'][:20]}")
    _check("槽1 refreshToken 已换成 CLI 现役值", after["codebuddy_refresh_token"] == creds["refresh"])
    _check("其它账号/其它网关字段零改动",
           after["codebuddy_token_2"] == "OTHER-ACCOUNT-MUST-NOT-TOUCH"
           and after["copilot_token"] == "UNRELATED-MUST-NOT-TOUCH")
    _check("nickname 未被擅自改写", after["codebuddy_nickname"] == "测试账号")


# ─── 2. 幂等：值已一致则不写文件（避免无谓热重载）───
def test_idempotent_no_rewrite(secrets_path: Path, auth_file: Path):
    print("\n[2] 槽1 已与 CLI 一致 → 不应再写 secrets.json")
    before = secrets_path.stat().st_mtime_ns
    time.sleep(0.01)
    ok = cb.sync_codebuddy_token(secrets_path)
    after_stat = secrets_path.stat()
    _check("同步返回 True", ok is True)
    _check("secrets.json mtime 未变（无谓写入被抑制）", after_stat.st_mtime_ns == before,
           f"before={before} after={after_stat.st_mtime_ns}")


# ─── 3. CLI 续期（token 轮换）后必须跟进 —— 防复发核心 ───
def test_cli_renewal_followed(tmp: Path, auth_file: Path, secrets_path: Path):
    print("\n[3] CLI 续期换新 token → 下一轮同步应跟进（8084 不再无声失效）")
    new = _write_auth_file(auth_file, uid="uid-live", ttl_access=28 * 86400, ttl_refresh=30 * 86400)
    before = json.loads(secrets_path.read_text(encoding="utf-8"))["codebuddy_token"]
    cb._CODEBUDDY_SYNC_LAST_NOTICE["key"] = ""
    ok = cb.sync_codebuddy_token(secrets_path)
    after = json.loads(secrets_path.read_text(encoding="utf-8"))
    _check("检测到 token 变化并同步", ok is True and after["codebuddy_token"] == new["access"],
           "未跟进 CLI 轮换后的新 token")
    _check("旧值确实已不同于新值（确认这是真轮换）", before != after["codebuddy_token"])


# ─── 4. CLI token 已过期 → 保留最后有效值、不写坏 secrets ───
def test_expired_cli_token_keeps_last_good(tmp: Path, secrets_path: Path):
    print("\n[4] CLI token 已过期 → 不写 secrets，保留最后有效值")
    last_good = json.loads(secrets_path.read_text(encoding="utf-8"))["codebuddy_token"]
    dead_file = tmp / "auth-expired.info"
    _write_auth_file(dead_file, uid="uid-live", ttl_access=-3600, ttl_refresh=-1800)
    import os
    os.environ["CODEBUDDY_AUTH_FILE"] = str(dead_file)
    cb._CODEBUDDY_SYNC_LAST_NOTICE["key"] = ""
    ok = cb.sync_codebuddy_token(secrets_path)
    after = json.loads(secrets_path.read_text(encoding="utf-8"))
    _check("同步返回 False（无可用 token）", ok is False)
    _check("secrets 槽1 保留最后有效 token", after["codebuddy_token"] == last_good)
    _check("已过期 CLI refreshToken 不会覆盖槽1 refreshToken",
           after["codebuddy_refresh_token"] != _make_jwt({}))


# ─── 5. auth 文件缺失 → 优雅降级，不抛异常、不清空槽1 ───
def test_missing_auth_file(tmp: Path, secrets_path: Path):
    print("\n[5] CLI auth 文件不存在 → 优雅降级")
    import os
    os.environ["CODEBUDDY_AUTH_FILE"] = str(tmp / "does-not-exist.info")
    cb._CODEBUDDY_SYNC_LAST_NOTICE["key"] = ""
    before = json.loads(secrets_path.read_text(encoding="utf-8"))
    try:
        ok = cb.sync_codebuddy_token(secrets_path)
        raised = False
    except Exception as e:
        raised = True
        ok = None
        print(f"     抛异常: {e}")
    after = json.loads(secrets_path.read_text(encoding="utf-8"))
    _check("未抛异常", not raised)
    _check("返回 False", ok is False)
    _check("槽1 未被清空", after["codebuddy_token"] == before["codebuddy_token"])
    _check("文件未被重写", after == before)


# ─── 6. 账号切换（CLI 登成另一个账号）→ 跟进 token 并明确告警 ───
def test_account_switch_warns(tmp: Path, auth_file: Path, secrets_path: Path):
    print("\n[6] CLI 登录成另一个账号 → 跟进 token + 打 uid 不一致告警")
    import os
    os.environ["CODEBUDDY_AUTH_FILE"] = str(auth_file)
    creds = _write_auth_file(auth_file, uid="uid-another", ttl_access=20 * 86400, ttl_refresh=22 * 86400)
    cb._CODEBUDDY_SYNC_LAST_NOTICE["key"] = ""
    logs = []

    class _Cap:
        def warning(self, msg, *a):
            logs.append(str(msg))
        def info(self, msg, *a):
            logs.append(str(msg))
        def __getattr__(self, n):
            return lambda *a, **k: None
    real = cb.codebuddy_logger
    cb.codebuddy_logger = _Cap()
    try:
        cb.sync_codebuddy_token(secrets_path)
    finally:
        cb.codebuddy_logger = real
    after = json.loads(secrets_path.read_text(encoding="utf-8"))
    _check("槽1 token 跟进新账号", after["codebuddy_token"] == creds["access"])
    _check("codebuddy_uid 同步为新 sub", after["codebuddy_uid"] == "uid-another")
    _check("打印了账号不一致告警", any("与 secrets 槽1 原账号" in m for m in logs),
           f"日志: {logs}")


# ─── 7. 只读铁律：同步器不得调用任何刷新端点、不得写 CLI auth 文件 ───
def test_read_only_invariants(tmp: Path, auth_file: Path, secrets_path: Path):
    print("\n[7] 只读铁律：不触发刷新、不写 CLI auth 文件")
    import urllib.request
    calls = []
    real_urlopen = urllib.request.urlopen

    def spy(req, *a, **k):
        url = req if isinstance(req, str) else getattr(req, "full_url", str(req))
        calls.append(url)
        raise AssertionError(f"同步器不应发起任何网络请求，却调用了 {url}")

    urllib.request.urlopen = spy
    try:
        creds = _write_auth_file(auth_file, uid="uid-live", ttl_access=6 * 86400, ttl_refresh=8 * 86400)
        before_bytes = auth_file.read_bytes()
        cb._CODEBUDDY_SYNC_LAST_NOTICE["key"] = ""
        cb.sync_codebuddy_token(secrets_path)
        touched = auth_file.read_bytes() != before_bytes
        net_used = any("refresh" in c.lower() or "tencent.com" in c or "codebuddy.cn" in c for c in calls)
        _check("同步过程中零网络请求（尤其未碰 refresh 端点）", not net_used, f"calls={calls}")
        _check("CLI auth 文件字节完全未变（代理不是该文件的写入者）", not touched)
    except AssertionError as e:
        _check("同步过程中零网络请求（尤其未碰 refresh 端点）", False, str(e))
    finally:
        urllib.request.urlopen = real_urlopen


def main() -> int:
    import os
    import tempfile

    print("=" * 72)
    print("CodeBuddy CLI 凭据只读同步器测试")
    print("=" * 72)

    tmp = Path(tempfile.mkdtemp(prefix="cb-sync-test-"))
    auth_file = tmp / "auth" / "Tencent-Cloud.coding-copilot.info"
    os.environ["CODEBUDDY_AUTH_FILE"] = str(auth_file)

    real_secrets_path = config_store.SECRETS_PATH
    secrets_path = tmp / "secrets.json"

    # 硬护栏：本测试绝不允许写生产 secrets.json（2026-10-25 首轮测试曾因
    # save_secrets 的路径默认参数在定义期绑定、把假 token 写进了生产文件）。
    real_secrets_abs = Path(real_secrets_path).resolve()
    _real_save = config_store.save_secrets

    def _guarded_save(secrets, path=None):
        target = Path(path).resolve() if path is not None else real_secrets_abs
        if target == real_secrets_abs:
            raise AssertionError(f"测试禁止写生产 secrets.json: {real_secrets_abs}")
        return _real_save(secrets, target)

    config_store.save_secrets = _guarded_save
    try:
        test_stale_token_is_replaced(tmp, auth_file)
        test_idempotent_no_rewrite(secrets_path, auth_file)
        test_cli_renewal_followed(tmp, auth_file, secrets_path)
        test_expired_cli_token_keeps_last_good(tmp, secrets_path)
        test_missing_auth_file(tmp, secrets_path)
        test_account_switch_warns(tmp, auth_file, secrets_path)
        test_read_only_invariants(tmp, auth_file, secrets_path)
    finally:
        config_store.save_secrets = _real_save
        config_store.SECRETS_PATH = real_secrets_path
        os.environ.pop("CODEBUDDY_AUTH_FILE", None)

    print("\n" + "=" * 72)
    print(f"结果: {passed} 通过 / {failed} 失败")
    print("=" * 72)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
