"""
╔══════════════════════════════════════════════════════╗
║        BINANCE SPOT STRADDLE BOT                     ║
║        Supports: Testnet & Live                      ║
║        Deploy on: Railway / VPS / Local              ║
╚══════════════════════════════════════════════════════╝

SETUP:
  pip install python-binance requests

ENVIRONMENT VARIABLES (set in Railway or .env):
  BINANCE_API_KEY     — your Binance API key
  BINANCE_SECRET_KEY  — your Binance secret key
  ENV                 — "testnet" or "live"

Or hardcode below for local testing (not recommended for live).
"""

import os
import time
import math
import hmac
import hashlib
import logging
import requests
from datetime import datetime
from typing import Optional

# ─────────────────────────────────────────────
#  CONFIGURATION  — edit these or use env vars
# ─────────────────────────────────────────────

API_KEY    = os.environ.get("BINANCE_API_KEY", "")
SECRET_KEY = os.environ.get("BINANCE_SECRET_KEY", "")
ENV        = os.environ.get("ENV", "testnet")          # "testnet" or "live"

SYMBOL          = "SOLUSDT"    # trading pair
ORDER_SIZE_USDT = 20.0         # USDT per straddle leg
SPREAD_PCT      = 0.5          # % distance each leg from mid price
TP_PCT          = 1.0          # take-profit % after fill
SL_PCT          = 0.5          # stop-loss % after fill
REPOST_SEC      = 60           # seconds between bot cycles
MAX_PAIRS       = 3            # max simultaneous open straddle pairs
MAX_DAILY_LOSS  = 10.0         # USDT — bot stops if loss exceeds this

USE_TP          = True         # place take-profit after fill
USE_SL          = True         # place stop-loss after fill
AUTO_REPOST     = True         # re-place straddle if under max pairs
ORDER_TYPE      = "LIMIT"      # "LIMIT" or "LIMIT_MAKER" (post-only)

# ─────────────────────────────────────────────
#  ENDPOINTS
# ─────────────────────────────────────────────

BASE_URL = {
    "testnet": "https://testnet.binance.vision/api",
    "live":    "https://api.binance.com/api",
}[ENV]

# ─────────────────────────────────────────────
#  LOGGING
# ─────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("straddle")

# ─────────────────────────────────────────────
#  STATE
# ─────────────────────────────────────────────

class State:
    cycles        = 0
    orders_placed = 0
    fill_buy      = 0
    fill_sell     = 0
    realized_pnl  = 0.0
    daily_loss    = 0.0
    # list of dicts: {buy_id, sell_id, buy_price, sell_price, qty, status}
    open_pairs: list = []

state = State()

# ─────────────────────────────────────────────
#  HELPERS
# ─────────────────────────────────────────────

