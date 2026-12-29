from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lnmarkets_sdk.rest.v3.http.client import LNMClient

from lnmarkets_sdk.rest.v3._internal.models import PaginatedResponse
from lnmarkets_sdk.rest.v3.models.account import (
    Account,
    AddBitcoinAddressParams,
    AddBitcoinAddressResponse,
    DepositLightningParams,
    DepositLightningResponse,
    GetBitcoinAddressResponse,
    GetLightningDepositsParams,
    GetLightningWithdrawalsParams,
    GetNotificationsParams,
    GetOnChainDepositsParams,
    GetOnChainWithdrawalsParams,
    LightningDeposits,
    LightningWithdrawal,
    Notification,
    OnChainDeposit,
    OnChainWithdrawal,
    WithdrawLightningParams,
    WithdrawLightningResponse,
    WithdrawOnChainParams,
    WithdrawOnChainResponse,
)


class AccountClient:
    """Client for account-related endpoints."""

    def __init__(self, client: "LNMClient") -> None:
        self._client = client

    async def get_account(self) -> Account:
        """
        Get account information.

        Example:
        ```python
        async with LNMClient(config) as client:
            account = await client.account.get_account()
            print(f"Balance: {account.balance} sats")
            print(f"Username: {account.username}")
        ```
        """
        return await self._client.request(
            "GET",
            "/account",
            credentials=True,
            response_model=Account,
        )

    async def get_bitcoin_address(self) -> GetBitcoinAddressResponse:
        """
        Get Bitcoin address for deposits.

        Example:
        ```python
        async with LNMClient(config) as client:
            address = await client.account.get_bitcoin_address()
            print(f"Bitcoin address: {address.address}")
        ```
        """
        return await self._client.request(
            "GET",
            "/account/address/bitcoin",
            credentials=True,
            response_model=GetBitcoinAddressResponse,
        )

    async def add_bitcoin_address(
        self, params: AddBitcoinAddressParams | None = None
    ) -> AddBitcoinAddressResponse:
        """
        Add a new Bitcoin address.

        Example:
        ```python
        from lnmarkets_sdk.rest.v3.models.account import AddBitcoinAddressParams

        async with LNMClient(config) as client:
            params = AddBitcoinAddressParams(format="p2wpkh")
            address = await client.account.add_bitcoin_address(params)
            print(f"New address: {address.address}")
        ```
        """
        return await self._client.request(
            "POST",
            "/account/address/bitcoin",
            params=params,
            credentials=True,
            response_model=AddBitcoinAddressResponse,
        )

    async def deposit_lightning(
        self, params: DepositLightningParams
    ) -> DepositLightningResponse:
        """
        Create a Lightning invoice for deposit.

        Example:
        ```python
        from lnmarkets_sdk.rest.v3.models.account import DepositLightningParams

        async with LNMClient(config) as client:
            params = DepositLightningParams(
                amount=100_000,
                comment="Deposit for trading"
            )
            deposit = await client.account.deposit_lightning(params)
            print(f"Payment request: {deposit.payment_request}")
        ```
        """
        return await self._client.request(
            "POST",
            "/account/deposit/lightning",
            params=params,
            credentials=True,
            response_model=DepositLightningResponse,
        )

    async def withdraw_lightning(
        self, params: WithdrawLightningParams
    ) -> WithdrawLightningResponse:
        """
        Withdraw via Lightning Network.

        Example:
        ```python
        from lnmarkets_sdk.rest.v3.models.account import WithdrawLightningParams

        async with LNMClient(config) as client:
            params = WithdrawLightningParams(invoice="lnbc...")
            withdrawal = await client.account.withdraw_lightning(params)
            print(f"Withdrawal ID: {withdrawal.id}")
        ```
        """
        return await self._client.request(
            "POST",
            "/account/withdraw/lightning",
            params=params,
            credentials=True,
            response_model=WithdrawLightningResponse,
        )

    async def withdraw_on_chain(
        self, params: WithdrawOnChainParams
    ) -> WithdrawOnChainResponse:
        """
        Withdraw via on-chain Bitcoin transaction.

        Example:
        ```python
        from lnmarkets_sdk.rest.v3.models.account import WithdrawOnChainParams

        async with LNMClient(config) as client:
            params = WithdrawOnChainParams(
                amount=100_000,
                address="bc1qxy2kgdygjrsqtzq2n0yrf2493p83kkfjhx0wlh"
            )
            withdrawal = await client.account.withdraw_on_chain(params)
            print(f"Withdrawal ID: {withdrawal.id}")
        ```
        """
        return await self._client.request(
            "POST",
            "/account/withdraw/on-chain",
            params=params,
            credentials=True,
            response_model=WithdrawOnChainResponse,
        )

    async def get_lightning_deposits(
        self, params: GetLightningDepositsParams | None = None
    ) -> PaginatedResponse[LightningDeposits]:
        """
        Get Lightning deposit history.

        Example:
        ```python
        from lnmarkets_sdk.rest.v3.models.account import GetLightningDepositsParams

        async with LNMClient(config) as client:
            params = GetLightningDepositsParams(limit=10, settled=True)
            response = await client.account.get_lightning_deposits(params)
            for deposit in response.data:
                print(f"Deposit: {deposit.id}, Amount: {deposit.amount}")
            if response.next_cursor:
                print(f"Next cursor: {response.next_cursor}")
        ```
        """
        return await self._client.request(
            "GET",
            "/account/deposits/lightning",
            params=params,
            credentials=True,
            response_model=PaginatedResponse[LightningDeposits],
        )

    async def get_lightning_withdrawals(
        self, params: GetLightningWithdrawalsParams | None = None
    ) -> PaginatedResponse[LightningWithdrawal]:
        """
        Get Lightning withdrawal history.

        Example:
        ```python
        from lnmarkets_sdk.rest.v3.models.account import GetLightningWithdrawalsParams

        async with LNMClient(config) as client:
            params = GetLightningWithdrawalsParams(
                limit=10,
                status="processed"
            )
            response = await client.account.get_lightning_withdrawals(params)
            for withdrawal in response.data:
                print(f"Withdrawal: {withdrawal.id}, Status: {withdrawal.status}")
            if response.next_cursor:
                print(f"Next cursor: {response.next_cursor}")
        ```
        """
        return await self._client.request(
            "GET",
            "/account/withdrawals/lightning",
            params=params,
            credentials=True,
            response_model=PaginatedResponse[LightningWithdrawal],
        )

    async def get_on_chain_deposits(
        self, params: GetOnChainDepositsParams | None = None
    ) -> PaginatedResponse[OnChainDeposit]:
        """
        Get on-chain deposit history.

        Example:
        ```python
        from lnmarkets_sdk.rest.v3.models.account import GetOnChainDepositsParams

        async with LNMClient(config) as client:
            params = GetOnChainDepositsParams(
                limit=10,
                status="CONFIRMED"
            )
            response = await client.account.get_on_chain_deposits(params)
            for deposit in response.data:
                print(f"TX ID: {deposit.tx_id}, Status: {deposit.status}")
            if response.next_cursor:
                print(f"Next cursor: {response.next_cursor}")
        ```
        """
        return await self._client.request(
            "GET",
            "/account/deposits/on-chain",
            params=params,
            credentials=True,
            response_model=PaginatedResponse[OnChainDeposit],
        )

    async def get_on_chain_withdrawals(
        self, params: GetOnChainWithdrawalsParams | None = None
    ) -> PaginatedResponse[OnChainWithdrawal]:
        """
        Get on-chain withdrawal history.

        Example:
        ```python
        from lnmarkets_sdk.rest.v3.models.account import GetOnChainWithdrawalsParams

        async with LNMClient(config) as client:
            params = GetOnChainWithdrawalsParams(
                limit=10,
                status="processed"
            )
            response = await client.account.get_on_chain_withdrawals(params)
            for withdrawal in response.data:
                print(f"Address: {withdrawal.address}, Status: {withdrawal.status}")
            if response.next_cursor:
                print(f"Next cursor: {response.next_cursor}")
        ```
        """
        return await self._client.request(
            "GET",
            "/account/withdrawals/on-chain",
            params=params,
            credentials=True,
            response_model=PaginatedResponse[OnChainWithdrawal],
        )

    async def read_notifications(self) -> None:
        """
        Mark all notifications as read.

        Example:
        ```python
        async with LNMClient(config) as client:
            await client.account.read_notifications()
        ```
        """
        await self._client.request_raw(
            "PUT",
            "/account/notifications",
            credentials=True,
        )

    async def get_notifications(
        self, params: GetNotificationsParams | None = None
    ) -> PaginatedResponse[Notification]:
        """
        Get account notifications.

        Example:
        ```python
        from lnmarkets_sdk.rest.v3.models.account import GetNotificationsParams

        async with LNMClient(config) as client:
            params = GetNotificationsParams(limit=10)
            response = await client.account.get_notifications(params)
            for notification in response.data:
                print(f"Notification: {notification.message}, Read: {notification.read}")
            if response.next_cursor:
                print(f"Next cursor: {response.next_cursor}")
        ```
        """
        return await self._client.request(
            "GET",
            "/account/notifications",
            params=params,
            credentials=True,
            response_model=PaginatedResponse[Notification],
        )
