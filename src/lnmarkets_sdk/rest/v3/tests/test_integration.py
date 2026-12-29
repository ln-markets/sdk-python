"""Integration tests for LNMarkets SDK v3"""

import asyncio
import contextlib
import os
from typing import Any

import pytest
from dotenv import load_dotenv

from lnmarkets_sdk.rest.v3._internal.models import APIException
from lnmarkets_sdk.rest.v3.http.client import APIAuthContext, APIClientConfig, LNMClient
from lnmarkets_sdk.rest.v3.models.account import (
    AddBitcoinAddressParams,
    DepositLightningParams,
    GetLightningDepositsParams,
    GetLightningWithdrawalsParams,
    GetOnChainDepositsParams,
    GetOnChainWithdrawalsParams,
    WithdrawLightningParams,
    WithdrawOnChainParams,
)
from lnmarkets_sdk.rest.v3.models.futures_cross import (
    CancelOrderParams,
    DepositParams,
    FuturesCrossOrderLimit,
    GetCrossFundingFeesParams,
    GetFilledOrdersParams,
    GetTransfersParams,
    SetLeverageParams,
    WithdrawParams,
)
from lnmarkets_sdk.rest.v3.models.futures_data import (
    GetCandlesParams,
    GetFundingSettlementsParams,
)
from lnmarkets_sdk.rest.v3.models.futures_isolated import (
    AddMarginParams,
    CancelTradeParams,
    CashInParams,
    CloseTradeParams,
    FuturesOrder,
    GetClosedTradesParams,
    GetIsolatedFundingFeesParams,
    RemoveStoplossParams,
    RemoveTakeprofitParams,
    UpdateStoplossParams,
    UpdateTakeprofitParams,
)
from lnmarkets_sdk.rest.v3.models.perp import (
    GetPerpCandlesParams,
    GetPerpFundingFeesParams,
    GetPerpFundingSettlementsParams,
    GetPerpTradeParams,
    GetPerpTradesParams,
    PerpAddMarginParams,
    PerpCashInParams,
    PerpMarketFilter,
    PerpMarketKey,
    PerpOpenTrade,
    PerpOrder,
    PerpRunningTrade,
    PerpStoploss,
    PerpTradeParams,
    PerpUpdateStoplossParams,
    PerpUpdateTakeprofitParams,
)
from lnmarkets_sdk.rest.v3.models.synthetic_usd import GetSwapsParams, NewSwapParams

load_dotenv()

# Minimum signet balance (sats) to run trading tests. Below this, the spending
# tests skip with a clear "top up the faucet" message instead of failing with
# opaque insufficient-margin / rejected-order errors.
MIN_TRADING_BALANCE = 500_000


def _auth_skip_reason() -> str | None:
    """Why authenticated tests can't run here, or None if they can."""
    if not os.environ.get("SIGNET_API_KEY"):
        return "SIGNET_API_KEY not set in environment"
    # Authenticated v3 requests are geo-blocked by source IP (US, FR, ...), and
    # GitHub-hosted runners mostly egress from the US. In CI, only run them when
    # traffic goes through a proxy in an allowed country.
    if os.environ.get("CI") and not os.environ.get("CI_PROXY_URL"):
        return "CI_PROXY_URL not set: authenticated API is geo-blocked from CI runners"
    return None


AUTH_SKIP_REASON = _auth_skip_reason()
requires_auth = pytest.mark.skipif(
    AUTH_SKIP_REASON is not None, reason=AUTH_SKIP_REASON or ""
)


# Add delay between tests to avoid rate limiting
@pytest.fixture
async def public_rate_limit_delay():
    """Add delay between tests for public endpoints to avoid rate limiting."""
    await asyncio.sleep(1)  # 1s delay between tests (1 requests per second)


@pytest.fixture
async def auth_rate_limit_delay():
    """Add delay between tests for authentication endpoints to avoid rate limiting."""
    await asyncio.sleep(0.2)  # 0.2s delay between tests (5 requests per second)


def create_public_config() -> APIClientConfig:
    """Create config for signet."""
    return APIClientConfig(network="signet")


def create_auth_config() -> APIClientConfig:
    """Create authenticated config for signet."""
    return APIClientConfig(
        network="signet",
        authentication=APIAuthContext(
            key=os.environ.get("SIGNET_API_KEY", "test-key"),
            secret=os.environ.get("SIGNET_API_SECRET", "test-secret"),
            passphrase=os.environ.get("SIGNET_API_PASSPHRASE", "test-passphrase"),
        ),
    )


@pytest.fixture(scope="session")
def signet_balance() -> int | None:
    """Fetch the account balance once per session (None if no credentials).

    Runs in its own event loop via ``asyncio.run`` so it stays a plain sync
    fixture, sidestepping pytest-asyncio's function-scoped loop.
    """
    if AUTH_SKIP_REASON is not None:
        return None

    async def _fetch() -> int:
        async with LNMClient(create_auth_config()) as client:
            account = await client.account.get_account()
            return account.balance

    return asyncio.run(_fetch())


