# 构建平台（Building Platform）

本文件描述 2026-10 引入的构建平台层：Build Plan、DAG 调度、分层缓存与时序、
失败分析、事务式自动修复、运行时验证与发布闸门。架构现状与差异清单见
`architecture-audit.md`。

全部入口都在 `scripts/` 下，本地与 CI 走同一套代码。

## 1. Build Plan：为什么这个包会被重建

`scripts/build-planner.py` 是唯一的构建决策点。输入 Git diff、`.SRCINFO`、
依赖图、overlay 变更、已发布仓库状态（ABI 清单）与历史耗时，输出
`build-plan/plan.json` 的 `changed / affected / rebuild / skipped` 与逐包 `reason`，
以及人类可读的 `build-plan/plan.txt`（CI 会写进 step summary）。

`./scripts/build-planner.py --selection changed --before HEAD~1 --after HEAD`
`./scripts/build-planner.py --selection all --repository-manifest published/x86_64/emoeem-abi-manifest.txt`

## 2. DAG 与资源感知调度

`scripts/build-dag.py` 由同一张图算出波次与槽位：真正互相依赖的包被串行化
（`ffmpeg-full` 必须等 `mpeghdec` / `quirc` / `svt-av2` / `svt-jpeg-xs-git`），其余按
CPU / 内存 / 磁盘 / GPU 权重打包；权重来自 `scripts/data/package-resources.yaml`，
有实测数据时以实测（CPU 时间、cgroup 峰值内存）为准。

`./scripts/build-dag.py --plan build-plan/plan.json`
`./scripts/build-dag.py --prerequisites-for ffmpeg-full`
`./scripts/parallel-build.sh --dry-run`     # 只看排期
`./scripts/parallel-build.sh --jobs 3`      # 本地波次并行构建

CI 侧 matrix 仍是一包一 job，但每个 job 会先执行
`scripts/wait-for-build-dependencies.sh`：等本 run 内自己的仓库内前置包结束。
该步骤刻意「失败开放」——API 读不到时告警并继续，宁可有排序风险，也不让监控接口阻断构建。

## 3. 分层缓存与 builder generation

| 层 | 路径 | key 依赖 |
| --- | --- | --- |
| pacman 包 | `.cache/pkgbuild/pacman` | generation + flavor + builder 定义 |
| VCS / 源码 | `.cache/pkgbuild/sources` | generation + flavor + 缓存校验脚本 |
| Cargo | `.cache/pkgbuild/cargo` | generation + builder 定义 |
| ccache | `.cache/pkgbuild/ccache` | generation + flavor |

四层各自有 `restore-keys`，key 落空时仍能从同层旧快照恢复，不会整体冷启动。

`.github/builder/generation` 是 builder 的唯一版本来源：修改它等于明确宣布
「所有派生缓存失效」，而不是改一次 Dockerfile 顺手把所有缓存扔掉的副作用。
Dockerfile 把它写成 LABEL 与 ENV，`builder.yml` 以 build-arg 传入。

### 3.1 ccache / sccache 评估

缓存的取舍按语言分开判断，不盲目全开：

| 类别 | 结论 | 依据 |
| --- | --- | --- |
| C / C++（ffmpeg-full、mpeghdec、quirc、svt-av2、svt-jpeg-xs-git、vapoursynth 插件） | **保持 ccache**（已在 builder 内，`CCACHE_DIR=/cache/ccache`、`CCACHE_MAXSIZE=2G`、PATH 前置 `/usr/lib/ccache/bin`） | 这些包的构建是「大量小 TU + 反复重编译」，ccache 的 per-TU 命中模型正好匹配；sccache 对本地同机构建没有额外收益，却多一层进程与网络回退风险 |
| Rust（scx-scheds-git） | **暂不引入 sccache**，先量 | Rust 需要 `RUSTC_WRAPPER`；cargo registry/git 缓存已经覆盖依赖下载，代码本体每次都会重编。是否值得引入要看首次真实构建的 `cpu_seconds` 与 `build` 阶段时长（本仓库目前没有该项的实测数据，不在这里编造） |
| CUDA（ffmpeg-full 的 nvcc 部分） | **不启用缓存** | nvcc 没有受支持的编译缓存；`ccache` 对 `.cu` 的命中率接近 0，启用只会增加噪声 |
| Go（daed-emo、sing-box-ebpf）、打包型包 | **不启用** | 构建时间主要在下载与链接，缓存收益低 |

