"""LLM-assisted market research; proposals are never executable orders."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping

from mexc_beast.ai_model import request_json

ALLOWED_STRATEGIES = {
    "TREND_FOLLOWING", "BREAKOUT", "PULLBACK_CONTINUATION",
    "MEAN_REVERSION", "MULTITIMEFRAME_MOMENTUM",
}


def validate_research_result(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("AI research result must be an object")
    summary = value.get("summary")
    proposals = value.get("proposals")
    risks = value.get("risks")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 2000:
        raise ValueError("AI research summary is missing or too long")
    if not isinstance(proposals, list) or len(proposals) > 5:
        raise ValueError("AI research must contain at most five proposals")
    if not isinstance(risks, list) or len(risks) > 10 or any(
        not isinstance(item, str) or len(item) > 500 for item in risks
    ):
        raise ValueError("AI research risks are malformed")
    clean = []
    for proposal in proposals:
        if not isinstance(proposal, dict):
            raise ValueError("AI strategy proposal must be an object")
        strategy = proposal.get("strategy")
        reason = proposal.get("reason")
        params = proposal.get("parameters")
        if strategy not in ALLOWED_STRATEGIES and strategy != "RESEARCH_IDEA":
            raise ValueError("AI proposed an unsupported strategy")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
            raise ValueError("AI proposal reason is invalid")
        if not isinstance(params, dict) or set(params) - {
            "minimum_score", "minimum_reward_risk", "max_holding_bars"
        }:
            raise ValueError("AI proposed unsupported or execution-sensitive parameters")
        normalized = {}
        if strategy == "RESEARCH_IDEA":
            idea = proposal.get("idea")
            if not isinstance(idea, str) or not idea.strip() or len(idea) > 1000 or params:
                raise ValueError("RESEARCH_IDEA requires an idea and empty parameters")
            clean.append({"strategy": "RESEARCH_IDEA", "idea": idea.strip(),
                          "reason": reason.strip(), "parameters": {},
                          "status": "RESEARCH_ONLY"})
            continue
        if "minimum_score" in params:
            score = params["minimum_score"]
            if isinstance(score, bool) or not isinstance(score, int) or not 60 <= score <= 95:
                raise ValueError("minimum_score must be an integer from 60 to 95")
            normalized["minimum_score"] = score
        if "minimum_reward_risk" in params:
            rr = params["minimum_reward_risk"]
            if isinstance(rr, bool) or not isinstance(rr, (int, float)) or not 1.2 <= rr <= 4:
                raise ValueError("minimum_reward_risk must be between 1.2 and 4")
            normalized["minimum_reward_risk"] = float(rr)
        if "max_holding_bars" in params:
            bars = params["max_holding_bars"]
            if isinstance(bars, bool) or not isinstance(bars, int) or not 5 <= bars <= 1440:
                raise ValueError("max_holding_bars must be between 5 and 1440")
            normalized["max_holding_bars"] = bars
        clean.append({"strategy": strategy, "reason": reason.strip(),
                      "parameters": normalized, "status": "RESEARCH_ONLY"})
    return {"summary": summary.strip(), "proposals": clean,
            "risks": list(risks), "execution_authorized": False}


def research_market(context: Mapping[str, Any], *, performance: Mapping[str, Any] | None = None,
                    model_request=request_json) -> dict[str, Any]:
    """Ask the configured model to critique market evidence and suggest testable ideas."""
    if not isinstance(context, Mapping):
        raise ValueError("market context must be an object")
    encoded = json.dumps({"market": context, "verified_performance": performance or {}},
                         sort_keys=True, default=str)
    if len(encoded) > 30000:
        raise ValueError("market research context exceeds 30 KB")
    messages = [
        {"role": "system", "content": (
            "You are a quantitative research analyst. Analyze only supplied evidence. "
            "Return JSON with summary, proposals (0-5), and risks (0-10). Each proposal "
            "has strategy, reason, parameters. Allowed strategies: " +
            ", ".join(sorted(ALLOWED_STRATEGIES)) + ", or RESEARCH_IDEA with an additional "
            "idea string and empty parameters. RESEARCH_IDEA is non-executable. "
            "Allowed parameters only: "
            "minimum_score integer 60..95, minimum_reward_risk 1.2..4, "
            "max_holding_bars integer 5..1440. Do not output orders, symbols to buy/sell, "
            "leverage, position size, API calls, code, or claims of guaranteed returns. "
            "Explicitly identify uncertainty and missing evidence."
        )},
        {"role": "user", "content": encoded},
    ]
    result = model_request(messages)
    return validate_research_result(result)


def build_bybit_research_context(*, limit: int = 10, client=None, scanner=None) -> dict[str, Any]:
    """Collect a fresh public Bybit Demo market snapshot for AI research."""
    if not 1 <= limit <= 40:
        raise ValueError("limit must be between 1 and 40")
    if client is None:
        from mexc_beast.exchange.bybit_public import BybitPublicClient
        client = BybitPublicClient()  # Public market data; Demo host by default.
    if scanner is None:
        from mexc_beast.bybit_scan import scan_bybit
        scanner = scan_bybit
    rows = scanner(client, limit=limit)
    markets = []
    for row in rows:
        signal = getattr(row, "signal", None)
        markets.append({
            "symbol": row.symbol,
            "last_price": str(row.last_price),
            "turnover_24h_usdt": str(row.turnover_24h),
            "spread_bps": str(row.spread_bps),
            "mark_price": str(row.mark_price) if row.mark_price is not None else None,
            "signal": None if signal is None else {
                "direction": signal.direction,
                "score": signal.score,
                "volume_ratio": str(signal.volume_ratio),
                "chart_diagnostics": list(signal.chart_diagnostics),
            },
            "rejections": list(row.rejection),
            "atr_pct": str(row.atr_pct) if row.atr_pct is not None else None,
            "regime_confidence": str(row.regime_confidence),
            "chart_alignment": row.chart_alignment,
        })
    return {
        "source": "Bybit Demo public market data",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "execution_enabled": False,
        "markets": markets,
    }


def research_live_bybit(*, performance: Mapping[str, Any] | None = None,
                        limit: int = 10, client=None, scanner=None,
                        model_request=request_json) -> dict[str, Any]:
    context = build_bybit_research_context(limit=limit, client=client, scanner=scanner)
    return research_market(context, performance=performance, model_request=model_request)
