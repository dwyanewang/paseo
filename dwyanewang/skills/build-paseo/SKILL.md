---
name: build-paseo
description: 执行 Paseo 本地打包，可选服务端、Android ARM64 APK、Windows x64 zip，支持不拉取代码时临时叠加本地测试分支并启动所选产物的下载服务。触发：/build-paseo，或用户说“打包 Paseo”“打 APK”“打 Windows 桌面端”“三端打包”等。
---

# Build Paseo

完整读取 [本地构建文档](../../../docs/local-build.md)，按其冻结请求、语义审查、
readiness、lifecycle 和后台 attempt 流程执行。文档是唯一流程来源，不复制阶段命令。

- 产品目录固定为 `/home/yangfei/Projects/paseo`，控制面为独立 `chore/build-paseo` worktree。
- 默认三端；按用户要求选择 server/android/windows。明确不拉取时使用 skip-preflight，
  一次性测试分支用 local-branch，不写持久清单。
- 请求 ID 和起点贯穿所有重试；后续 prepare 使用同一 run-id/no-fetch。
- 至少两个独立待审分支时用最多三个只读 reviewer subagent；主代理核对全部冻结坐标
  后自行接受，不请求用户人工确认，不把 patch 等价当作语义结论。
- 只有 ready 后才启动所选产物；冲突和发布恢复按文档续跑，不手工移动 rw 分支。
- 使用 MCP 创建和删除 heartbeat，先准备绝对 run-dir，再 setsid 后台启动并低输出等待。
- 成功要求同一 attempt 的 exit-status=0 与 ready result.env；保留失败日志和真实退出码。
- 禁止重启 6767 daemon，禁止覆盖不洁净 worktree，保留构建缓存。