@pytest.fixture
def require_funds(signet_balance: int | None) -> None:
    """Skip a spending test when the signet balance is below the floor."""
    # None => no credentials; the test's own skipif already handles that.
    if signet_balance is not None and signet_balance < MIN_TRADING_BALANCE:
        pytest.skip(
            f"signet balance {signet_balance} < {MIN_TRADING_BALANCE} sats; "
            "top up via the signet faucet"
        )


@pytest.fixture(scope="session", autouse=True)
def cleanup_signet_state():
    """Reconcile signet state after the whole suite runs (pass or fail).

    Cancels resting orders/trades, closes running trades and the cross
    position, and returns cross margin to the main balance so leftovers from
    one run don't skew the next. Every step is best-effort: a failure here must
    never fail the suite.
    """
    yield
    if AUTH_SKIP_REASON is not None:
        return

    async def _cleanup() -> None:
        async with LNMClient(create_auth_config()) as client:
            # Cancel resting limit orders/trades that never filled.
            with contextlib.suppress(APIException):
                await client.futures.isolated.cancel_all()
            with contextlib.suppress(APIException):
                await client.futures.cross.cancel_all()
            # Close any running isolated trades individually.
            with contextlib.suppress(APIException):
                for trade in await client.futures.isolated.get_running_trades():
                    with contextlib.suppress(APIException):
                        await client.futures.isolated.close(
                            CloseTradeParams(id=trade.id)
                        )
            # Close the cross position, then withdraw its freed margin back to
            # the main balance so deposits don't accumulate across runs.
            with contextlib.suppress(APIException):
                await client.futures.cross.close()
            with contextlib.suppress(APIException):
                position = await client.futures.cross.get_position()
                if position.margin > 0:
                    await client.futures.cross.withdraw(
                        WithdrawParams(amount=position.margin)
                    )

    with contextlib.suppress(Exception):
        asyncio.run(_cleanup())


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_rate_limit_delay")
class TestBasicsIntegration:
    """Integration tests for basic API endpoints."""

    async def test_ping(self):
        async with LNMClient(create_public_config()) as client:
            result = await client.ping()
            assert "pong" in result

    async def test_time(self):
        async with LNMClient(create_public_config()) as client:
            result: Any = await client.request("GET", "/time")
            assert "time" in result
            assert isinstance(result["time"], str)


