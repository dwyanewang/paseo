# Paseo 构建

## GitHub Actions 构建 Windows 和 Android

`/build-paseo` 默认在当前机器完成 Git 同步、语义审查、合并及冲突处理，交给 GitHub Actions
验证代码、并行打包 Windows x64 ZIP 和 Android ARM64 APK，成功后发布个人版 GitHub Release。
当前机器只需 Git 和 Python 3.9+，
Windows 使用 Git for Windows 自带的 Bash 读写操作记录。清单含 PR 或指定 PR 时还需已登录的 GitHub CLI。

从 `chore/build-paseo` 控制 worktree 执行。首次使用先检查 `git remote -v` 和
`git worktree list --porcelain`。缺少 upstream 时添加 `https://github.com/getpaseo/paseo.git`，
跟踪 main。拉取 origin，从对应的 origin 分支创建缺少的 main、rw-base、rw-main 和清单源分支。
优先复用已有的 rw-main worktree，否则用 `git worktree add ../paseo-product rw-main` 创建。
发现本机 rw 分支与远端分叉时先核对来源，切勿覆盖其他机器已推送的工作。

在 PowerShell 中用下列命令开始。Python 解释器也可用 Codex 内置运行时
`$env:USERPROFILE/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe`。
记录用户请求时间，无法恢复时用首次命令时间并注明。每次新请求生成一个 ID，重试复用它。

```powershell
$paseoPython = "$env:USERPROFILE/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe"
$paseoProduct = (Resolve-Path ../paseo-product).Path
$paseoRun = [guid]::NewGuid().ToString('N')
$paseoArgs = @('--github-actions', '--build-root', $paseoProduct, '--run-id', $paseoRun)
# 首次调用可能直接推送请求，先准备下文的中文发行说明。
& $paseoPython -X utf8 -B dwyanewang/prepare_rw_main_for_build.py @paseoArgs
```

从已公开的 `personal-v…-build.N` 中按运行序号选上一版，跳过草稿和预发布。检查其标签指向的
产品提交、上游区间和本次个人分支改动。核对新增功能、修复的症状、平台和升级影响，参考
上游 `CHANGELOG.zh-CN.md` 中实际合入的 PR。将简明中文摘要写入产品目录
`.dev/build-paseo-runs/<run-id>/release-notes.md`，UTF-8，第一行仅写上一版完整标签，
余下为公开 Markdown 正文。合并中发生变化时在续跑前更新，修复重试时在新请求目录重新核对。
同份产品源码重打包时写明打包原因和是否需要更新，保留具体变化的来源链接。发布任务会核对
上一版标签，缺少摘要或期间已有其他版本发布时自动对比两个产品提交，优先引用匹配的中文
更新条目，未收录的变更使用提交标题。构建信息和安装说明自动折叠。

默认同步最新 upstream/main。指定上游基线时首次追加 `--main-commit SHA`。下文的冻结快照、
清单、语义审查、冲突证据、续跑和 lifecycle 规则同样适用。Windows 直接用同一 Python
解释器执行 `manage_rw_base.py` 与 `rebuild_rw_main.py`。远程模式的 run-bound lifecycle
传 `--github-actions --run-id ID`，continue 复用 operation 中的模式。操作状态查询和 abort
只传操作控制参数。远程模式省去本地工具链、依赖、测试、构建、state-file、heartbeat 和下载服务。

此分工也覆盖临时源 worktree、插件适配、清单更新和失败后的代码修复。先用 Git 审查差异、
解决冲突，提交前检查暂存内容及 `git diff --cached --check`。需要运行的源分支定向回归，
在最终提交请求前写入产品目录 `.dev/build-paseo-runs/<run-id>/source-tests.txt`，UTF-8，
每行一条相对仓库根目录的 Linux 测试路径。由 Windows 打包任务在合并后运行全部选中的测试，
包括首次冲突中涉及的用例。下文 Linux 流程的本地依赖安装、快检和回归仅用于 Linux 本地构建。

- 退出 3 时审查完整冻结区间，用原参数加 `--no-fetch --accept-review-request REQUEST`。
  退出 4 时检查、提交并推送清单，随后原 ID 加 `--no-fetch` 续跑，省去已经接受的参数。
