"""
Trading212 REST API client.

API reference: https://t212public-api-docs.redoc.ly/
Rate limits: 1 request/second for most endpoints.
"""
from __future__ import annotations

import base64
import json
import logging
import re
from datetime import datetime, timedelta
from decimal import Decimal
from types import TracebackType
from typing import Any

import httpx
from pydantic import ValidationError
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
    wait_random,
)

from .models import (
    AccountSummary,
    HistoricalOrder,
    Order,
    OrderType,
    Position,
    TimeValidity,
)

logger = logging.getLogger(__name__)

LIVE_BASE_URL = "https://live.trading212.com"
DEMO_BASE_URL = "https://demo.trading212.com"

_PRECISION_MISMATCH = "quantity-precision-mismatch"


class Trading212Error(Exception):
    """Trading212 answered with an error. ``detail`` is the decoded answer, if it was JSON."""

    def __init__(self, status_code: int, message: str, detail: object = None) -> None:
        self.status_code = status_code
        fields = detail if isinstance(detail, dict) else {}
        kind = re.fullmatch(r"/api-errors/([a-z0-9-]{1,60})", str(fields.get("type")))
        self._kind = kind[1] if kind else None
        self._explanation = str(fields.get("detail"))
        super().__init__(f"Trading212 API error {status_code}: {message}")

    @property
    def reason(self) -> str:
        """Why, in general terms: the kind of error, or else its status code."""
        return self._kind.replace("-", " ") if self._kind else f"HTTP {self.status_code}"

    @property
    def quantity_decimals(self) -> int | None:
        """The decimals the instrument accepts, if the quantity was refused for having more."""
        if self._kind != _PRECISION_MISMATCH:
            return None
        found = re.fullmatch(r"invalid quantity precision (\d{1,2})", self._explanation)
        return int(found[1]) if found else None


class _RateLimitedError(Exception):
    """Internal signal used by tenacity to trigger retry on HTTP 429."""


def placement_may_have_reached(error: Exception) -> bool:
    """Whether an order may exist at Trading212 although placing it raised ``error``."""
    if isinstance(error, httpx.ConnectError | httpx.ConnectTimeout):
        return False  # never connected, so nothing was sent
    if isinstance(error, httpx.TimeoutException | httpx.NetworkError | httpx.RemoteProtocolError):
        return True  # the request may have been sent before the answer was lost
    if isinstance(
        error,
        json.JSONDecodeError | UnicodeDecodeError | ValidationError | httpx.DecodingError,
    ):
        return True  # it was accepted, but the answer can't be read
    if isinstance(error, Trading212Error):
        return error.status_code == 408 or error.status_code >= 500
    return False


_RETRYABLE = (httpx.TimeoutException, httpx.NetworkError, _RateLimitedError)
_BACKOFF = wait_exponential(multiplier=2, min=2, max=60) + wait_random(0, 2)

# How far before the placement attempt an order may be stamped and still be ours (clock skew)
_CLOCK_SKEW = timedelta(minutes=2)
# Shares are sent to four decimals; anything closer than this is the same quantity
_QUANTITY_TOLERANCE = Decimal("0.00005")


