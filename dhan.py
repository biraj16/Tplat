"""
adapters/dhan.py

Dhan broker adapter — wraps the official dhanhq Python library.

In the C# app, Dhan required hand-written binary WebSocket parsing
(DhanWebSocketClient.cs, ~19KB). The Python dhanhq library handles
all of that — this adapter is purely a translation/normalisation layer.

Dhan limits: 100 instruments per WebSocket connection.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Dict, List, Optional

try:
    from dhanhq import dhanhq, marketfeed
except ImportError:
    raise ImportError(
        "dhanhq library not installed. Run: pip install dhanhq"
    )

from adapters.base import BrokerAdapter
from data.models import (
    Greeks,
    OptionChainRow,
    OptionChainSnapshot,
    OptionDetails,
    OptionState,
    OiUpdate,
    Tick,
)

logger = logging.getLogger(__name__)


class DhanAdapter(BrokerAdapter):
    """
    Dhan broker adapter.

    Usage:
        adapter = DhanAdapter(client_id="...", access_token="...")
        adapter.on_tick(my_tick_handler)
        adapter.on_oi_update(my_oi_handler)
        await adapter.connect()
        await adapter.subscribe_ticks(["1333", "2885"])
        chain = await adapter.get_option_chain("NIFTY", "2025-01-16")
    """

    # Dhan exchange segment codes
    _SEGMENT_NSE_FNO = "NSE_FNO"
    _SEGMENT_NSE_EQ  = "NSE"
    _SEGMENT_IDX     = "IDX_I"

    # Dhan feed type codes
    _FEED_TICKER = marketfeed.Ticker   # LTP only
    _FEED_QUOTE  = marketfeed.Quote    # Full OHLCV

    def __init__(self, client_id: str, access_token: str) -> None:
        super().__init__()
        self._client_id     = client_id
        self._access_token  = access_token
        self._api           = dhanhq(client_id, access_token)
        self._feed: Optional[marketfeed.DhanFeed] = None
        self._subscribed:   Dict[str, str] = {}  # security_id → segment
        self._running       = False

    # ------------------------------------------------------------------
    # BrokerAdapter interface — metadata
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        return "Dhan"

    @property
    def max_ws_subscriptions(self) -> int:
        return 100

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        """
        Initialise the Dhan market feed WebSocket.
        dhanhq's DhanFeed runs its own internal loop — we wrap it here
        so the rest of the platform uses a consistent async interface.
        """
        logger.info("[DhanAdapter] Connecting to Dhan WebSocket...")

        try:
            # DhanFeed accepts the subscription list at init time.
            # We start with an empty list and add instruments after connect.
            self._feed = marketfeed.DhanFeed(
                client_id=self._client_id,
                access_token=self._access_token,
                subscription_code=self._FEED_QUOTE,
                on_message=self._on_message_raw,
                on_error=self._on_ws_error,
                on_close=self._on_ws_close,
            )
            self._running = True
            logger.info("[DhanAdapter] Connected.")
            if self._on_connect:
                self._on_connect()
        except Exception as e:
            logger.error(f"[DhanAdapter] Connection failed: {e}")
            if self._on_error:
                self._on_error(e)
            raise

    async def disconnect(self) -> None:
        self._running = False
        if self._feed:
            try:
                self._feed.close_connection()
            except Exception:
                pass
        logger.info("[DhanAdapter] Disconnected.")

    # ------------------------------------------------------------------
    # WebSocket subscriptions
    # ------------------------------------------------------------------

    async def subscribe_ticks(self, security_ids: List[str]) -> None:
        """
        Subscribe to tick feed for a list of security IDs.
        Instruments are assumed to be NSE FNO segment.
        For the underlying index, use subscribe_index() instead.
        """
        if not self._feed:
            raise RuntimeError("Not connected. Call connect() first.")

        instruments = [
            (self._SEGMENT_NSE_FNO, sid) for sid in security_ids
            if sid not in self._subscribed
        ]
        if not instruments:
            return

        try:
            self._feed.subscribe(instruments, self._FEED_QUOTE)
            for sid in security_ids:
                self._subscribed[sid] = self._SEGMENT_NSE_FNO
            logger.debug(f"[DhanAdapter] Subscribed {len(instruments)} FNO instruments")
        except Exception as e:
            logger.error(f"[DhanAdapter] subscribe_ticks failed: {e}")
            if self._on_error:
                self._on_error(e)

    async def subscribe_index(self, security_ids: List[str]) -> None:
        """Subscribe to index instruments (Nifty spot, BankNifty spot)."""
        if not self._feed:
            raise RuntimeError("Not connected. Call connect() first.")

        instruments = [
            (self._SEGMENT_IDX, sid) for sid in security_ids
            if sid not in self._subscribed
        ]
        if not instruments:
            return

        try:
            self._feed.subscribe(instruments, self._FEED_QUOTE)
            for sid in security_ids:
                self._subscribed[sid] = self._SEGMENT_IDX
            logger.debug(f"[DhanAdapter] Subscribed {len(instruments)} index instruments")
        except Exception as e:
            logger.error(f"[DhanAdapter] subscribe_index failed: {e}")
            if self._on_error:
                self._on_error(e)

    async def unsubscribe_ticks(self, security_ids: List[str]) -> None:
        """Unsubscribe instruments from tick feed (ATM window sliding)."""
        if not self._feed:
            return

        instruments = [
            (self._subscribed[sid], sid) for sid in security_ids
            if sid in self._subscribed
        ]
        if not instruments:
            return

        try:
            self._feed.unsubscribe(instruments)
            for sid in security_ids:
                self._subscribed.pop(sid, None)
            logger.debug(f"[DhanAdapter] Unsubscribed {len(instruments)} instruments")
        except Exception as e:
            logger.error(f"[DhanAdapter] unsubscribe_ticks failed: {e}")

    # ------------------------------------------------------------------
    # REST data
    # ------------------------------------------------------------------

    async def get_option_chain(
        self,
        underlying_symbol: str,
        expiry: str,
    ) -> Optional[OptionChainSnapshot]:
        """
        Fetch full option chain via Dhan REST API and normalise.
        Maps from Dhan's OptionChainResponse to our OptionChainSnapshot.
        """
        try:
            response = await asyncio.to_thread(
                self._api.option_chain,
                optionchain_flag="both",
                underlying_scrip=underlying_symbol,
                expiry_date=expiry,
            )

            if not response or response.get("status") != "success":
                logger.warning(f"[DhanAdapter] option_chain returned: {response}")
                return None

            data = response.get("data", {})
            underlying_ltp = float(data.get("last_price", 0))
            oc: dict = data.get("oc", {})

            rows: List[OptionChainRow] = []
            for strike_key, strike_data in oc.items():
                strike = float(strike_key)
                ce_data = strike_data.get("ce") or {}
                pe_data = strike_data.get("pe") or {}

                row = OptionChainRow(
                    strike_price=strike,
                    call=self._parse_option_data(ce_data),
                    put=self._parse_option_data(pe_data),
                )
                rows.append(row)

            # Sort by strike
            rows.sort(key=lambda r: r.strike_price)

            # Mark ATM
            atm_strike = min(rows, key=lambda r: abs(r.strike_price - underlying_ltp)).strike_price
            for row in rows:
                row.is_atm = row.strike_price == atm_strike
                row.call_state = self._option_state(row.strike_price, underlying_ltp, "CE")
                row.put_state  = self._option_state(row.strike_price, underlying_ltp, "PE")

            return OptionChainSnapshot(
                underlying_symbol=underlying_symbol,
                underlying_ltp=underlying_ltp,
                expiry=expiry,
                timestamp=datetime.utcnow(),
                rows=rows,
            )

        except Exception as e:
            logger.error(f"[DhanAdapter] get_option_chain failed: {e}")
            if self._on_error:
                self._on_error(e)
            return None

    async def get_expiry_list(self, underlying_symbol: str) -> List[str]:
        """Fetch available expiry dates for the underlying."""
        try:
            response = await asyncio.to_thread(
                self._api.expiry_list,
                underlying_scrip=underlying_symbol,
                instrument_type="OPTIDX",
            )
            if response and response.get("status") == "success":
                return response.get("data", [])
            return []
        except Exception as e:
            logger.error(f"[DhanAdapter] get_expiry_list failed: {e}")
            return []

    async def get_quote(self, security_id: str) -> Optional[Tick]:
        """Fetch a single quote snapshot via REST."""
        try:
            response = await asyncio.to_thread(
                self._api.quote_data,
                securities={"NSE_FNO": [int(security_id)]},
            )
            if not response or response.get("status") != "success":
                return None

            data_list = response.get("data", {}).get("NSE_FNO", [])
            if not data_list:
                return None

            d = data_list[0]
            return Tick(
                security_id=security_id,
                ltp=float(d.get("last_price", 0)),
                open=float(d.get("open", 0)),
                high=float(d.get("high", 0)),
                low=float(d.get("low", 0)),
                close=float(d.get("previous_close", 0)),
                volume=int(d.get("volume", 0)),
            )
        except Exception as e:
            logger.error(f"[DhanAdapter] get_quote failed: {e}")
            return None

    # ------------------------------------------------------------------
    # Internal — WebSocket message handling
    # ------------------------------------------------------------------

    def _on_message_raw(self, data: dict) -> None:
        """
        Raw message handler from dhanhq library.
        dhanhq already parses the binary protocol for us — we just
        translate the dict into our normalised models.
        """
        try:
            msg_type = data.get("type")

            if msg_type in ("Quote", "Ticker", "Full"):
                tick = self._parse_tick(data)
                if tick and self._on_tick:
                    self._on_tick(tick)

            elif msg_type == "OI":
                oi = self._parse_oi(data)
                if oi and self._on_oi_update:
                    self._on_oi_update(oi)

        except Exception as e:
            logger.error(f"[DhanAdapter] _on_message_raw error: {e}")

    def _on_ws_error(self, error) -> None:
        logger.error(f"[DhanAdapter] WebSocket error: {error}")
        if self._on_error:
            self._on_error(Exception(str(error)))

    def _on_ws_close(self) -> None:
        logger.warning("[DhanAdapter] WebSocket closed.")
        self._running = False

    # ------------------------------------------------------------------
    # Internal — parsing helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_tick(data: dict) -> Optional[Tick]:
        security_id = str(data.get("security_id", ""))
        if not security_id:
            return None

        return Tick(
            security_id=security_id,
            ltp=float(data.get("LTP", data.get("last_price", 0))),
            open=float(data.get("open", 0)),
            high=float(data.get("high", 0)),
            low=float(data.get("low", 0)),
            close=float(data.get("close", data.get("prev_close", 0))),
            volume=int(data.get("volume", 0)),
            last_traded_qty=int(data.get("LTQ", 0)),
            avg_trade_price=float(data.get("ATP", 0)),
            total_buy_qty=int(data.get("total_buy_qty", 0)),
            total_sell_qty=int(data.get("total_sell_qty", 0)),
            timestamp=datetime.utcnow(),
        )

    @staticmethod
    def _parse_oi(data: dict) -> Optional[OiUpdate]:
        security_id = str(data.get("security_id", ""))
        if not security_id:
            return None

        return OiUpdate(
            security_id=security_id,
            open_interest=int(data.get("OI", 0)),
            timestamp=datetime.utcnow(),
        )

    @staticmethod
    def _parse_option_data(d: dict) -> OptionDetails:
        greeks_raw = d.get("greeks") or {}
        return OptionDetails(
            security_id=str(d.get("securityId", d.get("security_id", ""))),
            ltp=float(d.get("last_price", 0)),
            previous_close=float(d.get("previous_close_price", d.get("previous_close", 0))),
            iv=float(d.get("implied_volatility", 0)),
            oi=int(d.get("oi", d.get("open_interest", 0))),
            previous_oi=int(d.get("previous_oi", 0)),
            volume=int(d.get("volume", 0)),
            greeks=Greeks(
                delta=float(greeks_raw.get("delta", 0)),
                gamma=float(greeks_raw.get("gamma", 0)),
                theta=float(greeks_raw.get("theta", 0)),
                vega=float(greeks_raw.get("vega", 0)),
            ),
        )

    @staticmethod
    def _option_state(strike: float, spot: float, option_type: str) -> OptionState:
        diff = strike - spot
        atm_tolerance = spot * 0.002  # 0.2% tolerance for ATM

        if abs(diff) <= atm_tolerance:
            return OptionState.ATM
        if option_type == "CE":
            return OptionState.OTM if diff > 0 else OptionState.ITM
        else:  # PE
            return OptionState.OTM if diff < 0 else OptionState.ITM
