# 教训：热重载"看起来生效"其实没到请求路径（2026-10-30）

**触发场景**：给 8082（copilot-enterprise）的 `responsesModels` 增加 `gpt-6.1-sol`，让 Chat Completions 请求能走 chat→`/responses` 桥接。

## 表象
- 改完 `targets.json`，日志出现 `♻️  检测到 targets.json 变更`（watcher 确实跑了）。
- 但真实请求仍然 **HTTP 400**：`model "gpt-6.1-sol" is not accessible via the /chat/completions endpoint`——请求还是打到了上游 `/chat/completions`，桥接没发生。
- 一次 `systemctl restart` 后立刻 200。

## 根因（不是时序问题，是设计缺陷）
- `server.py` 的 `_vendor_server(host, port, target)` 用 `lambda r, w: _handle_target_request(r, w, target)` **闭包捕获启动时的 target dict**。
- 热重载 `_reload_targets()` 只做两件事：`_TARGETS = cfg.get("targets", [])`（**整体换成新对象**）+ 端口增删 diff。已存在端口的 server 仍持有**旧 target 快照**。
- 结果是**状态分裂**：dashboard `/api/targets`（读 `_srv._TARGETS`）显示新值，请求路径（读闭包快照）走旧逻辑。
- 2026-09-05 那次 `muse-spark-1.3-contributor` 的"重启两次才生效"，很可能就是同一个根因——当时误归因为"重启时序"。

## 判据（下次直接照做）
1. **看两个来源**：dashboard `/api/targets`（内存新值）vs 请求实际行为（路径旧值）。两者不一致 → 闭包快照类问题。
2. **受控实验**：把目标字段从配置里去掉 → 等 2s 热重载 → 发真实请求。
   - 行为**不变**（仍按旧配置走）→ 证实请求路径没吃到热重载。
   - 行为**立刻改变** → 热重载链路正常，问题在别处。
3. `GET /__proxy_info__` **不序列化 `responsesModels`**，返回 `None` 是常态，不能作为判据。

## 修复
- `_vendor_server` 改为按 label 每次请求现取当前 target：
  ```python
  async def _handle(reader, writer):
      current = next((t for t in _TARGETS if t.get("label") == label), None) or target
      await _handle_target_request(reader, writer, current)
  ```
- 端口增删 diff 逻辑不变（仍由 `_reload_targets` 负责）。

## 验证（修复后实测）
- 重启后 `gpt-6.1-sol` → 200 + 日志 `responses bridge: gpt-6.1-sol → /responses`。
- **不重启**移除该模型 → 热重载后立即 400（不再走桥接）。
- **不重启**加回 → 热重载后立即 200。双向生效，配置改动无需重启。
- 回归：8082 已有桥接模型 `gpt-6-luna` 200 / 8081 `/v1/models` 200 / 8087 nous 免费模型 200 / 8080 聚合 200；`test_targets_schema.py` 52/52 通过。

## 关联改动
- `server.py`：`_vendor_server` 闭包 → 按 label 动态取 target
- `CHANGELOG.md`：Fixed 条目
- `AGENTS.md` §3：热重载说明补充"行为字段改动同样即时生效"