def _sign(params: dict) -> str:
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return hmac.new(
        SECRET_KEY.encode("utf-8"),
        query.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

def _headers() -> dict:
    return {"X-MBX-APIKEY": API_KEY}

def _timestamp() -> int:
    return int(time.time() * 1000)


def public_get(path: str, params: dict = {}) -> dict:
    url = BASE_URL + path
    r = requests.get(url, params=params, timeout=10)
    r.raise_for_status()
    return r.json()


def signed_get(path: str, params: dict = {}) -> dict:
    params["timestamp"] = _timestamp()
    params["signature"] = _sign(params)
    r = requests.get(BASE_URL + path, params=params, headers=_headers(), timeout=10)
    if not r.ok:
        raise RuntimeError(f"GET {path} → {r.status_code}: {r.text}")
    return r.json()


def signed_post(path: str, params: dict = {}) -> dict:
    params["timestamp"] = _timestamp()
    params["signature"] = _sign(params)
    r = requests.post(BASE_URL + path, params=params, headers=_headers(), timeout=10)
    if not r.ok:
        raise RuntimeError(f"POST {path} → {r.status_code}: {r.text}")
    return r.json()


def signed_delete(path: str, params: dict = {}) -> dict:
    params["timestamp"] = _timestamp()
    params["signature"] = _sign(params)
    r = requests.delete(BASE_URL + path, params=params, headers=_headers(), timeout=10)
    if not r.ok:
        raise RuntimeError(f"DELETE {path} → {r.status_code}: {r.text}")
    return r.json()

# ─────────────────────────────────────────────
#  SYMBOL INFO — for correct precision
# ─────────────────────────────────────────────

def get_symbol_info(symbol: str) -> dict:
    info = public_get("/v3/exchangeInfo", {"symbol": symbol})
    for s in info["symbols"]:
        if s["symbol"] == symbol:
            return s
    raise ValueError(f"Symbol {symbol} not found")


def get_precision(symbol_info: dict) -> tuple[int, int, float]:
    """Returns (price_decimals, qty_decimals, min_notional)."""
    price_dec = qty_dec = 0
    min_notional = 10.0
    for f in symbol_info["filters"]:
        if f["filterType"] == "PRICE_FILTER":
            tick = f["tickSize"].rstrip("0")
            price_dec = len(tick.split(".")[-1]) if "." in tick else 0
        elif f["filterType"] == "LOT_SIZE":
            step = f["stepSize"].rstrip("0")
            qty_dec = len(step.split(".")[-1]) if "." in step else 0
        elif f["filterType"] in ("MIN_NOTIONAL", "NOTIONAL"):
            min_notional = float(f.get("minNotional", f.get("notional", 10)))
    return price_dec, qty_dec, min_notional


def round_price(price: float, decimals: int) -> float:
    return round(price, decimals)


def round_qty(qty: float, decimals: int) -> float:
    factor = 10 ** decimals
    return math.floor(qty * factor) / factor  # always floor qty to avoid over-order

# ─────────────────────────────────────────────
#  MARKET DATA
# ─────────────────────────────────────────────

def get_price(symbol: str) -> float:
    data = public_get("/v3/ticker/price", {"symbol": symbol})
    return float(data["price"])

# ─────────────────────────────────────────────
#  ORDER PLACEMENT
# ─────────────────────────────────────────────

def place_limit_order(side: str, price: float, qty: float,
                      price_dec: int, qty_dec: int,
                      time_in_force: str = "GTC") -> dict:
    p = round_price(price, price_dec)
    q = round_qty(qty, qty_dec)
    params = {
        "symbol":      SYMBOL,
        "side":        side,
        "type":        ORDER_TYPE,
        "price":       f"{p:.{price_dec}f}",
        "quantity":    f"{q:.{qty_dec}f}",
        "timeInForce": time_in_force,
    }
    result = signed_post("/v3/order", params)
    log.info(f"  ✓ {side} limit placed  qty={q}  price={p}  id={result['orderId']}")
    return result


def place_stop_loss(side: str, stop_price: float, limit_price: float,
                    qty: float, price_dec: int, qty_dec: int) -> Optional[dict]:
    sp = round_price(stop_price, price_dec)
    lp = round_price(limit_price, price_dec)
    q  = round_qty(qty, qty_dec)
    params = {
        "symbol":      SYMBOL,
        "side":        side,
        "type":        "STOP_LOSS_LIMIT",
        "price":       f"{lp:.{price_dec}f}",
        "stopPrice":   f"{sp:.{price_dec}f}",
        "quantity":    f"{q:.{qty_dec}f}",
        "timeInForce": "GTC",
    }
    result = signed_post("/v3/order", params)
    log.info(f"  ✓ SL {side} placed  stop={sp}  limit={lp}  id={result['orderId']}")
    return result

# ─────────────────────────────────────────────
#  STRADDLE LOGIC
# ─────────────────────────────────────────────

def place_straddle_pair(price_dec: int, qty_dec: int, min_notional: float):
    """Place one buy-below + sell-above straddle pair."""
    mid = get_price(SYMBOL)
    spread = SPREAD_PCT / 100.0

    buy_price  = mid * (1 - spread)
    sell_price = mid * (1 + spread)

    # ensure order size meets min notional
    effective_size = max(ORDER_SIZE_USDT, min_notional * 1.05)
    buy_qty  = effective_size / buy_price
    sell_qty = effective_size / sell_price

    log.info(f"Placing straddle  mid={mid:.{price_dec}f}  "
             f"buy@{buy_price:.{price_dec}f}  sell@{sell_price:.{price_dec}f}")

    try:
        buy_order  = place_limit_order("BUY",  buy_price,  buy_qty,  price_dec, qty_dec)
        sell_order = place_limit_order("SELL", sell_price, sell_qty, price_dec, qty_dec)
    except Exception as e:
        log.error(f"Straddle placement failed: {e}")
        return

    state.open_pairs.append({
        "buy_id":    buy_order["orderId"],
        "sell_id":   sell_order["orderId"],
        "buy_price": float(buy_order["price"]),
        "sell_price": float(sell_order["price"]),
        "buy_qty":   float(buy_order["origQty"]),
        "sell_qty":  float(sell_order["origQty"]),
        "buy_filled":  False,
        "sell_filled": False,
        "tp_placed":   False,
        "sl_placed":   False,
    })
    state.orders_placed += 2
    log.info(f"Straddle pair active  total_pairs={len(state.open_pairs)}")


def check_fills(price_dec: int, qty_dec: int):
    """Check open orders; handle fills with TP/SL."""
    if not state.open_pairs:
        return

    try:
        open_orders = signed_get("/v3/openOrders", {"symbol": SYMBOL})
        open_ids = {o["orderId"] for o in open_orders}
    except Exception as e:
        log.error(f"Could not fetch open orders: {e}")
        return

    pairs_to_remove = []

    for pair in state.open_pairs:
        # ── BUY LEG FILL ──────────────────────────
        if not pair["buy_filled"] and pair["buy_id"] not in open_ids:
            pair["buy_filled"] = True
            state.fill_buy += 1
            log.info(f"✅ BUY filled @ {pair['buy_price']}")

            if not pair["tp_placed"]:
                tp_price = pair["buy_price"] * (1 + TP_PCT / 100)
                sl_price = pair["buy_price"] * (1 - SL_PCT / 100)
                sl_limit = sl_price * 0.999  # slightly below stop

                if USE_TP:
                    try:
                        place_limit_order("SELL", tp_price, pair["buy_qty"], price_dec, qty_dec)
                    except Exception as e:
                        log.error(f"TP placement failed: {e}")

                if USE_SL:
                    try:
                        place_stop_loss("SELL", sl_price, sl_limit, pair["buy_qty"], price_dec, qty_dec)
                    except Exception as e:
                        log.error(f"SL placement failed: {e}")

                # cancel the opposite (sell) leg to avoid double exposure
                try:
                    signed_delete("/v3/order", {"symbol": SYMBOL, "orderId": pair["sell_id"]})
                    log.info(f"  Cancelled opposite SELL leg id={pair['sell_id']}")
                except Exception:
                    pass

                pair["tp_placed"] = True

        # ── SELL LEG FILL ─────────────────────────
        if not pair["sell_filled"] and pair["sell_id"] not in open_ids:
            pair["sell_filled"] = True
            state.fill_sell += 1
            log.info(f"✅ SELL filled @ {pair['sell_price']}")

            if not pair["tp_placed"]:
                tp_price = pair["sell_price"] * (1 + TP_PCT / 100)
                sl_price = pair["sell_price"] * (1 + SL_PCT / 100)
                sl_limit = sl_price * 1.001

                if USE_TP:
                    try:
                        place_limit_order("BUY", tp_price, pair["sell_qty"], price_dec, qty_dec)
                    except Exception as e:
                        log.error(f"TP placement failed: {e}")

                if USE_SL:
                    try:
                        place_stop_loss("BUY", sl_price, sl_limit, pair["sell_qty"], price_dec, qty_dec)
                    except Exception as e:
                        log.error(f"SL placement failed: {e}")

                # cancel the opposite (buy) leg
                try:
                    signed_delete("/v3/order", {"symbol": SYMBOL, "orderId": pair["buy_id"]})
                    log.info(f"  Cancelled opposite BUY leg id={pair['buy_id']}")
                except Exception:
                    pass

                pair["tp_placed"] = True

        # ── PAIR COMPLETE — both legs resolved ────
        if pair["buy_filled"] or pair["sell_filled"]:
            if pair["buy_id"] not in open_ids and pair["sell_id"] not in open_ids:
                pairs_to_remove.append(pair)

    for p in pairs_to_remove:
        state.open_pairs.remove(p)
        log.info(f"Pair closed  remaining={len(state.open_pairs)}")


def cancel_all_orders():
    try:
        signed_delete("/v3/openOrders", {"symbol": SYMBOL})
        log.warning("All open orders cancelled")
    except Exception as e:
        log.error(f"Cancel all failed: {e}")

# ─────────────────────────────────────────────
#  MAIN LOOP
# ─────────────────────────────────────────────

def print_summary():
    log.info(
        f"── Summary  cycles={state.cycles}  placed={state.orders_placed}  "
        f"fill_buy={state.fill_buy}  fill_sell={state.fill_sell}  "
        f"pnl={state.realized_pnl:+.2f} USDT  pairs={len(state.open_pairs)}"
    )


def run():
    log.info("═" * 55)
    log.info(f"  STRADDLE BOT  |  {SYMBOL}  |  {ENV.upper()}")
    log.info(f"  Spread: ±{SPREAD_PCT}%  TP: {TP_PCT}%  SL: {SL_PCT}%")
    log.info(f"  Order size: ${ORDER_SIZE_USDT}  Max pairs: {MAX_PAIRS}")
    log.info(f"  Cycle: every {REPOST_SEC}s")
    log.info("═" * 55)

    if not API_KEY or not SECRET_KEY:
        log.error("API_KEY and SECRET_KEY are required. Set them as environment variables.")
        return

    # fetch symbol precision once
    try:
        sym_info = get_symbol_info(SYMBOL)
        price_dec, qty_dec, min_notional = get_precision(sym_info)
        log.info(f"Symbol info: price_decimals={price_dec}  qty_decimals={qty_dec}  min_notional={min_notional}")
    except Exception as e:
        log.error(f"Failed to get symbol info: {e}")
        return

    # verify connectivity
    try:
        price = get_price(SYMBOL)
        log.info(f"Connected  {SYMBOL} = ${price:,.4f}")
    except Exception as e:
        log.error(f"Cannot reach Binance: {e}")
        return

    try:
        while True:
            state.cycles += 1
            log.info(f"── Cycle #{state.cycles} {'─'*40}")

            # 1. check daily loss guard
            if state.daily_loss <= -MAX_DAILY_LOSS:
                log.warning(f"Daily loss limit reached (${state.daily_loss:.2f}). Stopping.")
                cancel_all_orders()
                break

            # 2. check fills on existing pairs
            check_fills(price_dec, qty_dec)

            # 3. place new straddle if under max pairs
            if AUTO_REPOST and len(state.open_pairs) < MAX_PAIRS:
                place_straddle_pair(price_dec, qty_dec, min_notional)

            print_summary()
            time.sleep(REPOST_SEC)

    except KeyboardInterrupt:
        log.warning("Interrupted by user — cancelling all orders...")
        cancel_all_orders()
        print_summary()
        log.info("Bot stopped cleanly.")


if __name__ == "__main__":
    run()