- 退出 5 或 6 时在指定 operation worktree 处理冲突、暂存、补齐 conflict-review.tsv，
  按下文恢复。候选测试按照 Linux runner 选择，超过 32 项仍按下文审查选择文件。
- 提交时原子推送 rw-base、rw-main、构建分支 `build-paseo/clients` 和指向同一请求的
  `build-paseo/clients/<run-id>/<产品完整 SHA>` 标签。只有构建分支的推送会触发打包。
  请求的目录来自控制分支，第一父是控制提交，第二父是产品提交，第三父（如有）是上次请求，
  使构建分支可以快进。标题是标签名，JSON 正文记录上游 `main` 和回归文件 `tests`。
  同一上游快照的后续请求继承仍适用的测试，并合入新增项。中断后同一 ID 续跑复用标签。
  代码未变时也可用新 ID 重打。
- `PASEO_PREFLIGHT_STATUS=submitted` 仅表示已推送。按 `PASEO_BUILD_REQUEST_COMMIT` 查询
  `GET /repos/dwyanewang/paseo/actions/runs?head_sha=<SHA>`，跟踪 build-paseo.yml 到终态。
  两个独立的 Ubuntu runner 验证同一产品提交和补丁。Windows 任务执行格式、lint、typecheck、
  选中的回归测试、Electron 导出和交叉打包。Android 任务用 JDK 21、Expo prebuild 和 Gradle
  打包 arm64-v8a Release，校验 JS bundle、原生库及 APK 签名。沿用本地构建的 Expo
  模板调试签名和 `sh.paseo` 包名。覆盖安装要求新旧 APK 签名一致。
- 构建请求推送后建立每 5 分钟运行一次的 MCP heartbeat，提示中绑定本次请求 SHA 和 Actions run。
  每次 heartbeat 只查询一次 run、jobs 和 steps，记录阶段进展、失败或重试状态。run 尚未出现或仍在运行时保留 heartbeat。
  到终态后停止轮询，成功时核对 Release 标签、产品 SHA 和附件，随后删除 heartbeat 并交付结果。
- GitHub 按 ref 隔离缓存。固定分支跨请求复用 npm 下载、Electron 和 Gradle 缓存。锁文件
  变化时恢复旧 npm 下载和 C++ 对象，由 npm 和 ccache 校验内容。Metro 按转换配置恢复，
  当次强制生成 Hermes bundle 后立即保存。原生库合并后立即保存 ccache，再执行 R8 和组装。
  各阶段共用 4 GiB 堆、最多 3 个 worker 的 Gradle daemon，组装要求 bundle 为 UP-TO-DATE。
- 两个平台独立排队。提交修复时保留运行中的 Android 任务。每次重新生成并核对 bundle，
  仅当产品文件（排除 `packages/server/src` 下的 TypeScript）、打包脚本、工具版本及生成
  资源指纹完全一致时才复用已校验 APK，再次检查 SHA256、包内 bundle 和签名证书。
- 单端失败时另一端继续执行。修复代码后用新 ID 加 `--main-commit` 固定原上游 SHA。
  同一提交的暂时故障可用 Re-run failed jobs。双端通过后，独立的 `publish-release` 任务
  校验本次两个 Artifact，创建指向产品提交的 `personal-v<版本>-build.<运行序号>` 草稿，
  三个附件的 SHA256 全部匹配后公开。发布失败时重试该任务即可续传。确认标签目标及附件，
  报告上游和产品 SHA、Actions、Release 和 APK、ZIP、SHA256SUMS.txt 直链。Actions 产物
  保留 14 天，Release 附件独立保留。
