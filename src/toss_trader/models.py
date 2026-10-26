"""토스 Open API 응답 모델.

스펙 요구사항에 따라 모르는 필드·enum 값을 허용한다(`extra="allow"`, 상태값은 문자열).
필드 이름은 계획서 4절 기준이며, 운영 PC에서 받은 `spec/openapi.json`과 대조해 보정한다.
원화 금액은 정수(원), 수량·비율은 Decimal로 다룬다.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator


class _ApiModel(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True, frozen=True)


def _krw(v: Any) -> Any:
    """원화 정수. "26105", 26105.0 같은 값을 int로. 소수 원 단위가 있으면 거부."""
    if v is None or isinstance(v, int):
        return v
    d = Decimal(str(v))
    if d != d.to_integral_value():
        raise ValueError(f"원화 금액은 정수여야 함: {v}")
    return int(d)


class OrderStatus:
    PENDING = "PENDING"
    PENDING_CANCEL = "PENDING_CANCEL"
    PENDING_REPLACE = "PENDING_REPLACE"
    PARTIAL_FILLED = "PARTIAL_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    CANCEL_REJECTED = "CANCEL_REJECTED"
    REPLACE_REJECTED = "REPLACE_REJECTED"
    REPLACED = "REPLACED"

    KNOWN = frozenset(
        {
            PENDING,
            PENDING_CANCEL,
            PENDING_REPLACE,
            PARTIAL_FILLED,
            FILLED,
            CANCELED,
            REJECTED,
            CANCEL_REJECTED,
            REPLACE_REJECTED,
            REPLACED,
        }
    )
    TERMINAL = frozenset({FILLED, CANCELED, REJECTED, REPLACED})

    @classmethod
    def is_known(cls, status: str | None) -> bool:
        return status in cls.KNOWN


class Account(_ApiModel):
    account_seq: int = Field(validation_alias=AliasChoices("accountSeq", "account_seq"))
    account_type: str | None = Field(default=None, validation_alias=AliasChoices("accountType", "type"))
    account_no: str | None = Field(default=None, validation_alias=AliasChoices("accountNo", "accountNumber"), repr=False)


class Holding(_ApiModel):
    symbol: str
    quantity: Decimal = Decimal(0)
    average_price: Decimal | None = Field(default=None, validation_alias=AliasChoices("averagePrice", "avgPrice"))
    current_price: Decimal | None = Field(default=None, validation_alias=AliasChoices("currentPrice", "price"))


class Price(_ApiModel):
    symbol: str
    price: int = Field(validation_alias=AliasChoices("price", "currentPrice", "lastPrice", "close"))
    traded_value: int | None = Field(
        default=None, validation_alias=AliasChoices("tradedValue", "tradingValue", "accumulatedTradeAmount")
    )
    volume: int | None = Field(default=None, validation_alias=AliasChoices("volume", "accumulatedVolume"))
    timestamp: datetime | None = Field(default=None, validation_alias=AliasChoices("timestamp", "time", "tradedAt"))

    _v_price = field_validator("price", "traded_value", mode="before")(_krw)


class OrderbookLevel(_ApiModel):
    price: int
    quantity: int = 0

    _v_price = field_validator("price", mode="before")(_krw)


class Orderbook(_ApiModel):
    symbol: str | None = None
    asks: list[OrderbookLevel] = Field(default_factory=list)
    bids: list[OrderbookLevel] = Field(default_factory=list)
    timestamp: datetime | None = None

    @property
    def best_ask(self) -> int | None:
        return min((a.price for a in self.asks), default=None)

    @property
    def best_bid(self) -> int | None:
        return max((b.price for b in self.bids), default=None)

    @property
    def spread_pct(self) -> Decimal | None:
        if self.best_ask is None or self.best_bid is None or self.best_bid <= 0:
            return None
        mid = Decimal(self.best_ask + self.best_bid) / 2
        return (Decimal(self.best_ask - self.best_bid) / mid * 100).quantize(Decimal("0.0001"))


class PriceLimits(_ApiModel):
    symbol: str | None = None
    upper_limit: int = Field(validation_alias=AliasChoices("upperLimit", "upperLimitPrice", "upper"))
    lower_limit: int = Field(validation_alias=AliasChoices("lowerLimit", "lowerLimitPrice", "lower"))

    _v = field_validator("upper_limit", "lower_limit", mode="before")(_krw)


class Candle(_ApiModel):
    time: datetime | date = Field(validation_alias=AliasChoices("time", "date", "timestamp", "openTime"))
    open: Decimal = Field(validation_alias=AliasChoices("openPrice", "open"))
    high: Decimal = Field(validation_alias=AliasChoices("highPrice", "high"))
    low: Decimal = Field(validation_alias=AliasChoices("lowPrice", "low"))
    close: Decimal = Field(validation_alias=AliasChoices("closePrice", "close"))
    volume: Decimal | None = None


class CandlePage(_ApiModel):
    candles: list[Candle] = Field(default_factory=list)
    next_before: str | None = Field(default=None, validation_alias=AliasChoices("nextBefore", "next_before"))


class StockInfo(_ApiModel):
    symbol: str
    name: str | None = None
    security_type: str | None = Field(default=None, validation_alias=AliasChoices("securityType", "security_type"))
    leverage_factor: Decimal | None = Field(
        default=None, validation_alias=AliasChoices("leverageFactor", "leverage_factor")
    )
    trading_suspended: bool = Field(
        default=False, validation_alias=AliasChoices("tradingSuspended", "isTradingSuspended", "suspended")
    )
    liquidation_trading: bool = Field(
        default=False, validation_alias=AliasChoices("liquidationTrading", "isLiquidationTrading", "liquidation")
    )
    listing_status: str | None = Field(default=None, validation_alias=AliasChoices("listingStatus", "status"))

    @model_validator(mode="before")
    @classmethod
    def _kr_detail(cls, v: Any) -> Any:
        """거래정지·정리매매는 koreanMarketDetail 안에 있다(미국 종목은 null). KRX·NXT 중 하나라도 정지면 정지로 본다."""
        if isinstance(v, dict) and isinstance(v.get("koreanMarketDetail"), dict):
            d = v["koreanMarketDetail"]
            v = {**v, "tradingSuspended": bool(d.get("krxTradingSuspended") or d.get("nxtTradingSuspended")),
                 "liquidationTrading": bool(d.get("liquidationTrading"))}
        return v


class StockWarning(_ApiModel):
    type: str | None = Field(default=None, validation_alias=AliasChoices("type", "warningType", "code"))
    message: str | None = Field(default=None, validation_alias=AliasChoices("message", "description", "name"))


class Execution(_ApiModel):
    filled_quantity: int = Field(default=0, validation_alias=AliasChoices("filledQuantity", "filled_quantity"))
    average_filled_price: Decimal | None = Field(default=None, validation_alias=AliasChoices("averageFilledPrice"))
    filled_amount: int | None = Field(default=None, validation_alias=AliasChoices("filledAmount"))
    commission: int = 0
    tax: int = 0
    settlement_date: date | None = Field(default=None, validation_alias=AliasChoices("settlementDate"))

    _v = field_validator("filled_amount", mode="before")(_krw)

    @field_validator("commission", "tax", mode="before")
    @classmethod
    def _fee_or_zero(cls, v: Any) -> Any:
        return 0 if v is None else _krw(v)  # 체결 전에는 null

    @field_validator("filled_quantity", mode="before")
    @classmethod
    def _int_qty(cls, v: Any) -> Any:
        return _krw(v) if v is not None else 0


class Order(_ApiModel):
    order_id: str = Field(validation_alias=AliasChoices("orderId", "order_id"))
    symbol: str | None = None
    side: str | None = None
    order_type: str | None = Field(default=None, validation_alias=AliasChoices("orderType", "order_type"))
    quantity: int | None = None
    price: int | None = None
    status: str | None = None
    ordered_at: datetime | None = Field(default=None, validation_alias=AliasChoices("orderedAt", "createdAt"))
    parent_order_id: str | None = Field(
        default=None, validation_alias=AliasChoices("originalOrderId", "parentOrderId")
    )
    execution: Execution = Field(default_factory=Execution)

    _v = field_validator("quantity", "price", mode="before")(_krw)

    @field_validator("execution", mode="before")
    @classmethod
    def _none_exec(cls, v: Any) -> Any:
        return {} if v is None else v


class OrderAck(_ApiModel):
    order_id: str = Field(validation_alias=AliasChoices("orderId", "order_id"))
    client_order_id: str | None = Field(default=None, validation_alias=AliasChoices("clientOrderId"))


class BuyingPower(_ApiModel):
    cash_buying_power: int = Field(validation_alias=AliasChoices("cashBuyingPower", "cash_buying_power"))

    _v = field_validator("cash_buying_power", mode="before")(_krw)


class SellableQuantity(_ApiModel):
    symbol: str | None = None
    sellable_quantity: int = Field(validation_alias=AliasChoices("sellableQuantity", "quantity"))


class Commission(_ApiModel):
    commission_rate: Decimal = Field(validation_alias=AliasChoices("commissionRate", "rate", "buyCommissionRate"))


class MarketDay(_ApiModel):
    """`/market-calendar/KR`의 하루. 스펙에는 isOpen이 없고 정규장(integrated.regularMarket) 유무로 판단한다."""

    date: date
    is_open: bool
    open_time: datetime | None = None
    close_time: datetime | None = None

    @classmethod
    def from_kr_day(cls, d: dict[str, Any]) -> MarketDay:
        regular = (d.get("integrated") or {}).get("regularMarket")  # 휴장일은 integrated가 null
        return cls(date=d["date"], is_open=regular is not None,
                   open_time=(regular or {}).get("startTime"), close_time=(regular or {}).get("endTime"))


class ExchangeRate(_ApiModel):
    currency_pair: str | None = Field(default=None, validation_alias=AliasChoices("currencyPair", "pair"))
    rate: Decimal = Field(validation_alias=AliasChoices("rate", "exchangeRate", "basePrice"))
    timestamp: datetime | None = None
