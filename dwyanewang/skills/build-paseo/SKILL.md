---
name: build-paseo
description: /build-paseo 在本机合并、审查并解决冲突，默认由 GitHub Actions 打 Windows x64 ZIP 和 Android ARM64 APK。支持指定上游提交和原 Linux 服务端、Android、Windows 构建流程。
---

# Build Paseo

完整读取 [构建文档](../../../docs/local-build.md)。默认走“GitHub Actions 构建 Windows 和 Android”流程，
本机只处理 Git、分支审查和冲突。使用当前控制 worktree 与独立产品 worktree，按文档初始化
缺失的 tracking 分支。使用同一请求 ID 完成 prepare、审查、冲突处理和续跑，远程模式始终带
`--github-actions`。源分支适配和 CI 修复也只在本机做 Git 审查、编辑、合并及提交。把额外的
定向测试路径写入本次请求的 `source-tests.txt`。由 Actions 安装依赖、编译、检查格式、lint、
类型和回归测试。下方 Linux 流程中的源 worktree 安装、编译和本地快检仅适用于本地构建。
已提交请求需要修复时，用新 ID 和相同上游 SHA，保留运行中的 Android 任务。
每次开始 prepare 前查上一份已公开的个人 Release。按文档把本次面向用户的中文更新摘要写入
请求目录的 `release-notes.md`，审查或解决冲突后在续跑前修订。重打包时说明原因和更新建议。
跟踪本次请求到双端构建和 `publish-release` 完成，核对发行标签的产品 SHA 和三个附件，
给出公开 Release、APK、ZIP、校验文件和 Actions 链接。
构建请求推送后建立每 5 分钟运行一次的 MCP heartbeat。每轮只读取一次该请求 SHA 对应的 Actions run、job 和 step 状态。
run 尚未出现或仍在运行时保留 heartbeat。到终态后核对结果与 Release，删除 heartbeat 并汇报。
只要求合并时按用户要求停在提交构建请求之前。

用户明确要求 Linux 本地构建、服务端、三端或仅本地测试叠加时按原 Linux 流程执行。
以下固定目录、ready、heartbeat、后台 attempt 和下载服务仅适用于该流程。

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
