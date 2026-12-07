---
name: metric-brief
description: >
  读取指标 CSV、计算统计并生成带来源的简报。当用户需要指标汇总、总计、均值或指标简报时使用。
---

# 指标简报

1. 按需读取 [数据约定](references/format.md)，确认字段和错误处理。
2. 从任务 inputs 获取 path；缺少路径时请用户补充，或说明无法完成。
3. 调用 run_skill_script，name 为 metric-brief，path 为 scripts/read_metrics.py，arguments 为 {"path": 实际路径}。在其他兼容宿主中按其提供的脚本能力运行这个脚本。
4. 检查脚本返回的 rows，再调用 metric_summary，arguments 为 {"rows": 脚本返回的 rows}。
5. 按需读取 [报告模板](assets/report.md)，用工具返回的 count、total、average 生成简报，保留数据来源。
6. 数据或工具失败时明确说明已完成部分与限制；不要编造结果，不要使用固定 Python Workflow 替代本 Skill 的指令执行。
