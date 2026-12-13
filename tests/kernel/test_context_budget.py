import pytest

from ouro.app.context.inspection import record_input
from ouro.kernel.context import ContextBudget, ModelRequestHeader, PreparedRequest
from ouro.serialization.context import ContextMetrics


@pytest.mark.parametrize("limit,capacity", [(None, 1000), (200, 800), (999, 1)])
def test_context_budget_uses_only_this_requests_limits(limit, capacity):
    budget = ContextBudget(context_window=1000, max_output_tokens=limit)
    request, _, _ = record_input(
        PreparedRequest(ModelRequestHeader("req", "default"), "", ()), (), budget
    )
    metrics = ContextMetrics.model_validate(request.header.context["metrics"])
    assert metrics.input_budget_tokens == capacity
    assert metrics.estimated_remaining_tokens == capacity
    assert not metrics.over_budget
    assert ContextMetrics.model_validate_json(metrics.model_dump_json()) == metrics


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_context_budget_rejects_invalid_output_limits(limit):
    with pytest.raises(ValueError, match="max_output_tokens must be a positive integer"):
        ContextBudget(context_window=1000, max_output_tokens=limit)


@pytest.mark.parametrize("limit", [1000, 1001])
def test_context_budget_reserves_capacity_for_input(limit):
    with pytest.raises(ValueError, match="lower than context_window"):
        ContextBudget(context_window=1000, max_output_tokens=limit)


def test_metrics_recalculate_from_measured_input_without_mutating_the_original():
    metrics = ContextMetrics(
        estimated_input_tokens=900,
        estimated_fixed_tokens=100,
        budget=ContextBudget(context_window=1000),
    )
    updated = metrics.with_budget(ContextBudget(context_window=1000, max_output_tokens=200))
    assert updated.estimated_input_tokens == metrics.estimated_input_tokens
    assert updated.estimated_remaining_tokens == -100
    assert updated.estimated_utilization_ratio == 1.125
    assert updated.over_budget
    assert metrics.estimated_remaining_tokens == 100
    assert not metrics.over_budget
