import pytest

from ouro.app.context.inspection import record_input
from ouro.kernel.context import ContextBudget, ModelRequestHeader, PreparedRequest


@pytest.mark.parametrize("limit,capacity", [(None, 1000), (200, 800), (999, 1)])
def test_context_budget_uses_only_this_requests_limits(limit, capacity):
    budget = ContextBudget(context_window=1000, max_output_tokens=limit)
    request, _, _ = record_input(
        PreparedRequest(ModelRequestHeader("req", "default"), "", ()), (), budget
    )
    metrics = request.header.context["metrics"]
    assert ContextBudget(**metrics["budget"]).input_tokens == capacity
    assert metrics["estimated_input_tokens"] == 0


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_context_budget_rejects_invalid_output_limits(limit):
    with pytest.raises(ValueError, match="max_output_tokens must be a positive integer"):
        ContextBudget(context_window=1000, max_output_tokens=limit)


@pytest.mark.parametrize("limit", [1000, 1001])
def test_context_budget_reserves_capacity_for_input(limit):
    with pytest.raises(ValueError, match="lower than context_window"):
        ContextBudget(context_window=1000, max_output_tokens=limit)