- 推送后持续查不到 run 时，先核实远端构建分支、标签和 Actions 设置。若 GitHub 返回
  `422 Actions has been disabled for this repository.`，即使权限 API 显示 `enabled: true`，
  也要报告阻塞和 GitHub 请求 ID，请仓库所有者联系 GitHub Support 复核。
  恢复后使用新请求 ID 和原 `--main-commit` 重新触发，核对产品 SHA。
  [GitHub Actions 仓库权限说明](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository/managing-github-actions-settings-for-a-repository#managing-github-actions-permissions-for-your-repository)

## Linux 本地构建

本地构建由 `chore/build-paseo` 控制面管理；产品目录固定为
`/home/yangfei/Projects/paseo`，正常停留在 `rw-main`。控制面不合入产品分支。
`main` 镜像上游，`rw-base` 追加保存长期功能，`rw-main` 按
`dwyanewang/rw-main-branches.txt` 的顺序叠加临时分支。

不得直接修改两个 rw 分支，不得覆盖不洁净 worktree，不得重启 6767 daemon。
保留 Gradle、Metro、NDK、Electron 缓存。工具链由 checkout 的 mise 配置激活；
Wine 使用 `~/.local/share/paseo/wineprefix`，不清理默认 Wine prefix。
控制工具需要 Python 3.9+（仅标准库），Bash 和 Node 入口保持原命令接口。

## 请求与准备

从用户消息时间记录 epoch 秒 `paseo_requested_at`，生成唯一 `paseo_run_id`。
不能恢复消息时间时注明使用首次命令时间。整个请求、修复和重试沿用这两个值。

```bash
paseo_build_root=/home/yangfei/Projects/paseo
paseo_preflight_state="$paseo_build_root/.dev/build-paseo-preflight.env"
bash "$paseo_chore_root/dwyanewang/prepare-rw-main-for-build.sh" \
  --build-root "$paseo_build_root" --run-id "$paseo_run_id" \
  --requested-at "$paseo_requested_at" --state-file "$paseo_preflight_state" --push
```

`paseo_chore_root` 取 `git worktree list --porcelain` 中
`branch refs/heads/chore/build-paseo` 对应的 worktree。所有控制入口使用同一把
非阻塞锁：产品目录 `.dev/build-paseo-artifacts.lock`。

### 选择上游基线

首次 prepare 拉取 `upstream` 和 `origin`，默认选用最新 `upstream/main`。
要固定上游版本，可用 `/build-paseo --main-commit 9b3fbfe57`，或说“按 9b3fbfe57 打 APK”。
在上面的 prepare 命令末尾追加 `--main-commit 9b3fbfe57`，产物脚本仍使用 `--preflight-state`。
指定的 SHA 只决定上游基线，最终构建仍包含 `rw-base` 的长期功能和清单中的临时分支。

可以使用完整 SHA 或唯一的短 SHA（7 至 40 位十六进制）。拉取后解析为完整提交 ID，
校验它属于 `upstream/main` 历史，并且本地 `main` 和 `origin/main` 都能快进到该提交或已在该提交。
目标无效、缩写有歧义或需要回退时停止，保留原分支，不自动改用最新提交。
若本地功能已包含更晚的上游提交，按冻结快照规则停止并报告具体分支。

首次同步保存 `main.snapshot` 和追加式 `main.refreshes`。重试沿用原 `--run-id`，
只加 `--no-fetch` 复用完整 SHA，不重传 `--main-commit`。只有用户明确要求更换基线时，
才用 `--refresh-main --main-commit SHA` 指定新版本，或单独用 `--refresh-main` 选择最新上游，
随后重新审查失效的 request。共享 tracking refs 可以前进，但本地 main 必须等于冻结快照，
base、overlay 和 lifecycle 候选不得带入更晚上游。

### 管理临时分支

显式新增项按用户顺序追加 `--add-pr NUMBER` 或 `--add-branch BRANCH`；已有项改 PR
用 `--update-pr BRANCH NUMBER`。新 PR 必须 OPEN、owner 为 dwyanewang、head 匹配；
已有 CLOSED PR 可以保留，MERGED PR 只有 merge commit 已被快照包含才自动移除。
不自动发现新 PR，不通过标题猜映射。长期功能走 lifecycle，一次性测试走 local overlay。

| 退出码 | 后续动作                                                             |
| ------ | -------------------------------------------------------------------- |
| 0      | 普通 prepare 已 ready；record-review-result 仅记录证据，不表示可打包 |
| 3      | 审查输出的 PASEO_REVIEW_REQUEST_FILE 中全部冻结区间                  |
| 4      | 清单已更新；统一提交、推送控制分支，再原 run-id/no-fetch 重跑        |
| 5      | rw-base lifecycle 冲突；在保留的 operation 中解决后 continue         |
| 6      | rw-main 叠加冲突；在保留的 operation 中解决后原 prepare 重跑         |
| 其他   | 按日志诊断并保留现场；未 ready 不启动产物构建                        |

## 语义审查

审查每项完整提交、路径、调用方和冲突解决 diff。rebase 后优先看 range-diff；
patch 等价和无文本冲突都不能代替语义结论。一个简单待审分支由主代理审查；
至少两个独立待审分支时，最多三个只读 reviewer subagent 并行审查，禁止改文件、
移动 refs 或运行测试。每项返回 branch、main/head 区间、keep/remove/partial 和证据。
主代理核对集合及全部坐标后自行接受，不等待用户人工确认。

上游未完整吸收则 keep；完整吸收则显式 `--remove-branch`；部分吸收则回源删除重复
实现、适配并定向验证。不能证明完整吸收时继续取证，最终默认 keep。
所有项目完成后，以原新增/重映射参数加
`--no-fetch --accept-review-request REQUEST` 接受。不要退回 main-only 接受。

上游把调用点拆到新模块时，先在源分支合并冻结 main，把本地接线迁移到新的拥有者，
再审查新的 head。只在旧冲突文件中保留上游实现会丢失本地接线；冲突恢复不得修改
未列出的新模块。回源后需要更新清单或控制 HEAD 时，先中止尚未发布的子 operation，
再中止父 lifecycle，仍沿用原 run-id 和 main 快照；已开始发布的 operation 只能恢复。

另一分支要回源时，先用同一 run/no-fetch 的
`--record-review-result REQUEST BRANCH keep|remove EVIDENCE` 记录已完成结论。
证据非空、坐标精确匹配才复用；remove 仍需最终显式删除。记录成功不重建、不写 ready。

mergeability 预检只读模拟真实叠加顺序：文本和 .patch 冲突继续审查，结构或二进制冲突
阻断。预检不解决冲突、不学习 rerere、不安装依赖、不运行构建或移动正式 refs。
有冲突时趁审查等待期分别在冲突一方冻结 head 和 main 快照运行直接回归；一方红而
main 绿是原有测试债，立即回源修复，避免重复消耗 readiness。

## 冲突恢复与长期功能

只修改 operation 打印的冲突路径并 git add；不得手工 commit/reset/rebase。
以 git write-tree 填写 conflict-review.tsv 的 resolution-tree 行，并为双父和每条
upstream 行填写非空、非 TODO 的保留或替代说明。缺行、旧 tree、未暂存、未跟踪或
非冲突改动均不能续跑。add/add patch 必须保留双方 target 和修改的语义并集。
rerere 只恢复内容，仍须暂存和审查；纠正旧解时重新记录实际审查的 tree。

多个冲突逐步暂停，合法前缀不重做；clean merge 的双父、说明和预期 tree 均有恢复
记录；已经被合法前缀包含的 overlay 是 no-op。重复冲突仅提示源维护，不自动 rebase。
operation-status 和 abort 在源 head 前进后仍可用；publishing/awaiting-ready 阶段
只能恢复，不能 abort。父 lifecycle 负责确认子 rw-main operation，不能手工 confirm。

长期功能使用 manage-rw-base.sh 的 status/promote/maintain/retire。
状态由第一父链结构化 trailers 重建；UNMANAGED 历史必须先核对，不自动推断或重复
promote。历史直提已被受管功能接管时，在同一次 maintain 显式 --adopt-commit SHA；
保留追加历史，不重写已推送 rw-base。retire 重放保留功能并记录 replacement。

配置和产品使用同一 worktree 时，checkout 产品 tree 会删除配置文件。生命周期必须
在切换前冻结完整执行器及相邻模块到临时目录，恢复期间沿用该快照；显式 helper 路径
由调用者保持有效，不能在 checkout 后从原配置路径重新加载。

请求内 lifecycle 同时传原 --run-id 和 --state-file，沿用快照且不 fetch/main push；
冲突或 ready 写入失败后使用 continue --operation。成功 ready 可直接进入产物链。
脱离请求的 standalone lifecycle 才同步最新 main。promote/maintain 前在源 worktree
对本次非测试改动运行直接回归，候选测试不会替源功能兜底。

新源 worktree 要提交时先 npm install --ignore-scripts、npm run postinstall、
npm run build:server；不要软链产品 node_modules 来提交。删除导出后检查全部调用方。
跨 workspace 的声明错误先构建拥有方；app 路由类型按当前候选刷新，不能宽类型强转。

## Readiness 与缓存

先合并完整候选，再验证一次。stamp miss 时按顺序运行 format:check、lint、
build:server-deps、audio build、app typecheck、server/CLI build、全仓 typecheck。
工具链只激活一次。通过后才移动本地 refs，并 atomic push rw-base/rw-main。
失败或暂停作废旧 ready；ready 绑定控制 HEAD、main、rw-base、rw-main。

readiness 可按相同 Git tree 复用，但工具链、实际 Node/npm、依赖/patch 和完整 dist
摘要必须匹配。正式产物只接受 exact HEAD 的 server stamp，异常则重新构建。
安装记录还绑定 npm 配置、安装元数据、workspace/bin 链接及本地归档内容；外部链接
禁用复用，凭据不写记录。唯一受审查的 scripts 例外是 protocol benchmark:hermes 的
精确标准命令，未知安装 hook 扩大输入并禁用例外。复用仍验证补丁，不能手造可信记录。

候选测试在 readiness 后执行：冲突的精确同名直接回归及平台变体，变化区间内相关
测试，以及依赖变化的相关源文件。排除 e2e/browser/real/local、Node runner、CLI
script runner 和配置外的 app 文件，并记录覆盖缺口。从 workspace 运行，app 用
--project unit，固定 LC_ALL=C LANG=C LANGUAGE=C，每批最多八个。超过 32 个适用
测试时填写绑定 tree/完整集合的 capability-test-selection.tsv；直接回归必须 run，
所有 run/skip 都需依据。验证不能把候选弄脏；PASS 绑定输入，发布恢复中失败保留进度。

提交前快检在临时副本只检查冲突路径的 lint、format 和直接回归，不记 PASS、不替代
readiness。它与 pre-commit、build 和可选 Playwright 验证不能并行。npm scripts
承担格式和 lint；只运行相关测试文件。合并空 tree 的提交 hook 跳过 typecheck 时
显式补跑。format 完成后才提交。

## 产物与交付

默认三端，可重复 --target server|android|windows，desktop 是 windows 别名。
server-only 不准备 app 或下载服务；Android-only 构建 app 依赖；Windows 包含 server/CLI
前置。明确不拉取时换为 --skip-preflight；临时测试分支同时追加 --local-branch。
local overlay 冻结本地 SHA、验证候选后构建，并在退出时恢复 rw-main/删除临时分支；
不改清单、正式 refs 或远端。

每次 attempt 必须指定独立绝对 --run-dir。先通过 agent MCP 创建五分钟一次、三小时
过期的 heartbeat；prompt 写明目录、请求、pid.env 恢复和禁止重启构建。
创建 heartbeat 时尚不知道真实后台 PID；PID 会写入 `pid.env`，之后按该文件恢复。
将 opaque ID
传给产物脚本，脚本不使用 CLI 创建/删除 heartbeat。

```bash
source "$paseo_chore_root/dwyanewang/build-paseo-state.sh"
paseo_prepare_artifact_run_dir "$paseo_artifact_run_dir" 60
setsid bash "$paseo_chore_root/dwyanewang/build-paseo-artifacts.sh" \
  --build-root "$paseo_build_root" --preflight-state "$paseo_preflight_state" \
  --run-dir "$paseo_artifact_run_dir" --heartbeat-id "$paseo_heartbeat_id" \
  >"$paseo_artifact_run_dir/launcher.log" 2>&1 < /dev/null &
printf '%s\n' "$!" >"$paseo_artifact_run_dir/launcher.pid"
paseo_wait_for_artifact_run "$paseo_artifact_run_dir" 20 60
```

产物链在锁内、所有输入验证后精确删除选中旧产物；保留其他格式和架构。只保留当前
Windows zip 和按 mtime 最近两个历史 x64 zip，资源校验失败不轮转。

Windows 交叉打包必须按 server 实际解析的 esbuild JS 版本准备 @esbuild/win32-x64，
通过 afterPack 放在 app.asar.unpacked 的物理路径，保留原 afterPack 行为，并在 ZIP
中验证版本和 Windows executable。--win 不会替 Linux node_modules 安装目标依赖。
2026-12-13 已确认本地 0.17.6/0.18.1/0.20.3 旧 ZIP 都只带 Linux esbuild；仅改
provider enabled 或 ESBUILD_BINARY_PATH 不能补齐缺失文件。上游 Windows CI 原生安装。

本地语音也有平台依赖。Windows x64 交叉打包按 server 实际解析的 sherpa-onnx-node
版本准备同版 sherpa-onnx-win-x64，排除宿主机的 Sherpa 原生包。JS 包按相对路径
加载相邻的 sherpa-onnx.node，必须在创建 app.asar 时通过 files 加入平台包，并用
asarUnpack 将原生模块和 DLL 放在同一目录。仅在 afterPack 复制文件会缺少 ASAR
索引。最终 ZIP 校验覆盖 JS 包与平台包版本、ASAR 解包标记和 Windows x64 二进制。
在 Wine 下可设置 ELECTRON_RUN_AS_NODE=1，用解压后的 Paseo.exe 调用包内的
loadSherpaOnnxNode 和 Silero VAD，验证时无需启动 daemon。

Android prebuild 后使用八个 Metro worker 和 local-balanced Hermes。第一段单 worker
并只 rerun bundle task；第二段八 worker、ARM64，不使用全局 rerun-tasks。
已知旧/current bundle 目录必须恰有一个非空输出；第二段 producer 必须精确 UP-TO-DATE。
Windows 必须等实时 bundle gate：MemAvailable >= 16 GiB 才并发，否则串行。
失败终止并等待兄弟进程组，保留真实失败码。Windows-only 无 Android 前置。
--android-native-jobs 1..64 仅限制第二段 CMake/Ninja 编译链接池，不改 Java/Kotlin 或
Metro/Hermes；不指定保持原策略，不清缓存。新配置首次可能触发原生重编。

产品仍跟踪 terminal-webview HTML 时生成并在退出时还原；已删除时不调用旧脚本。
校验 Expo modules 接受 package-less 本地模块，拒绝残留。补丁刷新只移除受管包，
安装后检查日志与反向应用结果，保留新文件/零上下文 patch 验证，不清空 node_modules。
补丁清单可同时注册同一包的根目录提升位置和 workspace 内位置（如 node-pty）。
npm 可以只安装其中一个位置；校验要求至少一个注册位置存在，并检查所有实际安装的副本。
补丁的新增或删除文件以非 `/dev/null` 一侧确定实际 target；SVG 补丁曾在新增文件的
无效旧侧带多余 `b/`，不能把该侧当作安装路径，但实际 target 仍须属于注册包。
Hermes OOM 检查 AOT 最大函数大小，不通过关闭优化掩盖。Wine 缺 wine32 只修专用 prefix。

交付以同一 attempt 的 exit-status=0 和 ready result.env 为准，不能只看 PID、zip
或命令退出。报告版本、target、main 快照时间/SHA、artifact 路径、并行模式、原生预算、
Windows retention，以及 summary 的 command_wall_seconds、CPU 和 memory/swap 字节字段。
不把 systemd service_runtime 或文本 Memory peak 当作实际命令指标。

请求目录保留 requested-at、main.snapshot/refreshes、全部 preflight 日志和阶段事件；
attempt 保留 build/stages/branch 日志、pid.env、exit-status、terminal-state、result.env
及 heartbeat.env。PASEO_BUILD_REQUEST_STAGE_LOG 是请求输入，PASEO_BUILD_STAGE_LOG 是
attempt 输出，不能互换。成功或明确放弃前不能裁剪请求目录。终态后由同一 agent MCP
删除 heartbeat，再以 PASEO_ARTIFACT_HEARTBEAT_DELETE_CONFIRMED=1 调用 cleanup helper。

下载默认 8800/10800 秒，拒绝 6767；可 --no-serve-dist。keep 保持原 TTL，stop 只停止
身份匹配的自有服务，不杀未知端口进程。最终核对两个 worktree 洁净与本地 refs。
