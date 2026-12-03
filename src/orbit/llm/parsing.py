"""模型输出协议适配；任何解析结果都必须再经过 Action 与执行层校验。"""

import json
import re
import xml.etree.ElementTree as ET

from orbit.domain.models import Action


def _boxed_answer(text: str) -> str | None:
    start = text.rfind("\\boxed{")
    if start < 0:
        return None
    begin = start + len("\\boxed{")
    depth = 1
    for index in range(begin, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[begin:index].strip() or None
    return None


def parse_action(text: str, action_format: str = "json") -> Action:
    if action_format == "json":
        return Action.model_validate_json(text)
    calls = re.findall(r"<use_mcp_tool>.*?</use_mcp_tool>", text, flags=re.DOTALL)
    if calls:
        if len(calls) != 1:
            raise ValueError("一次动作必须恰好包含一个工具调用")
        try:
            root = ET.fromstring(calls[0])
        except ET.ParseError as exc:
            raise ValueError("工具调用 XML 不完整") from exc
        if root.findtext("server_name", "").strip() != "orbit":
            raise ValueError("Miro 工具调用的 server_name 必须为 orbit")
        name = root.findtext("tool_name", "").strip()
        arguments = json.loads(root.findtext("arguments", "{}"))
        return Action(kind="tool", name=name, arguments=arguments)
    if "<use_mcp_tool" in text:
        raise ValueError("工具调用 XML 不完整")
    # 最终回答使用显式标签，避免把格式损坏的调用或推理文本当作完成。
    final = re.search(r"<final_answer>(.*?)</final_answer>", text, flags=re.DOTALL)
    if final:
        return Action(kind="final", answer=final.group(1).strip())
    incomplete = re.search(r"<incomplete_answer>(.*?)</incomplete_answer>", text, flags=re.DOTALL)
    if incomplete:
        return Action(kind="final", answer=incomplete.group(1).strip(), completed=False)
    boxed = _boxed_answer(text)
    if boxed:
        return Action(kind="final", answer=boxed)
    raise ValueError("模型没有返回完整工具调用或 final_answer")
