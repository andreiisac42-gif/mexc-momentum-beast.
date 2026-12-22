import tomllib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Config:
    app_name: str
    mode: str
    exchange_name: str
    base_url: str
    timeout: int
    max_age: int
    minimum_signal_score: int
    max_leverage: int
    position_risk: Decimal
    total_exposure: Decimal
    daily_loss: Decimal
    max_positions: int
    live_trading_enabled: bool


def load_config(path: Path) -> Config:
    with path.open("rb") as stream:
        raw = tomllib.load(stream)
    app, ex, strategy = raw["app"], raw["exchange"], raw["strategy"]
    risk, execution = raw["risk"], raw["execution"]
    cfg = Config(
        str(app["name"]), str(app["mode"]), str(ex["name"]),
        str(ex["base_url"]).rstrip("/"), int(ex["request_timeout_seconds"]),
        int(ex["market_data_max_age_seconds"]), int(strategy["minimum_signal_score"]),
        int(risk["max_leverage"]), Decimal(str(risk["max_position_risk_fraction"])),
        Decimal(str(risk["max_total_exposure_fraction"])),
        Decimal(str(risk["max_daily_loss_fraction"]),), int(risk["max_open_positions"]),
        bool(execution["live_trading_enabled"]),
    )
    validate_config(cfg)
    return cfg


def validate_config(cfg: Config) -> None:
    if cfg.mode not in {"paper", "research"}:
        raise ValueError("Only research and paper modes are supported")
    if cfg.exchange_name.lower() != "mexc":
        raise ValueError("Only MEXC is supported")
    if cfg.max_leverage < 1 or cfg.max_leverage > 3:
        raise ValueError("Foundation leverage must be between 1 and 3")
    for value in (cfg.position_risk, cfg.total_exposure, cfg.daily_loss):
        if not value.is_finite() or not 0 < value < 1:
            raise ValueError("Risk fractions must be finite and between 0 and 1")
    if not 1 <= cfg.minimum_signal_score <= 100:
        raise ValueError("Signal score must be between 1 and 100")
    if cfg.max_positions < 1:
        raise ValueError("At least one position slot is required")
    if cfg.live_trading_enabled:
        raise ValueError("Live trading is not implemented; keep it disabled")
