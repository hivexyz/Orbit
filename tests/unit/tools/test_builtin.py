import pytest

from orbit.tools.builtin import MetricSummaryTool, summarize_rows


def test_summarize_rows_preserves_numeric_accuracy():
    summary = summarize_rows([{"value": 1e16}, {"value": 1}, {"value": -1e16}])
    assert summary["total"] == 1
    assert summary["average"] == pytest.approx(1 / 3)


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"value": float("nan")}],
        [{"value": float("inf")}],
        [{"value": 1e308}, {"value": 1e308}],
    ],
)
def test_summarize_rows_rejects_invalid_totals(rows):
    with pytest.raises((ValueError, OverflowError)):
        summarize_rows(rows)


async def test_summary_tool_returns_structured_numeric_error():
    result = await MetricSummaryTool().execute(
        {"rows": [{"name": "metric", "value": float("nan")}]}
    )
    assert result.error.code == "INVALID_METRIC"


def test_summary_tool_rejects_unexpected_row_fields():
    assert MetricSummaryTool().validate({"rows": [{"name": "metric", "value": 1, "unexpected": 2}]})