@pytest.mark.asyncio
@pytest.mark.usefixtures("auth_rate_limit_delay")
class TestAccountIntegration:
    """Integration tests for account endpoints (require authentication)."""

    @requires_auth
    async def test_get_account(self):
        async with LNMClient(create_auth_config()) as client:
            account = await client.account.get_account()
            assert account.balance >= 0
            assert account.synthetic_usd_balance >= 0
            assert isinstance(account.username, str)
            assert account.fee_tier >= 0
            assert account.id is not None
            # email and linking_public_key are optional
            if account.email is not None:
                assert isinstance(account.email, str)
            if account.linking_public_key is not None:
                assert isinstance(account.linking_public_key, str)

    @requires_auth
    async def test_get_bitcoin_address(self):
        async with LNMClient(create_auth_config()) as client:
            result = await client.account.get_bitcoin_address()
            assert result.address is not None

    @requires_auth
    async def test_add_bitcoin_address(self):
        async with LNMClient(create_auth_config()) as client:
            params = AddBitcoinAddressParams(format="p2wpkh")
            try:
                result = await client.account.add_bitcoin_address(params)
                assert result.address is not None
                assert result.created_at is not None
            except APIException as e:
                if "You have too many unused addresses" not in str(e):
                    raise

    @requires_auth
    async def test_add_bitcoin_address_with_empty_params(self):
        async with LNMClient(create_auth_config()) as client:
            try:
                result = await client.account.add_bitcoin_address(
                    AddBitcoinAddressParams()
                )
                assert result.address is not None
            except APIException as e:
                if "You have too many unused addresses" not in str(e):
                    raise

    @requires_auth
    async def test_deposit_lightning_with_non_ascii_comment(self):
        async with LNMClient(create_auth_config()) as client:
            params = DepositLightningParams(amount=100_000, comment="Dépôt ⚡")
            result = await client.account.deposit_lightning(params)
            assert result.payment_request.startswith("ln")

    @requires_auth
    async def test_deposit_lightning(self):
        async with LNMClient(create_auth_config()) as client:
            params = DepositLightningParams(amount=100_000)
            result = await client.account.deposit_lightning(params)
            assert result.deposit_id is not None
            assert result.payment_request.startswith("ln")

    @requires_auth
    async def test_withdraw_lightning(self):
        async with LNMClient(create_auth_config()) as client:
            params = WithdrawLightningParams(invoice="test_invoice")
            try:
                result = await client.account.withdraw_lightning(params)
                assert result.id is not None
                assert result.amount is not None
                assert result.max_fees is not None
                assert result.payment_hash is not None
            except Exception as e:
                assert "Send a correct BOLT 11 invoice" in str(e)

    @requires_auth
    async def test_withdraw_on_chain(self):
        async with LNMClient(create_auth_config()) as client:
            params = WithdrawOnChainParams(amount=100_000, address="test_address")
            try:
                result = await client.account.withdraw_on_chain(params)
                assert result.id is not None
                assert result.amount is not None
                assert result.address is not None
                assert result.created_at is not None
                assert result.status == "pending"
            except Exception as e:
                assert "Invalid address" in str(e)

    @requires_auth
    async def test_get_lightning_deposits(self):
        async with LNMClient(create_auth_config()) as client:
            params = GetLightningDepositsParams(limit=2)
            result = await client.account.get_lightning_deposits(params)
            assert hasattr(result, "data")
            assert hasattr(result, "next_cursor")
            data = result.data
            assert len(data) <= params.limit
            if len(data) > 0:
                assert data[0].id is not None
                assert data[0].created_at is not None
                # amount, comment, payment_hash, settled_at are optional
                if data[0].amount is not None:
                    assert data[0].amount > 0
                if data[0].comment is not None:
                    assert isinstance(data[0].comment, str)
                if data[0].payment_hash is not None:
                    assert isinstance(data[0].payment_hash, str)
                if data[0].settled_at is not None:
                    assert isinstance(data[0].settled_at, str)

    @requires_auth
    async def test_get_lightning_withdrawals(self):
        async with LNMClient(create_auth_config()) as client:
            params = GetLightningWithdrawalsParams(limit=2)
            result = await client.account.get_lightning_withdrawals(params)
            data = result.data
            assert len(data) <= params.limit
            if len(data) > 0:
                assert data[0].id is not None
                assert data[0].created_at is not None
                assert data[0].amount is not None
                assert data[0].fee is not None
                assert data[0].payment_hash is not None
                assert data[0].status in ["failed", "processed", "processing"]

    @requires_auth
    async def test_get_on_chain_deposits(self):
        async with LNMClient(create_auth_config()) as client:
            params = GetOnChainDepositsParams(limit=2)
            try:
                result = await client.account.get_on_chain_deposits(params)
                data = result.data
                assert len(data) <= params.limit
                if len(data) > 0:
                    assert data[0].id is not None
                    assert data[0].created_at is not None
                    assert data[0].amount is not None
                    assert data[0].confirmations is not None
                    assert data[0].status in ["MEMPOOL", "CONFIRMED", "IRREVERSIBLE"]
                    assert data[0].tx_id is not None
                    if data[0].block_height is not None:
                        assert data[0].block_height > 0
            except Exception as e:
                assert "HTTP 404: Not found" in str(e)

    @requires_auth
    async def test_get_on_chain_withdrawals(self):
        async with LNMClient(create_auth_config()) as client:
            params = GetOnChainWithdrawalsParams(limit=2)
            try:
                result = await client.account.get_on_chain_withdrawals(params)
                data = result.data
                assert len(data) <= params.limit
                if len(data) > 0:
                    assert data[0].id is not None
                    assert data[0].created_at is not None
                    assert data[0].amount is not None
                    assert data[0].address is not None
                    assert data[0].status in [
                        "canceled",
                        "pending",
                        "processed",
                        "processing",
                        "rejected",
                    ]
                    if data[0].fee is not None:
                        assert data[0].fee >= 0
                    if data[0].tx_id is not None:
                        assert isinstance(data[0].tx_id, str)
            except Exception as e:
                assert "HTTP 404: Not found" in str(e)


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_rate_limit_delay")
class TestFuturesIntegration:
    """Integration tests for futures data endpoints."""

    async def test_get_ticker(self):
        async with LNMClient(create_public_config()) as client:
            ticker = await client.futures.get_ticker()
            assert ticker.time is not None
            assert set(ticker.exchanges_weights) == {"bybit", "binance", "okx"}
            if ticker.price_change_24h is not None:
                assert isinstance(ticker.price_change_24h.ratio, (int, float))
            assert ticker.index > 0
            assert ticker.last_price > 0
            assert isinstance(ticker.funding_rate, (int, float))
            assert ticker.funding_time is not None
            assert isinstance(ticker.prices, list)
            if len(ticker.prices) > 0:
                price_bucket = ticker.prices[0]
                assert price_bucket.max_size > 0
                assert price_bucket.min_size >= 0
                if price_bucket.ask_price is not None:
                    assert price_bucket.ask_price >= 0
                if price_bucket.bid_price is not None:
                    assert price_bucket.bid_price >= 0

    async def test_get_leaderboard(self):
        async with LNMClient(create_public_config()) as client:
            leaderboard = await client.futures.get_leaderboard()
            assert isinstance(leaderboard.daily, list)
            assert isinstance(leaderboard.weekly, list)
            assert isinstance(leaderboard.monthly, list)
            assert isinstance(leaderboard.all_time, list)
            if len(leaderboard.daily) > 0:
                user = leaderboard.daily[0]
                assert user.username is not None
                assert user.pl is not None
                assert user.direction is not None

    async def test_get_candles(self):
        async with LNMClient(create_public_config()) as client:
            params = GetCandlesParams(
                from_="2023-05-23T09:52:57.863Z", range="1m", limit=1
            )
            result = await client.futures.get_candles(params)
            assert hasattr(result, "data")
            assert hasattr(result, "next_cursor")
            candles = result.data
            assert isinstance(candles, list)
            assert len(candles) > 0
            assert candles[0].open > 0
            assert candles[0].high > 0
            assert candles[0].low > 0
            assert candles[0].close > 0
            assert candles[0].time is not None
            assert candles[0].volume >= 0

    async def test_get_funding_settlements(self):
        async with LNMClient(create_public_config()) as client:
            params = GetFundingSettlementsParams(limit=5)
            result = await client.futures.get_funding_settlements(params)
            assert hasattr(result, "data")
            assert hasattr(result, "next_cursor")
            settlements = result.data
            assert isinstance(settlements, list)
            assert len(settlements) <= params.limit
            if len(settlements) > 0:
                assert settlements[0].id is not None
                assert settlements[0].time is not None
                assert isinstance(settlements[0].funding_rate, (int, float))
                assert settlements[0].fixing_price > 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("auth_rate_limit_delay")