命中率不是猜的：`build-in-arch.sh` 在每次构建前 `ccache --zero-stats`，构建后
`ccache -s` 写入 `dist/ccache-stats.txt`，由 `build-timing.py collect` 解析成
`timings.json.cache.hit_rate`，并汇总到 `state/timing-history.jsonl`。
因此「要不要上 sccache」这类决策可以等到第一批真实数据（`build` 阶段耗时、
`cpu_seconds`、`hit_rate`）之后再做，而不是凭感觉开启。

## 4. 构建时序与缓存命中率

`scripts/build-in-arch.sh` 把 makepkg 输出经 `build-timing.py stamp` 打时间戳，
再用 makepkg 自己的阶段横幅（`==> Starting build()...`）切出真实分段：

`snapshot / retrieve / validate / extract / prepare / build / check / package / tidy / create`

外加编排阶段 `dependencies / verify / smoke / total`，ccache 命中率（每次构建前
`ccache --zero-stats`，因此统计只覆盖本次构建），以及资源画像（子进程 CPU 时间、
cgroup 峰值内存、源码缓存字节数、产物字节数、MAKE_JOBS）。

`./scripts/build-timing.py report --db state/timing-history.jsonl`

历史由 `publish` job 追加到 `state/timing-history.jsonl`，再反馈给 planner 的
耗时预估（`--timing-db`）。未测量的阶段显示为「未测量」，不会被当成 0。

## 5. 失败分析

`scripts/analyze-build-failure.py` 与 `scripts/data/build-errors/*.yaml`（59 条规则、
覆盖 16 类错误）把日志变成结构化结论：阶段、类别、根因、提供者、受影响包、
ABI 是否不匹配、建议动作、允许的自动修复等级与置信度。

排序刻意偏向「能行动的根因」：一个消失的 SONAME 同时会产出一个下游
`cannot find -l` 链接错误，把症状当结论正是 SONAME 漂移长期被误判为普通链接失败的原因。

每次失败都会产出 `artifacts/build-report/` 包：`summary.json`、`failure.log`、
`dependency-tree.txt`、`environment.txt`、`package-metadata.txt`、
`build-plan.json`、`timings.json`、`repair-*.json`。

## 6. 自动修复：分级 + 事务 + 预算

`scripts/auto-repair.sh` 的每次修改都走
`snapshot → apply → validate → (rebuild) → commit 或 rollback`。

| Level | 允许的内容 |
| --- | --- |
| 0 | 只报告，不碰文件 |
| 1 | `.SRCINFO` 重新生成、缓存 / 临时目录清理；把陈旧的 repository-managed 校验和交棒给 `config/package-updates.txt` 指定的更新工作流（不写任何文件） |
| 2 | 校验和刷新（仅 `.aur-url` 跟踪的包）、pkgrel bump |
| 3 | 需要重建 + 验证才能信任的修复（SONAME 漂移重建） |
| 4 | 禁止自动提交，只输出建议补丁 |

仓库自己钉住校验和的源（没有 `.aur-url`）不会被本脚本重钉：这类 checksum 失效会被
交棒给该包在 `config/package-updates.txt` 里登记的更新工作流（例如 `sing-box-rule-sets`
→ `refresh-rule-sets.yml`、`filee-bin` → `filee-update.yml`）。那支工作流先校验上游内容，再提交可审计的新哈希并触发重建，
所以 repair 只决定「何时」重钉，不代替它接受上游内容。交棒不写任何文件，因此列在
level 1，记录状态是 `dispatched` 而非 `applied`，`build.yml` 不会为它产生提交或推送；
若该工作流已有 queued / in_progress 的 run，则不重复派发。

### checksum 失效先排除缓存

`did not pass the validity check` 有两个成因，而日志无法区分它们：上游内容真的变了，
或者 `SRCDEST` 里躺着一份与声明不符的旧字节。`makepkg` 对缓存里已有的文件只打印
`-> Found <name>` 并不重新下载，随后哈希的就是那份旧内容——所以只靠重跑永远分不出
是哪一种，而两种成因的处置完全相反。

因此在任何重钉发生之前，`auto-repair.sh` 先调用 `validate-source-cache.sh` 复核缓存：

