"""Tests for Trading212Client against mocked Trading212 API responses."""
from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from t2d2_client import Trading212Client
from t2d2_client.client import Trading212Error, placement_may_have_reached
from t2d2_client.models import TimeValidity
from tenacity import wait_none

ACCOUNT_SUMMARY = {
    "id": 12345678,
    "currency": "GBP",
    "cash": {"availableToTrade": 1523.45, "inPies": 0, "reservedForOrders": 100.0},
    "investments": {
        "currentValue": 4876.21,
        "totalCost": 4500.0,
        "realizedProfitLoss": 120.5,
        "unrealizedProfitLoss": 376.21,
    },
    "totalValue": 6499.66,
}

AAPL_POSITION = {
    "instrument": {
        "ticker": "AAPL_US_EQ",
        "name": "Apple",
        "isin": "US0378331005",
        "currency": "USD",
    },
    "quantity": 2.5,
    "quantityAvailableForTrading": 2.5,
    "quantityInPies": 0,
    "averagePricePaid": 180.0,
    "currentPrice": 200.0,
    "createdAt": "2026-09-01T14:30:00Z",
    "walletImpact": {
        "currency": "GBP",
        "currentValue": 395.0,
        "totalCost": 355.0,
        "unrealizedProfitLoss": 40.0,
        "fxImpact": -2.1,
    },
}


def make_client(handler: Callable[[httpx.Request], httpx.Response]) -> Trading212Client:
    client = Trading212Client(api_key="key", api_secret="secret")
    client._client = httpx.AsyncClient(
        base_url="https://live.trading212.com", transport=httpx.MockTransport(handler)
    )
    return client


async def test_get_account_summary() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v0/equity/account/summary"
        return httpx.Response(200, json=ACCOUNT_SUMMARY)

    async with make_client(handler) as client:
        summary = await client.get_account_summary()

    assert summary.currency == "GBP"
    assert summary.cash.available_to_trade == Decimal("1523.45")
    assert summary.investments.current_value == Decimal("4876.21")
    assert summary.total_value == Decimal("6499.66")


async def test_get_positions() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v0/equity/positions"
        assert "ticker" not in request.url.params
        return httpx.Response(200, json=[AAPL_POSITION])

    async with make_client(handler) as client:
        positions = await client.get_positions()

    assert len(positions) == 1
    position = positions[0]
    assert position.ticker == "AAPL_US_EQ"
    assert position.average_price == Decimal("180.0")
    # Market value comes from walletImpact, i.e. in account currency (GBP), not USD
    assert position.market_value == Decimal("395.0")
    assert position.pnl_pct == pytest.approx(Decimal("11.1111"), abs=Decimal("0.001"))


async def test_get_position_filters_by_ticker() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v0/equity/positions"
        assert request.url.params["ticker"] == "AAPL_US_EQ"
        return httpx.Response(200, json=[AAPL_POSITION])

    async with make_client(handler) as client:
        position = await client.get_position("AAPL_US_EQ")

    assert position is not None
    assert position.ticker == "AAPL_US_EQ"


async def test_get_position_not_held_returns_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    async with make_client(handler) as client:
        assert await client.get_position("MSFT_US_EQ") is None


async def test_missing_scope_raises_trading212_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"code": "Scope( account ) missing for API key"})

    async with make_client(handler) as client:
        with pytest.raises(Trading212Error) as exc_info:
            await client.get_account_summary()

    assert exc_info.value.status_code == 403


async def test_server_error_raises_trading212_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    async with make_client(handler) as client:
        with pytest.raises(Trading212Error) as exc_info:
            await client.get_positions()

    assert exc_info.value.status_code == 503


async def test_place_limit_order_sends_good_till_cancel() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["timeValidity"] == "GOOD_TILL_CANCEL"
        return httpx.Response(
            200,
            json={
                "id": 1,
                "ticker": "AAPL_US_EQ",
                "type": "LIMIT",
                "side": "BUY",
                "status": "NEW",
                "initiatedFrom": "API",
                "quantity": 1.5,
                "limitPrice": 180.0,
                "timeInForce": "GOOD_TILL_CANCEL",
                "createdAt": "2026-10-01T09:00:00Z",
            },
        )

    async with make_client(handler) as client:
        order = await client.place_limit_order(
            ticker="AAPL_US_EQ", quantity=1.5, limit_price=180.0, time_validity=TimeValidity.GTC
        )

    assert order.side == "BUY"
    assert order.initiated_from == "API"


async def test_get_order_history_reads_fill_time() -> None:
    order = {
        "id": 1,
        "ticker": "AAPL_US_EQ",
        "type": "LIMIT",
        "status": "FILLED",
        "createdAt": "2026-10-01T09:00:00Z",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "items": [
                    {"order": order, "fill": {"filledAt": "2026-10-20T14:00:00Z"}},
                    {"order": {**order, "id": 2, "status": "CANCELLED"}, "fill": None},
                ],
                "nextPagePath": None,
            },
        )

    async with make_client(handler) as client:
        filled, cancelled = await client.get_order_history()

    assert filled.filled_at == datetime(2026, 10, 20, 14, tzinfo=UTC)
    assert cancelled.filled_at is None


async def test_cancel_order_not_found_raises_trading212_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/v0/equity/orders/1"
        return httpx.Response(404, json={"message": "Order not found"})

    async with make_client(handler) as client:
        with pytest.raises(Trading212Error) as exc_info:
            await client.cancel_order(1)

    assert exc_info.value.status_code == 404


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(200), id="empty"),
        pytest.param(httpx.Response(204), id="no-content"),
        pytest.param(httpx.Response(200, json={}), id="json"),
        pytest.param(httpx.Response(200, text="OK"), id="not-json"),
    ],
)
async def test_cancel_order_accepts_any_successful_response(response: httpx.Response) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return response

    async with make_client(handler) as client:
        await client.cancel_order(1)

    assert [(c.method, c.url.path) for c in calls] == [("DELETE", "/api/v0/equity/orders/1")]