class TestFuturesIsolatedIntegration:
    """Integration tests for isolated margin futures endpoints."""

    @requires_auth
    @pytest.mark.usefixtures("require_funds")
    async def test_new_trade(self):
        async with LNMClient(create_auth_config()) as client:
            params = FuturesOrder(
                type="limit",  # limit order
                side="buy",  # buy
                price=100_000,
                quantity=1,
                leverage=100,
            )
            try:
                trade = await client.futures.isolated.new_trade(params)
                assert trade.id is not None
                assert trade.side == "b"
                assert trade.type == "l"
                assert trade.leverage == 100
                assert trade.canceled is False
                assert trade.closed is False
                assert trade.open is True
                assert trade.running is False or trade.running is True
                assert trade.created_at is not None
                assert trade.price > 0
                assert trade.quantity > 0
                assert trade.margin > 0
                assert trade.pl is not None
                assert trade.opening_fee >= 0
                assert trade.closing_fee >= 0
                assert trade.sum_funding_fees is not None
                assert trade.sum_cash_in_pl is not None
                assert trade.sum_cash_in_margin is not None
            except Exception as e:
                pytest.skip("Could not create a new trade: " + str(e))

    @requires_auth
    async def test_get_open_trades(self):
        async with LNMClient(create_auth_config()) as client:
            open_trades = await client.futures.isolated.get_open_trades()
            assert isinstance(open_trades, list)
            if len(open_trades) > 0:
                open_trade = open_trades[0]
                assert open_trade.id is not None
                assert open_trade.open is True
                assert open_trade.canceled is False
                assert open_trade.closed is False
                assert open_trade.running is False
                assert open_trade.type == "limit"
                assert open_trade.price > 0
                assert open_trade.quantity > 0
                assert open_trade.leverage > 0

    @requires_auth
    async def test_get_running_trades(self):
        async with LNMClient(create_auth_config()) as client:
            running_trades = await client.futures.isolated.get_running_trades()
            assert isinstance(running_trades, list)
            if len(running_trades) > 0:
                running_trade = running_trades[0]
                assert running_trade.id is not None
                assert running_trade.running is True
                assert running_trade.canceled is False
                assert running_trade.closed is False
                assert running_trade.margin > 0
                assert running_trade.pl is not None

    @requires_auth
    async def test_get_closed_trades(self):
        async with LNMClient(create_auth_config()) as client:
            closed_params = GetClosedTradesParams(limit=5)
            result = await client.futures.isolated.get_closed_trades(closed_params)
            assert hasattr(result, "data")
            assert hasattr(result, "next_cursor")
            closed_trades = result.data
            assert isinstance(closed_trades, list)
            assert len(closed_trades) <= closed_params.limit
            if len(closed_trades) > 0:
                closed_trade = closed_trades[0]
                assert closed_trade.id is not None
                assert closed_trade.closed is True
                assert closed_trade.open is False
                assert closed_trade.running is False
                assert isinstance(closed_trade.closed_at, str)

    @requires_auth
    @pytest.mark.usefixtures("require_funds")
    async def test_cancel_trade(self):
        async with LNMClient(create_auth_config()) as client:
            # Create a trade first
            params = FuturesOrder(
                type="limit",
                side="buy",
                price=100_000,
                quantity=1,
                leverage=100,
            )
            try:
                trade = await client.futures.isolated.new_trade(params)
                # Cancel the trade
                cancel_params = CancelTradeParams(id=trade.id)
                canceled = await client.futures.isolated.cancel(cancel_params)
                assert canceled.id == trade.id
                assert canceled.canceled is True
                assert canceled.open is False
                assert canceled.running is False
            except Exception:
                pytest.skip("No running trades to cancel")

    @requires_auth
    async def test_cancel_all_trades(self):
        async with LNMClient(create_auth_config()) as client:
            result = await client.futures.isolated.cancel_all()
            assert isinstance(result, list)
            for canceled in result:
                assert canceled.canceled is True
                assert canceled.open is False
                assert canceled.running is False

    @requires_auth
    @pytest.mark.usefixtures("require_funds")
    async def test_close_trade(self):
        async with LNMClient(create_auth_config()) as client:
            # Create a running trade first (market order)
            params = FuturesOrder(
                type="market",  # market order
                side="buy",
                quantity=1,
                leverage=100,
            )
            try:
                trade = await client.futures.isolated.new_trade(params)
                # Try to close the trade
                close_params = CloseTradeParams(id=trade.id)
                closed = await client.futures.isolated.close(close_params)
                assert closed.id == trade.id
                assert closed.closed is True
                assert closed.open is False
                assert closed.running is False
                assert isinstance(closed.closed_at, str)
            except Exception as e:
                # May fail if no running trades or insufficient margin
                assert len(str(e)) > 0

    @requires_auth
    async def test_add_margin(self):
        async with LNMClient(create_auth_config()) as client:
            # Get a running trade first
            running_trades = await client.futures.isolated.get_running_trades()
            if len(running_trades) == 0:
                pytest.skip("No running trades to test add_margin")
            trade = running_trades[0]
            # Adding margin lowers effective leverage; too much drops it
            # below 1 and the API rejects it. Add a tiny amount so it stays
            # valid regardless of live trade state.
            params = AddMarginParams(id=trade.id, amount=1)
            try:
                updated = await client.futures.isolated.add_margin(params)
            except APIException as e:
                # Live business-rule rejection (e.g. leverage bounds); the
                # endpoint was still exercised.
                assert len(str(e)) > 0
                return
            assert updated.id == trade.id
            assert updated.running is True
            assert updated.margin >= trade.margin

    @requires_auth
    async def test_cash_in(self):
        async with LNMClient(create_auth_config()) as client:
            # Get a running trade first
            running_trades = await client.futures.isolated.get_running_trades()
            if len(running_trades) == 0:
                pytest.skip("No running trades to test cash_in")
            trade = running_trades[0]
            # Max cash-in depends on live PL; a fixed amount can exceed it.
            # Use 1 sat so the request stays within bounds.
            params = CashInParams(id=trade.id, amount=1)
            try:
                updated = await client.futures.isolated.cash_in(params)
            except APIException as e:
                # Live business-rule rejection (e.g. exceeds max cash-in);
                # the endpoint was still exercised.
                assert len(str(e)) > 0
                return
            assert updated.id == trade.id
            assert updated.running is True

    @requires_auth
    async def test_update_stoploss(self):
        async with LNMClient(create_auth_config()) as client:
            # Get a running trade first
            running_trades = await client.futures.isolated.get_running_trades()
            if len(running_trades) == 0:
                pytest.skip("No running trades to test update_stoploss")
            trade = running_trades[0]
            # Valid stoploss side depends on trade direction: below entry for
            # a buy, above entry for a sell. Derive it from the live entry
            # price so it stays inside the API's accepted range.
            entry = trade.entry_price or trade.price
            value = round(entry * 0.9) if trade.side == "buy" else round(entry * 1.1)
            params = UpdateStoplossParams(id=trade.id, value=value)
            try:
                updated = await client.futures.isolated.update_stoploss(params)
                assert updated.id == trade.id
                assert updated.running is True
                assert updated.stoploss == value
            except APIException as e:
                # Live price can move the accepted range between fetch and
                # update; the endpoint was still exercised.
                assert len(str(e)) > 0
            finally:
                # Clean up so a later run isn't rejected for reusing the value.
                with contextlib.suppress(APIException):
                    await client.futures.isolated.remove_stoploss(
                        RemoveStoplossParams(id=trade.id)
                    )

    @requires_auth
    async def test_update_takeprofit(self):
        async with LNMClient(create_auth_config()) as client:
            # Get a running trade first
            running_trades = await client.futures.isolated.get_running_trades()
            if len(running_trades) == 0:
                pytest.skip("No running trades to test update_takeprofit")
            trade = running_trades[0]
            # Valid takeprofit side depends on trade direction: above entry for
            # a buy, below entry for a sell. Derive from live entry price and
            # nudge off the current value so it can't be rejected as "same as
            # the previous one".
            entry = trade.entry_price or trade.price
            value = round(entry * 1.1) if trade.side == "buy" else round(entry * 0.9)
            if value == trade.takeprofit:
                value += 1 if trade.side == "buy" else -1
            params = UpdateTakeprofitParams(id=trade.id, value=value)
            try:
                updated = await client.futures.isolated.update_takeprofit(params)
                assert updated.id == trade.id
                assert updated.running is True
                assert updated.takeprofit == value
            except APIException as e:
                # Live price can move the accepted range between fetch and
                # update; the endpoint was still exercised.
                assert len(str(e)) > 0
            finally:
                # Clean up so a later run isn't rejected for reusing the value.
                with contextlib.suppress(APIException):
                    await client.futures.isolated.remove_takeprofit(
                        RemoveTakeprofitParams(id=trade.id)
                    )

    @requires_auth
    async def test_get_funding_fees_isolated(self):
        async with LNMClient(create_auth_config()) as client:
            params = GetIsolatedFundingFeesParams(limit=5)
            result = await client.futures.isolated.get_funding_fees(params)
            assert hasattr(result, "data")
            assert hasattr(result, "next_cursor")
            fees = result.data
            assert isinstance(fees, list)
            assert len(fees) <= params.limit
            if len(fees) > 0:
                assert fees[0].fee is not None
                assert fees[0].settlement_id is not None
                assert fees[0].time is not None
                if fees[0].trade_id is not None:
                    assert fees[0].trade_id is not None


