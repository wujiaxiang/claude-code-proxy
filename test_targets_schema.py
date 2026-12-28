"""
config_store 单元测试（targets.json / secrets.json 加载、迁移、校验、打码、解析）。
用法: python test_targets_schema.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import config_store
from config_store import validate_targets

passed = 0
failed = 0

# ─── 旧格式迁移 ───
def test_migrate_old_array_format():
    """旧 targets.json（数组）应迁移为 {modelDefaults, targets: [...]}。"""
    old = [
        {"label": "openrouter", "listenPort": 8090, "targetHost": "openrouter.ai",
         "targetPort": 443, "targetProtocol": "https", "routePrefix": "/api/v1", "models": []},
    ]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(old, f)
        p = Path(f.name)
    try:
        cfg = config_store.load_targets(p)
        assert cfg["modelDefaults"]["defaultPort"] == 8082, "默认转发端口应为 8082"
        assert isinstance(cfg["targets"], list) and len(cfg["targets"]) == 1
        t = cfg["targets"][0]
        assert t["category"] == "free", "旧条目默认 category 应为 free"
        assert t["handler"] == "passthrough", "旧条目默认 handler 应为 passthrough"
        assert t.get("isFree") is True, "旧 free 条目默认 isFree=true"
        assert "enabled" not in t or t["enabled"] is True, "旧条目默认 enabled"
    finally:
        p.unlink(missing_ok=True)


def test_load_new_object_format():
    """新格式（顶层对象）加载：顶层 models/modelDefaults 迁移进 anthropic target（T3 架构统一）。"""
    new = {"modelDefaults": {"defaultPort": 8084}, "targets": [
        {"label": "codebuddy", "listenPort": 8084, "category": "crack", "handler": "passthrough",
         "targetHost": "copilot.tencent.com", "targetPort": 443, "targetProtocol": "https",
         "routePrefix": "/v1", "crackTool": "crack_codebuddy.py", "secretRef": "codebuddy_token",
         "models": []},
    ], "models": [{"name": "sonnet", "aliases": [], "target": {"port": 8082, "model": "claude-sonnet"}}]}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(new, f)
        p = Path(f.name)
    try:
        cfg = config_store.load_targets(p)
        assert cfg["targets"][0]["label"] == "codebuddy"
        # T3: 顶层 models/modelDefaults 迁移进 anthropic target，顶层置空
        assert cfg["models"] == [], f"顶层 models 应已迁移置空，实际: {cfg['models']}"
        anth = config_store._get_anthropic_target(cfg)
        assert anth is not None, "应自动创建 anthropic target"
        assert anth["modelDefaults"]["defaultPort"] == 8084, f"嵌套 modelDefaults 应保留原值: {anth.get('modelDefaults')}"
        assert len(anth["models"]) == 1 and anth["models"][0]["name"] == "sonnet", \
            f"嵌套 models 应含原顶层 models: {anth.get('models')}"
    finally:
        p.unlink(missing_ok=True)


# ─── 校验 ───
def test_validate_duplicate_labels():
    cfg = {"anthropicForwardPort": 8082, "targets": [
        {"label": "a", "listenPort": 8082, "category": "crack", "handler": "passthrough", "targetHost": "x.com", "models": []},
        {"label": "a", "listenPort": 8083, "category": "free", "handler": "passthrough", "targetHost": "y.com", "models": []},
    ]}
    errors = config_store.validate_targets(cfg)
    assert any("label" in e["msg"] and "a" in e["msg"] for e in errors), f"应报重复 label，实际: {errors}"


def test_validate_duplicate_ports():
    cfg = {"anthropicForwardPort": 8082, "targets": [
        {"label": "a", "listenPort": 8082, "category": "crack", "handler": "passthrough", "targetHost": "x.com", "models": []},
        {"label": "b", "listenPort": 8082, "category": "free", "handler": "passthrough", "targetHost": "y.com", "models": []},
    ]}
    errors = config_store.validate_targets(cfg)
    assert any("端口" in e["msg"] or "port" in e["msg"].lower() for e in errors), f"应报重复端口，实际: {errors}"


def test_validate_invalid_category():
    cfg = {"anthropicForwardPort": 8082, "targets": [
        {"label": "a", "listenPort": 8082, "category": "hack", "handler": "passthrough", "targetHost": "x.com", "models": []},
    ]}
    errors = config_store.validate_targets(cfg)
    assert any("category" in e["msg"] for e in errors), f"应报非法 category，实际: {errors}"


def test_validate_missing_fields():
    cfg = {"anthropicForwardPort": 8082, "targets": [{"label": "a"}]}
    errors = config_store.validate_targets(cfg)
    assert len(errors) >= 1, "缺字段应报错"


def test_validate_clean_config_passes():
    cfg = {"anthropicForwardPort": 8082, "targets": [
        {"label": "openrouter", "listenPort": 8090, "category": "free", "handler": "passthrough",
         "isFree": True, "targetHost": "openrouter.ai", "targetPort": 443,
         "targetProtocol": "https", "routePrefix": "/api/v1", "models": []},
    ]}
    errors = config_store.validate_targets(cfg)
    assert errors == [], f"合法配置不应有错误，实际: {errors}"


# ─── messagesProfile 可选能力开关校验（Task 5）───


def _clean_target_with(**extra):
    t = {"label": "openrouter", "listenPort": 8090, "category": "free", "handler": "passthrough",
         "isFree": True, "targetHost": "openrouter.ai", "targetPort": 443,
         "targetProtocol": "https", "routePrefix": "/api/v1", "models": []}
    t.update(extra)
    return t


def test_validate_messages_profile_absent_ok():
    """messagesProfile 缺失（存量 target）→ 不报任何错误，完全向后兼容。"""
    cfg = {"anthropicForwardPort": 8082, "targets": [_clean_target_with()]}
    errors = config_store.validate_targets(cfg)
    assert errors == [], f"无 messagesProfile 不应报错，实际: {errors}"


def test_validate_messages_profile_valid_passes():
    """合法 messagesProfile（布尔 / 'true'/'false' 字符串）→ 校验通过。"""
    cfg = {"anthropicForwardPort": 8082, "targets": [_clean_target_with(messagesProfile={
        "supportsThinking": False,
        "supportsTopK": True,
        "supportsToolChoice": "false",
    })]}
    errors = config_store.validate_targets(cfg)
    assert errors == [], f"合法 messagesProfile 不应报错，实际: {errors}"


def test_validate_messages_profile_invalid_value_errors():
    """messagesProfile 子键为非布尔/非字符串值（如数字）→ 报错且路径精确。"""
    cfg = {"anthropicForwardPort": 8082, "targets": [_clean_target_with(
        messagesProfile={"supportsThinking": 1})]}
    errors = config_store.validate_targets(cfg)
    assert any(e["path"] == "targets[0].messagesProfile.supportsThinking" for e in errors), \
        f"应报 messagesProfile.supportsThinking 非法值，实际: {errors}"


def test_validate_messages_profile_non_dict_errors():
    """messagesProfile 非对象（如字符串）→ 报错。"""
    cfg = {"anthropicForwardPort": 8082, "targets": [_clean_target_with(
        messagesProfile="supportsThinking")]}
    errors = config_store.validate_targets(cfg)
    assert any(e["path"] == "targets[0].messagesProfile" for e in errors), \
        f"应报 messagesProfile 必须为对象，实际: {errors}"


# ─── 聚合网关（aggregator）校验 ───
def test_validate_aggregator_target():
    """合法聚合 target：无 targetHost + 有效 virtualModels → 校验通过。"""
    cfg = {"anthropicForwardPort": 8082, "targets": [
        {"label": "aggregator", "listenPort": 8080, "category": "aggregate", "handler": "aggregator",
         "enabled": True,
         "poolDefaults": {"defaultRetries": 2, "fallbackRetries": 1, "sessionAffinityTtlSeconds": 3600, "probeIntervalSeconds": 300},
         "quotaErrorPatterns": ["insufficient credit", "quota exceeded", "余额不足"],
         "virtualModels": {
             "agg:sonnet": {"defaultPool": [{"port": 8082, "model": "claude-sonnet-5", "weight": 3}, {"port": 8084, "model": "deepseek-v4-pro"}],
                            "fallbackPool": [{"port": 8090, "model": "openrouter/auto"}], "defaultRetries": 3, "fallbackRetries": 1},
             "agg:haiku": {"defaultPool": [{"port": 8082, "model": "claude-haiku-4.5"}], "fallbackPool": []}
         }}
    ]}
    errors = config_store.validate_targets(cfg)
    assert errors == [], f"合法聚合配置不应有错误，实际: {errors}"


def test_validate_aggregator_missing_virtual_models():
    """聚合 target 缺 virtualModels → 报错（含 label）。"""
    cfg = {"anthropicForwardPort": 8082, "targets": [
        {"label": "aggregator", "listenPort": 8080, "category": "aggregate", "handler": "aggregator"},
    ]}
    errors = config_store.validate_targets(cfg)
    assert any("aggregator" in e["msg"] and "virtualModels" in e["msg"] for e in errors), f"应报缺少 virtualModels，实际: {errors}"


def test_validate_aggregator_empty_virtual_models():
    """聚合 target 的 virtualModels 为空 dict → 报错。"""
    cfg = {"anthropicForwardPort": 8082, "targets": [
        {"label": "aggregator", "listenPort": 8080, "category": "aggregate", "handler": "aggregator",
         "virtualModels": {}},
    ]}
    errors = config_store.validate_targets(cfg)
    assert any("aggregator" in e["msg"] and "virtualModels" in e["msg"] for e in errors), f"应报空 virtualModels，实际: {errors}"


def test_validate_aggregator_empty_default_pool():
    """虚拟模型条目 defaultPool 为空 list → 报错（含虚拟模型 id）。"""
    cfg = {"anthropicForwardPort": 8082, "targets": [
        {"label": "aggregator", "listenPort": 8080, "category": "aggregate", "handler": "aggregator",
         "virtualModels": {"agg:sonnet": {"defaultPool": []}}},
    ]}
    errors = config_store.validate_targets(cfg)
    assert any("agg:sonnet" in e["msg"] and "defaultPool" in e["msg"] for e in errors), f"应报 defaultPool 为空，实际: {errors}"


def test_validate_aggregator_bad_pool_member():
    """池成员缺 port/model → 报错。"""
    cfg = {"anthropicForwardPort": 8082, "targets": [
        {"label": "aggregator", "listenPort": 8080, "category": "aggregate", "handler": "aggregator",
         "virtualModels": {"agg:sonnet": {"defaultPool": [{"port": 8082}]}}},
    ]}
    errors = config_store.validate_targets(cfg)
    assert any("agg:sonnet" in e["msg"] and "model" in e["msg"] for e in errors), f"应报成员缺 model，实际: {errors}"


def test_validate_aggregator_bad_weight():
    """池成员 weight 为负数 → 报错。"""
    cfg = {"anthropicForwardPort": 8082, "targets": [
        {"label": "aggregator", "listenPort": 8080, "category": "aggregate", "handler": "aggregator",
         "virtualModels": {"agg:sonnet": {"defaultPool": [{"port": 8082, "model": "m", "weight": -1}]}}},
    ]}
    errors = config_store.validate_targets(cfg)
    assert any("agg:sonnet" in e["msg"] and "weight" in e["msg"] for e in errors), f"应报 weight 非法，实际: {errors}"


# ─── models / modelDefaults 顶层配置校验 ───
def test_validate_models_valid():
    """合法 modelDefaults + models（无重复别名）→ 校验通过。"""
    cfg = {"targets": [], "modelDefaults": {"defaultPort": 8082},
           "models": [{"name": "sonnet", "aliases": [], "target": {"port": 8080, "model": "agg:sonnet"}},
                      {"name": "haiku", "aliases": ["claude-haiku"], "target": {"port": 8082, "model": "claude-haiku-4.5"}}]}
    errors = config_store.validate_targets(cfg)
    assert errors == [], f"合法配置不应有错误，实际: {errors}"


def test_validate_models_bad_default_port():
    """modelDefaults.defaultPort 为负数 → 报错。"""
    cfg = {"targets": [], "modelDefaults": {"defaultPort": -1}, "models": []}
    errors = config_store.validate_targets(cfg)
    assert any("defaultPort" in e["msg"] for e in errors), f"应报 defaultPort 非法，实际: {errors}"


def test_validate_models_missing_field():
    """models[] 记录缺 target.model → 报错（含索引）。"""
    cfg = {"targets": [], "modelDefaults": {"defaultPort": 8082},
           "models": [{"name": "a", "aliases": [], "target": {"port": 8082}}]}
    errors = config_store.validate_targets(cfg)
    assert any(e["path"] == "models[0].target.model" for e in errors), f"应报缺 target.model，实际: {errors}"


def test_validate_models_duplicate_alias():
    """两条记录别名重复 → 报错（含重复字符串）。"""
    cfg = {"targets": [], "modelDefaults": {"defaultPort": 8082},
           "models": [{"name": "a", "aliases": ["dup"], "target": {"port": 8082, "model": "x"}},
                      {"name": "b", "aliases": ["dup"], "target": {"port": 8083, "model": "y"}}]}
    errors = config_store.validate_targets(cfg)
    assert any("dup" in e["msg"] for e in errors), f"应报重复别名，实际: {errors}"


# ─── P2 结构化错误（RED：validate_targets 当前返回 str，重构后应返回 {"path","msg"}） ───
def _assert_structured(errors, ctx=""):
    """严格判定每个元素是 dict 且含 path/msg 两键。字符串元素必然失败（防误 GREEN）。"""
    assert isinstance(errors, list), f"{ctx}: 返回值应为 list，实际 {type(errors).__name__}"
    assert errors, f"{ctx}: 应至少报一个错误，实际为空"
    for e in errors:
        assert isinstance(e, dict), f"{ctx}: 元素应为 dict（结构化错误），实际 {type(e).__name__}: {e!r}"
        assert "path" in e and "msg" in e, f"{ctx}: 元素应含 path/msg 两键，实际 keys={sorted(e)}"
        assert isinstance(e["path"], str) and isinstance(e["msg"], str), \
            f"{ctx}: path/msg 应为 str，实际 {e!r}"


def _paths(errors):
    """提取 path 集合；非 dict 元素直接跳过，保证字符串返回值无法误命中。"""
    return {e["path"] for e in errors if isinstance(e, dict) and "path" in e}


def test_validate_targets_returns_structured():
    """缺 label 的 target → 返回 [{"path","msg"}] 结构化列表，而非字符串列表。"""
    cfg = {"targets": [
        {"listenPort": 8082, "category": "crack", "handler": "passthrough",
         "targetHost": "x.com", "crackTool": "crack_x.py", "models": []},
    ]}
    errors = validate_targets(cfg)
    _assert_structured(errors, "缺 label")


def test_validate_targets_path_addressing():
    """3 个 target，index 2 缺 label → 存在 path == 'targets[2].label' 的错误项。"""
    ok = {"category": "free", "handler": "passthrough", "targetHost": "x.com", "models": []}
    cfg = {"targets": [
        {"label": "a", "listenPort": 8090, **ok},
        {"label": "b", "listenPort": 8091, **ok},
        {"listenPort": 8092, **ok},  # index 2 缺 label
    ]}
    errors = validate_targets(cfg)
    _assert_structured(errors, "targets[2] 缺 label")
    assert "targets[2].label" in _paths(errors), \
        f"应有 path='targets[2].label'，实际 paths={sorted(_paths(errors))}"


def test_validate_targets_model_path():
    """models[1] 非 dict → 错误 path 定位到 models[1]（含子路径前缀亦可）。"""
    cfg = {"targets": [], "modelDefaults": {"defaultPort": 8082},
           "models": [{"id": "a"}, "bad"]}
    errors = validate_targets(cfg)
    _assert_structured(errors, "models[1] 非 dict")
    assert any(p == "models[1]" or p.startswith("models[1].") for p in _paths(errors)), \
        f"应有 path 指向 models[1]，实际 paths={sorted(_paths(errors))}"


# ─── 顶层 server 段 schema ───
def _load_cfg_with(raw: dict) -> dict:
    """把 raw 写入临时 JSON 后 load_targets（绝不碰仓库 targets.json）。"""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(raw, f)
        p = Path(f.name)
    try:
        return config_store.load_targets(p)
    finally:
        p.unlink(missing_ok=True)


#   精简后 server 段键（8081 legacy 清理 + T3 dashboardPort 加入）。
#   旧键 preferredProvider / legacyModels / copilot 已从 DEFAULT_SERVER_CONFIG 移除。
SLIM_SERVER_KEYS = {"listenPort", "dashboardPort", "log", "cache"}
REMOVED_SERVER_KEYS = ("preferredProvider", "legacyModels", "copilot")


def test_server_section_slim_shape():
    """DEFAULT_SERVER_CONFIG 与 load_targets 的 server 段都只有 listenPort/log/cache 三键。"""
    default_keys = set(config_store.DEFAULT_SERVER_CONFIG)
    assert default_keys == SLIM_SERVER_KEYS, \
        f"DEFAULT_SERVER_CONFIG 应只含 {sorted(SLIM_SERVER_KEYS)}，实际 {sorted(default_keys)}"
    cfg = _load_cfg_with({"targets": [], "modelDefaults": {"defaultPort": 8082}, "models": []})
    srv_keys = set(cfg["server"])
    assert srv_keys == SLIM_SERVER_KEYS, \
        f"load_targets 的 server 段应只含 {sorted(SLIM_SERVER_KEYS)}，实际 {sorted(srv_keys)}"
    for removed in REMOVED_SERVER_KEYS:
        assert removed not in default_keys, f"DEFAULT_SERVER_CONFIG 不应再有 {removed}"
        assert removed not in srv_keys, f"server 段不应再有 {removed}"


def test_server_section_defaults_when_absent():
    """缺失 server 段 → load_targets 返回完整默认（3 顶层键 + 关键默认值）。"""
    cfg = _load_cfg_with({"targets": [], "modelDefaults": {"defaultPort": 8082}, "models": []})
    srv = cfg["server"]
    assert set(srv) == set(config_store.DEFAULT_SERVER_CONFIG), \
        f"server 顶层键应与 DEFAULT_SERVER_CONFIG 一致，实际 {sorted(srv)}"
    assert len(srv) == len(SLIM_SERVER_KEYS), f"server 应有 {len(SLIM_SERVER_KEYS)} 个顶层键，实际 {len(srv)}: {sorted(srv)}"
    assert srv["listenPort"] == 8081, srv["listenPort"]
    assert srv["dashboardPort"] == 8079, srv["dashboardPort"]
    assert srv["log"]["file"] == "", repr(srv["log"]["file"])
    assert srv["log"]["debug"] is False, srv["log"]["debug"]
    assert srv["cache"]["enabled"] is True and srv["cache"]["maxSize"] == 500, srv["cache"]


def test_server_section_legacy_keys_ignored():
    """未迁移的旧配置（server 段含已删除的旧键）→ 校验不报错，load_targets 正常。"""
    legacy = {
        "listenPort": 8081,
        "preferredProvider": "openai",
        "legacyModels": {"big": "gpt-4.1", "medium": "gpt-4.1", "small": "gpt-4.1-mini"},
        "copilot": {"gheHost": "copilot-api.bmw.ghe.com", "integrationId": "copilot-developer-cli"},
        "log": {"debug": True},
    }
    errors = validate_targets({"targets": [], "models": [], "server": legacy})
    assert errors == [], f"server 段的未知旧键应被静默忽略，实际报错: {errors}"
    cfg = _load_cfg_with({"targets": [], "modelDefaults": {"defaultPort": 8082},
                          "models": [], "server": legacy})
    srv = cfg["server"]
    assert srv["listenPort"] == 8081, srv["listenPort"]
    assert srv["log"]["debug"] is True, srv["log"]
    assert srv["log"]["retentionDays"] == 7, "未提供的 log 子键仍取默认"
    assert srv["cache"] == config_store.DEFAULT_SERVER_CONFIG["cache"], srv["cache"]


def test_server_section_deep_merge_log():
    """部分 server.log → 只覆盖 debug，其余 log 子键全默认，其他顶层段也全默认。"""
    cfg = _load_cfg_with({"targets": [], "server": {"log": {"debug": True}}})
    srv = cfg["server"]
    assert srv["log"]["debug"] is True, srv["log"]
    assert srv["log"]["file"] == "", srv["log"]
    assert srv["log"]["retentionDays"] == 7, srv["log"]
    assert srv["log"]["rotateWhen"] == "midnight", srv["log"]
    assert srv["log"]["rotateInterval"] == 1, srv["log"]
    assert srv["listenPort"] == 8081, "未提供的顶层标量应取默认"
    assert srv["cache"] == config_store.DEFAULT_SERVER_CONFIG["cache"], srv["cache"]


def test_validate_server_section_clean_passes():
    """合并出的默认 server 段 → 校验无错误。"""
    cfg = {"targets": [], "modelDefaults": {"defaultPort": 8082}, "models": [],
           "server": config_store._merge_server_config({})}
    errors = validate_targets(cfg)
    assert errors == [], f"合法 server 段不应有错误，实际: {errors}"


def _server_errors(server):
    """只带 server 段跑校验，返回结构化错误列表。"""
    return validate_targets({"targets": [], "models": [], "server": server})


def test_validate_server_type_errors():
    """server 段各类型错误 → path/msg 精确匹配。"""
    cases = [
        ({"cache": {"maxSize": "abc"}}, "server.cache.maxSize",
         "server.cache.maxSize must be a non-negative integer"),
        ({"listenPort": "abc"}, "server.listenPort",
         "server.listenPort must be a non-negative integer"),
        ({"log": {"debug": "yes"}}, "server.log.debug",
         "server.log.debug must be a boolean"),
        ("nope", "server", "server must be an object"),
    ]
    for server, want_path, want_msg in cases:
        errors = _server_errors(server)
        _assert_structured(errors, f"server={server!r}")
        assert want_path in _paths(errors), \
            f"server={server!r} 应报 path={want_path}，实际 {sorted(_paths(errors))}"
        assert any(e["path"] == want_path and e["msg"] == want_msg for e in errors), \
            f"server={server!r} 应报 msg={want_msg!r}，实际 {errors}"


def test_validate_server_listen_port_vs_target_port_current_behavior():
    """现状记录：validate_targets 只查 target 之间端口重复，不查与 server.listenPort 冲突。

    读 config_store.validate_targets 确认：ports dict 仅由 targets 填充，
    server.listenPort 未参与冲突检测。此测试锁定当前行为，若将来实现冲突校验会变红提醒。
    """
    tgt = {"category": "free", "handler": "passthrough", "targetHost": "x.com", "models": []}
    # 不冲突（target 8090 vs server 8081）→ 无错误
    no_conflict = {"targets": [{"label": "a", "listenPort": 8090, **tgt}], "models": [],
                   "server": {"listenPort": 8081}}
    assert validate_targets(no_conflict) == [], \
        f"不冲突时不应报错，实际: {validate_targets(no_conflict)}"
    # 冲突（target 8081 == server.listenPort 8081）→ 现状不报错
    conflict = {"targets": [{"label": "a", "listenPort": 8081, **tgt}], "models": [],
                "server": {"listenPort": 8081}}
    assert validate_targets(conflict) == [], \
        f"现状：server.listenPort 与 target 端口冲突不报错，实际: {validate_targets(conflict)}"
    # 对照：两个 target 端口重复仍报错（证明端口检测本身生效）
    dup = {"targets": [{"label": "a", "listenPort": 8081, **tgt},
                       {"label": "b", "listenPort": 8081, **tgt}], "models": []}
    assert any(e["path"] == "targets[1].listenPort" for e in validate_targets(dup)), \
        f"target 间端口重复应报错，实际: {validate_targets(dup)}"


# ─── secrets 读写与打码 ───
def test_secrets_roundtrip():
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        p = Path(f.name)
    try:
        config_store.save_secrets({"copilot_token": "secret-abc"}, p)
        got = config_store.load_secrets(p)
        assert got == {"copilot_token": "secret-abc"}
    finally:
        p.unlink(missing_ok=True)


def test_load_secrets_missing_file():
    with tempfile.TemporaryDirectory() as d:
        got = config_store.load_secrets(Path(d) / "nope.json")
        assert got == {}, "缺失 secrets.json 应返回空 dict"


def test_mask_secret():
    assert config_store.mask_secret("") == ""
    assert config_store.mask_secret("sk-abc123xyz") == "sk-ab...xyz"
    assert config_store.mask_secret("a") == "a"


# ─── secret 解析优先级 ───
def test_resolve_secret_precedence():
    secrets = {"copilot_token": "from-secrets"}
    os.environ["COPILOT_GHE_TOKEN"] = "from-env"
    t1 = {"label": "copilot", "secretRef": "copilot_token"}   # secrets 优先
    assert config_store.resolve_secret(t1, secrets) == "from-secrets"
    t2 = {"label": "copilot2", "apikeyEnv": "COPILOT_GHE_TOKEN"}  # 无 secretRef → env
    assert config_store.resolve_secret(t2, secrets) == "from-env"
    t3 = {"label": "nokey"}                                   # 都没有 → ""
    assert config_store.resolve_secret(t3, secrets) == ""
    del os.environ["COPILOT_GHE_TOKEN"]


# ─── handler 模型映射（server.py 的函数经 import 测试） ───
import server as _srv


def test_resolve_model_alias_name_hit():
    """命中 name → 返回 target。"""
    models = [{"name": "sonnet", "aliases": [], "target": {"port": 8080, "model": "agg:sonnet"}}]
    r = config_store._resolve_model_alias(models, "sonnet")
    assert r == {"port": 8080, "model": "agg:sonnet"}, r


def test_resolve_model_alias_alias_hit():
    """命中 aliases → 返回 target。"""
    models = [{"name": "sonnet", "aliases": ["claude-sonnet"], "target": {"port": 8080, "model": "agg:sonnet"}}]
    r = config_store._resolve_model_alias(models, "claude-sonnet")
    assert r == {"port": 8080, "model": "agg:sonnet"}, r


def test_resolve_model_alias_miss():
    """未命中 → None。"""
    assert config_store._resolve_model_alias([], "nope") is None
    assert config_store._resolve_model_alias([{"name": "a", "aliases": [], "target": {"port": 1, "model": "m"}}], "unknown") is None


def test_resolve_model_alias_dict_input():
    """传完整 cfg dict（含 models key）也可解析。"""
    cfg = {"models": [{"name": "sonnet", "aliases": [], "target": {"port": 8080, "model": "agg:sonnet"}}]}
    r = config_store._resolve_model_alias(cfg, "sonnet")
    assert r == {"port": 8080, "model": "agg:sonnet"}, r


# ─── API 路由存在性测试（inspect 源码，不需服务运行） ───

import ast as _ast
import inspect as _inspect


def test_api_targets_shape():
    """通过 inspect 源码确认 /api/targets GET 路由已定义（server.py 或 dashboard 子包）。"""
    found = False
    # 扫描 server.py + dashboard/ 全部 .py（路由已拆分到 dashboard/api_*.py）
    fnames = ["server.py", "dashboard/routes.py"]
    dash_dir = Path(__file__).parent / "dashboard"
    if dash_dir.is_dir():
        fnames += sorted(str(p.relative_to(Path(__file__).parent))
                         for p in dash_dir.glob("*.py") if p.name != "routes.py")
    for fname in fnames:
        path = Path(__file__).parent / fname
        if not path.exists():
            continue
        with open(path, "r", encoding="utf-8") as f:
            tree = _ast.parse(f.read())
        for node in _ast.walk(tree):
            if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                for decorator in node.decorator_list:
                    # 找 @app.get(...) / @dashboard_router.get(...) 装饰器
                    if isinstance(decorator, _ast.Call) and isinstance(decorator.func, _ast.Attribute):
                        if decorator.func.attr == "get":
                            for arg in decorator.args:
                                if isinstance(arg, _ast.Constant) and arg.value == "/api/targets":
                                    found = True
                                    break
        if found:
            break
    assert found, "server.py 或 dashboard/ 子包中应有 /api/targets GET 路由"


def test_targets_json_top_level_object():
    """仓库 targets.json 应为顶层对象（含 anthropicForwardPort + targets 数组）。"""
    with open(Path(__file__).parent / "targets.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)
    assert isinstance(cfg, dict), "targets.json 顶层应为对象"
    assert "modelDefaults" in cfg, "应含 modelDefaults"
    assert isinstance(cfg.get("models"), list), "models 应为数组"
    assert isinstance(cfg.get("targets"), list), "targets 应为数组"
    assert len(cfg["targets"]) >= 9, f"至少 9 个 target，实际 {len(cfg['targets'])}"


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
            globals()["passed"] += 1
        except AssertionError as e:
            print(f"FAIL {t.__name__}: {e}")
            globals()["failed"] += 1
        except Exception as e:
            print(f"ERROR {t.__name__}: {e}")
            globals()["failed"] += 1
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


def test_repo_targets_file_valid():
    """仓库内 targets.json 应为新格式且校验通过。"""
    cfg = config_store.load_targets(config_store.TARGETS_PATH)
    errors = config_store.validate_targets(cfg)
    assert errors == [], f"targets.json 校验失败: {errors}"
    labels = {t["label"] for t in cfg["targets"]}
    for expected in ("copilot", "codebuddy", "trae-work",
                     "openrouter", "nvidia", "opencode-zen", "open-go"):
        assert expected in labels, f"缺少 target: {expected}"
    ports = {t["listenPort"] for t in cfg["targets"]}
    for expected_port in (8082, 8084, 8086, 8090, 8091, 8093, 8094):
        assert expected_port in ports, f"缺少端口: {expected_port}"
    # trae-work 预留：确认存在即可（enabled 状态为基线数据，不在此断言）
    tw = next(t for t in cfg["targets"] if t["label"] == "trae-work")
    assert tw is not None


def test_model_stats_structure():
    """模型级统计结构：label → model → 四计数。"""
    import server as _srv
    _srv._MODEL_STATS.clear()
    _srv._bump_model_stats("copilot", "claude-opus-4.8", "ok")
    _srv._bump_model_stats("copilot", "claude-opus-4.8", "translated429")
    s = _srv._MODEL_STATS["copilot"]["claude-opus-4.8"]
    assert s["requests"] == 2 and s["ok"] == 1 and s["translated429"] == 1 and s["err"] == 0, f"统计错误: {s}"
    print(f"PASS test_model_stats_structure: model stats structure correct")


def test_handler_prepare_body_alias_scoped_to_anthropic():
    """方案 A：全局别名解析仅对 handler=="anthropic"（8081）生效；
    其他端口模型名原样透传给本端口上游，cross_port_target 恒 None。"""
    import server as _srv
    _srv._MODELS_CFG["models"] = [
        {"name": "sonnet", "aliases": [], "target": {"port": 8080, "model": "agg:sonnet"}},
    ]
    _srv._MODELS_CFG["modelDefaults"] = {"defaultPort": 8082}
    try:
        # 非 anthropic 端口（passthrough/copilot）：全局别名不生效，模型名原样透传
        for handler in ("passthrough", "copilot"):
            b, j, cross = _srv._handler_prepare_body(
                {"label": "x", "handler": handler, "listenPort": 8082},
                b'{"model": "sonnet", "messages": []}')
            assert j is not None and cross is None, (handler, j, cross)
            assert j["model"] == "sonnet", f"{handler} 不应被全局别名改写 model: {j}"
        # 未命中模型同样原样透传
        b, j, cross = _srv._handler_prepare_body(
            {"label": "x", "handler": "passthrough", "listenPort": 8082},
            b'{"model": "nope-xyz", "messages": []}')
        assert j is not None and cross is None and j["model"] == "nope-xyz", (j, cross)
        # anthropic handler（8081）：全局别名解析仍生效（8081 由 FastAPI 承载，
        # 此处为函数语义兜底——跨端口命中返回 cross 信号，body model 不改写）
        b, j, cross = _srv._handler_prepare_body(
            {"label": "anthropic", "handler": "anthropic", "listenPort": 8081},
            b'{"model": "sonnet", "messages": []}')
        assert j is not None and cross == {"port": 8080, "model": "agg:sonnet"}, (j, cross)
        assert j["model"] == "sonnet", "跨端口命中不应改写 body model（由调用方处理）"
    finally:
        _srv._MODELS_CFG["models"] = []
        _srv._MODELS_CFG["modelDefaults"] = {"defaultPort": 8082}


# ─── P2: _get_target_models 统一接口契约测试（RED：函数尚未实现）───
def _inject_targets(targets, models=None, model_defaults=None):
    """临时把 fixture 注入 server 全局，返回还原函数。"""
    import server as _srv
    saved_t = _srv._TARGETS
    saved_m = _srv._MODELS_CFG
    _srv._TARGETS = targets
    if models is not None or model_defaults is not None:
        _srv._MODELS_CFG = {
            "models": models or [],
            "modelDefaults": model_defaults or {"defaultPort": 8082},
        }
    def restore():
        # 必须逐条 setattr：setattr 返回 None，用 and 串联会短路导致后者永不执行，
        # _MODELS_CFG 泄漏到后续测试（曾使 8081/validate 系列在全量跑时集体假失败）。
        _srv._TARGETS = saved_t
        _srv._MODELS_CFG = saved_m

    return restore


def test_get_target_models_copilot():
    """copilot handler → 上游 /models 拉取（mock），source=copilot。"""
    import server as _srv
    from unittest.mock import patch
    tgt = {"label": "copilot-8082", "listenPort": 8082, "category": "crack",
           "handler": "copilot", "targetHost": "x", "crackTool": "gh"}
    restore = _inject_targets([tgt])
    try:
        with patch("server._fetch_live_models", return_value=["gpt-4", "gpt-3.5-turbo"]):
            models = _srv._get_target_models("copilot-8082")
        assert models, "copilot 应返回非空模型列表"
        assert all(isinstance(m, dict) and m.get("source") == "copilot" for m in models), \
            f"copilot 模型 source 应为 copilot: {models}"
    finally:
        restore()


def test_get_target_models_static():
    """codebuddy 类 → target.get('models') 静态来源，source 正确。"""
    import server as _srv
    tgt = {"label": "codebuddy-8084", "listenPort": 8084, "category": "crack",
           "handler": "passthrough", "targetHost": "x",
           "models": [{"id": "m1", "enabled": True}]}
    restore = _inject_targets([tgt])
    try:
        models = _srv._get_target_models("codebuddy-8084")
        assert models, "静态模型应非空"
        assert models[0]["id"] == "m1", f"应含 m1: {models}"
        assert models[0].get("source") in ("codebuddy", "trae-work", "passthrough"), \
            f"source 应标记静态来源: {models[0]}"
    finally:
        restore()


def test_get_target_models_anthropic():
    """8081 anthropic 端口 → 等价于 _anthropic_port_models()，source=anthropic。"""
    import server as _srv
    tgt = {"label": "anthropic-compatible", "listenPort": 8081, "category": "free",
           "handler": "passthrough", "targetHost": "x"}
    restore = _inject_targets([tgt],
                               models=[{"name": "sonnet", "aliases": ["s"], "target": {"port": 8082, "model": "claude-sonnet"}}],
                               model_defaults={"defaultPort": 8081})
    try:
        models = _srv._get_target_models("anthropic-compatible")
        ref = _srv._anthropic_port_models()
        assert models, "anthropic 端口应返回模型"
        assert [m["id"] for m in models] == [m["id"] for m in ref], \
            f"应与 _anthropic_port_models 一致: {models} != {ref}"
        assert all(m.get("source") == "anthropic" for m in models), \
            f"source 应为 anthropic: {models}"
    finally:
        restore()


def test_get_target_models_aggregator():
    """aggregator → virtualModels，source=aggregator。"""
    import server as _srv
    tgt = {"label": "agg-8080", "listenPort": 8080, "category": "aggregate",
           "handler": "aggregator",
           "virtualModels": {"agg:sonnet": {"defaultPool": [{"port": 8082, "model": "claude-sonnet"}]}}}
    restore = _inject_targets([tgt])
    try:
        models = _srv._get_target_models("agg-8080")
        assert models, "聚合网关应返回虚拟模型"
        assert all(m.get("source") == "aggregator" for m in models), \
            f"source 应为 aggregator: {models}"
        assert any(m["id"] == "agg:sonnet" for m in models), f"应含 agg:sonnet: {models}"
    finally:
        restore()


# ─── P2: DeepSeek handler 进入 VALID_HANDLERS（RED：handler="deepseek" 尚未注册）───
def test_deepseek_path_rewrite():
    """stripV1 标志应把 /v1 前缀剥离为无 /v1 上游路径（DeepSeek api.deepseek.com）。

    DeepSeek 上游 API 是 https://api.deepseek.com（无 /v1 前缀），
    端点 POST /chat/completions、GET /models。target 用 handler=passthrough +
    stripV1=true 表达路径剥离（不再用自定义 deepseek handler）。
    """
    import server as _srv
    # stripV1=true 时剥离 /v1
    got_chat = _srv._rewrite_upstream_path("passthrough", "/v1/chat/completions", "", True)
    assert got_chat == "/chat/completions", \
        f"stripV1 /v1/chat/completions 应重写为 /chat/completions，实际: {got_chat!r}"
    got_models = _srv._rewrite_upstream_path("passthrough", "/v1/models", "", True)
    assert got_models == "/models", \
        f"stripV1 /v1/models 应重写为 /models，实际: {got_models!r}"
    # stripV1=false（默认）时保留原样
    got_default = _srv._rewrite_upstream_path("passthrough", "/v1/chat/completions", "")
    assert got_default == "/v1/chat/completions", \
        f"无 stripV1 应保留原样，实际: {got_default!r}"
    # routePrefix 优先级高于 stripV1
    got_prefix = _srv._rewrite_upstream_path("passthrough", "/v1/chat/completions", "/api/v1", True)
    assert got_prefix == "/api/v1/chat/completions", \
        f"routePrefix 应优先于 stripV1，实际: {got_prefix!r}"
    print("PASS test_deepseek_path_rewrite: stripV1 path rewrite correct")


# ─── T3: 8081 作为 targets[] 条目（handler="anthropic" + 嵌套 models/modelDefaults）───
#   架构统一：顶层 modelDefaults/models 重构进 targets[] 的 8081 target 对象。
#   config_store 当前不认 handler="anthropic"（不在 VALID_HANDLERS、不豁免 targetHost、
#   _resolve_model_alias 只读顶层 models）→ 以下前两个测试 RED。
def test_anthropic_target_no_target_host():
    """handler="anthropic" 的 8081 target 无 targetHost 应校验通过（类似 aggregator 豁免）。

    RED 依据：_REQUIRED_FIELDS 含 targetHost，仅 handler == "aggregator" 被 continue 跳过；
    且 VALID_HANDLERS 不含 "anthropic"。故当前会报
    targets[0].targetHost 缺少必需字段 + targets[0].handler 非法 → 断言 == [] 失败。
    """
    cfg = {"targets": [
        {"label": "anthropic-compatible", "listenPort": 8081, "category": "free",
         "handler": "anthropic", "enabled": True},
    ]}
    errors = validate_targets(cfg)
    assert errors == [], f"anthropic target 无 targetHost 应通过校验，实际报错: {errors}"
    print("PASS test_anthropic_target_no_target_host: anthropic target exempt from targetHost")


def test_anthropic_target_nested_models():
    """8081 target 内嵌 models[] + modelDefaults 应校验通过，且能被别名解析命中。

    RED 依据：① handler="anthropic" 当前非法且缺 targetHost（同上）；
    ② _resolve_model_alias 只认顶层 models（dict 时取 models["models"]），
    传入完整 cfg 时看不到 targets[0]["models"] 里的嵌套映射 → 返回 None。
    """
    nested_models = [
        {"name": "sonnet", "aliases": ["claude-sonnet"],
         "target": {"port": 8082, "model": "claude-sonnet-5"}},
        {"name": "haiku", "aliases": [],
         "target": {"port": 8084, "model": "claude-haiku-4.5"}},
        {"name": "opus", "aliases": [],
         "target": {"port": 8080, "model": "agg:opus"}},
    ]
    cfg = {"targets": [
        {"label": "anthropic-compatible", "listenPort": 8081, "category": "free",
         "handler": "anthropic", "enabled": True,
         "modelDefaults": {"defaultPort": 8082},
         "models": nested_models},
    ]}
    errors = validate_targets(cfg)
    assert errors == [], f"带嵌套 models 的 anthropic target 应通过校验，实际报错: {errors}"
    hit_name = config_store._resolve_model_alias(cfg, "sonnet")
    assert hit_name == {"port": 8082, "model": "claude-sonnet-5"}, \
        f"应从 8081 target 的嵌套 models 命中 name=sonnet，实际: {hit_name}"
    hit_alias = config_store._resolve_model_alias(cfg, "claude-sonnet")
    assert hit_alias == {"port": 8082, "model": "claude-sonnet-5"}, \
        f"应从嵌套 models 命中 alias=claude-sonnet，实际: {hit_alias}"
    hit_opus = config_store._resolve_model_alias(cfg, "opus")
    assert hit_opus == {"port": 8080, "model": "agg:opus"}, \
        f"应从嵌套 models 命中 name=opus，实际: {hit_opus}"
    assert config_store._resolve_model_alias(cfg, "nope-xyz") is None, "未命中应为 None"
    print("PASS test_anthropic_target_nested_models: nested models resolved from 8081 target")


def test_legacy_top_level_models_still_valid():
    """回归锁定：旧格式（顶层 modelDefaults/models）仍能通过校验并被别名解析命中。

    重构引入嵌套结构后此测试必须保持 GREEN（自动迁移/向后兼容不得破坏旧格式）。
    """
    cfg = {"targets": [
        {"label": "copilot", "listenPort": 8082, "category": "crack", "handler": "copilot",
         "targetHost": "api.githubcopilot.com", "crackTool": "crack_copilot.py", "models": []},
    ], "modelDefaults": {"defaultPort": 8082},
       "models": [
        {"name": "sonnet", "aliases": ["claude-sonnet"],
         "target": {"port": 8082, "model": "claude-sonnet-5"}},
        {"name": "haiku", "aliases": [], "target": {"port": 8084, "model": "claude-haiku-4.5"}},
    ]}
    errors = validate_targets(cfg)
    assert errors == [], f"旧顶层格式应继续通过校验，实际报错: {errors}"
    assert config_store._resolve_model_alias(cfg, "sonnet") == {"port": 8082, "model": "claude-sonnet-5"}, \
        "顶层 models 的 name 解析应保持可用"
    assert config_store._resolve_model_alias(cfg, "claude-sonnet") == {"port": 8082, "model": "claude-sonnet-5"}, \
        "顶层 models 的 alias 解析应保持可用"
    print("PASS test_legacy_top_level_models_still_valid: legacy top-level models still work")


# ─── 8081 模型窗口元数据 + extraHeaders ───
def test_validate_models_window_and_extra_headers():
    """contextWindow/maxOutputTokens/extraHeaders 可选字段校验通过；非法类型报错。"""
    base = {"name": "sonnet", "aliases": ["s"], "target": {"port": 8082, "model": "gpt-6-luna"},
            "contextWindow": 400000, "maxOutputTokens": 128000,
            "extraHeaders": {"X-Test-Header": "v1"}}
    cfg = {"targets": [
        {"label": "anthropic-compatible", "listenPort": 8081, "category": "free",
         "handler": "anthropic", "enabled": True, "models": [base]},
    ]}
    assert validate_targets(cfg) == [], f"合法可选字段应通过校验: {validate_targets(cfg)}"
    for key, bad in (("contextWindow", "400000"), ("contextWindow", True),
                     ("maxOutputTokens", 0), ("extraHeaders", ["X-Test"]),
                     ("extraHeaders", {"X-Only-Value": 1})):
        bad_model = dict(base)
        bad_model[key] = bad
        bad_cfg = {"targets": [dict(cfg["targets"][0], models=[bad_model])]}
        errors = validate_targets(bad_cfg)
        assert any(f".{key}" in e["path"] for e in errors), f"{key}={bad!r} 应报错: {errors}"


def test_resolve_model_entry_and_window_fields():
    """_resolve_model_entry 命中完整条目；_anthropic_port_models 按配置附带窗口字段。"""
    import server as _srv
    models = [
        {"name": "claude-sonnet-5", "aliases": ["sonnet"],
         "target": {"port": 8082, "model": "gpt-6.1-terra"},
         "contextWindow": 400000, "maxOutputTokens": 128000,
         "extraHeaders": {"X-Test": "1"}},
        {"name": "claude-opus-5", "aliases": ["opus"],
         "target": {"port": 8082, "model": "gpt-6.1-sol"}},
    ]
    restore = _inject_targets([], models=models)
    try:
        assert config_store._resolve_model_entry({"targets": [], "models": models}, "sonnet") == models[0]
        assert config_store._resolve_model_entry(models, "claude-sonnet-5") == models[0]
        assert config_store._resolve_model_entry(models, "nope") is None
        out = _srv._anthropic_port_models()
        s = next(m for m in out if m["id"] == "claude-sonnet-5")
        o = next(m for m in out if m["id"] == "claude-opus-5")
        assert s["context_window"] == 400000 and s["max_input_tokens"] == 400000 and s["max_tokens"] == 128000, s
        assert "context_window" not in o and "max_tokens" not in o and "max_input_tokens" not in o, o
    finally:
        restore()


def test_apply_model_extra_headers():
    """extraHeaders 合并到上游头且不覆盖 hop-by-hop 头；默认不注入 X-GitHub-Api-Version。"""
    import server as _srv
    hdrs = {"host": "127.0.0.1:8082", "content-length": "10", "content-type": "application/json"}
    _srv._apply_model_extra_headers(hdrs, {"extraHeaders": {
        "X-Custom": "abc", "HOST": "evil", "Content-Length": "999"}})
    assert hdrs["X-Custom"] == "abc"
    assert hdrs["host"] == "127.0.0.1:8082" and hdrs["content-length"] == "10"
    assert "X-GitHub-Api-Version" not in hdrs
    plain = {}
    _srv._apply_model_extra_headers(plain, None)
    assert plain == {}


def test_anthropic_stream_timeout_and_idle_ping():
    """流式 /v1/messages 读超时 600s；上游空闲时产出 Anthropic ping 帧。"""
    import asyncio
    import server as _srv
    assert _srv._ANTHROPIC_STREAM_TIMEOUT.read == 600.0

    class _FakeResp:
        async def aiter_bytes(self):
            await asyncio.sleep(0.12)
            yield b'data: {"type":"x"}\n\n'

    async def run():
        chunks = [c async for c in _srv._aiter_bytes_with_idle_ping(_FakeResp(), idle_seconds=0.03)]
        return chunks

    chunks = asyncio.run(run())
    assert chunks[0] == _srv._SSE_PING_FRAME and chunks[-1] == b'data: {"type":"x"}\n\n', chunks


def test_v1_models_window_metadata_http():
    """/v1/models 与 /v1/models/{id} 返回窗口字段，并保留既有字段。"""
    import asyncio
    import httpx
    import server as _srv
    models = [
        {"name": "claude-sonnet-5", "aliases": ["sonnet"],
         "target": {"port": 8082, "model": "gpt-6.1-terra"},
         "contextWindow": 400000, "maxOutputTokens": 128000},
        {"name": "claude-opus-5", "aliases": ["opus"],
         "target": {"port": 8082, "model": "gpt-6.1-sol"}},
    ]
    restore = _inject_targets([], models=models)
    try:
        async def run():
            transport = httpx.ASGITransport(app=_srv.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8081") as c:
                return (await c.get("/v1/models")).json(), (await c.get("/v1/models/sonnet")).json(), \
                    (await c.get("/v1/models/opus")).json()
        listed, one, plain = asyncio.run(run())
        s = next(m for m in listed["data"] if m["id"] == "claude-sonnet-5")
        assert s["context_window"] == 400000 and s["max_input_tokens"] == 400000 and s["max_tokens"] == 128000, s
        assert s["object"] == "model" and s["type"] == "model" and s["aliases"] == ["sonnet"], s
        assert one["context_window"] == 400000 and one["max_input_tokens"] == 400000 and one["max_tokens"] == 128000, one
        assert one["type"] == "model" and one["display_name"], one
        assert "context_window" not in plain and "max_tokens" not in plain, plain
    finally:
        restore()


if __name__ == "__main__":
    main()
