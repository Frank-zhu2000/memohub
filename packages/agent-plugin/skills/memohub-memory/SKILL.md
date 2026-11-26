---
name: memohub-memory
description: Use MemoHub MCP tools for persistent personal and team memory: fast-path user profiles, hybrid bi-temporal recall, progressive mem:// L0/L1/L2 browsing, and explicit retain/forget.
---

# MemoHub Memory Skill（便携通用壳）

> 本 Skill 与 `memohub` MCP Server 配合使用，面向**无原生 Hook**的 Harness（或作为有 Hook 的主力 Harness 的主动深挖补充）。

## 何时主动调用

1. **任务开始前（若当前 Harness 无 SessionStart Hook）**：
   - 先调用 `memory_profile()` 获取用户静态偏好 + 近期动态上下文；
   - 遇到历史项目、架构决策、线上排障时，先调 `memory_recall(query=..., budget_tokens=2048)`。
2. **渐进式目录浏览（省 Token）**：
   - 先用 `memory_browse(uri="mem://...", tier="L0")` 看目录速览；
   - 命中相关目录再调 `tier="L1"` 读概览，仅在需要精确依据时调 `tier="L2"` 下钻全文与来源。
3. **显式沉淀与纠偏**：
   - 当用户明确说出「记住这个规范」「以后统一用 X」「踩坑总结」时，调用 `memory_retain(content=..., visibility="private"|"team")`；
   - 当旧事实被推翻且系统未自动失效时，先查出旧 `memory_id`，再调用 `memory_forget(memory_id=..., reason=...)` 打失效标（保留历史可回溯）。
4. **安全红线**：
   - 严禁将明文密钥、密码、客户手机号/银行卡写入 `team` 空间（尽管服务端有写入守卫拦截，仍应在调用前自觉过滤）。