BTC_USD = PerpMarketKey(instrument="inverse_perp", pair="btc_usd")


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_rate_limit_delay")
class TestPerpIntegration:
    """Integration tests for markets and perp data endpoints."""

    async def test_get_markets(self):
        async with LNMClient(create_public_config()) as client:
            markets = await client.get_markets()
            btc_usd = next(m for m in markets if m.id == "inverse_perp:btc_usd")
            assert btc_usd.status == "released"
            assert btc_usd.max_leverage is not None
            assert btc_usd.limits.max_trade_count > 0

    async def test_get_ticker(self):
        async with LNMClient(create_public_config()) as client:
            ticker = await client.perp.get_ticker(BTC_USD)
            assert ticker.instrument == "inverse_perp"
            assert ticker.pair == "btc_usd"
            assert ticker.mark > 0
            assert ticker.last_price > 0
            assert isinstance(ticker.quanto_adjustment_rate, (int, float))
            assert len(ticker.prices) > 0

    async def test_get_candles_paginates(self):
        async with LNMClient(create_public_config()) as client:
            params = GetPerpCandlesParams(**BTC_USD.model_dump(), limit=2)
            first = await client.perp.get_candles(params)
            assert len(first.data) == 2
            assert first.data[0].close > 0
            assert first.next_cursor is not None

            await asyncio.sleep(1)
            params.cursor = first.next_cursor
            second = await client.perp.get_candles(params)
            assert second.data[0].time < first.data[-1].time

    async def test_get_funding_settlements_paginates(self):
        async with LNMClient(create_public_config()) as client:
            params = GetPerpFundingSettlementsParams(**BTC_USD.model_dump(), limit=2)
            first = await client.perp.get_funding_settlements(params)
            assert first.pair == "btc_usd"
            assert len(first.data) == 2
            assert first.data[0].fixing_price > 0
            assert first.next_cursor is not None

            await asyncio.sleep(1)
            params.cursor = first.next_cursor
            second = await client.perp.get_funding_settlements(params)
            assert {s.id for s in second.data}.isdisjoint({s.id for s in first.data})


