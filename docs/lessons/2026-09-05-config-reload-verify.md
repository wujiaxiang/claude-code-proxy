# 教训：配置改了 ≠ 进程加载了，验证必须靠真实请求探针（2026-09-05）

**触发场景**：`deepseek-v4-pro:agg` 池含 `8094:muse-spark-1.3-contributor`，聚合层 98/98 全 500、`breakers` 反复熔断。

## 表象
- 第一反应又是“上游 over capacity 限流”，差点归为表面现象收尾。实际聚合层把请求发给 `8094 muse-spark-1.3-contributor` 后，8094 把请求当普通 chat 转发到上游 `/v1/chat/completions`，而 muse 只支持 `/v1/responses` → 直接 500 over capacity。

## 根因
- `8094`（handler=`open-go`）的 `muse-spark-*` 必须进 `targets.json` 该 target 的 `responsesModels`，`server.py` 才会在 `_handle_target_request` 里做 chat→`/v1/responses` 翻译（`open_go_should_use_responses` 看 `target.get("responsesModels")`）。
- **我加了 `muse-spark-1.3-contributor` 到 `responsesModels` 并重启，但那次重启 8094 进程没真正加载新配置**——日志始终没有 `responses bridge: muse-spark-1.3-contributor → /responses (open-go muse)` 这一行，说明翻译根本没发生。直到再重启一次才生效。

## 两个坑（都已踩）
1. `/__proxy_info__` **不序列化 `responsesModels`** 字段，返回 `responsesModels: None` 是常态，**不能据此判断配置缺漏**。曾被这个假象误导，以为“配置没改/没加载”。
2. “我重启了” ≠ “进程加载了新配置”。mtime 热重载或某次 `systemctl restart` 可能因时序/缓存没真正生效。**唯一可信的验证是发一次真实请求探针并看实际行为与日志**。

## 正确做法
改 `targets.json` 任何影响 handler 行为的字段（`responsesModels` / `secretRef` / `routePrefix` / `normalizeSse` 等）后，**必须发一次对应端口的真实请求**（带 `model=<目标模型>`），确认：
1. 日志出现预期桥接/翻译行（如 `responses bridge ... open-go muse`）；
2. `/v1/chat/completions` 或对应端点返回 200；
3. 若走聚合网关，复测虚拟模型并查 `breakers` 为空。
只读文件或看一个不序列化该字段的 info 接口就收尾，等于没验证。

## 关联改动
- `targets.json` 8094 `responsesModels` 增加 `muse-spark-1.3-contributor`（已落盘，但需真实重启生效）
- 全局 `~/.config/opencode/AGENTS.md` §8 已同步记录