- 缓存条目与声明不符 → 策略 `clear_stale_source_cache`（level 1，不写工作区任何文件），
  删除该条目后由下一次构建重新下载。状态记为 `stale-cache-cleared`。
- 缓存与声明一致 → 才继续原有的「`.aur-url` 包刷新校验和 / repository-managed 包交棒」
  逻辑。

这一条是纪律而不是优化：对陈旧缓存跑 `updpkgsums` 会把旧字节的哈希钉进 `PKGBUILD`，
构建转绿而仓库从此声明了一份从未被校验过的内容。`tests/test_auto_repair.sh` 用两个
方向锁住它——缓存陈旧时 PKGBUILD 与 `.SRCINFO` 的 sha256 必须逐字节不变；缓存干净时
必须仍然落到 `refresh_checksum`。

### 缓存坏了没有对应文件可改

`<path> is not a clone of <url>` 是 `makepkg` 在抓取和哈希**之前**就 abort 的一类失败：
`SRCDEST` 里那个镜像的 `origin` 与声明的 URL 不符，于是每一次重建都在同一步停下。
这个缺陷在任何 `PKGBUILD` / `.SRCINFO` 里都不存在，工作区逐字节回滚也修不好它——
能被修的只有缓存本身。规则 `git-cache-not-a-clone`（`scripts/data/build-errors/cache.yaml`，
`CacheError`，level 1）把它映射到 `clear_cache`：删掉 `$CACHE_DIR/sources/<pkg>` 与
`$CACHE_DIR/yay/<pkg>`（前者是 makepkg 的 per-package `SRCDEST`，后者是 yay 给 AUR 依赖
用的构建树），下一次构建重新克隆。状态记为 `cache-cleared`，与 `stale-cache-cleared` 一样
不产生提交。

缓存清理走一条**绕开事务**的出口（`apply_fix` 里的 `clear_cache` → 关卡里的早退），因为
"删缓存" 在 `packages/` 下没有 diff：走正常的 apply/commit 流程只会提交一个空变更并谎称
`applied`。同理，若 `CACHE_DIR` 下压根没有该包的缓存（repair job 不恢复 cache），脚本
报告 `blocked-cache-absent` / `report-only` 并写明"nothing to clear"，而不是把"什么都没删"
记成一次成功修复。

### 依赖失败只报告，不猜

`DependencyError`（构建依赖或版本冲突在目标包开始构建之前就失败）留在 `report`：
工作区里没有任何文件能重建一个依赖，给它编一个策略只会掩盖真因。但"没有策略"必须是
**点名**的——早先这条路径落到通用的 `no automatic repair is known for this failure`，
把唯一有用的事实（哪个依赖、哪个版本、违反哪个约束）丢掉了。现在该分支输出的原因是
`root_cause` 本身（例如 `instance dependency version '1.4.313' does not satisfy '>= 1.4.321'`），
`tests/test_auto_repair.sh` 断言它必须出现在记录里、且通用文案不得出现。

### 修复没跑也要说

此前「找到策略但跑不了」（level 不够、预算用完、回滚）只把记录打印在一个折叠的
`::group::` 里，步骤依旧 `exit 0`——于是一次运行可以全绿、什么都没发布、仓库仍然是坏的。
现在 `build.yml` 把这些情形逐条写进 step summary、发 `::warning::` 注解，并在该包已有的
build-failure issue 上留一条评论说明为什么没修。

### 有证据才升一级（escalation）

`AUTO_FIX_LEVEL` 是上限：脚本自身默认 2，但 CI 只在设置了 repository variable
`AUTO_FIX_LEVEL` 时才抬高，否则传 `'1'`。上限是**在看见失败之前下的判断**，而 level 2
只有一个策略（`refresh_checksum`），所以单纯调这个数字并不能让修复变有用——它只会让
「接受新上游内容」变得更容易，那不是我们想要的那一步。

真正缺的是：同一次失败已经试过一次、便宜的修法被证明无效之后，该做的是一次**更贵但
可被验证**的动作，而不是把同一个修法再跑一遍。所以升级是条件和证据驱动的，四条同时满足
才开门（`--escalate` / `REPAIR_ESCALATE=1`，默认关；CI 打开）：

1. `state/repair-history.jsonl` 里存在同一 `(package, rule, category)` 的成功记录（重复失败，
   不是第一次猜测），窗口由 `REPAIR_SIGNATURE_WINDOW_HOURS` 控制，默认 24 小时；
