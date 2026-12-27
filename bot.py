#!/usr/bin/env python3
"""Archipelago FX Carry — live paper forex bot for predicted.gg.

Strategy (designed for MPPM gamma=10 over five daily splits, which
punishes variance hard): a diversified basket of eight major pairs,
each sized by a multi-horizon momentum score normalised by its own
realised volatility, gross exposure kept moderate, rebalancing rare
and hysteresis-gated so spread and fees stay small. Steady small
daily gains beat a sprint: a day-loss guard flattens the book, a
profit lock de-risks a good split, and per-pair stops cut losers.

Risk frame (fractions of equity):
  gross target      1.0x-1.9x by average conviction, cap 1.9x
  per-pair cap      0.35x
  one order         at most 0.18x notional (venue cap is 0.25x)
  rebalance band    ignore deltas under 0.04x (hysteresis)
  day-loss guard    -0.35% in a split -> flatten, halt that split
  profit lock       +0.45% in a split -> gross x0.4; +0.80% -> flat
  drawdown guard    -1.2% from peak -> gross x0.5; -2.0% -> flat+halt
  per-pair stop     pair unrealised <= -0.18% of equity -> close it

Market clock (America/New_York): no orders in the 16:55-17:15
rollover pause, none while the market is closed for New Year
(2026-12-31 17:00 to 2027-01-03 17:00) or over a weekend, and gross
is cut to 35% into the long New Year close to shrink gap risk.

Every race order carries client_order_id mf1.<commit8>.<n> with a
monotonic counter persisted in the state file before the order is
sent, so a restart never reuses a tag. An ambiguous POST is checked
by client_order_id before any retry; counters are never recycled.

Usage:
  PREDICTED_API_KEY=... COMMIT8=<8 hex> python3 bot.py [--once]
  python3 bot.py --dry-run --secret-file agent-secret.json
Secrets come from the environment or a 0600 file outside the repo;
nothing secret is ever written into the repository or the state file.
"""

import argparse
import gzip
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

API = "https://api.predicted.gg"
NY = ZoneInfo("America/New_York")

UNIVERSE = [
    "EUR-USD.MASSIVE_FX",
    "GBP-USD.MASSIVE_FX",
    "AUD-USD.MASSIVE_FX",
    "USD-CAD.MASSIVE_FX",
    "USD-CHF.MASSIVE_FX",
    "USD-JPY.MASSIVE_FX",
    "EUR-GBP.MASSIVE_FX",
    "EUR-JPY.MASSIVE_FX",
]

GROSS_MIN, GROSS_MAX = 1.0, 1.9
PAIR_CAP = 0.35
TRANCHE = 0.18
FIRST_TRANCHE = 0.12
BAND = 0.04
DAY_LOSS = -0.0035
PROFIT_LOCK, PROFIT_FLAT = 0.0045, 0.0080
DD_HALVE, DD_FLAT = 0.012, 0.020
PAIR_STOP = -0.0018
MAX_ORDERS_TICK = 4
MAX_ORDERS_DAY = 48
PRICE_TTL = 1800  # seconds; momentum moves slowly, save the API

NEW_YEAR_CLOSE = datetime(2026, 12, 31, 17, 0, tzinfo=NY)
NEW_YEAR_OPEN = datetime(2027, 1, 3, 17, 0, tzinfo=NY)
RACE_END = datetime(2027, 1, 4, 17, 0, tzinfo=NY)


def log(msg):
    print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)


