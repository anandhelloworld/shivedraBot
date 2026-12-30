import json
import os
import time
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

load_dotenv()

BASE_URL = "https://api.sharkexchange.in"
SYMBOL = os.getenv("SHARK_SYMBOL", "BTCUSDT").upper()
INTERVAL = os.getenv("INTERVAL", "1h").strip().lower()
# Interval -> minutes. Testing is quicker on a small one (5m or 15m).
INTERVAL_MINUTES = {
    "1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30,
    "1h": 60, "2h": 120, "4h": 240,
}
ATR_PERIOD = int(os.getenv("ATR_PERIOD", "10"))
MULTIPLIER = float(os.getenv("ST_MULTIPLIER", "3"))
# How many seconds before the candle closes the provisional check runs.
EARLY_BEFORE_SEC = int(os.getenv("EARLY_BEFORE_SEC", "300"))
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "15"))
PRICE_TYPE = os.getenv("PRICE_TYPE", "MARK_PRICE").strip().upper()
KLINE_URL = f"{BASE_URL}/v1/market/klines?priceType={PRICE_TYPE}"
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_IDS = [x.strip() for x in os.getenv("TELEGRAM_CHAT_IDS", "").split(",") if x.strip()]
TZ = ZoneInfo(os.getenv("DISPLAY_TIMEZONE", "Asia/Kolkata"))
# Crypto moves in whole dollars, so 2 decimals is enough for BTC.
PRICE_DECIMALS = int(os.getenv("PRICE_DECIMALS", "2"))

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("chatu-btc-alerts")
session = requests.Session()
session.headers.update({"Content-Type": "application/json", "User-Agent": "Chatu-ST-Alerts/1.0"})

STATE_FILE = os.getenv("STATE_FILE", "alert_state_btc.json")


def bar_ms():
    if INTERVAL not in INTERVAL_MINUTES:
        raise SystemExit(f"INTERVAL must be one of {sorted(INTERVAL_MINUTES)}")
    return INTERVAL_MINUTES[INTERVAL] * 60 * 1000


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def telegram_send(message, delivered=None):
    """Send to every chat not already in `delivered` (updated in place).
    Returns True once all chats have the message."""
    delivered = [] if delivered is None else delivered
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for chat_id in CHAT_IDS:
        if chat_id in delivered:
            continue
        try:
            r = session.post(url, json={"chat_id": chat_id, "text": message}, timeout=15)
            payload = r.json()
            if not payload.get("ok"):
                log.error("Telegram rejected chat ending %s: HTTP %s %s",
                          chat_id[-4:], r.status_code, payload.get("description"))
                continue
            delivered.append(chat_id)
        except (requests.RequestException, ValueError) as e:
            # Do not log the exception text: it can contain the URL with the bot token.
            log.error("Telegram delivery failed for chat ending %s: %s", chat_id[-4:], type(e).__name__)
    return all(chat_id in delivered for chat_id in CHAT_IDS)


