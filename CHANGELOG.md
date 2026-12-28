# Changelog

## [Unreleased]

### Added
- **8081 模型窗口声明与按模型附加请求头（2026-12-28）**：8081 (`handler="anthropic"`) 的 `models[]` 支持可选 `contextWindow`（正整数）、`maxOutputTokens`（正整数）、`extraHeaders`（字符串字典），`config_store._validate_models` 校验类型，热重载生效。
  - `/v1/models` 与 `/v1/models/{id}` 按配置输出 `context_window` / `max_input_tokens`（= `contextWindow`）与 `max_tokens`（= `maxOutputTokens`），未配置时不加这些字段，既有字段不变。当前 `claude-sonnet-5`（→ 8082 `gpt-6.1-terra`）与 `claude-haiku-4-5-20251001`（→ `gpt-6-luna`）配 `400000 / 128000`，映射未改；`claude-opus-5` 未配置。
  - `extraHeaders` 仅合并到该模型命中的 8081 转发上游头（不覆盖 host/content-length/content-type）；**默认不注入任何头（含 `X-GitHub-Api-Version`）**，8082 target 全局 `extraHeaders` 保持原样。
  - 流式 `/v1/messages` 读超时放宽至 600s（`connect=10s` 不变），翻译流式分支在上游空闲 15s 时下发 `event: ping` 保活（passthrough messages 分支因有界窥视逻辑未改，未加 ping）。
  - Claude Code 侧需同步把 `~/.claude/settings.json` 的 `CLAUDE_CODE_AUTO_COMPACT_WINDOW` 从 `180k` 改为 `400000`（可选 `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=100` 避免 80% 提前压缩）；仅 `/v1/models` 声明窗口不会改变 Claude Code 对已识别 `claude-*` ID 的内置窗口假设。
- **决策模型聚合端口 8099（handler=systemone，2026-12-03）**：新增 `gateways/systemone.py` + `targets.json` target，把散落在各端口的**决策模型**（模型列表里 `type: decision`，不生成文本，只按 `state` 回答带类型的问题）收敛到一个入口：`POST /v1/systemone`（System One）、`POST /v1/decisions`（OpenAI Decisions 格式）、`GET /v1/models`（只列决策模型并标注支持的协议）。
  - **上游路径不统一，所以必须按 model 路由**（实测）：`8082` GHE 的 `microsoft-decision-1-1` 走 `/v1/systemone`，而 `gpt-6-luna-decisions` **只认 `/v1/decisions`**（把 System One 体发过去上游回 400 `The request body is not valid JSON`）；`8093` opencode-zen 的 `jev-1.13-free` 映射 `/zen/v1/systemone`；`8094` open-go 的 `jev-1.14` / `gemini-decision-1` / `gpt-6-luna-decision` 映射 `/zen/go/v1/systemone`。路由表由 `targets.json.decisionRoutes` 驱动（`{"<model>": {"port": 8082, "systemone": "/v1/systemone"}}`），热重载生效。
  - **不做格式转换**：决策请求/响应体是上游私有契约，本端口只挑路径、原样透传 body；它不是 chat 协议，也不能塞进 8080 聚合网关（那是 chat body + SSE/JSON 语义）。
  - **凭据不进聚合层**：转发时剥掉客户端 `authorization`/`x-api-key`，由被路由到的本地端口注入自己那份 secret（与 8080 同约定）；8099 自身不进 `usage_daily`（下游端口已各自计数，避免双计），模型级 ok/err 记在 `_MODEL_STATS`。
  - **账户侧现状（2026-12-03 二次实测，Go 模型访问开启后）**：GHE 两个 + OpenCode Go 三个共 **5/6** 经 8099 全部 200——`microsoft-decision-1-1`（System One）、`gpt-6-luna-decisions`（Decisions）、`jev-1.14` / `gemini-decision-1` / `gpt-6-luna-decision`（System One）。只剩 `jev-1.13-free` 不可用：它不在 Go 模型清单内（Go 端点 400 `isn't included in OpenCode Go`），免费档 key 又回 429 `FreeUsageLimitError`（免费模型仅限 OpenCode 客户端）。
  - **两种 body 格式（同语义不同拼法）**：System One = `{model,state,questions:{id:{type:noul|choice|score,instructions,criteria}}}`，响应 `answers` 是以 id 为键的对象；OpenAI Decisions = `{model,input:"文本或 messages[]",questions:[{type:predicate|choice|score,name,instructions,...}]}`，响应 `answers` 是数组。**官方 schema（developers.openai.com/api/docs/guides/decisions）**：是/否用 `predicate`（返回 `probability`），不是 `choice`+布尔；`choice` 需 2–255 个 `{value,description}`；`score` 需 2–10 个 `{label,description}` 级别、返回概率加权均值；单请求 1–400 问；`instructions` 支持 `input_text`/`input_image` 内容块，另有 `input_json`、`prompt_cache_key`/`prompt_cache_options`/`safety_identifier`、`refusal` 应答。GHE 侧实测：`name` 必填、`choices` 只认 `value`/`description`（传 `label` 会 400）、`levels` 必须是对象数组、响应 `model` 回显 `gpt-6-luna`。
  - **Dashboard 打磨（2026-12-03 补）**：① 卡片改按 `listenPort` 升序渲染（原先按 targets.json 数组顺序，8099 会夹在 8094/8095 之间，后加端口一律错位）；② 模型表新增「协议」列，决策模型按 `decisionRoutes` 标注 `System One` / `OpenAI Decisions`；③ 页面加 `Cache-Control: no-store`，避免重启窗口渲染出的「全离线」快照被浏览器缓存；④ 端口状态探测失败重试 3 次（0.3s 间隔）再判离线，消除「刚重启整面板全红、几秒后自己变绿」的假离线。
  - **Dashboard 卡片（2026-12-03 补）**：卡片循环原先 `category=="aggregate"` 无条件跳过（假定只有 8080 手写聚合卡片），导致 8099 只出现在顶部状态点、不出卡片。修复为只跳过 `handler=="aggregator"`，8099 归入「直连网关」组，展示 `决策聚合` / `System One 决策协议` 徽章、`base_url=…:8099/v1`、六模型只读表（去掉会误导的「编辑模型」按钮——模型路由在 `decisionRoutes`）、以及 decisionRoutes 路由表；不渲染 token 输入框（8099 不持凭据）。
  - **其他**：`config_store.VALID_HANDLERS` 加 `systemone` + `decisionRoutes` 结构化校验（port 合法、不能路由到自身、至少一条协议路径且以 `/` 开头）；`handler=systemone` 免 `targetHost` 必填。测试 `test_systemone.py` 44 项（路由拼装 / 未知模型 / 协议不匹配 / 上游错误透传 / 配置校验，全离线 stub）。
- **MiniMax Token Plan 套餐额度查询（Dashboard）**：新增 `gateways/minimax_quota.py`（官方 `GET /v1/token_plan/remains` 解析）+ `dashboard/api_minimax.py`（`GET /api/targets/minimax-tokenplan/quota`），在 `minimax-tokenplan` 卡片内按需展示 5 小时窗口与周窗口的**剩余**比例、进度条与重置时间；订阅 Key 只在服务端从 `secrets.json` 读取，不下发浏览器。
  - **百分比语义是"剩余"不是"已用"**：官方字段为 `current_interval_remaining_percent` / `current_weekly_remaining_percent`，官方 CLI（`MiniMax-AI/cli`）也渲染成"剩余 / Left"。展示文案统一带「剩余」前缀，避免误读。
  - **周额度可能 > 100%**：官方对周窗口下发 `weekly_boost_permille`（本机 1500 = 1.5× 加成），CLI 的做法是 `base% × boost`，显示上限 200%。界面同时给出加成倍率与基础百分比（如"剩余 136.5% · 含 1.5× 加成（基础 91%）"），避免看成 bug。
  - **绝对用量不是没做，是官方没给**：时间窗口套餐（M Plan / Token Plan）下 `current_*_total_count` 与 `current_*_usage_count` 恒为 0，即"无绝对量"而非"用量为 0"；界面在计数缺失时显式说明，不显示假数字。按次数计量的套餐则照常显示"已用 X / Y"。
  - **M Plan 只有 5 小时与周两个额度窗口，没有月度窗口**（官方 FAQ：两个窗口均从首次使用起计时，5 小时 / 7 天，额度不跨计费周期结转）。月付/年付是订阅计费周期，不是额度窗口。
  - **视频模型只受周窗口约束**（官方 FAQ + Go 档不含视频模型）：video 行仅显示周额度；不在套餐内时显示文字状态而非空面板。
  - **测试**：`test_minimax_quota.py` 7 项（剩余百分比语义、计数缺失/存在两种口径、周加成、无限量与不在套餐内、业务错误、畸形响应、接口不泄露 Key）。

- **CodeBuddy / WorkBuddy 每日签到（Buddy加油站，100 积分/天，2026-10-10）**：`codebuddy_checkin()` 此前用成长计划（growth streak / energy）**代理**当作"签到"上报，`checkedIn` 恒为 `False`、`credits` 塞的是能量余额，dashboard 上显示的"签到"从来不是真签到。补上真实接口后，`crack_daily` 每天 03:00 自动领取，无需人工干预。
  - **端点**（本机 token 实测）：`POST /v2/billing/meter/checkin-activity-status`（状态）/ `POST /v2/billing/meter/daily-checkin`（领取，每日 100 积分）
  - **WorkBuddy 与 CodeBuddy 共用用户体系（核心结论）**：同一个 `codebuddy_token` 在 `copilot.tencent.com` / `www.workbuddy.cn` / `www.codebuddy.cn` 三域上直接可调签到接口，**响应完全一致**（uid/积分/连续天数相同）——无需为 WorkBuddy 另存 accessToken。认证只认 `Authorization: Bearer`，`X-User-Id` / `User-Agent` 实测非必需
  - **新增函数**：`codebuddy_checkin_status()`（纯查询）、`codebuddy_claim_checkin()`（领取，幂等）
  - **端点回退按 `data.active` 判定，不按 HTTP 状态码**：现行 `checkin-activity-status` 与旧版 `checkin-status` **都返回 200 + `code=0`**，旧端点恒 `active=false` 且数值全 0。社区通用写法"仅 404/405 才回退"会读到死端点并误判"今天没签到"从而重复领取
  - **重复领取是幂等成功语义**：`HTTP 400 + {"code":10001,"msg":"今天已签到，请明天再来"}` 映射为 `ok=True/already=True`，`crack_daily` 的失败重试不会误判
  - **`total_credits` 是赛季内累计不是终身余额**：赛季切换 `streak_days` 归 1、`total_credits` 重算，勿跨赛季比较
  - **签到走独立 base 列表** `CHECKIN_BASE_URLS`（国内三域），与额度用的 `BASE_URLS`（含国际站）分开
  - **文档**：`docs/codebuddy.md` 新增 §4.5（机制/端点选择坑/幂等语义/赛季边界/调度）+ 已知陷阱 #6~#8