@pytest.mark.parametrize("body", ["", "OK"])
async def test_request_for_data_still_fails_without_json(body: str) -> None:
    async with make_client(lambda request: httpx.Response(200, text=body)) as client:
        with pytest.raises(json.JSONDecodeError):
            await client.get_positions()


def _order(**fields: object) -> dict[str, object]:
    return {
        "id": 7,
        "ticker": "AAPL_US_EQ",
        "type": "LIMIT",
        "side": "BUY",
        "initiatedFrom": "API",
        "status": "NEW",
        "quantity": 0.5,
        "limitPrice": 190.5,
        "createdAt": "2026-12-21T15:00:05Z",
        **fields,
    }


SENT_AT = datetime(2026, 12, 21, 15, 0, 0, tzinfo=UTC)


async def test_order_placement_is_not_retried_after_a_timeout() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise httpx.ReadTimeout("slow", request=request)

    async with make_client(handler) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.place_limit_order("AAPL_US_EQ", 0.5, 190.5)

    assert len(calls) == 1  # a second POST could buy twice


async def test_order_placement_is_retried_after_429(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Trading212Client._place.retry, "wait", wait_none())  # type: ignore[attr-defined]
    responses = [httpx.Response(429), httpx.Response(200, json=_order())]

    def handler(request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    async with make_client(handler) as client:
        order = await client.place_limit_order("AAPL_US_EQ", 0.5, 190.5)

    assert order.id == 7 and responses == []


def _lookup(open_orders: list[dict[str, object]], history: list[dict[str, object]]):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v0/equity/orders":
            return httpx.Response(200, json=open_orders)
        assert request.url.path == "/api/v0/equity/history/orders"
        assert request.url.params["ticker"] == "AAPL_US_EQ"
        items = [{"order": o, "fill": None} for o in history]
        return httpx.Response(200, json={"items": items, "nextPagePath": None})

    return handler


async def test_find_order_among_open_orders() -> None:
    async with make_client(_lookup([_order(ticker="MSFT_US_EQ", id=1), _order()], [])) as client:
        assert await client.find_order("AAPL_US_EQ", 0.5, 190.5, SENT_AT) == 7


async def test_find_order_in_history_when_already_filled() -> None:
    async with make_client(_lookup([], [_order(id=9, status="FILLED")])) as client:
        assert await client.find_order("AAPL_US_EQ", 0.5, 190.5, SENT_AT) == 9


@pytest.mark.parametrize(
    "other",
    [
        {"quantity": 0.6},
        {"limitPrice": 191.0},
        {"side": "SELL"},
        {"initiatedFrom": "WEB"},
        {"createdAt": "2026-12-21T14:50:00Z"},  # before the attempt
    ],
)
async def test_find_order_ignores_orders_that_are_not_ours(other: dict[str, object]) -> None:
    async with make_client(_lookup([_order(**other)], [_order(**other)])) as client:
        assert await client.find_order("AAPL_US_EQ", 0.5, 190.5, SENT_AT) is None


async def test_find_market_order_has_no_limit_price() -> None:
    market = _order(type="MARKET", limitPrice=None)
    async with make_client(_lookup([market], [])) as client:
        assert await client.find_order("AAPL_US_EQ", 0.5, None, SENT_AT) == 7
        assert await client.find_order("AAPL_US_EQ", 0.5, 190.5, SENT_AT) is None


@pytest.mark.parametrize("body", ["", "OK", "{}"])
async def test_unreadable_answer_to_a_placement_may_have_placed_it(body: str) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, text=body)

    async with make_client(handler) as client:
        with pytest.raises(ValueError) as exc_info:
            await client.place_limit_order("AAPL_US_EQ", 0.5, 190.5)

    assert placement_may_have_reached(exc_info.value)
    assert len(calls) == 1


async def test_order_that_could_not_be_written_was_not_sent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing should be sent")

    async with make_client(handler) as client:
        with pytest.raises(ValueError) as exc_info:
            await client.place_limit_order("AAPL_US_EQ", float("nan"), 190.5)

    assert not placement_may_have_reached(exc_info.value)


@pytest.mark.parametrize(
    ("body", "reason", "decimals"),
    [
        (
            {"type": "/api-errors/quantity-precision-mismatch",
             "detail": "invalid quantity precision 1"},
            "quantity precision mismatch",
            1,
        ),
        (
            {"type": "/api-errors/quantity-precision-mismatch", "detail": "something new"},
            "quantity precision mismatch",
            None,
        ),
        (
            {"type": "/api-errors/insufficient-funds", "detail": "invalid quantity precision 1"},
            "insufficient funds",
            None,
        ),
        ({"type": "Account 123: £5"}, "HTTP 400", None),
        (["unexpected"], "HTTP 400", None),
    ],
)
async def test_refusal_gives_a_general_reason_and_the_allowed_decimals(
    body: object, reason: str, decimals: int | None
) -> None:
    async with make_client(lambda request: httpx.Response(400, json=body)) as client:
        with pytest.raises(Trading212Error) as exc_info:
            await client.place_limit_order("AAPL_US_EQ", 0.1234, 190.5)

    assert exc_info.value.reason == reason
    assert exc_info.value.quantity_decimals == decimals
