# Orbit 经验沉淀与知识复用方案

状态：设计提案，尚未修改运行时代码。目标是在现有 Python Harness 上增加「工作时记录、后台整理、后续复用」的闭环，产出可追溯的知识文档和经过验证的标准 Skill。

2026-12-17 范围更新：[V2：Agent 接入与 Skill 持续改进](agent-learning-v2.md) 优先交付外部执行 trace 到 Skill 候选、验证、发布和分发的闭环，不以本文完整的 Memory v2 / Wiki 建设为前置条件。本文保留为后续知识体系方案；V2 的用户范围、Agent 环境与交付顺序以新版文档为准。

确定的实现约束：不调用 Claude 原生 Dreams API，不保留云端 Dreams 适配分支。仅参考其 Memory / Dreams 设计思想，经验整理、存储、调度、验证和发布均由 Orbit 的 Python 模块实现。

## 1. 官方文档提供的设计依据

| 文档机制 | Orbit 采用方式 |
| --- | --- |
| Memory store 是按路径寻址的文本文档集合，工作区内可跨会话使用 | 用独立的存储 ID 与用户/项目范围替代 `(owner, agent_name)` 键值表；Agent 升级不丢记忆 |
| 会话显式附加存储，分别配置 read_only / read_write | 会话创建时固定资源绑定；共享知识默认只读，经验收集写入单独的草稿库 |
| 记忆变更创建版本，更新支持 content_sha256 前置条件 | 所有写入和重命名创建版本，采用 CAS；回滚创建新版本，保留变更来源 |
| Dreams 读取一个既有存储和 1–100 个历史会话，异步生成另一个输出存储 | 后台 DreamJob 对输入快照进行核对、去重、归纳，生成独立的 staging 知识库 |
| 原始输入不修改，失败或取消时保留部分输出 | 作业状态与发布状态分离；失败输出可检查，但不能成为线上知识 |
| Dreams 由调用方决定何时运行、选择哪些会话与综合方向 | Orbit 提供手动、定时和积累阈值触发；不假设 Claude 服务会自动定期运行 |

Memory 中文正文已读取。Dreams 中文与英文页面在本次访问中跳转到地区不可用提示，机制通过官方葡萄牙语正文和官方公开索引核实。Dreams 当前是研究预览，Memory 当前是 beta；原生 Dreams 输出是记忆库，官方文档没有承诺自动生成标准 Skill。

来源：

