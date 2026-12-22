from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN


ZERO = Decimal("0")


class ContractSpecError(ValueError):
    """Raised when MEXC contract sizing metadata is missing or invalid."""


def _decimal(value: object, name: str, *, optional: bool = False) -> Decimal | None:
    if optional and value is None:
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ContractSpecError(f"Invalid MEXC {name}") from exc
    if not result.is_finite() or result <= ZERO:
        raise ContractSpecError(f"MEXC {name} must be positive and finite")
    return result


@dataclass(frozen=True, slots=True)
class MexcContractSpec:
    """Verified public MEXC contract sizing rules.

    contract_size is the base-asset amount represented by one contract.
    All portfolio and execution quantities are normalized to base units.
    """
    symbol: str
    contract_size: Decimal
    min_contracts: Decimal
    volume_step: Decimal
    max_contracts: Decimal | None = None

    def __post_init__(self) -> None:
        if not self.symbol or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for ch in self.symbol):
            raise ContractSpecError("Invalid MEXC contract symbol")
        for name in ("contract_size", "min_contracts", "volume_step"):
            value = _decimal(getattr(self, name), name)
            object.__setattr__(self, name, value)
        if self.max_contracts is not None:
            maximum = _decimal(self.max_contracts, "max_contracts")
            if maximum < self.min_contracts:
                raise ContractSpecError("max_contracts is below min_contracts")
            object.__setattr__(self, "max_contracts", maximum)

    @classmethod
    def from_payload(cls, payload: dict) -> "MexcContractSpec":
        if not isinstance(payload, dict):
            raise ContractSpecError("MEXC contract detail must be an object")
        symbol = str(payload.get("symbol", "")).upper()
        return cls(
            symbol=symbol,
            contract_size=_decimal(payload.get("contractSize"), "contractSize"),
            min_contracts=_decimal(payload.get("minVol"), "minVol"),
            volume_step=_decimal(payload.get("volUnit"), "volUnit"),
            max_contracts=_decimal(payload.get("maxVol"), "maxVol", optional=True),
        )

    def quantity_for_notional(self, notional_usdt: Decimal, price: Decimal) -> tuple[Decimal, Decimal]:
        notional = _decimal(notional_usdt, "notional_usdt")
        px = _decimal(price, "price")
        raw_contracts = notional / (px * self.contract_size)
        contracts = (raw_contracts / self.volume_step).to_integral_value(rounding=ROUND_DOWN) * self.volume_step
        if self.max_contracts is not None:
            contracts = min(contracts, self.max_contracts)
        if contracts < self.min_contracts:
            raise ContractSpecError("POSITION_BELOW_MEXC_MIN_CONTRACTS")
        base_quantity = contracts * self.contract_size
        if base_quantity <= ZERO:
            raise ContractSpecError("ROUNDED_BASE_QUANTITY_IS_ZERO")
        return contracts, base_quantity

    def depth_to_usdt_notional(self, contract_quantity: Decimal, price: Decimal) -> Decimal:
        quantity = _decimal(contract_quantity, "contract_quantity")
        px = _decimal(price, "price")
        return quantity * self.contract_size * px