def fetch_klines():
    payload = {"pair": SYMBOL, "interval": INTERVAL, "limit": 250}
    r = session.post(KLINE_URL, json=payload, timeout=20)
    r.raise_for_status()
    data = r.json()
    # Shark docs show a raw array. Handle a data wrapper too, if returned.
    if isinstance(data, dict):
        data = data.get("data", data.get("result", []))
    if not isinstance(data, list) or len(data) < ATR_PERIOD + 5:
        raise RuntimeError(f"Unexpected/insufficient kline response: {str(data)[:400]}")
    candles = []
    for item in data:
        try:
            candles.append({
                "start": int(item.get("startTime", item.get("openTime"))),
                "open": float(item["open"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "close": float(item["close"]),
                "end": int(item.get("endTime", 0)),
            })
        except (TypeError, ValueError, KeyError):
            continue
    candles.sort(key=lambda x: x["start"])
    if len(candles) < ATR_PERIOD + 5:
        raise RuntimeError("Kline response did not contain enough valid OHLC candles.")
    return candles


def supertrend(candles):
    """TradingView ta.supertrend-style bands/direction. direction: -1 up, +1 down."""
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]
    closes = [c["close"] for c in candles]
    tr = [highs[0] - lows[0]]
    for i in range(1, len(candles)):
        tr.append(max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        ))

    # Wilder's RMA, matching the ATR smoothing used by TradingView.
    atr = [None] * len(candles)
    if len(candles) <= ATR_PERIOD:
        raise RuntimeError("Not enough candles to calculate ATR.")
    atr[ATR_PERIOD - 1] = sum(tr[:ATR_PERIOD]) / ATR_PERIOD
    for i in range(ATR_PERIOD, len(candles)):
        atr[i] = (atr[i - 1] * (ATR_PERIOD - 1) + tr[i]) / ATR_PERIOD

    final_upper = [None] * len(candles)
    final_lower = [None] * len(candles)
    direction = [None] * len(candles)
    st = [None] * len(candles)

    for i in range(ATR_PERIOD - 1, len(candles)):
        hl2 = (highs[i] + lows[i]) / 2
        basic_upper = hl2 + MULTIPLIER * atr[i]
        basic_lower = hl2 - MULTIPLIER * atr[i]

        if i == ATR_PERIOD - 1:
            final_upper[i] = basic_upper
            final_lower[i] = basic_lower
            direction[i] = 1 if closes[i] <= basic_upper else -1
        else:
            prev_close = closes[i - 1]
            final_upper[i] = (
                basic_upper if basic_upper < final_upper[i - 1] or prev_close > final_upper[i - 1]
                else final_upper[i - 1]
            )
            final_lower[i] = (
                basic_lower if basic_lower > final_lower[i - 1] or prev_close < final_lower[i - 1]
                else final_lower[i - 1]
            )
            if direction[i - 1] == 1:
                direction[i] = -1 if closes[i] > final_upper[i] else 1
            else:
                direction[i] = 1 if closes[i] < final_lower[i] else -1

        st[i] = final_lower[i] if direction[i] == -1 else final_upper[i]

    valid = [i for i, d in enumerate(direction) if d is not None]
    if len(valid) < 2:
        raise RuntimeError("Supertrend calculation did not produce enough values.")
    last = valid[-1]
    prev = valid[-2]
    return {
        "direction": direction[last],
        "previous_direction": direction[prev],
        "st": st[last],
        "previous_st": st[prev],
    }


def direction_name(direction):
    return "BUY" if direction == -1 else "SELL"


def fmt_price(value):
    return f"{value:,.{PRICE_DECIMALS}f}"


def format_time(epoch_ms):
    return datetime.fromtimestamp(epoch_ms / 1000, timezone.utc).astimezone(TZ).strftime("%d-%b-%Y %I:%M %p %Z")