2. 策略在可升级集合内：`regenerate_srcinfo`、`clear_stale_source_cache`、`clear_cache`、
   `bump_pkgrel`——全部由随后的重建验证，失败就逐字节回滚工作区；
3. **`refresh_checksum` 永不可升级**：重钉意味着接受新的上游内容，而一次构建失败不构成
   「新内容是可信的」的证据。提高上限不能把「拒绝」变成「同意」；
4. 目标级别不超过 `REPAIR_ESCALATE_MAX`（默认 3）、永不触及 level 4，且该失败在窗口内
   没有已经被升级过——否则一个包会靠连续失败把级别一级一级抬上去。

验证失败会**逐字节回滚**工作区：`tests/test_auto_repair.sh` 用 sha256 断言「失败的修复不会
留下半改的 PKGBUILD」。`scripts/repair-budget.sh` 用 `state/repair-history.jsonl` 限制
「build → fix → build」循环（默认 24 小时窗口内最多 2 次），到顶即交给人工。

### 运行指标（`state/autopilot-runs.jsonl`）

每次尝试追加一行紧凑 JSON（`ts` / `package` / `rule` / `category` / `strategy` / `level` /
`max_level` / `escalated` / `status` / `attempt` / `duration_ms`），**不论结果**。要看的
比值是 `repaired / triaged`：一个「找到了策略但被挡回去」的尝试永远不会出现在只记录
成功修复的日志里，而这正是「运行全绿、仓库仍坏」的成因。

有修复落地时它随 `state/repair-history.jsonl` 一起提交；没有任何修复时该步骤在提交之前就
退出了，所以同一份文件也由 `autopilot-runs-<run id>` artifact 保留（`if: always()`）。


## 7. 运行时验证与发布闸门

`makepkg` 成功不等于包能用。`scripts/runtime-verify.sh` 检查未解析的共享库
（`ldd`）、SONAME 与文件名不符、断裂符号链接、缺失或不可执行的预期二进制、
`pacman -Qkk` 的文件属性、缺失运行时依赖，以及 `scripts/data/smoke-tests.yaml`
中声明的 smoke 命令（例如 `ffmpeg -version`）。

发布前还有最后一道闸门 `scripts/repository-install-test.sh`：在一次性容器里从
**刚发布的仓库**安装刚构建的包，再对安装结果跑一遍运行时验证。装不上的仓库不会被
发布；依赖闭包过大的包默认跳过，可用 `INSTALL_TEST_ALL=1` 打开。

## 8. 一键诊断

`./scripts/doctor.sh`（或 TUI 的「运行环境自检」）一次检查 Git、CI 配置
（`actionlint`）、`shellcheck`、GitHub CLI、容器运行时、pacman、makepkg、ccache、
仓库完整性、未跟踪脚本、缓存、磁盘、内存、网络，最后给出
`READY` / `READY WITH WARNINGS` / `NOT READY`；`--json` 输出机器可读结果。

## 9. 统一验证入口

`./tests/run-all.sh` 与 CI integration job 执行同一套检查：

| 组 | 内容 |
| --- | --- |
| Syntax | 全部 `.sh` 的 `bash -n` |
| Lint | `shellcheck --severity=warning`、`actionlint` |
| Python | `py_compile` + 全部 `tests/test_*.py` |
| Behaviour | 全部 `tests/test-*.sh` / `tests/test_*.sh` |

`./tests/run-all.sh --fast` 用于跳过需要容器或 root 的项。
`tests/test_workflow_references.py` 专门守「workflow 引用的脚本必须已提交」——
CI 检出的是提交而不是工作区，曾经因此让发布 job 在运行时才失败。

## 10. 优化指标

| 指标 | 观测方式 |
| --- | --- |
| 构建时长 | `state/timing-history.jsonl`、`build-timing.py report` |
| 缓存命中率 | 每次构建的 ccache 命中率（`timings.json.cache.hit_rate`） |
| 无谓重建 | Build Plan 的 `skipped` 计数与逐包 reason |
| 失败定位时间 | `build-report/summary.json` 的三个字段：category/root_cause/provider |
| 自动修复成功率 | `state/repair-history.jsonl` 中 `status=applied` 的比例 |
| 回归率 | `tests/run-all.sh` 的通过与失败计数 |
| 发布可靠性 | `verify-repository.sh` + `repository-install-test.sh` 的分步结论 |
