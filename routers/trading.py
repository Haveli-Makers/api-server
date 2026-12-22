import asyncio
import logging
import math
import time

from typing import Dict, List, NamedTuple, Optional

from fastapi import APIRouter, Depends, HTTPException

# Create module-specific logger
logger = logging.getLogger(__name__)
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, TradeType
from pydantic import BaseModel
from starlette import status

from deps import get_accounts_service, get_connector_service
from models import (
    ActiveOrderFilterRequest,
    FundingPaymentFilterRequest,
    OrderFilterRequest,
    PaginatedResponse,
    PositionFilterRequest,
    TradeFilterRequest,
    TradeRequest,
    TradeResponse,
)
from models.accounts import LeverageRequest, PositionModeRequest
from services.accounts_service import AccountsService

router = APIRouter(tags=["Trading"], prefix="/trading")


# Trade Execution
@router.post("/orders", response_model=TradeResponse, status_code=status.HTTP_201_CREATED)
async def place_trade(
    trade_request: TradeRequest,
    accounts_service: AccountsService = Depends(get_accounts_service),
):
    """
    Place a buy or sell order using a specific account and connector.

    Args:
        trade_request: Trading request with account, connector, trading pair, type, amount, etc.
        accounts_service: Injected accounts service

    Returns:
        TradeResponse with order ID and trading details

    Raises:
        HTTPException: 400 for invalid parameters, 404 for account/connector not found, 500 for trade execution errors
    """
    try:
        # Convert string names to enum instances
        trade_type_enum = TradeType[trade_request.trade_type]
        order_type_enum = OrderType[trade_request.order_type]
        position_action_enum = PositionAction[trade_request.position_action]

        order_id = await accounts_service.place_trade(
            account_name=trade_request.account_name,
            connector_name=trade_request.connector_name,
            trading_pair=trade_request.trading_pair,
            trade_type=trade_type_enum,
            amount=trade_request.amount,
            order_type=order_type_enum,
            price=trade_request.price,
            position_action=position_action_enum,
        )

        return TradeResponse(
            order_id=order_id,
            account_name=trade_request.account_name,
            connector_name=trade_request.connector_name,
            trading_pair=trade_request.trading_pair,
            trade_type=trade_request.trade_type,
            amount=trade_request.amount,
            order_type=trade_request.order_type,
            price=trade_request.price,
            status="submitted",
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unexpected error placing trade: {str(e)}")


@router.post("/{account_name}/{connector_name}/orders/{client_order_id}/cancel")
async def cancel_order(
    account_name: str,
    connector_name: str,
    client_order_id: str,
    accounts_service: AccountsService = Depends(get_accounts_service),
):
    """
    Cancel a specific order by its client order ID.

    Args:
        account_name: Name of the account
        connector_name: Name of the connector
        client_order_id: Client order ID to cancel
        trading_pair: Trading pair for the order
        accounts_service: Injected accounts service

    Returns:
        Success message with cancelled order ID

    Raises:
        HTTPException: 404 if account/connector not found, 500 for cancellation errors
    """
    try:
        cancelled_order_id = await accounts_service.cancel_order(
            account_name=account_name, connector_name=connector_name, client_order_id=client_order_id
        )
        return {"message": f"Order cancellation initiated for {cancelled_order_id}"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error cancelling order: {str(e)}")


@router.post("/positions", response_model=PaginatedResponse)
async def get_positions(
    filter_request: PositionFilterRequest,
    accounts_service: AccountsService = Depends(get_accounts_service),
    connector_service = Depends(get_connector_service)
):
    """
    Get current positions across all or filtered perpetual connectors.

    This endpoint fetches real-time position data directly from the connectors,
    including unrealized PnL, leverage, funding fees, and margin information.

    Args:
        filter_request: JSON payload with filtering criteria

    Returns:
        Paginated response with position data and pagination metadata

    Raises:
        HTTPException: 500 if there's an error fetching positions
    """
    try:
        all_positions = []
        all_connectors = connector_service.get_all_trading_connectors()

        # Filter accounts
        accounts_to_check = filter_request.account_names if filter_request.account_names else list(all_connectors.keys())

        for account_name in accounts_to_check:
            if account_name in all_connectors:
                # Filter connectors
                connectors_to_check = (
                    filter_request.connector_names
                    if filter_request.connector_names
                    else list(all_connectors[account_name].keys())
                )

                for connector_name in connectors_to_check:
                    # Only fetch positions from perpetual connectors
                    if connector_name in all_connectors[account_name] and "_perpetual" in connector_name:
                        try:
                            positions = await accounts_service.get_account_positions(account_name, connector_name)
                            # Add cursor-friendly identifier to each position
                            for position in positions:
                                position["_cursor_id"] = f"{account_name}:{connector_name}:{position.get('trading_pair', '')}"
                            all_positions.extend(positions)
                        except Exception as e:
                            # Log error but continue with other connectors
                            import logging

                            logger.warning(f"Failed to get positions for {account_name}/{connector_name}: {e}")

        # Sort by cursor_id for consistent pagination
        all_positions.sort(key=lambda x: x.get("_cursor_id", ""))

        # Apply cursor-based pagination
        start_index = 0
        if filter_request.cursor:
            # Find the position after the cursor
            for i, position in enumerate(all_positions):
                if position.get("_cursor_id") == filter_request.cursor:
                    start_index = i + 1
                    break

        # Get page of results
        end_index = start_index + filter_request.limit
        page_positions = all_positions[start_index:end_index]

        # Determine next cursor and has_more
        has_more = end_index < len(all_positions)
        next_cursor = page_positions[-1].get("_cursor_id") if page_positions and has_more else None

        # Clean up cursor_id from response data
        for position in page_positions:
            position.pop("_cursor_id", None)

        return PaginatedResponse(
            data=page_positions,
            pagination={
                "limit": filter_request.limit,
                "has_more": has_more,
                "next_cursor": next_cursor,
                "total_count": len(all_positions),
            },
        )

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching positions: {str(e)}")


# Active Orders Management - Real-time from connectors
@router.post("/orders/active", response_model=PaginatedResponse)
async def get_active_orders(
    filter_request: ActiveOrderFilterRequest,
    connector_service = Depends(get_connector_service)
):
    """
    Get active (in-flight) orders across all or filtered accounts and connectors.

    This endpoint fetches real-time active orders directly from the connectors' in_flight_orders property,
    providing current order status, fill amounts, and other live order data. With include_exchange_orders,
    open orders that Hummingbot isn't tracking are also fetched from the exchanges.

    Args:
        filter_request: JSON payload with filtering criteria

    Returns:
        Paginated response with active order data and pagination metadata. Connectors whose orders could not
        be fetched, so that the list may be incomplete, are listed in pagination.failed_connectors.

    Raises:
        HTTPException: 500 if there's an error fetching orders
    """
    try:
        all_active_orders = []
        failed_connectors = []
        all_connectors = connector_service.get_all_trading_connectors()

        # Use filter request values
        accounts_to_check = filter_request.account_names if filter_request.account_names else list(all_connectors.keys())

        targets = []  # (account_name, connector_name, connector)
        for account_name in accounts_to_check:
            account_connectors = all_connectors.get(account_name, {})
            for connector_name in filter_request.connector_names or list(account_connectors.keys()):
                if connector_name in account_connectors:
                    targets.append((account_name, connector_name, account_connectors[connector_name]))

        exchange_results = [None] * len(targets)
        if filter_request.include_exchange_orders:
            exchange_results = await asyncio.gather(*[
                _get_untracked_exchange_open_orders(connector, account_name, connector_name, filter_request.trading_pairs)
                for account_name, connector_name, connector in targets
            ])

        for (account_name, connector_name, connector), exchange_result in zip(targets, exchange_results):
            try:
                tracked_ids = set()
                for client_order_id, order in connector.in_flight_orders.items():
                    if filter_request.trading_pairs and order.trading_pair not in filter_request.trading_pairs:
                        continue

                    # Convert to standardized format to match orders search response
                    standardized_order = _standardize_in_flight_order_response(order, account_name, connector_name)
                    standardized_order["_cursor_id"] = f"{account_name}:{connector_name}:{client_order_id}"
                    all_active_orders.append(standardized_order)
                    tracked_ids.update(_order_ids(client_order_id, order.exchange_order_id))

                if exchange_result is None:
                    continue
                if exchange_result.error:
                    raise RuntimeError(exchange_result.error)
                for raw_order in exchange_result.orders:
                    if tracked_ids & _order_ids(raw_order.get("client_order_id"), raw_order.get("exchange_order_id")):
                        continue
                    all_active_orders.append(
                        _standardize_exchange_order_response(raw_order, account_name, connector_name)
                    )

            except Exception as e:
                logger.warning(f"Failed to get active orders for {account_name}/{connector_name}: {e}")
                failed_connectors.append({
                    "account_name": account_name,
                    "connector_name": connector_name,
                    "error": str(e),
                })

        # Sort by cursor_id for consistent pagination
        all_active_orders.sort(key=lambda x: x["_cursor_id"])

        remaining_orders = all_active_orders
        if filter_request.cursor:
            remaining_orders = [order for order in all_active_orders if order["_cursor_id"] > filter_request.cursor]

        # Get page of results
        page_orders = remaining_orders[:filter_request.limit]

        # Determine next cursor and has_more
        has_more = len(remaining_orders) > filter_request.limit
        next_cursor = page_orders[-1]["_cursor_id"] if page_orders and has_more else None

        # Clean up cursor_id from response data
        for order in page_orders:
            order.pop("_cursor_id", None)

        return PaginatedResponse(
            data=page_orders,
            pagination={
                "limit": filter_request.limit,
                "has_more": has_more,
                "next_cursor": next_cursor,
                "total_count": len(all_active_orders),
                "failed_connectors": failed_connectors,
            },
        )

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching active orders: {str(e)}")


# Historical Order Management - From registry/database
@router.post("/orders/search", response_model=PaginatedResponse)
async def get_orders(
    filter_request: OrderFilterRequest,
    accounts_service: AccountsService = Depends(get_accounts_service),
    connector_service = Depends(get_connector_service)
):
    """
    Get historical order data across all or filtered accounts from the database/registry.

    Args:
        filter_request: JSON payload with filtering criteria

    Returns:
        Paginated response with historical order data and pagination metadata
    """
    try:
        all_orders = []

        # Determine which accounts to query
        if filter_request.account_names:
            accounts_to_check = filter_request.account_names
        else:
            # Get all accounts
            all_connectors = connector_service.get_all_trading_connectors()
            accounts_to_check = list(all_connectors.keys())

        # Collect orders from all specified accounts
        for account_name in accounts_to_check:
            try:
                orders = await accounts_service.get_orders(
                    account_name=account_name,
                    connector_name=(
                        filter_request.connector_names[0]
                        if filter_request.connector_names and len(filter_request.connector_names) == 1
                        else None
                    ),
                    trading_pair=(
                        filter_request.trading_pairs[0]
                        if filter_request.trading_pairs and len(filter_request.trading_pairs) == 1
                        else None
                    ),
                    status=filter_request.status,
                    start_time=filter_request.start_time,
                    end_time=filter_request.end_time,
                    limit=filter_request.limit * 2,  # Get more for filtering
                    offset=0,
                )
                # Add cursor-friendly identifier to each order
                for order in orders:
                    order["_cursor_id"] = f"{order.get('timestamp', 0)}:{order.get('client_order_id', '')}"
                all_orders.extend(orders)
            except Exception as e:
                # Log error but continue with other accounts
                import logging

                logger.warning(f"Failed to get orders for {account_name}: {e}")

        # Apply filters for multiple values
        if filter_request.connector_names and len(filter_request.connector_names) > 1:
            all_orders = [order for order in all_orders if order.get("connector_name") in filter_request.connector_names]
        if filter_request.trading_pairs and len(filter_request.trading_pairs) > 1:
            all_orders = [order for order in all_orders if order.get("trading_pair") in filter_request.trading_pairs]

        # Sort by timestamp (most recent first) and then by cursor_id for consistency
        all_orders.sort(key=lambda x: (x.get("timestamp", 0), x.get("_cursor_id", "")), reverse=True)

        # Apply cursor-based pagination
        start_index = 0
        if filter_request.cursor:
            # Find the order after the cursor
            for i, order in enumerate(all_orders):
                if order.get("_cursor_id") == filter_request.cursor:
                    start_index = i + 1
                    break

        # Get page of results
        end_index = start_index + filter_request.limit
        page_orders = all_orders[start_index:end_index]

        # Determine next cursor and has_more
        has_more = end_index < len(all_orders)
        next_cursor = page_orders[-1].get("_cursor_id") if page_orders and has_more else None

        # Clean up cursor_id from response data
        for order in page_orders:
            order.pop("_cursor_id", None)

        return PaginatedResponse(
            data=page_orders,
            pagination={
                "limit": filter_request.limit,
                "has_more": has_more,
                "next_cursor": next_cursor,
                "total_count": len(all_orders),
            },
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching orders: {str(e)}")


@router.post("/orders/exchange-history", response_model=PaginatedResponse)
async def get_exchange_order_history(
    filter_request: OrderFilterRequest,
    accounts_service: AccountsService = Depends(get_accounts_service),
    connector_service = Depends(get_connector_service)
):
    """
    Get filled orders/trades fetched LIVE from the exchange for the selected
    account(s)/connector(s).
    """
    try:
        if filter_request.account_names:
            accounts_to_check = filter_request.account_names
        else:
            all_connectors = connector_service.get_all_trading_connectors()
            accounts_to_check = list(all_connectors.keys())

        all_trades = []
        for account_name in accounts_to_check:
            if filter_request.connector_names:
                connector_names = filter_request.connector_names
            else:
                account_connectors = connector_service.get_all_trading_connectors().get(account_name, {})
                connector_names = list(account_connectors.keys())

            for connector_name in connector_names:
                try:
                    trades = await accounts_service.get_exchange_trade_history(
                        account_name=account_name,
                        connector_name=connector_name,
                        start_time=filter_request.start_time,
                        end_time=filter_request.end_time,
                        limit=filter_request.limit,
                        trading_pairs=filter_request.trading_pairs,
                    )
                    all_trades.extend(trades)
                except Exception as e:
                    logger.warning(f"Failed to get exchange trade history for {account_name}/{connector_name}: {e}")

        all_trades.sort(key=lambda x: (x.get("created_at") or 0), reverse=True)
        page_trades = all_trades[: filter_request.limit]

        return PaginatedResponse(
            data=page_trades,
            pagination={
                "limit": filter_request.limit,
                "has_more": len(all_trades) > filter_request.limit,
                "next_cursor": None,
                "total_count": len(all_trades),
            },
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching exchange trade history: {str(e)}")


# Trade History
@router.post("/trades", response_model=PaginatedResponse)
async def get_trades(
    filter_request: TradeFilterRequest,
    accounts_service: AccountsService = Depends(get_accounts_service),
    connector_service = Depends(get_connector_service)
):
    """
    Get trade history across all or filtered accounts with complex filtering.

    Args:
        filter_request: JSON payload with filtering criteria

    Returns:
        Paginated response with trade data and pagination metadata
    """
    try:
        all_trades = []

        # Determine which accounts to query
        if filter_request.account_names:
            accounts_to_check = filter_request.account_names
        else:
            # Get all accounts
            all_connectors = connector_service.get_all_trading_connectors()
            accounts_to_check = list(all_connectors.keys())

        # Collect trades from all specified accounts
        for account_name in accounts_to_check:
            try:
                trades = await accounts_service.get_trades(
                    account_name=account_name,
                    connector_name=(
                        filter_request.connector_names[0]
                        if filter_request.connector_names and len(filter_request.connector_names) == 1
                        else None
                    ),
                    trading_pair=(
                        filter_request.trading_pairs[0]
                        if filter_request.trading_pairs and len(filter_request.trading_pairs) == 1
                        else None
                    ),
                    trade_type=(
                        filter_request.trade_types[0]
                        if filter_request.trade_types and len(filter_request.trade_types) == 1
                        else None
                    ),
                    start_time=filter_request.start_time,
                    end_time=filter_request.end_time,
                    limit=filter_request.limit * 2,  # Get more for filtering
                    offset=0,
                )
                # Add cursor-friendly identifier to each trade
                for trade in trades:
                    trade["_cursor_id"] = f"{trade.get('timestamp', 0)}:{trade.get('trade_id', '')}"
                all_trades.extend(trades)
            except Exception as e:
                # Log error but continue with other accounts
                import logging

                logger.warning(f"Failed to get trades for {account_name}: {e}")

        # Apply filters for multiple values
        if filter_request.connector_names and len(filter_request.connector_names) > 1:
            all_trades = [trade for trade in all_trades if trade.get("connector_name") in filter_request.connector_names]
        if filter_request.trading_pairs and len(filter_request.trading_pairs) > 1:
            all_trades = [trade for trade in all_trades if trade.get("trading_pair") in filter_request.trading_pairs]
        if filter_request.trade_types and len(filter_request.trade_types) > 1:
            all_trades = [trade for trade in all_trades if trade.get("trade_type") in filter_request.trade_types]

        # Sort by timestamp (most recent first) and then by cursor_id for consistency
        all_trades.sort(key=lambda x: (x.get("timestamp", 0), x.get("_cursor_id", "")), reverse=True)

        # Apply cursor-based pagination
        start_index = 0
        if filter_request.cursor:
            # Find the trade after the cursor
            for i, trade in enumerate(all_trades):
                if trade.get("_cursor_id") == filter_request.cursor:
                    start_index = i + 1
                    break

        # Get page of results
        end_index = start_index + filter_request.limit
        page_trades = all_trades[start_index:end_index]

        # Determine next cursor and has_more
        has_more = end_index < len(all_trades)
        next_cursor = page_trades[-1].get("_cursor_id") if page_trades and has_more else None

        # Clean up cursor_id from response data
        for trade in page_trades:
            trade.pop("_cursor_id", None)

        return PaginatedResponse(
            data=page_trades,
            pagination={
                "limit": filter_request.limit,
                "has_more": has_more,
                "next_cursor": next_cursor,
                "total_count": len(all_trades),
            },
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching trades: {str(e)}")


@router.post("/{account_name}/{connector_name}/position-mode")
async def set_position_mode(
    account_name: str,
    connector_name: str,
    request: PositionModeRequest,
    accounts_service: AccountsService = Depends(get_accounts_service),
):
    """
    Set position mode for a perpetual connector.

    Args:
        account_name: Name of the account
        connector_name: Name of the perpetual connector
        position_mode: Position mode to set (HEDGE or ONEWAY)

    Returns:
        Success message with status

    Raises:
        HTTPException: 400 if not a perpetual connector or invalid position mode
    """
    try:
        # Convert string to PositionMode enum
        mode = PositionMode[request.position_mode.upper()]
        result = await accounts_service.set_position_mode(account_name, connector_name, mode)
        return result
    except KeyError:
        raise HTTPException(
            status_code=400, detail=f"Invalid position mode '{request.position_mode}'. Must be 'HEDGE' or 'ONEWAY'"
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{account_name}/{connector_name}/position-mode")
async def get_position_mode(
    account_name: str, connector_name: str, accounts_service: AccountsService = Depends(get_accounts_service)
):
    """
    Get current position mode for a perpetual connector.

    Args:
        account_name: Name of the account
        connector_name: Name of the perpetual connector

    Returns:
        Dictionary with current position mode, connector name, and account name

    Raises:
        HTTPException: 400 if not a perpetual connector
    """
    try:
        result = await accounts_service.get_position_mode(account_name, connector_name)
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{account_name}/{connector_name}/leverage")
async def set_leverage(
    account_name: str,
    connector_name: str,
    request: LeverageRequest,
    accounts_service: AccountsService = Depends(get_accounts_service),
):
    """
    Set leverage for a specific trading pair on a perpetual connector.

    Args:
        account_name: Name of the account
        connector_name: Name of the perpetual connector
        request: Leverage request with trading pair and leverage value
        accounts_service: Injected accounts service

    Returns:
        Dictionary with success status and message

    Raises:
        HTTPException: 400 for invalid parameters or non-perpetual connector, 404 for account/connector not found, 500 for execution errors
    """
    try:
        result = await accounts_service.set_leverage(
            account_name=account_name, connector_name=connector_name, trading_pair=request.trading_pair, leverage=request.leverage
        )
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unexpected error setting leverage: {str(e)}")


@router.post("/funding-payments", response_model=PaginatedResponse)
async def get_funding_payments(
    filter_request: FundingPaymentFilterRequest,
    accounts_service: AccountsService = Depends(get_accounts_service),
    connector_service = Depends(get_connector_service)
):
    """
    Get funding payment history across all or filtered perpetual connectors.

    This endpoint retrieves historical funding payment records including
    funding rates, payment amounts, and position data at time of payment.

    Args:
        filter_request: JSON payload with filtering criteria

    Returns:
        Paginated response with funding payment data and pagination metadata

    Raises:
        HTTPException: 500 if there's an error fetching funding payments
    """
    try:
        all_funding_payments = []
        all_connectors = connector_service.get_all_trading_connectors()

        # Filter accounts
        accounts_to_check = filter_request.account_names if filter_request.account_names else list(all_connectors.keys())

        for account_name in accounts_to_check:
            if account_name in all_connectors:
                # Filter connectors
                connectors_to_check = (
                    filter_request.connector_names
                    if filter_request.connector_names
                    else list(all_connectors[account_name].keys())
                )

                for connector_name in connectors_to_check:
                    # Only fetch funding payments from perpetual connectors
                    if connector_name in all_connectors[account_name] and "_perpetual" in connector_name:
                        try:
                            payments = await accounts_service.get_funding_payments(
                                account_name=account_name,
                                connector_name=connector_name,
                                trading_pair=filter_request.trading_pair,
                                limit=filter_request.limit * 2,  # Get more for pagination
                            )
                            # Add cursor-friendly identifier to each payment
                            for payment in payments:
                                payment["_cursor_id"] = (
                                    f"{account_name}:{connector_name}:{payment.get('timestamp', '')}:{payment.get('trading_pair', '')}"
                                )
                            all_funding_payments.extend(payments)
                        except Exception as e:
                            # Log error but continue with other connectors
                            import logging

                            logger.warning(f"Failed to get funding payments for {account_name}/{connector_name}: {e}")

        # Sort by timestamp (most recent first) and then by cursor_id for consistency
        all_funding_payments.sort(key=lambda x: (x.get("timestamp", ""), x.get("_cursor_id", "")), reverse=True)

        # Apply cursor-based pagination
        start_index = 0
        if filter_request.cursor:
            # Find the payment after the cursor
            for i, payment in enumerate(all_funding_payments):
                if payment.get("_cursor_id") == filter_request.cursor:
                    start_index = i + 1
                    break

        # Get page of results
        end_index = start_index + filter_request.limit
        page_payments = all_funding_payments[start_index:end_index]

        # Determine next cursor and has_more
        has_more = end_index < len(all_funding_payments)
        next_cursor = page_payments[-1].get("_cursor_id") if page_payments and has_more else None

        # Clean up cursor_id from response data
        for payment in page_payments:
            payment.pop("_cursor_id", None)

        return PaginatedResponse(
            data=page_payments,
            pagination={
                "limit": filter_request.limit,
                "has_more": has_more,
                "next_cursor": next_cursor,
                "total_count": len(all_funding_payments),
            },
        )

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching funding payments: {str(e)}")


EXCHANGE_OPEN_ORDERS_TIMEOUT = 10  
EXCHANGE_OPEN_ORDERS_CACHE_TTL = 5


class _ExchangeOpenOrders(NamedTuple):
    fetched_at: float
    orders: List[dict]
    error: Optional[str] = None


_exchange_open_orders_tasks: Dict[tuple, asyncio.Task] = {}


def _to_iso_timestamp(value) -> Optional[str]:
    """Exchange timestamps come as epoch seconds, epoch milliseconds or ISO strings."""
    from datetime import datetime, timezone

    if value in (None, ""):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return value
    try:
        seconds = float(value) / 1000 if float(value) > 1e11 else float(value)
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _order_ids(*ids) -> set:
    """The given order ids as strings, without the missing ones."""
    return {str(order_id) for order_id in ids if order_id}


def _is_same_order(raw_order: dict, order) -> bool:
    """Whether an order listed by the exchange looks like the given in-flight order, judging by everything but its ids."""
    def matches(raw_value, value) -> bool:
        if value is None or math.isnan(value):  # e.g. the price of a market order
            return True
        return math.isclose(float(raw_value or 0), float(value), rel_tol=1e-9)

    return (
        raw_order.get("trading_pair") == order.trading_pair
        and str(raw_order.get("trade_type") or "").upper() == order.trade_type.name
        and matches(raw_order.get("price"), order.price)
        and matches(raw_order.get("amount"), order.amount)
    )


def _filter_untracked_orders(raw_orders, in_flight_orders: dict, trading_pairs: Optional[List[str]]) -> List[dict]:
    """Keep the orders listed by the exchange that aren't among Hummingbot's in-flight orders."""
    tracked_ids = set()
    orders_being_placed = []
    for client_order_id, order in in_flight_orders.items():
        tracked_ids |= _order_ids(client_order_id, order.exchange_order_id)
        if not order.exchange_order_id and not order.is_done:
            orders_being_placed.append(order)

    untracked = []
    for raw_order in raw_orders or []:
        if not isinstance(raw_order, dict):
            continue
        if trading_pairs and raw_order.get("trading_pair") not in trading_pairs:
            continue
        if tracked_ids & _order_ids(raw_order.get("client_order_id"), raw_order.get("exchange_order_id")):
            continue
        placing = next((order for order in orders_being_placed if _is_same_order(raw_order, order)), None)
        if placing is not None:
            orders_being_placed.remove(placing)
            continue
        untracked.append(raw_order)
    return untracked


async def _list_exchange_open_orders(connector, trading_pairs: Optional[List[str]]) -> List[dict]:
    """Call the connector's get_all_open_orders, leaving out trading pairs that the exchange doesn't have."""
    try:
        return await connector.get_all_open_orders(trading_pairs=trading_pairs)
    except KeyError:
        if not trading_pairs or not connector.trading_pair_symbol_map_ready():
            raise
        known_pairs = []
        for trading_pair in trading_pairs:
            try:
                await connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
                known_pairs.append(trading_pair)
            except KeyError:
                pass
        if len(known_pairs) == len(trading_pairs):
            raise
        return await connector.get_all_open_orders(trading_pairs=known_pairs) if known_pairs else []


async def _fetch_untracked_exchange_open_orders(connector, account_name: str, connector_name: str,
                                                trading_pairs: Optional[List[str]]) -> _ExchangeOpenOrders:
    """Fetch the open orders from the exchange. Errors are returned in the result instead of raised."""
    try:
        in_flight_orders = dict(connector.in_flight_orders)
        raw_orders = await asyncio.wait_for(_list_exchange_open_orders(connector, trading_pairs),
                                            timeout=EXCHANGE_OPEN_ORDERS_TIMEOUT)
        in_flight_orders.update(connector.in_flight_orders)
        return _ExchangeOpenOrders(time.monotonic(), _filter_untracked_orders(raw_orders, in_flight_orders, trading_pairs))
    except asyncio.TimeoutError:
        error = f"Timed out fetching exchange open orders after {EXCHANGE_OPEN_ORDERS_TIMEOUT}s"
    except Exception as e:
        error = f"Failed to fetch exchange open orders: {type(e).__name__}: {e}"[:300]
    logger.warning(f"{account_name}/{connector_name}: {error}")
    return _ExchangeOpenOrders(time.monotonic(), [], error)


async def _get_untracked_exchange_open_orders(connector, account_name: str, connector_name: str,
                                              trading_pairs: Optional[List[str]]) -> Optional[_ExchangeOpenOrders]:
    """
    Open orders listed live by the exchange that Hummingbot isn't tracking, e.g. orders placed on the
    exchange's website or app. Cached for a few seconds to spare the rate limits shared with the bots.

    Returns None when the connector can't list them, or can't without trading pairs and none are given.
    """
    if not callable(getattr(connector, "get_all_open_orders", None)):
        return None
    if not trading_pairs and not getattr(connector, "supports_all_open_orders_without_pair", False):
        return None

    now = time.monotonic()
    for key, task in list(_exchange_open_orders_tasks.items()):
        if task.done() and (task.cancelled() or now - task.result().fetched_at > EXCHANGE_OPEN_ORDERS_CACHE_TTL):
            del _exchange_open_orders_tasks[key]

    key = (account_name, connector_name, id(connector), tuple(sorted(set(trading_pairs or []))))
    if key not in _exchange_open_orders_tasks:
        _exchange_open_orders_tasks[key] = asyncio.create_task(
            _fetch_untracked_exchange_open_orders(connector, account_name, connector_name, trading_pairs)
        )
    return await asyncio.shield(_exchange_open_orders_tasks[key])


def _standardize_exchange_order_response(raw_order: dict, account_name: str, connector_name: str) -> dict:
    """Convert an open order listed by the exchange to the format of _standardize_in_flight_order_response."""
    exchange_order_id = str(raw_order.get("exchange_order_id") or "")
    client_order_id = str(raw_order.get("client_order_id") or "")
    created_at = _to_iso_timestamp(raw_order.get("created_at"))
    return {
        "order_id": client_order_id or exchange_order_id,
        "account_name": account_name,
        "connector_name": connector_name,
        "trading_pair": raw_order.get("trading_pair"),
        "trade_type": str(raw_order.get("trade_type") or "").upper(),
        "order_type": str(raw_order.get("order_type") or "").upper(),
        "amount": float(raw_order.get("amount") or 0),
        "price": float(raw_order["price"]) if raw_order.get("price") else None,
        "status": str(raw_order.get("status") or "OPEN").upper(),
        "filled_amount": float(raw_order.get("filled_amount") or 0),
        "average_fill_price": None,
        "fee_paid": None,
        "fee_currency": None,
        "created_at": created_at,
        "updated_at": created_at,
        "exchange_order_id": exchange_order_id or None,
        "error_message": None,
        "source": "exchange",
        "_cursor_id": f"{account_name}:{connector_name}:exchange:{exchange_order_id or client_order_id}",
    }


def _standardize_in_flight_order_response(order, account_name: str, connector_name: str) -> dict:
    """
    Convert a Hummingbot InFlightOrder to standardized format matching the orders search response.

    Args:
        order: Hummingbot InFlightOrder instance
        account_name: Name of the account
        connector_name: Name of the connector

    Returns:
        Dictionary with standardized order format
    """
    # Map OrderState to status strings
    from hummingbot.core.data_type.in_flight_order import OrderState

    status_mapping = {
        OrderState.PENDING_CREATE: "SUBMITTED",
        OrderState.OPEN: "OPEN",
        OrderState.PENDING_CANCEL: "PENDING_CANCEL",  # Cancellation in progress
        OrderState.CANCELED: "CANCELLED",
        OrderState.PARTIALLY_FILLED: "PARTIALLY_FILLED",
        OrderState.FILLED: "FILLED",
        OrderState.FAILED: "FAILED",
        OrderState.PENDING_APPROVAL: "SUBMITTED",
        OrderState.APPROVED: "SUBMITTED",
        OrderState.CREATED: "SUBMITTED",
        OrderState.COMPLETED: "FILLED",
    }

    # Get status string
    status = status_mapping.get(order.current_state, "SUBMITTED")

    # Convert timestamps to ISO format
    from datetime import datetime, timezone

    created_at = datetime.fromtimestamp(order.creation_timestamp, tz=timezone.utc).isoformat()
    updated_at = datetime.fromtimestamp(
        getattr(order, "last_update_timestamp", order.creation_timestamp), tz=timezone.utc
    ).isoformat()

    return {
        "order_id": order.client_order_id,
        "account_name": account_name,
        "connector_name": connector_name,
        "trading_pair": order.trading_pair,
        "trade_type": order.trade_type.name,
        "order_type": order.order_type.name,
        "amount": float(order.amount) if order.amount and not math.isnan(float(order.amount)) else 0,
        "price": float(order.price) if order.price and not math.isnan(float(order.price)) else None,
        "status": status,
        "filled_amount": float(getattr(order, "executed_amount_base", 0) or 0) if not math.isnan(float(getattr(order, "executed_amount_base", 0) or 0)) else 0,
        "average_fill_price": float(getattr(order, "last_executed_price", 0)) if getattr(order, "last_executed_price", None) and not math.isnan(float(getattr(order, "last_executed_price", 0))) else None,
        "fee_paid": float(getattr(order, "cumulative_fee_paid_quote", 0)) if getattr(order, "cumulative_fee_paid_quote", None) and not math.isnan(float(getattr(order, "cumulative_fee_paid_quote", 0))) else None,
        "fee_currency": None,  # InFlightOrder doesn't store fee currency directly
        "created_at": created_at,
        "updated_at": updated_at,
        "exchange_order_id": order.exchange_order_id,
        "error_message": None,  # InFlightOrder doesn't store error messages
        "source": "hummingbot",
    }