### Fixed
- **DEBUG 日志脱敏 + 静默吞异常补日志（2026-12-28）**：新增纯标准库 `log_utils.py`（`sanitize_headers` / `sanitize_body_preview`），敏感请求头（Authorization / x-api-key / api-key / cookie）与 token 类 JSON 字段（access_token / refresh_token / token / api_key / secret / password / *_token）值只保留前 4 字符 + `***`；已应用于 `server.py` 的 422 DEBUG body 预览，非 DEBUG 行为不变。同时给 `gateways/copilot.py`、`crack_daily.py`、`crack_codebuddy_q.py`、`crack_copilot_q.py`、`crack_traework.py`、`crack_nous.py`、`gateways/nous.py` 中静默 `except Exception: pass` / 吞异常补上 `logger.warning/debug(..., exc_info=True)`，控制流完全不变；新增 `test_log_utils.py`（8 项单元测试）。
- **成功响应被误判成上游错误：模型输出里出现 `forbidden`/`api_error` 等词 → 客户端收到 403（2026-12-04）**：统一透传引擎对**所有**响应 body 跑 `_map_upstream_error` 关键词匹配，包括 HTTP 200 的成功补全——只要模型正文/思考链里出现映射表里的英文词（`forbidden`、`api_error`、`invalid_request_error`…），200 就会被改写成 403 `permission_error`，并把真实原因替换成固定文案 `Upstream temporarily over capacity.`。n8n 的 MiniMax 请求就是这样被误杀（NodeApiError: 403）。修复：① 200 且 body 是合法补全（含 `choices`/`object`）时**不翻译**；② 200 伪成功（真错误信封）翻译时打原始 body 日志；③ 翻译后的错误体新增 `upstream_detail` 字段，保留上游原文前 300 字符，不再只给一句泛化文案。实测：让模型输出 `forbidden` 的请求稳定 200，真实 404/429 仍正确翻译。
- **热重载只更新了内存 `_TARGETS`，请求路径仍用启动时的旧 target 快照（2026-10-30）**：`_vendor_server` 用 `lambda r, w: _handle_target_request(r, w, target)` 闭包捕获启动时的 target dict，而 `_reload_targets()` 是把 `_TARGETS` **整体替换成新对象**、只对端口做增删 diff——已存在端口的 server 永远持有旧快照。后果是状态分裂：dashboard `/api/targets` 显示新配置，请求却按旧配置跑。典型症状：把模型加进 `responsesModels` 后日志已出现 `♻️ 检测到 targets.json 变更`，真实请求仍 400 `not accessible via the /chat/completions endpoint`（上游只支持 `/responses`），**必须重启进程才生效**。修复：`_vendor_server` 改为按 label 每次请求现取当前 target（`next((t for t in _TARGETS if t.get("label") == label), None) or target`），端口增删 diff 逻辑不变。修复后 `responsesModels` / `models` / `secretRef` / `routePrefix` / `normalizeSse` 等行为字段的改动**热重载即生效，无需重启**。教训全文见 [docs/lessons/2026-10-30-hot-reload-closure-snapshot.md](docs/lessons/2026-10-30-hot-reload-closure-snapshot.md)。
- **MiniMax 额度查询间歇性 502「上游不可达」（2026-10-26）**：两处叠加原因。其一，额度查询原本跑在事件循环上，而 dashboard 的 crack 状态查询（`/api/crack/*/status`）用的是**同步阻塞**上游调用（`httpx.Client`），实测其运行期间一个纯内存的本地接口从 0.02s 涨到 3~5s——循环被阻塞，额度请求被饿死、连超时定时器都没机会触发，最终误报"上游不可达"。修复：额度查询改为在 worker 线程内用独立同步客户端执行（`anyio.to_thread.run_sync`），不再与事件循环争用。其二，新建客户端到 `api.minimaxi.com` 的 TLS 握手在本机要 3~5s，而 connect 超时只给了 5s，首次点击必然踩线失败。修复：改用进程内复用的专用客户端（握手只付一次，后续请求约 0.1s）并放宽 connect 超时到 10s。验证：并发压 8 次 crack 状态查询时额度查询 5/5 全部 200（此前同样条件必 502）。
- **`daily_codebuddy` 成长任务领取恒打 ✅（掩盖真实失败）**：领取未完成的任务时服务端返回 HTTP 400 `task not completed`（正常拒绝），旧代码无论成功失败都记 `✅ ... 领取任务`，整条签到链路出问题时无法从日志发现。现按 `code` 如实标 `✅`/`⚠️`，且 `claimed` 只统计真正成功的数量。
- **CodeBuddy 额度查询全线 403 导致 dashboard 额度区报错（2026-10-14）**：`/billing/meter/get-user-resource` 缺失 `User-Agent` 头时返回 `403 code=10085 请求不合法`。签到/账号/成长类端点裸 Bearer 可通，唯独额度类要求 UA，故此前 `_call()` 只发 `Authorization` 时额度查询必然失败。修复：`_call()` 统一带 `User-Agent: WorkBuddy`（已逐个实测其余端点带 UA 仍返回 200，无副作用）。修复后 11 个资源包全部正常返回、0 错误。
- **CodeBuddy 额度数字口径混用，显示出自相矛盾的结果（2026-10-14）**：`codebuddy_quota()` 的 `limit`/`remain` 取终身字段 `CapacitySize`/`CapacityRemain`，`used` 却取本周期字段 `CycleCapacityUsed`，导致 dashboard 渲染出"256 / 500（剩 500）"——已用量大于剩余量。根因是上游每个资源包下发两套口径：终身累计 vs 当前计费周期。修复：三者统一取 Cycle*（与 `cycleStart`/`expireAt` 同口径，也正是 dashboard 算"使用速度 / 约 N 天耗尽"所需），优先 `*Precise` 浮点变体，缺省回落终身字段。同时把上游按**字符串**下发的数字转成真数值并抹掉浮点毛刺（`256.40999988` → `256.41`），保证 `used + remain == limit`（11/11 项校验通过）。
- **`_call()` 失败时只报最后一个 base 的错误，掩盖真实原因（2026-10-14）**：`last_err` 被每次尝试覆写，于是"国际站 `www.codebuddy.ai` 超时"把国内站 `copilot.tencent.com` 的 `403 code=10085`（缺 UA 的真因）整个盖掉，排查时被误导成网络问题。修复：汇总每个 base 的失败原因一起抛出。
- **聚合网关熔断探测超时过短导致熔断永远无法自动恢复（2026-08-25）**：`_aggregator_prober` 探测请求超时仅 5s，而 nous（8087）等上游连"模型不存在"的 404 快速失败响应都会偶发慢到 7s+，导致探测反复超时失败 → `record_probe_result` 重置 `tripped_at` → 每 300s 重试再失败，熔断陷入死循环无法自愈（实测 8087 因 `400_client_error` 熔断后连续两轮探测窗口均未恢复）。修复：探测超时 `5s → 15s`；同时补上探测结果日志（原失败路径纯静默 `except: ok=False`，排障只能靠猜），成功打 `probe port {port}: ok, breaker cleared`，失败打 `[aggregator] probe port {port} failed: <异常类型>`。附带说明：重启服务会清空全部内存态（熔断/统计/会话粘性），本次借助重启即时解除了 8087 存量熔断。
- **所有直连网关（handler=passthrough）必须配置 secretRef 字段（2026-08-18）**：修复直连网关（open-go、deepseek、openrouter、nvidia）因缺少 secretRef 字段导致代理无法自动注入 API 密钥的问题。根因：`_handler_prepare_headers` 函数对 free/paid 无 secretRef 的端口优先使用客户端传入的 Authorization，只有客户端未传时才用 secrets.json 兜底；但客户端通常传入 dummy 密钥，导致上游服务返回 401。修复：为所有直连网关添加 secretRef 和 apikeyEnv 字段，确保代理始终注入真实密钥。规范：**所有直连网关（无论分类 free/paid/crack）都必须配置 secretRef 字段**，详见 `docs/architecture.md` §直连网关凭据注入规范。
  - **测试结果**：修复后所有直连网关和聚合网关虚拟模型均正常工作。探针测试显示：
    - 8094 (open-go): 使用 dummy 密钥成功访问，代理自动注入真实密钥
    - 8095 (deepseek): 使用 dummy 密钥成功访问，代理自动注入真实密钥  
    - 8090 (openrouter): 使用 dummy 密钥成功访问，代理自动注入真实密钥
    - 8091 (nvidia): 使用 dummy 密钥成功访问，代理自动注入真实密钥
    - 聚合网关 (8080) 所有虚拟模型：deepseek-v4-flash:agg、north-mini-code:agg:free、hy3:agg、gpt-4o:agg:free、ling-3.0-flash:agg:free 均返回成功响应
    - 熔断状态：无熔断端口，所有端口正常工作
    - 会话粘性：命中率 91.7%（12 次查找，11 次命中）

- **Messages Protocol Passthrough 架构升级（2026-08-17，Hyperplan 设计+实施）**：基于对抗性多代理规划（5 成员 3 轮交叉攻击），完成 10 个任务的增量修复，覆盖 reasoning_content echo bug、auth injection、SSRF 防护、字段白名单、能力门控、错误标准化、流式守护、完整测试套件和安全审查。详见 `docs/architecture-messages-passthrough.md` §10。
  - **核心决策**：保持 passthrough "薄"（字节流+header 策略+最小验证），三态 fail 策略（安全字段 fail-closed / 未知字段 fail-open / 语义字段 capability-driven），不合并 convert 模块
  - **关键修复**：
    - reasoning_content 多轮回传（`anthropic_convert.py`）
    - auth injection + fail-closed 凭据剥离（`server.py` `_resolve_auth` 调用）
    - SSRF egress guard（`_is_internal_host` + IPv6 映射处理）
    - 字段白名单集中化 + `thinking` 字段（`gateways/messages_contract.py`）
    - `messagesProfile` 能力门控（`targets.json` 可选配置）
    - 错误枚举扩展（7 种 Anthropic error.type）
    - 流式路径错误标准化 + Anthropic 帧守护
  - **安全审查**：发现并修复 IPv6-mapped IPv4 SSRF 绕过漏洞
  - **测试**：48 个新测试，110 个全量通过
  - **文档**：`docs/architecture-messages-passthrough.md` 添加实施结果、踩坑记录、commit 策略

