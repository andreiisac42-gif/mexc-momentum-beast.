"""Promotion gates and nested out-of-sample parameter research."""
from __future__ import annotations

from dataclasses import asdict, replace
from decimal import Decimal

from mexc_beast.research.backtest import ReplayConfig, walk_forward_replay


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


def default_replay_candidate_grid(base: ReplayConfig = ReplayConfig()) -> tuple[ReplayConfig, ...]:
    """Return a deterministic, bounded parameter grid for offline experiments."""
    candidates = []
    for score in (65, 70, 75, 80, 85):
        for holding in (60, 120, 240):
            for activation in (Decimal("1.0"), Decimal("1.5"), Decimal("2.0")):
                candidates.append(replace(
                    base, minimum_score=score, max_holding_bars=holding,
                    trailing_activation_pct=activation,
                ))
    return tuple(candidates)


def nested_walk_forward_search(candles, signals, candidates, *, folds=4,
                               minimum_trades=20,
                               maximum_fold_drawdown_pct=Decimal("10")):
    """Select on the first 60%, validate once on 20%, and test once on final 20%.

    The final holdout is never used to choose parameters. Even a passing result
    remains review-only and cannot change a live or Demo execution profile.
    """
    candles = tuple(candles)
    signals = tuple(signals)
    candidates = tuple(candidates)
    if not candidates or len(candidates) > 50:
        raise ValueError("candidate grid must contain between 1 and 50 configurations")
    if folds < 2 or len(candles) < folds * 10:
        raise ValueError("not enough candles for three independent walk-forward partitions")
    train_end = int(len(candles) * 0.60)
    validation_end = int(len(candles) * 0.80)
    partitions = (
        candles[:train_end],
        candles[train_end:validation_end],
        candles[validation_end:],
    )
    if any(len(part) < folds * 2 for part in partitions):
        raise ValueError("each chronological partition must contain at least two bars per fold")

    def evaluate(partition, config):
        start = partition[0].close_timestamp
        end = partition[-1].close_timestamp
        selected_signals = [item for item in signals if start <= item.timestamp <= end]
        report = walk_forward_replay(partition, selected_signals, folds=folds, config=config)
        return report, evaluate_walk_forward(
            report, minimum_trades=minimum_trades,
            maximum_fold_drawdown_pct=maximum_fold_drawdown_pct,
        )

    training_results = []
    for config in candidates:
        report, metrics = evaluate(partitions[0], config)
        if metrics["eligible_for_review"]:
            training_results.append((config, report, metrics))
    if not training_results:
        return {
            "status": "NO_TRAINING_CANDIDATE_PASSED",
            "training_candidates": len(candidates),
            "selected_config": None,
            "validation": None,
            "holdout": None,
            "automatic_promotion": False,
        }

    # Deterministic selection uses development data only; the final holdout is untouched.
    selected, train_report, train_metrics = max(
        training_results,
        key=lambda item: (
            Decimal(item[2]["aggregate_net_pnl"]),
            Decimal(item[2]["profitable_fold_fraction"]),
            -Decimal(item[2]["worst_fold_drawdown_pct"]),
        ),
    )
    validation_report, validation_metrics = evaluate(partitions[1], selected)
    holdout_report, holdout_metrics = evaluate(partitions[2], selected)
    eligible = validation_metrics["eligible_for_review"] and holdout_metrics["eligible_for_review"]
    return {
        "status": "ELIGIBLE_FOR_REVIEW" if eligible else "REJECTED_OUT_OF_SAMPLE",
        "training_candidates": len(candidates),
        "training_passed": len(training_results),
        "selected_config": {
            key: str(value) if isinstance(value, Decimal) else value
            for key, value in asdict(selected).items()
        },
        "training": train_metrics,
        "validation": validation_metrics,
        "holdout": holdout_metrics,
        "automatic_promotion": False,
    }