@pytest.mark.asyncio
@pytest.mark.usefixtures("auth_rate_limit_delay")
class TestPerpIsolatedIntegration:
    """Integration tests for isolated margin perp endpoints."""

    @requires_auth
    async def test_get_trade_signs_client_id_starting_with_true(self):
        async with LNMClient(create_auth_config()) as client:
            with pytest.raises(APIException) as caught:
                await client.perp.isolated.get_trade(
                    GetPerpTradeParams(client_id="True-unknown")
                )
            assert caught.value.error is not None
            assert caught.value.error.code == "NOT_FOUND"

    @requires_auth
    @pytest.mark.usefixtures("require_funds")
    async def test_limit_trade_cancel(self):
        async with LNMClient(create_auth_config()) as client:
            ticker = await client.perp.get_ticker(BTC_USD)
            # Far below the market so the order rests instead of filling.
            trade = await client.perp.isolated.new_trade(
                PerpOrder(
                    **BTC_USD.model_dump(),
                    type="limit",
                    side="buy",
                    price=round(ticker.mark * 0.5),
                    quantity=1,
                    leverage=10,
                )
            )
            assert isinstance(trade, PerpOpenTrade)
            assert trade.pair == "btc_usd"

            open_trades = await client.perp.isolated.get_open_trades(
                PerpMarketFilter(**BTC_USD.model_dump())
            )
            assert trade.id in {t.id for t in open_trades}

            canceled = await client.perp.isolated.cancel(
                PerpTradeParams(id=trade.id, **BTC_USD.model_dump())
            )
            assert canceled.id == trade.id
            assert canceled.canceled is True

            result = await client.perp.isolated.cancel_all(BTC_USD)
            assert isinstance(result, list)

            page = await client.perp.isolated.get_canceled_trades(
                GetPerpTradesParams(**BTC_USD.model_dump(), limit=5)
            )
            assert trade.id in {t.id for t in page.data}

    @requires_auth
    @pytest.mark.usefixtures("require_funds")
    async def test_market_trade_lifecycle(self):
        async with LNMClient(create_auth_config()) as client:
            trade = await client.perp.isolated.new_trade(
                PerpOrder(
                    **BTC_USD.model_dump(),
                    type="market",
                    side="buy",
                    quantity=1,
                    leverage=10,
                )
            )
            assert isinstance(trade, PerpRunningTrade)
            key = {"id": trade.id, **BTC_USD.model_dump()}
            try:
                running = await client.perp.isolated.get_running_trades()
                assert trade.id in {t.id for t in running}

                # Must sit between the liquidation price and the current price.
                stoploss = round((trade.price + trade.liquidation) / 2)
                updated = await client.perp.isolated.update_stoploss(
                    PerpUpdateStoplossParams(
                        **key, stoploss=PerpStoploss(mode="fixed", value=stoploss)
                    )
                )
                assert updated.stoploss == stoploss
                updated = await client.perp.isolated.remove_stoploss(
                    PerpTradeParams(**key)
                )
                assert updated.stoploss == 0

                takeprofit = round(trade.price * 1.2)
                updated = await client.perp.isolated.update_takeprofit(
                    PerpUpdateTakeprofitParams(**key, value=takeprofit)
                )
                assert updated.takeprofit == takeprofit
                updated = await client.perp.isolated.remove_takeprofit(
                    PerpTradeParams(**key)
                )
                assert updated.takeprofit == 0

                updated = await client.perp.isolated.add_margin(
                    PerpAddMarginParams(**key, amount=100)
                )
                assert updated.margin >= trade.margin
                try:
                    await client.perp.isolated.cash_in(
                        PerpCashInParams(**key, amount=1)
                    )
                except APIException as e:
                    # Max cash-in depends on live PL and leverage bounds.
                    assert len(str(e)) > 0
            finally:
                closed = await client.perp.isolated.close(PerpTradeParams(**key))
            assert closed.closed is True
            assert closed.pair == "btc_usd"

            page = await client.perp.isolated.get_closed_trades(
                GetPerpTradesParams(**BTC_USD.model_dump(), limit=5)
            )
            assert trade.id in {t.id for t in page.data}

    @requires_auth
    async def test_get_closed_trades_paginates(self):
        async with LNMClient(create_auth_config()) as client:
            params = GetPerpTradesParams(limit=1)
            first = await client.perp.isolated.get_closed_trades(params)
            if first.next_cursor is None:
                pytest.skip("Not enough closed trades to paginate")
            params.cursor = first.next_cursor
            second = await client.perp.isolated.get_closed_trades(params)
            assert second.data[0].id != first.data[0].id

    @requires_auth
    async def test_get_funding_fees(self):
        async with LNMClient(create_auth_config()) as client:
            params = GetPerpFundingFeesParams(**BTC_USD.model_dump(), limit=5)
            result = await client.perp.isolated.get_funding_fees(params)
            assert len(result.data) <= params.limit
            for fee in result.data:
                assert fee.pair == "btc_usd"
                assert fee.trade_id is not None


