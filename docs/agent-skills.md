# Agent Skills 支持

本实现依据当前 [Agent Skills 格式规范](https://agentskills.io/specification) 与 [官方集成指南](https://agentskills.io/integrate-skills)，在 2026-12-04 核对。参考仓库 skill-loader 的目录检测思路，并实现完整 YAML 解析、渐进披露、指令保护和受控资源操作。

## 定义与目录

Skill 是一个包含 `SKILL.md` 的目录。`SKILL.md` 使用 YAML frontmatter 描述名称和用途，Markdown 正文提供操作指令；`scripts/`、`references/`、`assets/` 是可选资源。

```text
skills/metric-brief/
├── SKILL.md
├── scripts/read_metrics.py
├── references/format.md
├── assets/report.md
└── agents/openai.yaml
```

元数据要求 name 和 description。名称为 1–64 个小写字母、数字和单连字符，默认与目录名一致；description 非空且最多 1024 字符。支持可选 license、compatibility、metadata 字符串映射和实验性 allowed-tools 字符串。完整 YAML 支持多行描述和嵌套 metadata，重复字段与无效类型会被拒绝。

## 渐进披露

1. 发现阶段只读取 frontmatter，给模型披露 name 和 description。
2. 用户或模型选择 Skill 后，加载完整正文和资源文件名；正文放进受保护的 active_skills 上下文。
3. 模型根据指令按需读取资源、调用工具或执行已绑定脚本。

正文不会被普通观察截断或清理。窗口不足时明确返回上下文预算错误。重复激活使用当前任务已加载的版本；不同任务的激活状态彼此隔离。资源文件名的模型视图有上限，正文中的相对引用仍可按需读取。

## 发现和兼容

`skills.directories` 是按优先级排列的配置目录，第一条目录先发现的同名 Skill 生效。默认只扫描仓库 `skills/`，不自动读取宿主的用户级技能。

可显式配置 `.agents/skills/`、`.claude/skills/` 或其他本地路径。支持普通 SKILL.md 目录、`.claude-plugin/SKILL.md`，以及本地 marketplace.json 中的显式 skills 引用和自动发现。Marketplace source 和引用必须留在所属仓库内，不自动下载远程插件。

无效技能跳过并保留诊断，扫描目录、技能数量和文件大小均有上限。兼容不同目录名时可设置 strict_names=false，加载同时记录诊断。

## 运行方式

```bash
uv run orbit skills list
uv run orbit skills show metric-brief
```

配置模型地址和 ORBIT_MODEL_API_KEY 后：

```bash
uv run orbit --config config/agent-skills.yaml run "生成指标简报" \
  --skill metric-brief --inputs '{"path":"examples/data/metrics.csv"}'
```

JSON API 使用 `skill: "metric-brief"` 显式选择文档 Skill。没有显式选择时，模型阅读目录自行决定是否激活。

模型可调用 activate_skill、read_skill_resource 和 run_skill_script，也可返回对应结构化动作。资源采用 Skill 名称与相对路径定位。文本按字符分页，二进制资源返回 Base64 分页。

HTTP 提供 `GET /v1/skills`、`GET /v1/skills/{name}`、`GET /v1/skills/{name}/resources?path=...`。调用方可通过 allowed_skills 限制可见技能。disable-model-invocation 和 user-invocable 是客户端扩展，控制模型或用户能否激活。

## 脚本和权限

技能中的脚本不会在发现或激活时执行。部署配置必须显式把 Skill 相对脚本路径绑定到某个已注册 CLI 工具；该工具的固定命令必须包含该脚本路径。

```yaml
skills:
  directories: [../skills]
  script_bindings:
    - skill: metric-brief
      path: scripts/read_metrics.py
      tool: metric_query
```

脚本调用继续经过 ExecutionContext 的权限、schema、超时、输出与预算校验。allowed-tools 被解析并提供为技能声明；目前不解释其他客户端的 Bash 等模式，也不会根据声明扩大运行权限。脚本绑定属于部署方对代码的信任，现有本地 CLI 执行器不构成操作系统沙箱。

## Workflow 区分与迁移

Python 固定流程现在明确称为 Workflow，位于 `src/orbit/workflows/`。它们继续提供输入输出 schema、工具依赖和完成校验。

```bash
uv run orbit run "生成指标简报" --workflow metric_brief \
  --inputs '{"path":"examples/data/metrics.csv"}'
```

JSON 中使用 workflow 字段运行固定流程；catalog 分别返回 skills 和 workflows。旧版 skill 字段若匹配旧 Python 流程名，暂时按 Workflow 兼容并记录 legacy_workflow_selector。存储中的旧请求会归一化后比较，幂等键继续有效。

规则模式可以发现和加载文档 Skill，但无法解释指令，任务会明确返回 MODEL_REQUIRED。固定 Workflow 可显式运行，无需模型。文档 Skill 的激活不代表任务已经完成。

## 实现入口

- skills/parser.py：完整 YAML 与 Markdown 分离。
- skills/catalog.py：有界目录发现和 metadata 目录。
- skills/runtime.py：激活、资源和脚本调度。
- agent/memory.py：受保护的 active_skills。
- workflows/：固定 Python 业务流程。

仓库示例已通过格式校验，模型驱动流程用 HTTP 模拟模型响应验证。真实模型对不同 Skill 的遵循效果仍需要业务评测。
