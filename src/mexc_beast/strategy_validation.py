"""Promotion gates for chronological out-of-sample strategy experiments."""
from __future__ import annotations

from decimal import Decimal


def evaluate_walk_forward(report, *, minimum_trades=20,
                          minimum_profitable_fold_fraction=Decimal("0.60"),
                          maximum_fold_drawdown_pct=Decimal("10")):
    folds = tuple(getattr(report, "folds", ()))
    total_trades = sum(len(getattr(fold, "trades", ())) for fold in folds)
    profitable = sum(1 for fold in folds if fold.net_pnl > 0)
    worst_drawdown = max(
        (Decimal(str(fold.max_drawdown_pct)) for fold in folds),
        default=Decimal("0"),
    )
    aggregate = Decimal(str(getattr(report, "aggregate_net_pnl", 0)))
    fraction = (Decimal(profitable) / Decimal(len(folds))) if folds else Decimal("0")
    checks = {
        "enough_trades": total_trades >= minimum_trades,
        "positive_aggregate": aggregate > 0,
        "profitable_fold_fraction": fraction >= minimum_profitable_fold_fraction,
        "drawdown_within_limit": worst_drawdown <= maximum_fold_drawdown_pct,
    }
    return {
        "eligible_for_review": bool(folds) and all(checks.values()),
        "checks": checks,
        "folds": len(folds),
        "total_trades": total_trades,
        "profitable_folds": profitable,
        "profitable_fold_fraction": str(fraction),
        "aggregate_net_pnl": str(aggregate),
        "worst_fold_drawdown_pct": str(worst_drawdown),
        "automatic_promotion": False,
    }


def compare_candidate_to_baseline(candidate, baseline, *, minimum_trades=20):
    candidate_result = evaluate_walk_forward(candidate, minimum_trades=minimum_trades)
    baseline_result = evaluate_walk_forward(baseline, minimum_trades=minimum_trades)
    no_worse_drawdown = (
        Decimal(candidate_result["worst_fold_drawdown_pct"])
        <= Decimal(baseline_result["worst_fold_drawdown_pct"])
    )
    better_oos_pnl = (
        Decimal(candidate_result["aggregate_net_pnl"])
        > Decimal(baseline_result["aggregate_net_pnl"])
    )
    return {
        "candidate": candidate_result,
        "baseline": baseline_result,
        "eligible_for_review": (
            candidate_result["eligible_for_review"] and no_worse_drawdown and better_oos_pnl
        ),
        "automatic_promotion": False,
        "comparison_checks": {
            "higher_out_of_sample_net_pnl": better_oos_pnl,
            "no_worse_worst_fold_drawdown": no_worse_drawdown,
        },
    }
