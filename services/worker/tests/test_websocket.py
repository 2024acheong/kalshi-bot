import asyncio
import json
from decimal import Decimal

import pytest
import websockets

from worker.kalshi.websocket import KalshiWebSocketClient
from worker.normalizer import normalize_ws_ticker_message


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class RecordingWebSocket:
    def __init__(self) -> None:
        self.sent_messages = []

    async def send(self, message: str) -> None:
        self.sent_messages.append(message)


def test_normalize_ws_ticker() -> None:
    market = normalize_ws_ticker_message(
        {
            "type": "ticker",
            "market_ticker": "KXBTC-26APR-B90000",
            "seq": 42,
            "msg": {
                "yes_bid": 45,
                "yes_ask": 47,
                "yes_bid_size": 100,
                "yes_ask_size": 80,
                "last_price": 46,
                "volume": 5000,
            },
        }
    )

    assert market is not None
    assert market.ticker == "KXBTC-26APR-B90000"
    assert market.source == "websocket"
    assert market.raw_sequence == 42


def test_normalize_ws_missing_msg() -> None:
    assert (
        normalize_ws_ticker_message(
            {
                "type": "ticker",
                "market_ticker": "KXBTC-26APR-B90000",
                "seq": 42,
            }
        )
        is None
    )


def test_normalize_ws_price_conversion() -> None:
    market = normalize_ws_ticker_message(
        {
            "type": "ticker",
            "market_ticker": "KXBTC-26APR-B90000",
            "seq": 42,
            "msg": {
                "yes_bid": 45,
            },
        }
    )

    assert market is not None
    assert market.yes_bid == Decimal("0.45")


def test_normalize_orderbook_snapshot_raw_sequence() -> None:
    market = normalize_ws_ticker_message(
        {
            "type": "orderbook_snapshot",
            "market_ticker": "KXBTC-26APR-B90000",
            "seq": 42,
            "msg": {
                "yes": [[45, 100]],
                "no": [[54, 80]],
            },
        }
    )

    assert market is not None
    assert market.raw_sequence == 42


@pytest.mark.anyio
async def test_websocket_subscribe_skips_empty_ticker_list() -> None:
    websocket = RecordingWebSocket()
    client = KalshiWebSocketClient(
        tickers=[],
        on_market_update=lambda message: None,
        on_disconnect=lambda: None,
        on_reconnect=lambda: None,
    )

    await client._subscribe(websocket)

    assert websocket.sent_messages == []


@pytest.mark.anyio
async def test_update_tickers_resubscribes_without_reporting_an_outage() -> None:
    subscriptions: asyncio.Queue[list[str]] = asyncio.Queue()
    received: asyncio.Queue[str] = asyncio.Queue()
    lifecycle: list[str] = []

    async def serve(connection) -> None:
        async for raw in connection:
            tickers = json.loads(raw)["params"]["market_tickers"]
            await subscriptions.put(tickers)
            # Every connection starts counting from its own first sequence number.
            for seq, ticker in enumerate(tickers, start=5 * len(tickers)):
                await connection.send(
                    json.dumps(
                        {"type": "ticker", "sid": 1, "seq": seq, "msg": {"market_ticker": ticker}}
                    )
                )

    async with websockets.serve(serve, "127.0.0.1", 0) as server:
        client = KalshiWebSocketClient(
            tickers=["OLD"],
            on_market_update=lambda message: received.put(message["market_ticker"]),
            on_disconnect=lambda: lifecycle.append("disconnect"),
            on_reconnect=lambda: lifecycle.append("reconnect"),
            url=f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}",
        )
        running = asyncio.create_task(client.run())
        try:
            async with asyncio.timeout(5):
                assert await subscriptions.get() == ["OLD"]
                assert await received.get() == "OLD"

                await client.update_tickers(["NEW", "OTHER"])

                assert await subscriptions.get() == ["NEW", "OTHER"]
                assert [await received.get(), await received.get()] == ["NEW", "OTHER"]
                assert lifecycle == []

                # A drop that nobody asked for is still reported.
                for connection in list(server.connections):
                    await connection.close()
                assert await subscriptions.get() == ["NEW", "OTHER"]
                assert await received.get() == "NEW"
                assert lifecycle == ["disconnect", "reconnect"]
        finally:
            running.cancel()