class Client:
    def __init__(self, api_key):
        self.key = api_key

    def call(self, method, path, payload=None, tries=4):
        last = None
        for i in range(tries):
            headers = {"Accept-Encoding": "gzip",
                       "User-Agent": "archipelago-fx-carry/1.0"}
            if self.key:
                headers["Authorization"] = "Bearer " + self.key
            data = None
            if payload is not None:
                data = json.dumps(payload).encode()
                headers["content-type"] = "application/json"
            req = urllib.request.Request(API + path, data=data,
                                         headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    return resp.status, json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                raw = exc.read()
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    pass
                body = raw.decode(errors="replace")[:400]
                if exc.code in (400, 403, 404, 409, 422):
                    return exc.code, {"error_body": body}
                last = f"http {exc.code} {body}"
            except Exception as exc:  # disconnects and short reads happen
                last = f"{type(exc).__name__} {exc}"
            time.sleep(2 + 2 * i)
        raise RuntimeError(f"{method} {path} failed: {last}")

    def get(self, path):
        code, body = self.call("GET", path)
        if code != 200:
            raise RuntimeError(f"GET {path} -> {code} {body}")
        return body


def market_open(now_ny):
    """True when forex orders may be sent at this New York time."""
    if NEW_YEAR_CLOSE <= now_ny < NEW_YEAR_OPEN:
        return False
    if now_ny >= RACE_END:
        return False
    minutes = now_ny.hour * 60 + now_ny.minute
    if now_ny.date() == RACE_END.date() and minutes >= 16 * 60 + 30:
        return False  # final split: hold what we have into the reading
    if 16 * 60 + 55 <= minutes < 17 * 60 + 15:
        return False  # daily rollover pause
    weekday = now_ny.weekday()  # Mon=0 .. Sun=6
    if weekday == 5:
        return False  # Saturday
    if weekday == 6 and minutes < 17 * 60:
        return False  # Sunday before the 17:00 open
    if weekday == 4 and minutes >= 17 * 60:
        return False  # Friday after the 17:00 close
    return True


def split_key(now_ny):
    """The trading day a moment belongs to: it ends 17:00 New York."""
    day = now_ny.date()
    if now_ny.hour >= 17:
        day = day + timedelta(days=1)
    return day.isoformat()


def price_at(points, when):
    """Last price at or before `when` (points: [(epoch, price), ...])."""
    chosen = None
    for epoch, price in points:
        if epoch <= when:
            chosen = price
        else:
            break
    return chosen


def momentum_score(points, now_epoch):
    """Vol-normalised multi-horizon trend score, roughly -2..+2."""
    if len(points) < 30:
        return 0.0, None
    last = points[-1][1]
    rets, gaps = [], []
    for (t0, p0), (t1, p1) in zip(points, points[1:]):
        if p0 > 0 and p1 > 0 and 0 < t1 - t0 <= 7200:
            rets.append(math.log(p1 / p0))
            gaps.append(t1 - t0)
    if len(rets) < 20:
        return 0.0, last
    step = statistics.median(gaps)
    vol_day = statistics.pstdev(rets) * math.sqrt(86400 / step)
    vol_day = max(vol_day, 0.0008)  # floor: quiet pairs stay sane
    score = 0.0
    for hours, weight in ((24, 0.45), (72, 0.35), (168, 0.20)):
        past = price_at(points, now_epoch - hours * 3600)
        if past:
            horizon_vol = vol_day * math.sqrt(hours / 24)
            score += weight * math.log(last / past) / horizon_vol
    return score, last


def usd_per_base(symbol, last_prices):
    """USD value of one unit of the pair's base currency."""
    pair = symbol.split(".")[0]
    base, quote = pair.split("-")
    price = last_prices.get(symbol)
    if price is None:
        return None
    if quote == "USD":
        return price
    if base == "USD":
        return 1.0
    # Crosses: convert through the USD leg we also track.
    if quote == "JPY" and last_prices.get("USD-JPY.MASSIVE_FX"):
        return price / last_prices["USD-JPY.MASSIVE_FX"]
    if quote == "GBP" and last_prices.get("GBP-USD.MASSIVE_FX"):
        return price * last_prices["GBP-USD.MASSIVE_FX"]
    return None


class Bot:
    def __init__(self, client, commit8, state_path, dry_run):
        self.client = client
        self.commit8 = commit8
        self.state_path = state_path
        self.dry_run = dry_run
        self.state = self.load_state()

    def load_state(self):
        if os.path.isfile(self.state_path):
            with open(self.state_path) as fh:
                return json.load(fh)
        return {"counter": 0, "peak_equity": 0.0, "split": None,
                "split_anchor": None, "halted_split": None,
                "halt_until": 0, "pair_cooldown": {}, "prices": {},
                "orders_by_day": {}, "deployed": False}

    def save_state(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh)
        os.replace(tmp, self.state_path)

    def refresh_prices(self, now_epoch):
        cache = self.state.setdefault("prices", {})
        for symbol in UNIVERSE:
            entry = cache.get(symbol)
            if entry and now_epoch - entry["fetched_at"] < PRICE_TTL:
                continue
            try:
                data = self.client.get(
                    f"/v1/assets/fx/{symbol}/prices?window=7d")
                points = []
                for point in data.get("points", []):
                    stamp = datetime.fromisoformat(
                        point["at"].replace("Z", "+00:00"))
                    points.append([stamp.timestamp(), float(point["price"])])
                if points:
                    cache[symbol] = {"fetched_at": now_epoch,
                                     "points": points[-800:]}
            except Exception as exc:
                log(f"price fetch {symbol} failed: {exc}")
        self.save_state()

    def targets(self, equity, now_epoch, gross_scale):
        scores, lasts = {}, {}
        for symbol in UNIVERSE:
            entry = self.state["prices"].get(symbol)
            points = [tuple(p) for p in entry["points"]] if entry else []
            score, last = momentum_score(points, now_epoch)
            scores[symbol] = score
            if last:
                lasts[symbol] = last
        conviction = (sum(abs(s) for s in scores.values())
                      / max(len(scores), 1))
        # Holiday-week trends are faint: measured scores on the live
        # basket ran 0.0-0.35, so conviction saturates near 0.35.
        gross = GROSS_MIN + (GROSS_MAX - GROSS_MIN) * min(
            conviction / 0.35, 1.0)
        gross *= gross_scale
        weights = {}
        for symbol, score in scores.items():
            if abs(score) < 0.08:
                weights[symbol] = 0.0  # no trend, no spread paid
            else:
                weights[symbol] = math.tanh(score / 0.30)
        active = sum(1 for v in weights.values() if v != 0)
        # Never concentrate the whole gross in one or two pairs.
        gross = min(gross, PAIR_CAP * active)
        raw = {symbol: 0.0 for symbol in scores}
        remaining = gross
        pool = {k: v for k, v in weights.items() if v != 0}
        for _ in range(len(pool) + 1):
            total = sum(abs(v) for v in pool.values())
            if total == 0 or remaining <= 0:
                break
            capped = []
            for symbol, weight in pool.items():
                share = remaining * weight / total
                if abs(share) > PAIR_CAP:
                    raw[symbol] = math.copysign(PAIR_CAP, share)
                    remaining -= PAIR_CAP
                    capped.append(symbol)
                else:
                    raw[symbol] = share
            if not capped:
                break
            for symbol in capped:
                pool.pop(symbol)
        return raw, scores, lasts, gross

    def place(self, symbol, side, qty_base, now_ny):
        day = split_key(now_ny)
        used = self.state["orders_by_day"].get(day, 0)
        if used >= MAX_ORDERS_DAY:
            log("daily order budget reached, skipping")
            return False
        self.state["counter"] += 1
        counter = self.state["counter"]
        client_id = f"mf1.{self.commit8}.{counter}"
        self.state["orders_by_day"][day] = used + 1
        self.save_state()  # counter is burned before the order is sent
        payload = {
            "client_order_id": client_id,
            "symbol": symbol,
            "asset_class": "fx",
            "side": side,
            "type": "market",
            "time_in_force": "day",
            "qty": str(int(qty_base)),
        }
        if self.dry_run:
            log(f"DRY {client_id} {side} {symbol} qty {int(qty_base)}")
            return True
        try:
            code, body = self.client.call("POST", "/v1/orders", payload)
        except RuntimeError as exc:
            # Ambiguous: the order may exist. Check by tag, never resend
            # the same counter; the next tick recomputes the delta.
            log(f"order {client_id} ambiguous: {exc}")
            try:
                found = self.client.get(
                    f"/v1/orders?client_order_id={client_id}")
                items = found.get("items", [])
                log(f"order {client_id} lookup: {len(items)} found")
            except Exception as lookup_exc:
                log(f"order {client_id} lookup failed: {lookup_exc}")
            return False
        order = body.get("order", {}) if isinstance(body, dict) else {}
        log(f"order {client_id} {side} {symbol} qty {int(qty_base)} "
            f"-> http {code} status {order.get('status')} "
            f"filled {order.get('filled_qty')} "
            f"avg {order.get('avg_fill_price')} fees {order.get('fees')}")
        return code in (200, 201, 202)

    def tick(self):
        now_ny = datetime.now(NY)
        now_epoch = time.time()
        account = self.client.get("/v1/account")
        equity = float(account["equity"])
        positions = {}
        for item in self.client.get("/v1/positions").get("items", []):
            if item.get("asset_class") == "fx":
                positions[item["symbol"]] = item
        state = self.state
        state["peak_equity"] = max(state.get("peak_equity", 0.0), equity)
        key = split_key(now_ny)
        if state.get("split") != key:
            state["split"] = key
            state["split_anchor"] = equity
            log(f"new split {key}, anchor equity {equity:.2f}")
        self.save_state()

        anchor = state.get("split_anchor") or equity
        day_pnl = equity / anchor - 1.0 if anchor else 0.0
        drawdown = (1.0 - equity / state["peak_equity"]
                    if state["peak_equity"] else 0.0)
        gross_now = sum(abs(float(p.get("market_value") or 0))
                        for p in positions.values()) / equity
        log(f"equity {equity:.2f} day_pnl {day_pnl*100:+.3f}% "
            f"drawdown {drawdown*100:.3f}% gross {gross_now:.2f}x "
            f"positions {len(positions)} market_open {market_open(now_ny)}")

        if not market_open(now_ny):
            return
        if state.get("halted_split") == key or now_epoch < state.get(
                "halt_until", 0):
            log("halted by guard; holding cash")
            return

        # Guards that flatten the whole book.
        flatten_reason = None
        if day_pnl <= DAY_LOSS:
            flatten_reason = f"day loss {day_pnl*100:.3f}%"
            state["halted_split"] = key
        elif day_pnl >= PROFIT_FLAT:
            flatten_reason = f"profit flat {day_pnl*100:.3f}%"
            state["halted_split"] = key
        elif drawdown >= DD_FLAT:
            flatten_reason = f"drawdown {drawdown*100:.3f}%"
            state["halt_until"] = now_epoch + 86400
        self.refresh_prices(now_epoch)
        lasts = {}
        for symbol in UNIVERSE:
            entry = state["prices"].get(symbol)
            if entry and entry["points"]:
                lasts[symbol] = entry["points"][-1][1]

        if flatten_reason:
            log(f"FLATTEN: {flatten_reason}")
            self.save_state()
            for symbol, pos in positions.items():
                self.close_position(symbol, pos, lasts, now_ny)
            return

        gross_scale = 1.0
        if day_pnl >= PROFIT_LOCK:
            gross_scale = 0.4
            log(f"profit lock: gross x{gross_scale}")
        if drawdown >= DD_HALVE:
            gross_scale *= 0.5
            log(f"drawdown guard: gross x{gross_scale}")
        if now_ny >= NEW_YEAR_CLOSE - timedelta(hours=2) and \
                now_ny < NEW_YEAR_CLOSE:
            gross_scale *= 0.35
            log("into New Year close: gross cut to 35%")

        target_frac, scores, lasts, gross = self.targets(
            equity, now_epoch, gross_scale)
        log("scores " + " ".join(
            f"{s.split('.')[0]}={scores[s]:+.2f}" for s in UNIVERSE))
        log(f"gross target {gross:.2f}x targets " + " ".join(
            f"{s.split('.')[0]}={target_frac[s]:+.3f}" for s in UNIVERSE))

        # Per-pair stops first.
        orders = 0
        for symbol, pos in list(positions.items()):
            unrealised = float(pos.get("unrealized_pnl") or 0)
            if unrealised <= PAIR_STOP * equity:
                log(f"pair stop {symbol} unrealised {unrealised:.2f}")
                if self.close_position(symbol, pos, lasts, now_ny):
                    orders += 1
                state["pair_cooldown"][symbol] = now_epoch + 12 * 3600
                positions.pop(symbol, None)
        self.save_state()

        tranche_cap = TRANCHE if state.get("deployed") else FIRST_TRANCHE
        deltas = []
        for symbol in UNIVERSE:
            if now_epoch < state["pair_cooldown"].get(symbol, 0):
                continue
            target_usd = target_frac[symbol] * equity
            current_usd = float(
                positions.get(symbol, {}).get("market_value") or 0)
            delta = target_usd - current_usd
            if abs(delta) >= BAND * equity:
                deltas.append((abs(delta), symbol, delta))
        deltas.sort(reverse=True)
        for _, symbol, delta in deltas:
            if orders >= MAX_ORDERS_TICK:
                break
            step_usd = math.copysign(
                min(abs(delta), tranche_cap * equity), delta)
            per_base = usd_per_base(symbol, lasts)
            if not per_base:
                log(f"no USD conversion for {symbol}, skipping")
                continue
            qty_base = abs(step_usd) / per_base
            if qty_base < 1:
                continue
            side = "buy" if step_usd > 0 else "sell"
            if self.place(symbol, side, qty_base, now_ny):
                orders += 1
        if orders and not state.get("deployed"):
            # First deployment goes out in two waves of small tranches,
            # which also clears the ten-fill gate across the basket.
            if gross_now > 0.5:
                state["deployed"] = True
        self.save_state()
        log(f"tick done, orders sent {orders}")

    def close_position(self, symbol, pos, lasts, now_ny):
        qty = float(pos.get("qty") or 0)
        if qty == 0:
            return False
        side = "sell" if qty > 0 else "buy"
        remaining = abs(qty)
        sent = False
        while remaining >= 1:
            per_base = usd_per_base(symbol, lasts) or 1.0
            # Close in slices no larger than the tranche cap in USD;
            # qty is in base currency, so convert the cap.
            equity_cap_qty = (TRANCHE * 100000) / per_base
            slice_qty = min(remaining, max(equity_cap_qty, 1))
            if not self.place(symbol, side, slice_qty, now_ny):
                break
            sent = True
            remaining -= slice_qty
            if self.dry_run:
                break
        return sent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true",
                        help="run a single tick and exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="plan and log orders without sending them")
    parser.add_argument("--interval", type=int, default=600,
                        help="seconds between ticks (default 600)")
    parser.add_argument("--state", default=os.environ.get(
        "BOT_STATE", "state.json"))
    parser.add_argument("--secret-file", default=os.environ.get(
        "PREDICTED_SECRET_FILE"))
    parser.add_argument("--commit8", default=os.environ.get("COMMIT8"))
    args = parser.parse_args()

    api_key = os.environ.get("PREDICTED_API_KEY")
    if not api_key and args.secret_file:
        with open(args.secret_file) as fh:
            api_key = json.load(fh)["api_key"]
    if not api_key:
        print("no API key: set PREDICTED_API_KEY or --secret-file",
              file=sys.stderr)
        return 2
    commit8 = (args.commit8 or "").lower()
    if len(commit8) != 8 or any(c not in "0123456789abcdef"
                                for c in commit8):
        print("COMMIT8 must be the first 8 hex chars of the submitted "
              "commit", file=sys.stderr)
        return 2

    bot = Bot(Client(api_key), commit8, args.state, args.dry_run)
    while True:
        try:
            bot.tick()
        except Exception as exc:
            log(f"tick error: {type(exc).__name__} {exc}")
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