def main():
    if not TELEGRAM_TOKEN or not CHAT_IDS:
        raise SystemExit("Missing Telegram setup. Run the token cell first.")
    period_ms = bar_ms()
    if not 0 < EARLY_BEFORE_SEC < period_ms / 1000:
        raise SystemExit(f"EARLY_BEFORE_SEC must be between 1 and {int(period_ms / 1000) - 1} for interval {INTERVAL}.")
    if PRICE_TYPE not in ("MARK_PRICE", "LAST_PRICE"):
        raise SystemExit("PRICE_TYPE must be MARK_PRICE or LAST_PRICE.")
    state = load_state()
    log.info("Chatu BTC engine started | %s | %s | Supertrend %s,%s | early %ss before close",
             SYMBOL, INTERVAL, ATR_PERIOD, MULTIPLIER, EARLY_BEFORE_SEC)
    telegram_send(
        f"🟢 Chatu BTC Supertrend Engine ONLINE\n"
        f"Source: Shark Exchange ({PRICE_TYPE})\n"
        f"Symbol: {SYMBOL} | TF: {INTERVAL} | Supertrend: {ATR_PERIOD},{MULTIPLIER}\n"
        f"Early check: {EARLY_BEFORE_SEC}s before close\n"
        f"Message only on a Supertrend flip — no orders will be placed."
    )

    while True:
        try:
            candles = fetch_klines()
            now_ms = int(time.time() * 1000)
            current = candles[-1]
            # Require the last returned candle to be the currently forming one.
            current_start = (now_ms // period_ms) * period_ms
            if current["start"] != current_start:
                log.warning("Latest API candle is not the current one. API latest=%s, current=%s",
                            current["start"], current_start)
                time.sleep(POLL_SECONDS)
                continue

            elapsed_sec = (now_ms - current_start) / 1000
            remaining_sec = period_ms / 1000 - elapsed_sec
            key = str(current["start"])
            result = supertrend(candles)
            current_dir = result["direction"]
            previous_dir = result["previous_direction"]
            current_side = direction_name(current_dir)
            record = state.get(key, {})

            # Provisional: the candle is still open, so this can still reverse.
            if remaining_sec <= EARLY_BEFORE_SEC and not record.get("early_sent"):
                if current_dir != previous_dir:
                    msg = (
                        f"⚠️ PROVISIONAL {current_side} — {SYMBOL}\n"
                        f"Shark Exchange | {INTERVAL} Supertrend {ATR_PERIOD},{MULTIPLIER}\n"
                        f"Current price: {fmt_price(current['close'])}\n"
                        f"Supertrend: {fmt_price(result['st'])}\n"
                        f"Candle: {format_time(current['start'])}\n"
                        f"⏳ Candle is still open. Signal can reverse before close."
                    )
                    delivered = record.setdefault("early_chats", [])
                    record["early_sent"] = telegram_send(msg, delivered)
                    if delivered:
                        record["early_side"] = current_side
                        log.info("Provisional %s sent for candle %s", current_side, key)

            # Final: only once the API has moved on to a new candle, so candles[-2]
            # is the completed one.
            if len(candles) >= 3 and candles[-2]["start"] == current_start - period_ms:
                closed_candle = candles[-2]
                closed_key = str(closed_candle["start"])
                closed_result = supertrend(candles[:-1])
                final_side = direction_name(closed_result["direction"])
                closed_record = state.get(closed_key, {})
                if not closed_record.get("final_sent"):
                    early_side = closed_record.get("early_side")
                    if early_side:
                        status = "✅ CONFIRMED" if early_side == final_side else "❌ CANCELLED"
                        msg = (
                            f"{status} — {SYMBOL} {final_side}\n"
                            f"Shark Exchange | {INTERVAL} Supertrend {ATR_PERIOD},{MULTIPLIER}\n"
                            f"Close: {fmt_price(closed_candle['close'])}\n"
                            f"Supertrend: {fmt_price(closed_result['st'])}\n"
                            f"Candle closed: {format_time(closed_candle['start'] + period_ms)}\n"
                            f"Early alert: {early_side}"
                        )
                    elif closed_result["direction"] != closed_result["previous_direction"]:
                        msg = (
                            f"📌 FINAL {final_side} — {SYMBOL}\n"
                            f"Shark Exchange | {INTERVAL} Supertrend {ATR_PERIOD},{MULTIPLIER}\n"
                            f"Close: {fmt_price(closed_candle['close'])}\n"
                            f"Supertrend: {fmt_price(closed_result['st'])}\n"
                            f"Candle closed: {format_time(closed_candle['start'] + period_ms)}\n"
                            f"No provisional alert was sent."
                        )
                    else:
                        msg = None
                    if msg:
                        delivered = closed_record.setdefault("final_chats", [])
                        closed_record["final_sent"] = telegram_send(msg, delivered)
                        closed_record["final_side"] = final_side
                        state[closed_key] = closed_record
                        if delivered:
                            log.info("Final %s message sent for candle %s", final_side, closed_key)

            state[key] = record
            # Keep the file small: only the most recent candles.
            state = {k: state[k] for k in sorted(state, key=int)[-96:]}
            save_state(state)
        except requests.HTTPError as e:
            body = e.response.text[:500] if e.response is not None else str(e)
            log.error("Shark API HTTP error: %s", body)
        except Exception:
            log.exception("Engine loop error")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