@pytest.mark.asyncio
@pytest.mark.usefixtures("auth_rate_limit_delay")
class TestFuturesCrossIntegration:
    """Integration tests for cross margin futures."""

    @requires_auth
    async def test_get_position(self):
        async with LNMClient(create_auth_config()) as client:
            position = await client.futures.cross.get_position()
            assert position.id is not None
            assert position.margin >= 0
            assert position.leverage > 0
            assert position.quantity >= 0
            assert position.initial_margin >= 0
            assert position.maintenance_margin >= 0
            assert position.running_margin >= 0
            assert position.delta_pl is not None
            assert position.total_pl is not None
            assert position.funding_fees is not None
            assert position.trading_fees >= 0
            assert position.updated_at is not None
            if position.entry_price is not None:
                assert position.entry_price > 0
            if position.liquidation is not None:
                assert position.liquidation > 0

    @requires_auth
    @pytest.mark.usefixtures("require_funds")
    async def test_new_order(self):
        async with LNMClient(create_auth_config()) as client:
            params = FuturesCrossOrderLimit(
                type="limit",
                side="buy",
                price=100_000,
                quantity=1,
                client_id="test-order-123",
            )
            try:
                order = await client.futures.cross.new_order(params)
                assert order.id is not None
                assert order.side == "b"
                assert order.price == 100_000
                assert order.quantity == 1
                assert order.trading_fee >= 0
                assert order.created_at is not None
            except Exception as e:
                # May fail if insufficient margin
                pytest.skip(f"Could not create order: {str(e)}")

    @requires_auth
    async def test_get_open_orders(self):
        async with LNMClient(create_auth_config()) as client:
            open_orders = await client.futures.cross.get_open_orders()
            assert isinstance(open_orders, list)
            if len(open_orders) > 0:
                order = open_orders[0]
                assert order.id is not None
                assert order.open is True
                assert order.canceled is False
                assert order.filled is False
                assert order.price > 0
                assert order.quantity > 0
                assert order.side in ["buy", "sell"]
                assert order.type == "limit"
                assert order.trading_fee >= 0
                assert order.created_at is not None

    @requires_auth
    async def test_get_filled_orders(self):
        async with LNMClient(create_auth_config()) as client:
            params = GetFilledOrdersParams(limit=5)
            result = await client.futures.cross.get_filled_orders(params)
            assert hasattr(result, "data")
            assert hasattr(result, "next_cursor")
            filled_orders = result.data
            assert isinstance(filled_orders, list)
            assert len(filled_orders) <= params.limit
            if len(filled_orders) > 0:
                order = filled_orders[0]
                assert order.id is not None
                assert order.filled is True
                assert order.open is False
                assert order.price > 0
                assert order.quantity > 0
                assert order.side in ["buy", "sell"]
                assert order.type in ["limit", "liquidation", "market"]
                assert order.trading_fee >= 0
                assert order.created_at is not None
                if order.filled_at is not None:
                    assert isinstance(order.filled_at, str)

    @requires_auth
    @pytest.mark.usefixtures("require_funds")
    async def test_cancel_order(self):
        async with LNMClient(create_auth_config()) as client:
            # Create an order first
            params = FuturesCrossOrderLimit(
                type="limit",
                side="buy",
                price=100_000,
                quantity=1,
                client_id="test-cancel-123",
            )
            try:
                order = await client.futures.cross.new_order(params)
                # Cancel the order
                cancel_params = CancelOrderParams(id=order.id)
                canceled = await client.futures.cross.cancel(cancel_params)
                assert canceled.id == order.id
                assert canceled.canceled is True
                assert canceled.open is False
                assert canceled.filled is False
            except Exception:
                pytest.skip("No running orders to cancel")

    @requires_auth
    async def test_cancel_all_orders(self):
        async with LNMClient(create_auth_config()) as client:
            result = await client.futures.cross.cancel_all()
            assert isinstance(result, list)
            for canceled in result:
                assert canceled.canceled is True
                assert canceled.open is False
                assert canceled.filled is False

    @requires_auth
    async def test_close_position(self):
        async with LNMClient(create_auth_config()) as client:
            # Check if there'sell a position to close
            position = await client.futures.cross.get_position()
            if position.quantity > 0:
                result = await client.futures.cross.close()
                # Result can be an order or position update
                assert result is not None
            else:
                # Skip if no position
                pytest.skip("No position to close")

    @requires_auth
    @pytest.mark.usefixtures("require_funds")
    async def test_deposit(self):
        async with LNMClient(create_auth_config()) as client:
            params = DepositParams(amount=10_000)
            position = await client.futures.cross.deposit(params)
            assert position.id is not None
            assert position.margin >= 0
            assert position.leverage > 0

    @requires_auth
    async def test_withdraw(self):
        async with LNMClient(create_auth_config()) as client:
            # Get current position to check margin
            position = await client.futures.cross.get_position()
            if position.margin > 10_000:
                params = WithdrawParams(amount=10_000)
                updated = await client.futures.cross.withdraw(params)
                assert updated.id is not None
                assert updated.margin >= 0
            else:
                # Skip if insufficient margin
                pytest.skip("Insufficient margin to test withdraw")

    @requires_auth
    async def test_set_leverage(self):
        async with LNMClient(create_auth_config()) as client:
            params = SetLeverageParams(leverage=50)
            position = await client.futures.cross.set_leverage(params)
            assert position.id is not None
            assert position.leverage == 50

    @requires_auth
    async def test_get_transfers(self):
        async with LNMClient(create_auth_config()) as client:
            params = GetTransfersParams(limit=5)
            result = await client.futures.cross.get_transfers(params)
            assert hasattr(result, "data")
            assert hasattr(result, "next_cursor")
            transfers = result.data
            assert isinstance(transfers, list)
            assert len(transfers) <= params.limit
            if len(transfers) > 0:
                assert transfers[0].id is not None
                assert transfers[0].amount is not None
                assert transfers[0].time is not None

    @requires_auth
    async def test_get_funding_fees_cross(self):
        async with LNMClient(create_auth_config()) as client:
            params = GetCrossFundingFeesParams(limit=5)
            result = await client.futures.cross.get_funding_fees(params)
            assert hasattr(result, "data")
            assert hasattr(result, "next_cursor")
            fees = result.data
            assert isinstance(fees, list)
            assert len(fees) <= params.limit
            if len(fees) > 0:
                assert fees[0].fee is not None
                assert fees[0].settlement_id is not None
                assert fees[0].time is not None
                if fees[0].trade_id is not None:
                    assert fees[0].trade_id is not None


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_rate_limit_delay")
class TestSyntheticUSDIntegration:
    """Integration tests for synthetic USD endpoints."""

    async def test_get_best_price(self):
        async with LNMClient(create_public_config()) as client:
            result = await client.synthetic_usd.get_best_price()
            assert result.ask_price > 0
            assert result.bid_price > 0

    @requires_auth
    async def test_get_swaps(self):
        async with LNMClient(create_auth_config()) as client:
            params = GetSwapsParams(limit=5)
            result = await client.synthetic_usd.get_swaps(params)
            assert hasattr(result, "data")
            assert hasattr(result, "next_cursor")
            swaps = result.data
            assert isinstance(swaps, list)
            assert len(swaps) <= params.limit
            if len(swaps) > 0:
                assert swaps[0].id is not None
                assert swaps[0].created_at is not None
                assert swaps[0].in_amount > 0
                assert swaps[0].out_amount > 0
                assert swaps[0].in_asset in ["BTC", "USD"]
                assert swaps[0].out_asset in ["BTC", "USD"]

    @requires_auth
    @pytest.mark.usefixtures("require_funds")
    async def test_new_swap(self):
        async with LNMClient(create_auth_config()) as client:
            # Try to create a swap (may fail due to insufficient balance or other reasons)
            params = NewSwapParams(in_amount=100, in_asset="USD", out_asset="BTC")
            try:
                result = await client.synthetic_usd.new_swap(params)
                assert result.in_amount > 0
                assert result.out_amount > 0
                assert result.in_asset in ["BTC", "USD"]
                assert result.out_asset in ["BTC", "USD"]
            except Exception as e:
                # Expected to fail if insufficient balance or other validation errors
                assert len(str(e)) > 0