- **Nous Portal 网关（8096，crack/passthrough，2026-08-11）**：直连 [Nous Portal](https://portal.nousresearch.com)（Hermes 模型订阅网关）免费 tier 的 `:free` 模型（实测 5 个：`poolside/laguna-s-2.1:free` / `poolside/laguna-xs-2.1:free` / `tencent/hy3:free` / `stepfun/step-3.7-flash:free` / `upstage/solar-pro4:free`），上游 `inference-api.nousresearch.com/v1`（OpenAI 兼容）。
  - **凭据设计（区别于其他 crack 网关）**：OAuth token 生命周期完全由 **hermes 容器**（`nousresearch/hermes-agent`，auth.json 挂载于宿主机 `/data/docker/hermes/data/auth.json`）负责（登录/刷新/回写），**auth.json 的唯一写入者 = hermes 进程（hermes 用户）**——`gateways/nous.py` 只做**只读同步**（60s 周期只读 auth.json → access_token 有效且变化才写 secrets.json 的 `nous_access_token`/`nous_expires_at`；快过期/缺失/revoke 仅告警），**代理永不触发刷新**，请求时由 crack 类通用注入逻辑加 Bearer。
  - **新文件**：`gateways/nous.py`（只读同步器 + 后台循环）、`crack_nous.py`（只读凭据提取 CLI）、`docs/nous.md`；server.py lifespan 注册 `nous_sync_loop` + 启动同步一次
  - **2026-08-11 事故修复（重要，勿改回触发刷新）**：初版曾用 `docker exec hermes ... resolve_nous_runtime_credentials(force_refresh=True)` 触发刷新，导致 Nous Portal **refresh-token reuse 判定 revoke 整个 session**（auth.json `last_auth_error` 原文：Nous refresh tokens are single-use — only Hermes may call the refresh endpoint）。根因：Nous refresh_token **单次使用**，外部触发刷新未持久化旋转后的新 refresh_token，下次复用即被判 reuse revoke；且 docker exec 默认以容器 root 回写 auth.json，属主变 `root:root` 后 hermes 主进程（hermes 用户）失去写权限。修复：移除全部触发刷新逻辑（`HERMES_REFRESH_CMD`/`_trigger_hermes_refresh`/`crack_nous --refresh`），改为只读+告警；同步器检测无 token / `last_auth_error` 时告警提示重新登录（`hermes auth add nous --type oauth`，device-code 流程）。
  - 文档：`docs/nous.md`（只读同步机制/踩坑记录/陷阱）、`AGENTS.md` 端口表与模块清单同步
- **聚合网关 8080 支持 `GET /v1/models`（2026-08-12）**：返回全部已配置的虚拟模型 id（OpenAI 格式 `{"object":"list","data":[{"id":...}]}`），opencode 等 OpenAI 兼容客户端可自动发现模型列表而无需手写；POST chat 请求仍按 body `model` 字段路由，不受影响（`gateways/aggregator/http_adapter.py`）

### Removed
- **qclaw 8085 网关下线**：上游服务已下线，移除 8085 target 与 `handler=qclaw`；dashboard 的 qclaw 专属渲染分支/CSS/文案、状态查询与凭据 schema 专属逻辑，以及 `docs/qclaw.md`、`QCLAW_19000_GATEWAY_REVERSE.md` 和各文档中的 qclaw 段落/端口表条目/索引链接同步清理。
- **legacy 单端口模式彻底下线（2026-08-08）**：8081 早期是「一个端口按 `PREFERRED_PROVIDER` 选后端 + LiteLLM 翻译」的单端口代理，多端口架构上线后这条路径已长期无人走，本次连同其全部依赖一次性删除。
  - **删除 legacy `/v1/chat/completions` 端点**：8081 不再提供 OpenAI 协议入口（各 target 端口自己的 `/v1/chat/completions` 不受影响）
  - **删除 `PREFERRED_PROVIDER` 机制**：连同 `targets.server` 段的 `preferredProvider` / `legacyModels` / `copilot` / `qclaw` 四个旧键一并移除。`DEFAULT_SERVER_CONFIG` 现在只剩 `listenPort` / `dashboardPort` / `log` / `cache` 四个键；旧配置里残留这些键不会报错，深合并时静默丢弃
  - **移除 LiteLLM 依赖**：`import litellm`、`convert_anthropic_to_litellm` 及整个 `_PROVIDER_STRATEGIES` 策略族、OAI↔Anthropic 转换（`_convert_oai_to_anthropic`）、`_close_json_fragment` 全部删除。`gateways/translate.py` 从 ~370 行缩到 ~130 行，只剩 token 估算族 + `clean_gemini_schema`
  - **删除 `/v1/messages` 的分支 B / 分支 C**：分支 B（copilot 原生透传）与分支 C（LiteLLM 翻译）移除，只保留分支 A：查 `models[]` 拿 `{port, model}` → `anthropic_convert` 翻译 → httpx 转发本地端口 → 译回 Anthropic。**未在 `models[]` 配路由的模型直接返回 404**，不再有兜底路径
  - **validator 模型映射退化**：`MessagesRequest` 的模型 validator 不再做 provider 前缀改写/大中小模型映射，只保留 `original_model` 记录

### Changed
- **全局模型别名解析收窄到 8081（方案 A，2026-08-16）**：`_handler_prepare_body` 中的 `_resolve_model_alias(_MODELS_CFG, ...)` 只对 `handler=="anthropic"`（8081）生效，其他 target 端口模型名**原样透传**给自己的上游。此前对所有端口生效，会把 8082 上 `claude-sonnet-5` / `claude-haiku-4.5` 劫持跨端口路由到 8080 聚合网关（映射 deepseek-v4-flash:agg / hy3:agg），永远到不了 8082 自己的 GHE 上游。实测 GHE（copilot-api.bmw.ghe.com）claude 模型 `supported_endpoints` 原生包含 `/v1/messages` 与 `/chat/completions`，直连 `/v1/messages` 返回 200；修复后 8082 两个协议均可直通 GHE。8081 `/v1/messages` 翻译路由（server.py 内 `_resolve_model_alias` 调用）不受影响，别名表（`claude-sonnet-5`→8080、`claude-haiku-4-5-20251001`→8080、`claude-opus-5`→8082）保持原样。
- **`/v1/messages/count_tokens` 改纯 tiktoken 估算**：不再经 LiteLLM 转换，直接走 `_estimate_messages_tokens`（含 system 与 tools 的文本提取），无网络调用、无第三方翻译层
- **`COPILOT_*` 配置函数化**：原 `server.copilot` 段的 GHE host / integration id / 大中小模型名改为每次调用实时推导，`gateways/copilot.py` 新增 `_copilot_api_base()` / `_copilot_integration_id()` / `_copilot_big_model()` 等，数据源是 copilot target（8082/8083）的 `targetHost` / `extraHeaders` / `modelRoles`。同理原 `server.qclaw.baseUrl` 由 qclaw target 的 `targetHost` 承载。配置从此单一事实源在 target 定义里，不再两处各写一份
- **文档同步**：`AGENTS.md` / `README.md` / `README-zh.md` / `docs/architecture.md` 移除 LiteLLM 依赖、provider 策略机制、四个 server 段旧键的描述，8081 路由说明改为单一路径 + 404 语义

### Changed (架构统一, 2026-08-08)
- **DeepSeek 用通用 `passthrough` + `stripV1` 表达无 `/v1` 上游**：原自定义 `deepseek` handler（仅用于路径重写）废弃，`VALID_HANDLERS` 移除 `deepseek`。DeepSeek target（8095）改用 `handler="passthrough"` + `stripV1:true`——`_rewrite_upstream_path` 新增 `stripV1` 分支，把客户端 `/v1/xxx` 剥成 `/xxx`（上游 `api.deepseek.com` 根路径直接挂 `/chat/completions`，无 `/v1`）。`routePrefix` 是替换语义无法删除 `/v1`，`stripV1` 是通用「删 /v1」表达。
- **dashboard 分类统一**：8081 anthropic target 归入独立「Anthropic 入口」组（不再误入直连网关）；卡片由 `targets[]` 循环统一渲染（含运行状态 / 统计 / 嵌套 models 表），删除原手动 8081 卡；`_model_details_html` 兼容 `{name, aliases, target}` 路由型结构。
- **`PUT /api/models` 保存路径修正**：模型定义写 `targets[]` 的 anthropic target 嵌套（原写顶层导致 `duplicate model name`——顶层与嵌套同名冲突）。
- **8081 成为 `targets[]` 中一个普通 target（handler=`anthropic`）**：8081 不再是"特殊端口 + 全局配置"，而是与其他 target 一致，由 `targets[]` 里 `label`/`listenPort:8081`/`handler:"anthropic"` 的那条定义。server.py 启动时扫 `targets[]` 找 `handler=="anthropic"` 的 target 作为 Anthropic 翻译入口，`_MODELS_CFG` 从该 target 读取。
- **dashboard + 全部 `/api/*` 管理 API 拆到独立端口 8079**：新增 `server.dashboardPort`（默认 `8079`）。dashboard 与所有 `/api/*` 路由挂在独立的 8079 app；8081 仅保留 Anthropic 翻译端点（`/v1/messages` / `count_tokens` / `/v1/models` / `/api/tags` / `/`），其 `/dashboard`、`/api/*` 请求由 `_DASHBOARD_PORT` 反向代理到 8079。dashboard 地址改为 `http://<IP>:8079/dashboard`（8081 的反向代理仍可用，属转发）。
- **`models` / `modelDefaults` 迁入 anthropic target 嵌套**：原 `targets.json` 顶层的 `models[]` / `modelDefaults` 迁移进 `targets[]` 的 8081 anthropic target 内部；server.py 从该 target 读嵌套字段填充 `_MODELS_CFG`，顶层残留的 `models` / `modelDefaults` 不再是有效数据源（仅保留兼容加载）。dashboard「模型定义」modal 经 `GET/PUT /api/models` 读写该嵌套字段。
- **`server` 段新增 `dashboardPort`（第四个键）**：`DEFAULT_SERVER_CONFIG` 现有四个键 `listenPort` / `dashboardPort` / `log` / `cache`（详见 §Added 配置架构整合条）。
- **文档同步**：`AGENTS.md` §3/§4/§7/§9、`docs/architecture.md`（端口表/schema/模型定义/dashboard 地址）、`README.md` / `README-zh.md`（端口表/dashboard 地址/server 段键/models 位置）同步到 8079 拆分与 8081-as-target 现状。

### Added
- **配置架构整合：`.env` 废弃 → `targets.json` 顶层 `server` 段（2026-08-07）**：配置文件从三个（targets.json / secrets.json / .env）收敛为两个（targets.json / secrets.json）。原 `.env` 的非私密运行配置整体并入 `targets.json` 顶层新增的 `server` 段，`.env` 已删除（备份 `.env.bak`）
  - **`server` 段 schema**（`config_store.py` 的 `DEFAULT_SERVER_CONFIG`，用户段与默认做一层深合并）：`listenPort`（原 ANTHROPIC_PORT，默认 8081）/ `preferredProvider`（原 PREFERRED_PROVIDER，默认 openai，**仍被模型映射消费**，非死代码）/ `legacyModels{big,medium,small}`（原 BIG/MEDIUM/SMALL_MODEL）/ `log{debug,file,retentionDays,rotateWhen,rotateInterval}`（原 DEBUG/LOG_*）/ `cache{enabled,maxSize,ttlSeconds,maxItemSizeKb}`（原 CACHE_*）/ `copilot{gheHost,integrationId,bigModel,mediumModel,smallModel}`（原 COPILOT_*）/ `qclaw{baseUrl}`（原 QCLAW_BASE_URL）
  - **迁移脚本**：`scripts/migrate_env_to_targets.py`（一次性，旧 `.env` → `targets.server` 段）
  - **导出/导入升级到 v2**：`GET /api/config/export` / `POST /api/config/import` 结构改为 `{version, exportedAt, targets, secrets}`（`version=2`），移除独立 `env` 段（运行配置已在 `targets.server`）；导入校验 version + `validate_targets`（失败 422 不写盘），成功写两文件 + `_reload_targets()`（端口 diff）+ `_refresh_secrets()` 即时生效
  - **死代码清理**：删除因配置整合而失效的 `.env` 加载/`ENV_EXPORT_KEYS` 写回等相关路径
  - **8081 转发统一引擎**：8081 anthropic-compatible 入口与 target 端口共享同一 HTTP 转发引擎（`server_http.py`），去除重复分支
  - **文档同步**：AGENTS.md §3 / README.md / README-zh.md / docs/architecture.md / docs/windows-deployment.md / scripts/windows/{README.md,start_proxy.bat} 去除 `.env` 作为配置源的引用，改述 `server` 段（`.env.bak`/迁移脚本/CHANGELOG 历史记录处保留）
- **全量配置导出/导入（2026-08-07）**：`GET /api/config/export` + `POST /api/config/import`（dashboard「📦 导出配置 / 📥 导入配置」按钮），把两个 gitignored 配置源（targets.json / secrets.json）打包成**单个 JSON**（v2：`{version, exportedAt, targets, secrets}`），实现"从 GitHub 下载代码 → 导入一个配置文件 → 达到现有配置效果"的迁移诉求
  - **导出**：`GET /api/config/export` 聚合两源返回（含完整私密凭据，前端提示妥善保管）
  - **导入**：`POST /api/config/import` 校验 version + `validate_targets`（失败 422 且不写任何文件，原子性），成功写两文件 + `_reload_targets()`（端口 diff）+ `_refresh_secrets()` 即时生效
  - **物理文件保持分离**：热重载粒度（targets mtime 2s / secrets 即时）与私密凭据隔离是刻意设计，导出/导入仅做快照级打包还原，不合并配置源
  - 测试：test_dashboard.py 新增 5 用例（导出完整性/含真实凭据/导入往返+热重载+还原/拒绝坏版本/拒绝非法 targets）
- **dashboard/ 子包拆分（2026-08-07）**：`dashboard/routes.py`（3235 行）按职责拆为装配入口 + 7 个子模块，逻辑逐字节不变、行为零变化，server.py 挂载点零改动（仍 `from dashboard.routes import dashboard_router`）
  - `dashboard/routes.py`（74 行）：定义 `dashboard_router` + import 子模块触发路由注册 + re-export
  - `dashboard/frontend.py`：`DASHBOARD_STYLE` + HTML 渲染辅助函数（`_html_escape`/`_get_lan_ip`/`_format_uptime`/`_model_details_html`/`_build_card_html`）+ `dashboard()` 页面
  - `dashboard/schemas.py`：5 个 Pydantic 请求体模型（`ModelsUpdate`/`AggregateConfigUpdate`/`TargetUpdate`/`SecretUpdate`/`SecretBulkUpdate`）
  - `dashboard/api_*.py` ×5：18 个 `/api/*` 路由按业务分组（targets/models/aggregate/secrets/crack）
  - 热重载全局沿用 `import server as _srv` + `_srv.X` 访问；`test_targets_schema.py::test_api_targets_shape` 扫描范围扩展至 dashboard/ 子包

- **配置能力统一 P1**（依据 `docs/config-capability-unification.md` §4）：三个编辑 modal 共享基础设施 + 用户可感知的"改动=生效"反馈
  - **作用域提示**：每个 modal 顶部新增 `mm-scope` 条，明示「本页改什么、不改什么」——models-modal 影响 8081、agg-modal 影响 8080 聚合、model-modal 仅影响该端口白名单
  - **保存成功反馈升级**：三个 save 函数统一 `mmMsg()` 提示，并追加「已保存 N 个 X → Y 卡片已更新」
  - **保存后局部刷新**：新增 `refreshCardDom(port)` 重拉 dashboard HTML、替换目标卡片 DOM、保留手风琴展开态。**不再 `location.reload()`**（仅 prune/recrack/doReload/credentials 仍用全页，符合各自职责）
  - **悬空引用警示条**：后端新增只读 `GET /api/config/dangling` 扫描 `models[].target` 与 `virtualModels.{vm}.{defaultPool|fallbackPool}[]` 的端口存在性 + 模型白名单匹配；dashboard 顶部 `<div id="dangling-bar">` 由 `loadDanglingBar()` 在初始化与每次保存后拉取渲染，命中项显示 `<code>path</code>` + 原因
  - **共享 JS 函数**（`mmMsg` / `mmInsertRow` / `mmOwnsNode` / `mmScope`）：四个 add 函数全部走 `mmInsertRow`，三个 save 全部走 `mmMsg`；`mmOwnsNode` 是 Bug 1（嵌套锚点撞名）的双重保险
  - **顺手重构**：手风琴 IIFE → 具名 `bindCardAccordion`（可重绑，支撑局部刷新）；卡片增加 `data-port` 属性供 `refreshCardDom` 锚点
- **SSE 帧规范化层（`normalizeSse`，2026-08-05）**：passthrough 端口新增可选的上游 SSE 帧清洗能力，用于修正不合规上游。配置驱动（targets.json `normalizeSse` / `normalizeFinishReason`），不硬编码 label；当前对 codebuddy 启用
  - `_SseLineBuffer`：按 `\n` 切行的缓冲器，重组跨 TCP chunk 的半截 SSE 帧。**纯字节透传时无需要，但一旦要逐帧改写就必须先重组**，否则会切坏 JSON（原诊断逻辑按 chunk 边界 `splitlines()` 只影响日志准确性，改写模式下则会污染数据流）
  - `_normalize_codebuddy_sse_line`：逐帧规范化，清洗**所有空值字段**（`content`/`reasoning_content`/`tool_calls`/`function_call`/`refusal`/`extra_fields`）+ `finish_reason:""` 归一为 `null`；有内容的结构字段严格保留
    > 首版曾采用"保守策略"保留 `tool_calls` 等空字段，后经实测推翻——见下方 Fixed 的续修条目
  - 三条工程红线：① 诊断统计基于**改写前**的原始行（否则规范化自身的 bug 会掩盖上游真实异常）；② 解析失败/畸形帧/`[DONE]`/keep-alive 一律原样透传，绝不吞帧或中断流（流断了比渲染难看严重得多）；③ 未改动的帧返回原对象，保住大部分帧的零序列化开销
- **聚合网关 8080 端口**（`aggregator.py` + `config_store.py` aggregate/aggregator 支持）：
  - 虚拟模型 id（agg:xxx）→ 默认池（权重/平等）+ 降级池（可为空）路由，可配置重试次数
  - 会话保持（`(虚拟模型id, session_id)` → 成员，本地缓存 + TTL），防止同会话漂移丢缓存
  - 熔断摘除：下游响应匹配 `quotaErrorPatterns`（额度/积分不足）→ 按端口摘除全部模型，dashboard 状态展示 + 每 300s 最小探测恢复；与 429 限流（`_VENDOR_ERROR_PATTERNS`）严格区分
  - 监控：`/api/aggregate/status`（每成员请求/成功/失败/降级/延迟 + 会话命中率 + 熔断状态），dashboard 聚合卡片 10s 自动刷新
- **8081 转发目标可配置**（`anthropicForward`）：`defaultPort` + 按模型 `modelMap` 映射（可指向聚合模型 agg:xxx 或非聚合），dashboard「转发配置」编辑
- **dashboard 配置编辑**：8080「编辑配置」modal（虚拟模型/池成员/权重/retries 增删改）+ 8081「转发配置」modal；卡片头/详情区与其他卡片统一（监控视角为主）
- **trae-work 模型列表自动同步**（`_trae_fetch_models`）：`/v1/models` 从上游 `get_detail_param` 实时拉取（TTL 5 分钟），过滤 `__dev`/不可用/隐藏，失败回退配置 → 静态列表
- **trae-work 传图支持**：`_openai_to_trae_body` 按标准 OpenAI `image_url:{url}` 格式透传；图片能力仅对内置多模态模型开放（`Doubao_1_6`/`qwen-3.7-plus`/`minimax-m3`/`Doubao-Seed-2.0-Code` 实测成功）
- **破解网关额度/签到状态查询**（dashboard `GET /api/crack/{label}/status`）：`crack_*_q.py` 模块族 + `crack_common.CRACK_STATUS_HANDLERS` 注册表
  - `crack_copilot_q.py`：copilot-enterprise（GHE，`api.bmw.ghe.com/copilot_internal/user`）+ copilot 个人版（`api.github.com`，quota_snapshots）
  - `crack_qclaw_q.py`：QClaw 积分余额（`jprx.m.qq.com/data/4110/forward`）+ 今日 token（4075）+ 流水（4222），认证从 177 提取（userInfo/jwtToken/device-id）
  - `crack_codebuddy_q.py`：CodeBuddy 资源包额度（`billing/meter/get-user-resource`）+ 成长计划任务/连续天数（`/v2/activity/growth/*`）
- **8083 个人版 copilot 端口**：上游 `api.githubcopilot.com`，token 从本地 `/root/.copilot/config.json` 破解（`copilot_personal_token`），与 8082 企业账号完全隔离
- **统一每日任务 `crack_daily.py`**：插件化调度器（DAILY_HANDLERS 注册表），单一 cron 入口 `scripts/cron/crack_daily.sh`（每日 03:00），无 key 网关自动跳过
- dashboard `isFree` 标签尊重 targets.json 显式配置（crack 类可标记"收费"）
- 横向扩展多端口架构：一端口一供应商（8082 copilot / 8084 codebuddy / 8085 qclaw / 8086 trae-work 预留 / 8090-8094 免费代理）
- targets.json 新 schema（category/isFree/handler/crackTool/secretRef/enabled/modelMapping/reasoning）
- secrets.json 私密 key/token 存储（gitignore，dashboard 热更新）
- 独立破解工具 crack_qclaw / crack_codebuddy / crack_copilot / crack_traework（统一 CLI）
- dashboard 管理界面：REST API（/api/targets、/api/secrets、/api/reload、recrack）+ token/isFree 编辑表单
- 配置热重载：mtime 轮询（2s），端口动态增删，无需重启
- **gemini-native handler**（8092）：OpenAI ↔ Google 原生 generateContent 协议转换（流式/非流式/工具/image inline_data），替代旧 OpenAI 兼容端点
- **dashboard 分类栏**：聚合网关（8081）/ 破解网关 / 直连网关 三组，带数量徽标
- **模型编辑弹框**：modal + iOS 滑动开关 + 总开关（全开/全关/部分开 indeterminate）+ 搜索框 + 编辑态自动拉取下游真实模型列表（失败降级配置）
- **crackEnv 环境检测**：破解按钮按当前 OS/依赖置灰（非 Windows 的 codebuddy/qclaw 提示"仅支持 Windows，待后续补齐"）
- **8081 anthropic-compatible 统计**：卡片改名 + `/v1/messages` 请求数与模型级统计（中间件记录）
- **可粘贴 base_url**：卡片详情显示局域网 IP + 端口 + 后缀（crack/gemini 统一 /v1，free/paid 透传 routePrefix）
- **Windows 启动脚本子目录化**：scripts/windows/（VBS/BAT/PS1 内部动态定位项目根，不再硬编码路径）

### Fixed
- **codebuddy system 消息位置敏感触发 content_filter（2026-08-08，cd09d52）**：腾讯上游对 **`messages[0]` 里 role:"system" 消息**做结构检查 100% 触发 content_filter（HTTP 200 空 SSE + `finish_reason=content_filter`），**同一段 system 内容放顶层 `system` 字段则不触发**——与内容无关，是位置敏感。现象：走 8081 的 sonnet（hy3:agg → 8084）100% 失败零输出，同会话 opus/haiku 走其他池（qclaw/openrouter）正常。排除链（二分+反证法）：非偶发、非长对话、非单一关键词、非聚合网关——决定性对照是直连 8084 时 `messages[0]` vs 顶层字段两种放法。修复：`anthropic_convert.py` 的 `convert_anthropic_request_to_openai` 把 system 移出 messages[]，非空时写顶层 `system` 字段。验证：用户完整请求（29 条历史 + 完整 Claude Code system prompt）经 8081 全链路 content_filter=0、完整响应。文档：docs/codebuddy.md §6.3（含排除链表与同类风险检查）、AGENTS.md 网关级陷阱同步

### Changed
- 8082 从 PREFERRED_PROVIDER 动态切换改为固定 copilot
- qclaw 配置从 .env 迁入 targets.json 的 8085 条目
- 8081 转发目标由 anthropicForwardPort 配置（默认 8082）
- 8092 gemini-openai → gemini（handler=gemini-native）
- README 精简为多端口架构视角，Windows 部署坑拆至 docs/windows-deployment.md
- **配置架构收敛（2026-08-05）**：私密凭据唯一事实源 = `secrets.json`（dashboard 热编辑 + mtime 热重载 2s 生效）。`.env` 只留非私密运行配置（`DEBUG`/`LOG_*`/`COPILOT_GHE_HOST`/`COPILOT_INTEGRATION_ID`/`COPILOT_*_MODEL`/`PREFERRED_PROVIDER`）。`COPILOT_GHE_TOKEN` 并入 secrets.json `copilot_token`（同源，server.py 翻译层 `_load_vendor_targets`/`_reload_targets`/`_refresh_secrets` 热重载同步）；`.env` 冗余 `CODEBUDDY_TOKEN` 已删（target 走 secretRef）
- `test_qclaw_429.py` → `test_error_code_mapping.py`：覆盖面早已超出 qclaw（多网关多格式错误码映射 + LiteLLM 限流路径），原名有误导性；同步更新 `docs/error-code-mapping.md`
- **每日任务 handler 签名统一**（`crack_daily.py`）：全部改为 `fn(secrets, out, secrets_path=None)`，删除 `main()` 里 `if label in ("trae-work","codebuddy")` 的硬编码分流。此前两类签名并存，新增网关需同步改 `main()` 分支（易漏）；现调用点无分支，扩展只需在 `DAILY_HANDLERS` 加一行
- 调度约定收敛为单一事实源：完整扩展方式与设计理由写入 `crack_daily.py` docstring（含"为什么是单一 cron 而非 systemd timer / APScheduler"及升级触发条件），`AGENTS.md` §5.3 与 `docs/crack-tools.md` 只保留速查与指针，避免同一段约定在多处重复导致改动不同步

### Removed
- **`scripts/cron/trae_work_daily.sh`**（死代码）：功能早已被 `crack_daily.py` 的 `daily_traework()` 完全覆盖且实现更优（旧脚本无脑调 `--claim`，新实现先 `checkin_status()` 判断今日是否已签到，幂等）。crontab / systemd / 代码均无引用，唯一作用是让人误以为 trae 签到归它管。同步清理 `docs/trae-work.md` 两处过时引用（§6.3 自动续期、代码位置表）
- `_write_response` 的 `log_sse` 分支从"按 chunk 边界 splitlines 只读诊断"改为"行缓冲逐帧处理"，为规范化提供正确的分帧基础；诊断日志新增 `normalized=N` 计数

### Changed
- **8081 模型列表统一数据源（2026-08-05）**：移除硬编码 `_ANTHROPIC_PORT_MODELS`（曾含 `claude-opus-4-20250514` / `claude-sonnet-4-20250514` / `claude-haiku-4-20250514` 三个带日期死名单——无法被 `_resolve_model_alias` 命中，展示但不可用，误导客户端与监控视图）。新增 `_anthropic_port_models()` 动态来自 targets.json 顶层 `models[]`（与 dashboard「模型定义」编辑视图同一数据源），替换 `__proxy_info__` / socket `/v1/models` / FastAPI `list_models()` / dashboard 8081 卡片共 5 处引用；`_build_models_list` 的 `_claude_aliases` 硬编码分支同步改为动态生成（name + aliases 均可命中）。**监控视图新增「别名」列**（`_model_details_html` 正常态表格，数据源含 aliases 字段即渲染，空别名显示 —），监控展示什么 = 编辑视图改什么，彻底消除歧义
- **dashboard 三个编辑 modal 统一升级到 agg-* 视觉体系（2026-08-05）**：借鉴 8080 聚合配置编辑器（agg-modal）的样式风格与选项便捷性——
  - **模型定义 modal（models-modal）**：窄 modal → `modal-wide`；端口/模型从纯手输改为**联动下拉**（端口下拉带供应商名「8082 · copilot-enterprise」→ 选端口后重建模型下拉只显示该端口真实模型 → 下拉外值自动补「(自定义)」选项）；`openModelsEditor` 并行 fetch `/api/aggregate/config` 注入 `_aggAvailablePorts` 数据源；`onAggPortChange` 选择器兼容 `.mm-row`（聚合编辑器与模型定义联动共用同一套函数）
  - **模型编辑 modal（model-modal）**：搜索框始终置顶、总开关+「共 N 个/已开启 M 个」统计条并入 summary 条、模型列表带边框容器 + hover 态、添加区独立分层；兼容类名（`mrow`/`model-show`/`model-master`/`model-search` 等）全部保留，test_dashboard 契约不变
  - **凭据 modal（cred-modal）**：独立 `cred-*` 旧体系（圆角 14px 与 modal 16px 不一致、固定 560px 宽）并入标准 `modal-overlay > modal` 体系；`cred-field` 对齐 `agg-field` 纵向字段风格；表单/JSON 双 tab 与 schema 驱动渲染保留

### Fixed
- **crack 类透传客户端 `x-api-key` 导致上游 401 invalid_format（2026-08-05）**：`_handler_prepare_headers` 对 crack 类只注入 `authorization`（secrets.json 真 token），未删除客户端透传的 `x-api-key`。8081 翻译转发链路（Anthropic 客户端带 `x-api-key: dummy` → 8084 codebuddy）上游 `copilot.tencent.com` **优先用 x-api-key 校验**，无视已注入的 authorization → 401 `{"message":"invalid_format"}`（直连 8084 带 `Authorization` 正常，带 `x-api-key` 必现）。修复：crack 类注入 authorization 后 `fwd_headers.pop("x-api-key", None)`——凭据唯一事实源 secrets.json 不受影响（与「私密凭据收敛约定」一致）。**由 dashboard 重构后的全链路功能测试暴露**：配置编辑 → Anthropic→OpenAI 翻译 → 转发聚合/破解/直连网关逐段验证时发现
- **codebuddy 思考链被切成数百个独立思考块（2026-08-05，续修）**：前次只删空 `content` 解决了一半。真实现象**不是文本换行，而是思考链被拆成几百个独立块**——上游每帧 delta 都塞满"存在但为空"的结构字段（`tool_calls:[]` / `function_call:null` / `refusal:""` / `extra_fields:null`），而 opencode 用的 Vercel AI SDK（`@ai-sdk/openai-compatible`）按**"键是否出现"**判断段落边界：见 `tool_calls` 键即认为工具调用段开始 → 结束当前 reasoning part → 下一帧再开新 part（实测 597/599 帧命中）。现改为清洗全部空值字段（含首帧 `function_call:{"name":"","arguments":""}` 这种空内容 dict，`== None` 匹配不到需单独判断），带内容的 `tool_calls`/`function_call` 严格保留。实测带 `tool_calls` 键的帧 597→0，最终 589 帧为纯 `('reasoning_content',)`
  > **判断失误复盘**：首版特意保留这些字段，理由是"对本 bug 零收益，却可能破坏依赖键存在性做类型推断的客户端"——恰恰相反，正是"依赖键存在性"这一特性导致切段。教训：面对未知客户端解析逻辑，"保守保留"不必然安全，应先确认客户端 SDK 的分段规则。另一教训：现象描述精确度决定排查方向，"换行"与"拆成多块"是两个完全不同的问题
- **每日任务调度健壮性缺口（2026-08-05）**：架构评审后修复四处隐患——① **失败完全静默**：`main()` 恒返回 0 且 handler 结果被丢弃，任务挂了无人知晓（可能连续多天错过签到才发现）。现按 handler result 里的 `error` 判定失败并返回退出码 1，crontab 的 `||` 钩子追写 `logs/crack_daily.alert`；② **日志放 `/tmp`**：容器重启即清空，且违反项目自己定的"跨进程状态勿用 /tmp"约定（代理 `PrivateTmp=true` 根本读不到），迁至仓库内 `logs/crack_daily.log`；③ **无超时上限**：某网关上游卡死会拖垮整个 daily，外层加 `timeout 300`（超时码 124 同样触发告警）；④ **无重试**：网络抖动导致当天签到失败即错过，现失败自动重试一次（`--retry-delay` 可调，各 handler 均幂等——签到类先查状态再领取）
- **codebuddy 思考帧夹带空 `content`（2026-08-05，kimi-k3-1 等 reasoning 模型）**〔首版修复，仅解决一半，完整修复见上方续修条目〕：根因**不在拼接逻辑，而在帧结构透传**——上游 `copilot.tencent.com` 返回的 SSE 帧不符合 OpenAI 协议：思考阶段每帧夹带 `"content":""`（实测 465/465 帧命中），正文阶段反过来夹带 `"reasoning_content":""`，且 `finish_reason` 用空串而非 `null`。8084 是 `passthrough` 纯字节转发（`aiter_bytes()`），畸形帧原样透传给客户端；客户端见 `content` 键即认为正文块开始 → 结束当前思考段 → 下一帧再开新段 → 逐字换行。**定位关键佐证**：正文阶段同样逐词发送却无此现象，两者唯一结构差异就是思考帧多了空 `content`，据此排除了"客户端把每个 SSE 帧当一行渲染"的可能。修复见 Added 的 SSE 帧规范化层。实测思考帧空 content 465→0、正文帧空 reasoning 67→0、finish_reason 空串 586→0，思考链与正文内容完整无损
- openrouter 免费池限流文案未被识别 —— `_VENDOR_ERROR_MAPS` 新增 `rate-limited` 关键词（上游返回 `temporarily rate-limited upstream`，2026-08-05 实测 `gemma-4-31b-it:free` 命中），原映射表未覆盖导致该类限流未翻译成 429
- 【模型映射】按钮误扩散到所有 target 卡片 —— 改为仅 8081 转发网关专属
- `config_store.load_targets` 丢弃顶层 `anthropicForward` 字段 —— 保留并校验
- 聚合引擎启动预初始化（首请求前 `/api/aggregate/status` 即可用）
- dashboard 卡头状态位显示请求数而非运行状态（8081）—— 固定显示"运行中"
- 模型编辑弹框保存时总开关行（"全部模型"）被误存为模型 —— 前端跳过无子开关行 + 后端 API 防御性过滤
- qclaw handler 客户端不带 system message 时上游 400 —— asyncio 端口补齐 system 消息（与 FastAPI 路径一致）
- config_store.py 合法 handler 校验遗漏 gemini-native
- **codebuddy 非流式请求自动转流式聚合**：上游（copilot.tencent.com）对所有模型拒绝非流式 chat（11101），代理检测后自动 `stream:true` 重试并聚合 SSE 为完整 JSON（含 reasoning_content/tool_calls/usage），非流式客户端也可用
- **trae-work 工具历史协议（seed-code 空响应修复）**：`_openai_to_trae_body` 将 assistant `tool_calls` 文本化拼入 content（`[Tool Call: name]\nArguments: args`）、`role=tool` 消息转 `user` 加前缀（`[Tool Call Result: name]`）——修复 `Doubao-Seed-Code` 对孤立 tool 消息返回 200+空 SSE 流（0 chunks）问题；响应侧兼容 output 新格式（`type:text/content/reasoning`，2026-05）、SSE `error` 事件不再静默（WARNING+文本透传）、过滤 `Building prompt:` 进度提示（逆向 trae-local-api 对照）
- **trae-work 采样参数透传**：`temperature/top_p/presence_penalty/frequency_penalty/stop/seed/n` 尽力透传，`max_tokens` 截断 128000
- **trae-work 排队处理（简化）**：上游 `request_wait_in_queue` 事件 → 直接返回繁忙提示终止（不做降级重发，曾实现分档降级后撤回）
- **trae-work [Tool Call:] 文本格式解析**：seed-code 模型从历史文本化格式学到 `[Tool Call: name]\nArguments: {...}` 纯文本输出（非 DSML/tool_calls 事件）——扩展 `_parse_dsml_tool_calls` 识别该格式（分片半截检测 + arguments 平衡括号提取），避免原始标记透传客户端导致 IDE 不识别；修复 arguments 混入 reasoning 文本 bug
- **trae-work 流式架构重构：正文纯累积 + 流结束统一解析**（`_resolve_trae_text`，替代原"边收边猜是否为标记"的启发式方案）：曾在流式接收阶段实时判断 chunk 是否为工具调用/reasoning 标记的开头/半截（`_is_potential_toolcall_prefix` 等），陆续暴露三种真实抓包变种 bug——`[Tool Call:` 开头 `"["` 独立成 chunk 被误判丢弃、`{"reasoning_content":"..."}` 子串检测导致缓冲区永久判定为"疑似标记"从而无限期挂起（表现为卡顿数秒）、reasoning JSON 被截断永不闭合同样导致无限期缓冲；参考 `trae-local-api` 官方实现架构（流式阶段只做纯文本累积，上游流结束后对完整文本一次性解析），重写为：`response`/`content` 正文流式阶段只累积不转发，`reasoning_content`/原生 `tool_calls`（结构化字段，无歧义）逐 chunk 立即转发，流结束后统一解析清洗（DSML/`[Tool Call:]`/`<tool_call>` XML 三种格式）。非流式路径同步复用同一套解析逻辑
- **DSML 标记解析修复（`_DSML_PAIR_RE`）**：原 `_DSML_FN_RE` 非贪婪匹配 `<｜function｜>(.*?)</｜function｜>` 会在内层 `<｜function name｜>...</｜function｜>` 的闭合处提前终止（两者共用同一闭合标记字符串），导致 `<｜parameter｜>` 从未被捕获到块内——该函数自引入以来从未真正工作过（补充单元测试时发现），现改为一次性配对正则同时捕获 name+parameter
- **trae-work reasoning 多段提取修复**：`_extract_reasoning_text` 曾用 `.search()`/`.sub(count=1)` 只提取/摘除第一段 `{"reasoning_content":"..."}` JSON 字面量，而 seed-code 会把多段思考拆成多个独立 JSON 拼接输出——后续几段原样以裸露 JSON 字面量泄漏到正文；改用 `.finditer()`/`.sub()`（不限 count）处理全部片段
- **trae-work `<tool_call>` XML 参数提取修复 + 同类问题根治**：`_TOOLCALL_XML_JSON_RE` 用正则 `\{[\s\S]*?\}` 非贪婪匹配 `arguments` JSON 对象，遇到嵌套花括号（如 `edit` 工具 oldString/newString 里的 JS 代码 `{{}}`）或转义引号会在第一个 `}` 处提前截断，`json.loads` 校验失败、`tool_calls` 解析为空，导致整段 `<tool_call>...</tool_call>` 原始文本泄漏到正文（表现为 IDE 界面直接显示裸露的工具调用 JSON，未被解析执行）。教训：**任何"提取 JSON 对象子串"场景一律禁止用正则模拟花括号配对**，统一改用平衡括号扫描 `_extract_balanced_json`（原仅用于 `[Tool Call:]` 文本格式，现 DSML/XML 两条路径同步收编）。这是同一类错误连续第三次出现（DSML 配对正则、reasoning 多段提取、这次的 XML JSON 提取），已做代码级审查确认无残留同类正则
- **trae-work 回归测试套件**：`test_trae_protocol.py`（单元 71 项，无网络，覆盖 reasoning 多段提取 + XML 嵌套花括号/转义引号/未闭合三种真实抓包变种）+ `test_trae_work_e2e.py`（端到端 14 用例矩阵，`scripts/test-cases/trae-work/`），改完相关代码必须完整跑一遍

---

## 2026-07-16 — qclaw-local provider 方案落地 + 19000 网关机制完整破解

### 新增

#### `qclaw-local` provider（方案2：寄生代理）

- 新增 `qclaw_inject.js`：通过 Electron inspector 在 QClaw 主进程内注入 HTTP 服务器（19001 端口），使用 QClaw 自带的 axios 实例（含签名拦截器）转发请求到 19000 网关
- `server.py` 新增 `qclaw-local` provider 支持：
  - `QCLAW_LOCAL_BASE_URL = http://127.0.0.1:19001`
  - 透传链路和 LiteLLM provider 链路均支持 qclaw-local
  - 启动诊断自动选择对应 base URL
- 架构：`client → server.py(8083) → 19001(寄生服务器) → 19000(QClaw 网关) → 上游 LLM`
- 测试通过：非流式 ✅、流式（SSE）✅、Anthropic 格式 ✅

#### 19000 网关进程来源检查机制完整破解

- **HMAC-SHA256 签名算法完全破解**（密钥 + payload 格式 + 算法验证通过）
- **确认网关采用 OS 级 PID 反查机制**，通过 koffi FFI 直接调用 IPHLPAPI.DLL 的 `GetExtendedTcpTable`
- **结论：独立签名不可行**，PID 由 Windows 内核管理，用户态无法伪造
- 详见 `QCLAW_19000_GATEWAY_REVERSE.md`（完整逆向调研报告）

### 变更

- `server.py` 中 qclaw-local 的注释更新为"寄生转发服务器"，引用 `qclaw_inject.js`
- `.gitignore` 新增对临时调研脚本（`_*` 前缀）和调研目录的忽略规则

### 清理

- 删除 89 个临时调查脚本（`_*.js`/`_*.py`/`_*.txt`）和 2 个调研目录（`_app_asar_extracted/`、`_asar_regions/`）
- 将方案2 核心脚本从 `_reinject_v3.js` 重命名为 `qclaw_inject.js` 并加生产级注释

### 使用方法

```bash
# 1. QClaw 需以 --inspect=9229 模式启动
# 2. 注入寄生转发服务器
node qclaw_inject.js

# 3. 启动代理（本地调试用 8083 端口避免与 8082 冲突）
$env:PREFERRED_PROVIDER = "qclaw-local"
$env:PORT = "8083"
python server.py
```

---

## 2026-07-16 — QClaw 19000 端口签名机制逆向分析（调查记录）

### 概述

为推进 `qclaw-local` provider（走 19000 端口本地网关）方案，对 QClaw v0.2.33.617 的 19000 端口 HTTP API 签名认证机制进行了系统逆向分析。本次为**调查记录**，尚未产出代码变更；签名算法的具体实现仍待破解（V8 字节码保护）。

### 关键发现

#### 1. 19000 端口端点认证差异

| 端点 | 方法 | 认证 | 返回 |
|------|------|------|------|
| `/proxy/llm/models` | GET | **无需认证** | 200 + 模型列表 |
| `/proxy/llm/chat/completions` | POST | **需要签名头部** | 403 / 9002（缺签名时） |

- `/proxy/llm/models` 即使不带任何认证头部也返回 200，列出所有可用模型（modelroute, pool-hy3-preview, pool-deepseek-v4-pro/flash, pool-glm-5.2/5.1, pool-kimi-k2.7-code-highspeed, pool-kimi-k2.6, pool-minimax-m3/m2.7 等）
- `/proxy/llm/chat/completions` 必须携带完整的签名头部集合，否则网关返回 403 + 错误码 9002

#### 2. 签名算法：HMAC-SHA256（非 Ed25519）

**重要纠正**：早期文档（含 2026-07-09 条目）记载"19000 端口使用 Ed25519 设备签名认证，无法绕过"。本次逆向证实该结论不准确：

- **Ed25519** 仅用于 WebSocket 握手时的设备身份认证（`noble-ed25519` 库），不是 HTTP API 调用的签名机制
- **HTTP API 签名** 使用 **HMAC-SHA256**（在字节码中定位到 `createHmac` 调用，位置 1423170）
- HMAC-SHA256 是对称签名，只要拿到密钥即可伪造合法签名，比 Ed25519 容易突破

#### 3. 签名相关 HTTP 头部

通过字符串扫描 `out/main/index.cjsc` 定位到以下签名头部集合：

| 头部 | 用途推测 |
|------|----------|
| `x-signature` | 主签名值（HMAC 输出） |
| `x-sign-signature` | 备用/二级签名 |
| `x-server-timestamp` | 服务端时间戳（时间同步用） |
| `x-client-timestamp` | 客户端时间戳（防重放） |
| `x-nonce` | 一次性随机数（防重放） |
| `x-qclaw-version` | 客户端版本号 |
| `x-auth-version` | 认证协议版本 |
| `x-token` | 网关 token（gateway.auth.token） |
| `x-conversation-message-id` | 会话消息 ID |
| `x-media-attachment` | 媒体附件标识 |

#### 4. 签名状态机

在字节码中识别出 `llmSignature` 相关的状态字符串：

- `llm_signature_ok` — 签名验证通过
- `llm_signature_time_sync_failed` — 客户端/服务端时间同步失败
- `llm_signature_missing_header` — 缺少必要签名头部
- `llm_signature_inject_failed` — 签名注入失败

#### 5. 关键函数名（位于 `out/main/index.cjsc`）

| 函数名 | 字节码内偏移 | 推测职责 |
|--------|-------------|----------|
| `signRequestBody` | 202554 | 对请求体执行签名 |
| `injectLlmSignature` | 212961 | 将签名头部注入 HTTP 请求 |
| `buildRequestSign` | 208290 | 构造待签名 payload |
| `buildUpstreamHeaders` | 208586 | 构造发往上游的完整头部集合 |

#### 6. 签名代码保护机制

- 签名实现位于 `out/main/index.cjsc`（6,924,424 bytes），是 **V8 字节码文件**（非明文 JS）
- 字符串常量可读（函数名、头部名、状态字符串），但函数体为 V8 bytecode，无法直接还原源码
- asar 包内其他 `.js` 文件均不包含签名逻辑（已全量扫描确认）
- asar 包总大小 143,256,891 bytes，包含 7555 个文件

### 调查方法

1. **asar 解包**：用 Python 手动解析 asar 格式（pickle header + JSON header + content），提取文件清单和偏移
2. **字符串归属定位**：编写 `_find_string_owner.py` 扫描所有 asar 内文件，确认签名字符串仅出现在 `out/main/index.cjsc`
3. **上下文提取**：对每个关键字符串提取前后 1KB 上下文，确认相邻符号关系
4. **端点探测**：用 QClaw 自带的 `node.exe`（v22.22.3）直接请求 19000 端口，验证认证差异
5. **openclaw CLI 探查**：运行 `openclaw doctor --generate-gateway-token` 生成独立 token，但证实该 token 与 QClaw 运行时使用的 token 不同（QClaw 通过 `OPENCLAW_GATEWAY_TOKEN` 环境变量注入运行时 token）

### 待解决问题

1. **HMAC 密钥来源**：HMAC-SHA256 的密钥是固定值、设备派生值、还是从 gateway.auth.token 派生？需逆向 V8 字节码或运行时 hook 才能确认
2. **签名 payload 构造**：待签名字符串的具体拼接格式（哪些头部参与签名、顺序如何、是否包含请求体 hash）
3. **时间同步协议**：`x-server-timestamp` 与 `x-client-timestamp` 的校验逻辑（是否要求服务端先返回时间戳才能签名）
4. **V8 字节码反编译**：需用 `v8-decompiler` 或运行时 `--print-bytecode` 才能还原 `signRequestBody` 等函数的实现

### 替代突破方案（来自 Google 调研）

- **方案 A**：获取 `gateway.auth.token` + Ed25519 签名（适用于 WebSocket 握手，非 HTTP API）
- **方案 B**：MITM 抓包截获 QClaw 客户端发往 19000 的合法请求，复制 `device` 结构体在 5 分钟时间窗内重放
- **方案 C**：修改 `~/.openclaw/openclaw.json` 将 `gateway.auth.mode` 从 `ed25519`/`strict` 降级为 `none`/`token`（需文件写权限且重启网关）
- **方案 D**（本次新增）：直接逆向 HMAC-SHA256 签名算法，在代理端自行构造合法签名头部

### 关键路径

- QClaw 安装目录：`C:\Program Files\QClaw\v0.2.33.617\`
- asar 包：`C:\Program Files\QClaw\v0.2.33.617\resources\app.asar`
- 签名代码：`out/main/index.cjsc`（asar 内偏移 51,313,148，绝对偏移 53,091,540）
- 配置存储：`%APPDATA%\QClaw\app-store.json`（含加密的 `authGateway.providers.qclaw.apiKey`）
- openclaw 配置：`~/.openclaw/openclaw.json`（独立实例，与 QClaw 运行时 token 不同）
- QClaw 自带 Node：`C:\Program Files\QClaw\v0.2.33.617\resources\node\node.exe`（v22.22.3）
- QClaw 自带 openclaw：`C:\Program Files\QClaw\v0.2.33.617\resources\openclaw\node_modules\openclaw\openclaw.mjs`

### 文件变更

本次为纯调查记录，**无代码变更**。以下为调查过程中产生的临时分析脚本（待清理）：

| 文件 | 用途 |
|------|------|
| `_parse_asar.py` | 解析 asar 格式 |
| `_find_auth_gateway_v2.py` | 搜索 auth gateway 模式 |
| `_find_string_owner.py` | 定位签名字符串归属文件 |
| `_extract_cjsc.py` | 提取并分析 index.cjsc |
| `_extract_key_regions.py` | 提取关键区域到独立文件 |
| `_find_llm_signature.py` | 搜索 llmSignature 函数 |
| `_find_sign_impl.py` | 搜索签名实现 |
| `_extract_sign_impl.py` | 提取 signRequestBody / injectLlmSignature |
| `_search_signing_all.py` | 全 asar 搜索签名模式 |
| `_test_19000_node.js` | 用 node.exe 测试 19000 端口 |
| `_test_sign_with_qclaw.js` | 尝试加载 QClaw 内部模块 |
| `_app_asar_extracted/` | 提取的 cjsc 和上下文文件 |

---

## 2026-07-15 — 本地 token 估算（tiktoken）

### 概述

QClaw 上游网关不返回 `usage` 字段，导致 Claude Code 等客户端无法显示用量。引入 `tiktoken` 在代理端本地估算 input/output tokens，替换原本硬编码的 0 值。

### 变更

- **新增依赖** `tiktoken>=0.7.0`（[pyproject.toml](file:///c:/Users/Administrator/claude-code-proxy-main/pyproject.toml)）
- **新增工具函数**（[server.py L44-L155](file:///c:/Users/Administrator/claude-code-proxy-main/server.py#L44-L155)）：
  - `_get_tokenizer(model)` — 缓存 cl100k_base tokenizer 实例
  - `_extract_text_from_content(content)` — 从 str / list[dict] 抽取纯文本（兼容 Anthropic content blocks 与 OpenAI message content）
  - `_estimate_messages_tokens(messages, model, system, tools)` — 估算输入 tokens（参考 OpenAI 公式：每条 msg 4 + role + text，加 3 priming）
  - `_estimate_text_tokens(text, model)` — 估算输出 tokens
- **替换硬编码 0 值**（5 个位置）：
  - `_convert_oai_to_anthropic` — fallback 路径的 `Usage(input_tokens=0, output_tokens=0)`
  - `convert_litellm_to_anthropic` — QClaw 网关不返回 usage 时估算 prompt/completion tokens
  - `handle_streaming` — `message_start.input_tokens` 用请求 messages 估算；`message_delta.output_tokens` 在 early-exit 和 final 两个路径都用累积响应文本估算
  - `/v1/chat/completions` 透传响应 — 缺失 usage 时注入估算的 `prompt_tokens` / `completion_tokens` / `total_tokens`
  - `/v1/messages/count_tokens` — ImportError fallback 从硬编码 1000 改为 tiktoken 估算
- **`handle_qclaw_streaming`** — output_tokens 估算从 `len(accumulated.split())`（按空格分词）改为 tiktoken

### 估算精度

- DeepSeek/GLM/Kimi/MiniMax/Claude 均使用 `cl100k_base`（经验上误差 ±10%）
- 仅做客户端展示用途，不影响上游计费

### 文件变更

| 文件 | 变更 |
|------|------|
| `pyproject.toml` | 新增 tiktoken 依赖 |
| `server.py` | 新增估算工具函数 + 替换 5 处硬编码 0 值 |

---

## 2026-07-09 (v2) — 测试套件整合

### 概述

将根目录三个历史测试文件整合为一个统一测试套件 `test_suite.py`，消除功能重叠，统一 QClaw 模型名适配。

### 变更

- **新增 `test_suite.py`**（869 行）：整合 `test_claude_api.py` / `test_messages_endpoint.py` / `tests.py`
  - 15 大类测试场景，38 个测试点
  - 合并 `test_messages_endpoint.py` 的 thinking 场景（adaptive/enabled/budget/历史 422 bug/工具组合）和 SSE 事件序列验证
  - 合并 `tests.py` 的 argparse 支持（`--simple` / `--tools` / `--oai` / `--no-streaming`）
  - 统一根据 `PREFERRED_PROVIDER` 动态选择模型名
- **删除 `test_claude_api.py`**（528 行）
- **删除 `test_messages_endpoint.py`**（262 行）
- **删除 `tests.py`**（691 行）
- **`README-zh.md`** 更新测试章节，反映整合后的使用方式

### 文件变更

| 文件 | 变更 |
|------|------|
| `test_suite.py` | 新增，整合三个历史测试文件 |
| `test_claude_api.py` | 删除 |
| `test_messages_endpoint.py` | 删除 |
| `tests.py` | 删除 |
| `README-zh.md` | 更新测试章节 |

---

## 2026-07-09 — QClaw 上游直连 + API Key 自动解密

### 概述

彻底放弃 19000 本地网关方案（Ed25519 设备签名认证无法绕过），改用 GetQClawAPIKey 方法：从 QClaw 客户端本地存储解密 API Key，直连上游 `mmgrcalltoken.3g.qq.com` OpenAI 兼容接口。支持指定具体模型（如 `pool-deepseek-v4-flash`），流式和非流式均正常。

### 修复

- **`QCLAW_BASE_URL`** 默认值从 `http://127.0.0.1:19000/proxy/llm` 改为 `https://mmgrcalltoken.3g.qq.com/aizone/v1`
- **新增 `_decrypt_qclaw_api_key()`**：从 `%APPDATA%\QClaw\Local State` 读取 DPAPI 保护的 AES-256 密钥，用 AES-256-GCM 解密 `app-store.json` 中的 v10 密文，得到 `sk-...` API Key
- **新增 `_dpapi_unprotect()`**：Windows DPAPI 解密（ctypes 调用 CryptUnprotectData）
- **移除所有 `__QCLAW_AUTH_GATEWAY_MANAGED__`** 引用，改用解密的真实 API Key
- **移除 `x-agent-id` 请求头**（上游不需要）
- **移除 `Connection: close`**（不再需要避免网关缓存，恢复 keepalive）
- **`max_keepalive_connections`** 从 0 改为 10（恢复连接复用）
- **所有 httpx 客户端添加 `trust_env=False`**（绕过系统代理，解决 Python urllib/httpx 因系统代理导致请求失败的问题）
- **移除 403/9002 专属重试逻辑**（直连上游不会有 9002）
- **保留 `User-Agent: OpenAI/JS 6.39.1`**（上游拒绝 python-httpx 默认 UA，返回 400 "invalid request"）
- **`.env`** 移除旧 19000 URL，新增可选 `QCLAW_API_KEY` 环境变量覆盖
- **`test_claude_api.py`** 适配 QClaw 模式：透传链路用 pool-* 模型名，根据 PREFERRED_PROVIDER 动态选择

### 文件变更

| 文件 | 变更 |
|------|------|
| `server.py` | API Key 解密 + 上游直连 + trust_env + User-Agent + 清理 9002 逻辑 |
| `.env` | 移除旧网关 URL，新增可选 API Key |
| `test_claude_api.py` | 适配 QClaw 模式，动态模型名 |
| `README-zh.md` | 新增 QClaw 上游直连设计文档 + 解密链路 + 排查指南 |

### 背景

- QClaw 19000 端口使用 Ed25519 设备签名认证，客户端外无法模拟
- 60227 等动态端口是 agent 级别会话接口，非 LLM 级别
- 上游 `mmgrcalltoken.3g.qq.com` 是标准 OpenAI 兼容接口，用解密的 API Key 即可调用
- Python urllib 受系统代理影响返回 400，Node.js fetch 和 httpx(trust_env=False) 正常

---

## 2026-07-08 (v2) — QClaw body 字段清理 + 死代码修复

### 概述

排查发现 QClaw 网关非常稳定，问题出在代理把客户端请求的 body 原封不动透传给网关，非标准字段（如 `thinking`、`reasoning_effort`、`metadata` 等 Anthropic 专属参数）导致网关返回 9002。

### 修复

- **新增 `_clean_qclaw_body()` 函数**：白名单过滤，只保留标准 OpenAI chat completion 字段
- **qclaw 透传路径**：发送前调用 `_clean_qclaw_body()` 清理 body（line 1721）
- **`_qclaw_provider`**：加强 litellm 请求清理，移除 `thinking`/`reasoning`/`reasoning_effort`/`extra_body`/`provider_specific_fields`/`custom_llm_provider`/`model_info`（lines 470-474）
- **修复死代码**：`/v1/chat/completions` 9002 fallback 路径中不再引用已删除的 `_qclaw_fallback_chat_completion`，改用直连 httpx（lines 1854-1872）
- **调试日志**：透传前打印 body keys 方便排查（line 1722）

### 文件变更

| 文件 | 变更 |
|------|------|
| `server.py` | +30 / -6 |

---

## 2026-07-08 — QClaw 透传 9002 修复

### 概述

修复 QClaw 透传路径中 litellm keep-alive 连接触发网关 9002 后，透传 fallback 也被污染的问题。

### 根因

litellm 先用 keep-alive 连接发请求 → 网关返回 9002 → 网关在进程/IP 级别缓存 9002 → 紧接着的透传 fallback（同一秒内）也中 9002。

### 修复

- **qclaw 透传 header 加 `Connection: close`**：避免 keep-alive 复用被污染的连接 (line 1643)
- **流式透传路径**：每次重试新建 `httpx.AsyncClient` + `asyncio.sleep(0.5)` 让网关缓存过期 + 新增 403 重试逻辑 (lines 1682-1709)
- **非流式透传路径**：重试前 `asyncio.sleep(0.5)` 让网关缓存过期 (lines 1714-1716)

### 文件变更

| 文件 | 变更 |
|------|------|
| `server.py` | +13 / -8 |

---

## 2026-07-06 — 全 provider 透传扩展

### 概述

将 `/v1/chat/completions` 的透传模式从仅 qclaw 扩展到 `openai`、`gemini-openai`、`copilot` 四个 provider。
这些 provider 的后端本身即为 OpenAI 兼容格式，无需经过 LiteLLM 翻译。

### 改动

- **透传 provider 列表扩展**：`qclaw` → `qclaw / openai / copilot / gemini-openai`
- **openai 透传**：去掉 `openai/` 前缀，注入 `Authorization: Bearer`，转发到 `OPENAI_BASE_URL`
- **copilot 透传**：模型映射（haiku/sonnet/opus → COPILOT_*_MODEL），注入 `Copilot-Integration-Id`，清理空 content 和无效 tool_choice
- **gemini-openai 透传**：去掉 `gemini/` 前缀，注入 `Authorization: Bearer`，转发到 `GEMINI_BASE_URL`
- **保留翻译模式**：`anthropic` 和 `gemini`（原生 API）仍走 LiteLLM 翻译
- 通用：所有透传 provider 共享全局 httpx 连接池 + 3 次重试

### 文件变更

| 文件 | 变更 |
|------|------|
| `server.py` | +64 / -30 |

---

## 2026-07-06 — QClaw 透传 + 连接池 + 模型注册扩展

### 概述

为支持 QClaw 网关作为后端 provider，对 `server.py` 进行了 +132/-14 行改动。
核心目标：qclaw 模式下 `/v1/chat/completions` 直接透传请求到 QClaw 网关，绕过 litellm，
同时修复模型映射和注册问题。

### 新增

- **全局 httpx 连接池** (`get_http_client()` + FastAPI `lifespan`)
  - 复用连接，避免长时间运行后端口/连接泄漏
  - 最多 50 并发连接，20 个 keepalive，超时 300s
  - 应用关闭时自动清理

- **`/v1/chat/completions` qclaw 透传模式** (+68 行)
  - qclaw 模式下直接转发请求体给 QClaw 网关，不做模型映射和协议转换
  - 自动去掉 `qclaw/` 前缀
  - 自动补 system message（QClaw 网关强制要求）
  - 连接错误 / 网关 5xx 自动重试 3 次
  - 支持 streaming 和非 streaming 两种模式

- **QClaw 模型注册扩展** (3 → 11 个)
  - 新增: `pool-hy3-preview`, `pool-glm-5.2`, `pool-glm-5.2-night`, `pool-glm-5.1`,
    `pool-kimi-k2.7-code-highspeed`, `pool-kimi-k2.6`, `pool-minimax-m3`, `pool-minimax-m2.7`

### 修复

- **`validate_model_field` 模型映射** — qclaw/copilot 模式下不再错误添加 `openai/` 前缀
  - 影响 `MessagesRequest` 和 `TokenCountRequest` 两个类的 `haiku`/`sonnet`/`opus` 映射逻辑
  - qclaw 模式现在直接使用模型名，不加 provider 前缀

### 文件变更

| 文件 | 变更 |
|------|------|
| `server.py` | +132 / -14 |

### 合并信息

- 分支: `feat/qclaw-passthrough` → `main`
- 合并方式: `--allow-unrelated-histories`（两条历史线无共同祖先）
- 冲突解决: 采用 `feat/qclaw-passthrough` 分支的 `server.py`
