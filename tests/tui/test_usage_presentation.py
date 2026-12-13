import pytest

from ouro.kernel.usage import UsageReport, UsageSummary
from ouro.tui.runtime.client import project_usage_system_status
from ouro.tui.runtime.models import TuiDailyUsage, TuiSystemStatus


@pytest.mark.parametrize(
    "count,priced,cost,modes",
    [
        (1, 0, None, ("subscription",)),
        (1, 1, 0, ("usage_based",)),
        (1, 1, 0.1, ("usage_based",)),
        (2, 1, 0.1, ("subscription", "usage_based")),
    ],
)
def test_welcome_usage_excludes_pricing_from_totals_and_daily_counts(count, priced, cost, modes):
    today = UsageSummary(
        requests=count,
        priced_requests=priced,
        cost_microusd=round(1_000_000 * cost) if cost is not None else None,
        billing_modes=modes,
        input_tokens=30,
        output_tokens=4,
        cache_read_tokens=10,
    )
    previous = UsageSummary(requests=3, input_tokens=12, output_tokens=2, cache_read_tokens=6)
    summary = UsageReport(
        totals=UsageSummary.combine([previous, today]),
        by_day={"2026-09-17": today, "2026-09-16": previous},
    )
    status = project_usage_system_status(TuiSystemStatus(), summary)
    assert status == TuiSystemStatus(
        usage_request_count=count + 3,
        usage_input_tokens=42,
        usage_output_tokens=6,
        usage_cache_read_tokens=16,
        usage_daily=(
            TuiDailyUsage("2026-09-16", 3, 12, 2, 6),
            TuiDailyUsage("2026-09-17", count, 30, 4, 10),
        ),
    )


def test_empty_usage_clears_previous_totals_and_history_but_keeps_workspace():
    status = TuiSystemStatus(
        workspace="project",
        usage_request_count=3,
        usage_input_tokens=12,
        usage_output_tokens=2,
        usage_cache_read_tokens=6,
        usage_daily=(TuiDailyUsage("2026-09-16", 3, 12, 2, 6),),
    )
    cleared = project_usage_system_status(status, UsageReport(totals=UsageSummary()))
    assert cleared == TuiSystemStatus(workspace="project")