- [Memory 中文](https://platform.claude.com/docs/zh-CN/managed-agents/memory)
- [Dreams 中文链接](https://platform.claude.com/docs/zh-CN/managed-agents/dreams)
- [Dreams 官方葡萄牙语正文](https://platform.claude.com/docs/pt-BR/managed-agents/dreams)
- [官方动态 dreaming 工作流参考](https://platform.claude.com/cookbook/managed-agents-cma-dreaming-with-a-dynamic-workflow)

## 2. 三类内容的职责

| 内容 | 保存什么 | 谁写 | 谁读 |
| --- | --- | --- | --- |
| Episode / 草稿经验 | 本次执行的观察、成功路径、失败、未确认结果和用户纠正 | 运行时自动采集；模型可补充候选笔记 | DreamWorker 和有权限的审核者 |
| Memory / Wiki | 有适用条件和来源的事实、偏好、排障知识、项目约定 | DreamWorker 写入新候选库；发布者确认共享内容 | 正常任务按需检索，只读访问共享库 |
| Skill | 可重复的任务方法、前置条件、步骤、异常处理、验收方式 | SkillBuilder 从已验证的流程知识生成候选，校验后发布 | Agent 按标准 SKILL.md 激活 |

Wiki 是已发布 Memory 文档的目录、链接、检索与人工维护视图。两者使用同一份内容，避免再维护一套需要同步的事实库。Skill 则继续使用现有文档包格式，与知识库分开管理。

## 3. 整体链路

```mermaid
flowchart TD
    R[正常任务运行] --> H[不可变历史与工具结果]
    H --> O[事务 Outbox]
    O --> E[Episode 草稿库]
    K[当前已发布知识快照] --> D[后台 DreamWorker]
    E --> D
    H --> D
    D --> S[独立 staging 知识库]
    S --> V[来源核对 / 冲突检查 / 差异评审]
    V --> P[发布新版 Memory]
    P --> W[Wiki 目录与检索视图]
    P --> B[可复用流程候选]
    B --> T[Skill 格式与行为验证]
    T --> C[发布标准 Skill]
    P --> N[下一次会话按需读取]
    C --> N
    N --> R
```

正常任务完成时只记录事实和投递事件，不同步等待大模型复盘。DreamWorker 使用独立额度和后台执行槽，不能占满前台任务资源。

## 4. Memory v2：版本化文档库

### 范围与权限

每个用户或项目绑定自己的存储 ID，存储生命周期不依赖 Agent 名称。会话创建时由服务端解析范围和权限，模型不能声明自己属于其他用户或项目。

建议分别附加：

- 用户偏好库：用户自己的显式偏好，用户可维护，其他用户不可见。
- 项目知识库：已发布的事实与方法，任务只读，DreamWorker 的输入只读。
- 经验草稿库：按用户/项目分区，正常任务仅允许追加有来源的候选笔记。
- 静态参考库：人工维护的规范，只读；DreamWorker 默认不能改写。

子任务只能继承父任务允许读取的范围；会话授权不自动继承，写入目标也不能扩大。项目共享由显式 ACL 授权，不因为两个 Agent 名相同或文本相似就跨用户合并。

输出范围不能比来源更广。用户私有笔记不进入项目级 Dream；项目整理只读取被明确允许共享的执行片段。输入授权撤销或删除请求会使相关作业停止使用该输入，派生文档通过来源索引支持追踪与清除。

第一版通过受控 `memory_list`、`memory_search`、`memory_read`、`memory_append` 工具访问虚拟文档路径，不把模型路径直接映射到宿主文件系统。以后可以增加受控文件投影视图：读取输入快照，写入独立输出目录，再由服务端校验并提交。

### 文档与版本

路径示例：

```text
/preferences/report-language.md
/facts/metrics-api-v2.md
/incidents/csv-schema-change.md
/procedures/metrics-report.md
```

每条文档保存：`id`、`store_id`、`path`、`kind`、`head_version_id`、`content_sha256`、状态和适用条件。

每个版本保存：正文、创建者类型、session / turn / call ID、原始历史位置、工具结果哈希、工具/代码版本、验证时间、失效条件、替代关系以及生成它的 DreamJob。模型填写的置信度只能作为辅助字段，不能代替来源验证。

更新必须提供读取时的内容哈希。CAS 失败后重读并重新合并，不允许自动覆盖。删除、重命名、纠正和恢复都有审计记录；恢复写入一个新版本。敏感内容清除需要同时处理版本正文、索引与派生文档，审计元数据可保留。

初期建议每会话最多 8 个存储、每文档最多 64 KiB、每库最多 5000 文档，均由部署配置限制。这些是 Orbit 初始参数，不是 Claude 的服务限制；官方 Memory 文档给出的上限是每文档 100 kB、每库 10000 文档、每会话 8 个存储。

## 5. 在线记录：覆盖成功与失败

统一在存储层检测「轮次进入终态」，并在提交终态的同一事务写入 outbox，避免只在 `SessionRuntime._finish` 中挂钩而漏掉模型正常结束、取消或恢复路径。兼容任务入口也要从 TaskStore 的结束事务投递事件。

Episode 以 `(source_kind, source_id, terminal_revision)` 去重，采集：

1. 任务目标和实际使用的工具、Skill、Workflow。
2. 工具输入、结果引用、错误、尝试次数、用量、最终状态。
3. 用户明确纠正、确认和业务验收反馈。
4. 原始记录位置与输出哈希；大结果只存预览和引用。

不把「模型最后说完成」视为业务成功。失败任务中已经成功的步骤仍可提炼，取消和结果未知也可形成边界知识。对于 `TOOL_OUTCOME_UNKNOWN`，只能记录「需要核对原系统」，不能转成「失败后可直接重试写操作」。

模型主动写笔记继续允许，但默认写入草稿。服务端补齐真实身份与来源，不能信任模型伪造的 session ID、权限标记或验证结果。

## 6. DreamWorker：跨会话整理

### 作业输入与输出

DreamJob 输入是一个已发布知识快照、限定范围的 Episode/会话集合、整理方向、提示词版本和验证策略版本。没有既有知识时使用空库。首批选择 10–20 个会话，批量上限可参考官方的 100 个会话，但还要受字节和 token 额度约束。

输入清单固定存储 revision、文档 head、会话历史上界 cursor 和哈希。作业只读这些内容，运行期间新增经验进入下一批。

输出库先克隆输入，再在 staging 中改动。staging ID 可以在运行早期返回，但只有验证完成并发布后，才能被新任务读取。状态使用 `pending / running / completed / failed / canceled`，阶段另记 `snapshot / extract / reconcile / validate`。`completed` 表示输出生成成功，发布另有独立状态。

### 整理过程

1. **提取**：找出有来源的事实、用户偏好、稳定步骤与失败边界。
2. **核对**：回看原始工具结果和验收反馈，删除无依据的结论。
3. **合并**：按主题、环境与工具版本合并重复记录，保留来源列表。
4. **处理冲突**：同一适用范围内比较来源权威性、验证状态和时间。无法判定时保留冲突，不直接选择模型最后一次表达。
5. **整理**：输出短文档、目录和交叉链接；标记过期知识和待验证方法。
6. **验证**：检查来源存在、哈希一致、内容范围、权限相关规则和敏感数据。

Dream 指令用于选择综合方向和组织方式。具体某一行的人工纠正走文档更新 API，不依赖 Dream 精确执行文本补丁。

DreamWorker 只有记忆读写和指定历史读取工具，没有业务写工具、任意 shell、网络连接、调度和无限派生能力。它可以整理方法，不能自行去生产系统尝试这些方法。

建议初始作业额度：30 次模型工作调用、32000 输出 token、20 分钟作业时限、一个后台执行槽。前台额度单独保留。当前 Orbit 的全局会话时间上限不能直接放大给所有客户端；应新增仅由服务端设置的内部 `dream` 执行策略。

### 触发、并发与恢复

支持手动触发、每日定时和累计 20 个有效 Episode 的阈值触发。首轮人工触发确认质量，再开启自动触发。Dream 生成的会话默认排除出下一轮输入，避免无限自我复盘。

同一知识范围只允许一个整理作业持有发布租约；运行 ID 根据输入清单、整理提示和策略版本去重。checkpoint 记录已处理来源、输出 head 和用量。失败/取消保留部分输出，不能自动上线。

发布使用当前知识 generation 的 CAS。发布与 outbox 水位推进在同一事务完成；若人工维护或另一发布已经改变 generation，保留本次输出并重新比较差异。并发产生的新草稿不会丢失，也不能提前标成已处理。

## 7. Wiki 与 Skill 发布

### Wiki

Wiki 从已发布 Memory 生成目录、主题标签、全文检索和交叉引用。初期使用 SQLite FTS5 与路径/关键词检索；需要语义搜索时再添加索引适配，原始文档和版本仍是唯一事实源。

人工编辑同样经过版本和 CAS，不绕过审计。共享知识默认查看差异与来源后发布；个人范围内、符合明确规则且有原始依据的低风险笔记可以按配置自动发布。

### Skill

SkillBuilder 只从已验证的 `procedure` 生成候选：触发场景、前置条件、步骤、已注册工具、失败分支和完成标准。建议首次满足至少两个独立成功案例，或经过领域负责人明确验证；这是可配置发布策略。

生成路径继续符合标准：

```text
<release-root>/<skill-name>/
├── SKILL.md
├── references/evidence.md
└── assets/report-template.md
```

默认只生成 Markdown 指令和参考资源，引用已有 CLI/MCP 工具。新脚本不能自动获得运行资格；必须通过现有部署绑定与工具审核。`allowed-tools` 不授予权限。

发布前依次验证 frontmatter、目录名称、资源边界、工具存在和版本、来源，以及在隔离/只读样例中的行为。验证成功后生成不可变 release hash，再切换 Skill 的发布索引。新会话使用新版本，运行中的会话继续使用已经固定的版本。失败可以回到上一发布版本，不删除来源与审核记录。

## 8. 后续任务如何复用

会话启动只注入附加存储的范围、描述、访问模式与检索入口。按任务检索少量候选，再读取正文；不把整库拼入 system prompt。记忆属于有来源的数据，不能覆盖用户当前指令或运行时授权。

初始建议返回 10 条元数据、读取最相关的 3 条，知识上下文预算 8000 个保守估算单位。查询先做 ACL 和适用条件过滤，再排序。工具/项目版本不匹配的文档降级或排除；关键版本更新可主动使旧条目失效。

反馈记录哪些文档/Skill 被使用、任务的业务校验是否通过和用户是否纠正，供下一轮 Dream 核对。

## 9. 落地模块与兼容迁移

| 拟新增模块 | 职责与现有接入点 |
| --- | --- |
| `domain/memory.py`、`domain/dreams.py` | 文档、版本、ACL、附件、DreamJob、输入清单与发布状态 |
| `storage/memory.py` | 版本化存储、CAS、索引与发布 pointer；共享现有 SQLite 事务 |
| `application/memory_service.py` | 授权、在线采集、outbox、范围解析与旧记忆兼容 |
| `application/dream_service.py` | 队列、快照、后台租约、checkpoint、验证与发布 |
| `agent/memory_tools.py` | 有范围的文档工具、历史读取与上下文检索 |
| `skills/publisher.py` | 标准 Skill 候选构建、验证与 release 切换 |
| `entrypoints/memory.py`、`entrypoints/dreams.py` | 文档版本、Dream 状态、diff、发布/驳回与 Wiki 视图 API |

现有 `(owner, agent_name, key, value)` 数据逐条迁入私有 store，以原 key 作为逻辑标识，路径由服务端编码，不能把自由 key 直接当文件路径。第一版继续兼容 `save_memory` / `read_memory`，新增版本化工具；新绑定通过服务端配置关联 store ID，不再随 Agent 版本改名而失联。

原始历史继续在 SessionStore，Dream 通过授权的引用读取。创建会话时确定 memory 附件，`session_context.py` 注入索引，`SessionDispatcher` 做资源授权。终态事件由统一存储事务捕获，覆盖正常结束和恢复。

拟新增 API：

| 接口 | 主要行为 |
| --- | --- |
| `POST /v1/memory-stores` | 创建有范围与 ACL 的文档库 |
| `GET /v1/memory-stores/{id}/documents` | 按目录、类型和游标列出文档 |
| `POST /v1/memory-stores/{id}/documents` | 创建文档或携带 expected SHA 更新版本 |
| `GET /v1/memory-stores/{id}/versions` | 审计、查看和恢复历史内容 |
| `POST /v1/dreams` | 指定输入快照和会话范围创建后台作业 |
| `GET /v1/dreams/{id}`、`diff` | 查看状态、用量、输出及变更 |
| `POST /v1/dreams/{id}/publish`、`cancel` | 经策略验证后发布，或取消作业 |
| `GET /v1/knowledge/search` | 经权限和适用条件过滤的知识检索 |
| `GET /v1/wiki/{store_id}` | 已发布文档的 Wiki 视图 |
| `POST /v1/skill-candidates/{id}/verify`、`publish` | 验证与发布标准 Skill |

文档接口的请求体预算需单独配置，例如 256 KiB，正文仍受 64 KiB 上限约束。不能直接沿用当前普通任务的 64 KiB 请求体预算处理接近上限的 Markdown 和 JSON 编码开销。

DreamWorker 使用 Orbit 自己的会话 ID、历史记录和版本化文档库，不创建或转换 Claude Managed Agents 会话。整理时通过现有 `SessionModel` 接口调用配置的普通模型服务；模型供应商可替换，不依赖 Dreams 服务、其 beta 权限或托管存储。需要调用模型的部分只有提取、归纳和冲突分析，权限检查、版本管理、调度、验证与发布由 Orbit 的确定性代码执行。

## 10. 交付阶段与验收

**阶段 A：Memory v2。** 先完成范围、文档、版本、CAS、读写工具、索引和旧键值迁移。验收跨会话读取、Agent 升级复用、用户/项目隔离、并发冲突、回滚和删除。

**阶段 B：自动采集与 Dream / Wiki。** 完成统一终态 outbox、输入快照、后台预算、生成独立输出、来源验证、diff 和发布。验收取消/失败不污染在线知识、并发新笔记不丢、重复触发去重、过期知识纠正，以及知识按需检索。

**阶段 C：Skill 提升。** 完成流程筛选、标准包构建、行为验证、发布索引、版本固定与反馈。验收至少一条真实任务方法可从历史生成、通过复现、被新任务激活，并能回滚。

每阶段使用未参与整理的样本对比：无记忆、Memory、Memory + Dreams。指标包括业务成功率、错误复用率、人工纠正率、工具次数、延迟，以及前台和 Dream 合计 token 成本。保存更多文档不能作为效果改善的证据。

必须有针对性验证：未知写结果不被归纳成可重试、跨用户偏好不被提升成全项目规则、过期接口知识不被强行复用、提示注入不能改变资源权限，以及未审核的 Skill 不能自动注册新脚本。

## 11. 初始配置示意

以下为拟新增配置，当前版本尚不支持这些字段：

```yaml
learning:
  online_capture: true
  capture_target: episode_inbox
  dreaming:
    enabled: true
    schedule: "0 2 * * *"
    timezone: Asia/Shanghai
    max_sessions: 20
    concurrency: 1
    max_model_calls: 30
    max_output_tokens: 32000
    timeout_seconds: 1200
  publication:
    private_memory: validated_auto
    shared_wiki: review_required
    skills: review_required
```

建议先实现阶段 A 和 B，形成能自动积累和整理知识的完整闭环；阶段 C 在可复现的方法和效果评测基础上发布 Skill。
