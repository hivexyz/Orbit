---
name: version-brief
description: >
  查询当前工具运行环境的 Python 版本并生成准确简报。当用户询问 Python 版本或运行环境版本时使用。
---

# Python 版本简报

1. 需要明确查询范围时读取 [范围说明](references/scope.md)。
2. 调用 py_version，参数为空对象。
3. 以工具返回的原文输出当前 Python 版本，并说明查询的是工具运行环境。
4. 调用失败时说明原因；不能凭模型知识推测当前机器的版本。
