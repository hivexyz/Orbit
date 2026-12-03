import pytest

from orbit.llm.parsing import parse_action


def test_json_action_accepts_incomplete_final_and_explicit_resolution():
    action = parse_action('{"kind":"final","answer":"仍缺少资料","completed":false}')
    assert action.completed is False
    action = parse_action('{"kind":"tool","name":"query","resolves":["tool:old_query"]}')
    assert action.resolves == ["tool:old_query"]


def test_miro_xml_maps_registered_tool_action():
    action = parse_action(
        '<use_mcp_tool><server_name>orbit</server_name><tool_name>query</tool_name><arguments>{"q":"data"}</arguments></use_mcp_tool>',
        "miro_xml",
    )
    assert action.kind == "tool"
    assert action.name == "query"
    assert action.arguments == {"q": "data"}
    assert parse_action("<final_answer>结论</final_answer>", "miro_xml").answer == "结论"


def test_miro_native_boxed_answer_preserves_nested_braces():
    action = parse_action(r"研究完成：\boxed{\frac{1}{2}}", "miro_xml")
    assert action.kind == "final"
    assert action.answer == r"\frac{1}{2}"
    assert not parse_action("<incomplete_answer>尚缺资料</incomplete_answer>", "miro_xml").completed


def test_malformed_tool_call_cannot_be_hidden_by_boxed_answer():
    with pytest.raises(ValueError, match="不完整"):
        parse_action(r"<use_mcp_tool>broken \boxed{完成}", "miro_xml")


@pytest.mark.parametrize(
    "text",
    [
        "<use_mcp_tool><server_name>other</server_name></use_mcp_tool>",
        "<use_mcp_tool><server_name>orbit</server_name>",
        "没有任何动作标签",
    ],
)
def test_miro_xml_rejects_ambiguous_or_incomplete_actions(text):
    with pytest.raises(ValueError):
        parse_action(text, "miro_xml")
