---
name: build-paseo
description: 执行 Paseo 本地打包，默认使用最新 upstream/main，可指定上游 commit ID 并保留本地功能。可选服务端、Android ARM64 APK、Windows x64 zip，支持不拉取代码时临时叠加本地测试分支并启动所选产物的下载服务。触发：/build-paseo，或用户说“打包 Paseo”“打 APK”“打 Windows 桌面端”“三端打包”等。
---

# Build Paseo

完整读取 [本地构建文档](../../../docs/local-build.md)，按其冻结请求、语义审查、
readiness、lifecycle 和后台 attempt 流程执行。文档是唯一流程来源，不复制阶段命令。

- 产品目录固定为 `/home/yangfei/Projects/paseo`，控制面为独立 `chore/build-paseo` worktree。
- 默认三端，按用户要求选择 server/android/windows。首次 prepare 默认同步最新 `upstream/main`。
  用户指定 commit ID（如 `/build-paseo --main-commit 9b3fbfe57` 或“按 9b3fbfe57 打 APK”）
  时给 prepare 传 `--main-commit SHA`，照常叠加 `rw-base` 和清单分支。校验失败时报告原因，
  禁止自动改用最新版。交付时区分上游基线与最终 `rw-main` 提交。
- 请求 ID 和起点贯穿所有重试。后续 prepare 用原 `--run-id` 和 `--no-fetch`，不重传 SHA。
  仅在用户明确要求更换基线时按文档刷新。
- 明确不拉取时使用 `--skip-preflight`，一次性测试分支用 `--local-branch`，不写持久清单。
  若同时要求指定上游提交和不拉取，先说明两种模式互斥并确认选择。
- 至少两个独立待审分支时用最多三个只读 reviewer subagent；主代理核对全部冻结坐标
  后自行接受，不请求用户人工确认，不把 patch 等价当作语义结论。
- 只有 ready 后才启动所选产物；冲突和发布恢复按文档续跑，不手工移动 rw 分支。
- 使用 MCP 创建和删除 heartbeat，先准备绝对 run-dir，再 setsid 后台启动并低输出等待。
- 成功要求同一 attempt 的 exit-status=0 与 ready result.env；保留失败日志和真实退出码。
- 禁止重启 6767 daemon，禁止覆盖不洁净 worktree，保留构建缓存。