class Trading212Client:
    """Async Trading212 API client. Use as an async context manager."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = LIVE_BASE_URL,
        timeout: float = 30.0,
    ) -> None:
        encoded = base64.b64encode(f"{api_key}:{api_secret}".encode()).decode()
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={
                "Authorization": f"Basic {encoded}",
                "Content-Type": "application/json",
            },
            timeout=timeout,
        )

    async def __aenter__(self) -> Trading212Client:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self._client.aclose()

    async def close(self) -> None:
        await self._client.aclose()

    @retry(
        retry=retry_if_exception_type(_RETRYABLE),
        wait=_BACKOFF,
        stop=stop_after_attempt(4),
        reraise=False,
    )
    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        return await self._send(method, path, **kwargs)

    @retry(
        retry=retry_if_exception_type(_RateLimitedError),
        wait=_BACKOFF,
        stop=stop_after_attempt(4),
        reraise=True,
    )
    async def _place(self, path: str, payload: dict[str, Any]) -> Any:
        """POST an order. Placing is not idempotent, so only a 429 is retried.

        A 429 means Trading212 refused the request, so nothing was placed. After a timeout or a
        dropped connection the order may exist, and sending it again could buy twice: those
        errors reach the caller, which can look for the order with ``find_order``.
        """
        return await self._send("POST", path, json=payload)

    async def _send(
        self, method: str, path: str, *, expect_body: bool = True, **kwargs: Any
    ) -> Any:
        """Send one request and return its JSON, or None if no body is expected."""
        response = await self._client.request(method, path, **kwargs)
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            suffix = f"; retry after {retry_after}s" if retry_after else ""
            logger.warning("Rate limited by T212 (429)%s", suffix)
            raise _RateLimitedError("rate limited")
        if not response.is_success:
            try:
                detail = response.json()
            except Exception:
                detail = response.text
            raise Trading212Error(response.status_code, str(detail), detail)
        if not expect_body or response.status_code == 204:
            return None
        return response.json()

    # -------------------------------------------------------------------------
    # Account
    # -------------------------------------------------------------------------

    async def get_account_summary(self) -> AccountSummary:
        """Fetch cash and investment totals for the account."""
        data = await self._request("GET", "/api/v0/equity/account/summary")
        return AccountSummary.model_validate(data)

    # -------------------------------------------------------------------------
    # Positions
    # -------------------------------------------------------------------------

    async def get_positions(self) -> list[Position]:
        """Fetch all open positions."""
        data = await self._request("GET", "/api/v0/equity/positions")
        return [Position.model_validate(p) for p in data]

    async def get_position(self, ticker: str) -> Position | None:
        """Fetch a specific position, returns None if not held."""
        data = await self._request("GET", "/api/v0/equity/positions", params={"ticker": ticker})
        for p in data:
            position = Position.model_validate(p)
            if position.ticker == ticker:
                return position
        return None

    # -------------------------------------------------------------------------
    # Orders
    # -------------------------------------------------------------------------

    async def place_market_order(self, ticker: str, quantity: float) -> Order:
        """Place a market buy order for a given number of shares."""
        payload = {
            "ticker": ticker,
            "quantity": quantity,
        }
        logger.info("Placing MARKET order: %s x%.4f", ticker, quantity)
        data = await self._place("/api/v0/equity/orders/market", payload)
        return Order.model_validate(data)

    async def place_limit_order(
        self,
        ticker: str,
        quantity: float,
        limit_price: float,
        time_validity: TimeValidity = TimeValidity.DAY,
    ) -> Order:
        """Place a limit buy order."""
        payload = {
            "ticker": ticker,
            "quantity": quantity,
            "limitPrice": limit_price,
            "timeValidity": time_validity,
        }
        logger.info(
            "Placing LIMIT order: %s x%.4f @ %.4f", ticker, quantity, limit_price
        )
        data = await self._place("/api/v0/equity/orders/limit", payload)
        return Order.model_validate(data)

    async def place_value_order(
        self,
        ticker: str,
        value_gbp: float,
        order_type: OrderType = OrderType.MARKET,
        limit_price: float | None = None,
    ) -> Order:
        """
        Place an order for a specific GBP value rather than share count.
        Calculates quantity from current price internally.
        """
        position = await self.get_position(ticker)
        if position is None:
            # No existing position — fetch current price from a separate call
            # For now, raise — caller should pre-fetch price
            raise ValueError(
                f"No position found for {ticker}; cannot derive share price for value order"
            )

        current_price = float(position.current_price)
        quantity = value_gbp / current_price
        quantity = round(quantity, 6)

        if order_type == OrderType.LIMIT:
            if limit_price is None:
                raise ValueError("limit_price required for LIMIT orders")
            return await self.place_limit_order(ticker, quantity, limit_price)
        return await self.place_market_order(ticker, quantity)

    async def cancel_order(self, order_id: int) -> None:
        """Cancel an open order. Any successful status counts: the body may be empty."""
        await self._request("DELETE", f"/api/v0/equity/orders/{order_id}", expect_body=False)
        logger.info("Cancelled order %d", order_id)

    async def get_order(self, order_id: int) -> Order:
        data = await self._request("GET", f"/api/v0/equity/orders/{order_id}")
        return Order.model_validate(data)

    async def get_all_orders(self) -> list[Order]:
        data = await self._request("GET", "/api/v0/equity/orders")
        return [Order.model_validate(o) for o in data]

    async def find_order(
        self,
        ticker: str,
        quantity: float,
        limit_price: float | None,
        since: datetime,
    ) -> int | None:
        """Find a buy order we sent but got no answer for; its Trading212 id, or None.

        Looks at open orders, then at the ticker's latest history (an order that filled at once
        is no longer open). An order matches when it is an API buy of the same ticker, quantity
        and limit price, created no earlier than ``since`` less a little clock skew.
        """
        earliest = since - _CLOCK_SKEW
        wanted_quantity = Decimal(str(quantity))
        wanted_limit = None if limit_price is None else Decimal(str(limit_price))

        def matches(
            order_ticker: str,
            side: str | None,
            origin: str | None,
            order_quantity: Decimal | None,
            order_limit: Decimal | None,
            created: datetime | None,
        ) -> bool:
            return (
                order_ticker == ticker
                and side in (None, "BUY")
                and origin in (None, "API")
                and order_quantity is not None
                and abs(order_quantity - wanted_quantity) < _QUANTITY_TOLERANCE
                and order_limit == wanted_limit
                and created is not None
                and created >= earliest
            )

        for order in await self.get_all_orders():
            if order.id is not None and matches(
                order.ticker, order.side, order.initiated_from, order.quantity,
                order.limit_price, order.creation_time,
            ):
                return order.id
        for past in await self.get_order_history(ticker=ticker, limit=20):
            if matches(
                past.ticker, past.side, past.initiated_from, past.quantity, past.limit_price,
                past.creation_time,
            ):
                return past.id
        return None

    # -------------------------------------------------------------------------
    # Historical data
    # -------------------------------------------------------------------------

    async def get_order_history(
        self,
        cursor: int = 0,
        ticker: str | None = None,
        limit: int = 50,
    ) -> list[HistoricalOrder]:
        params: dict[str, Any] = {"cursor": cursor, "limit": limit}
        if ticker:
            params["ticker"] = ticker
        data = await self._request("GET", "/api/v0/equity/history/orders", params=params)
        items = data.get("items", [])
        return [
            HistoricalOrder.model_validate(
                {**o.get("order", o), "filledAt": (o.get("fill") or {}).get("filledAt")}
            )
            for o in items
        ]
