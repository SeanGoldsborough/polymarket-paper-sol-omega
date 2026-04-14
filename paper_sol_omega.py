#!/usr/bin/env python3
"""
PAPER SOL OMEGA — Solana 5-min Both Sides
==========================================
Strategy:
  - Buy BOTH sides via GTC limit bids (MAKER, 0% fee)
  - Hold winner to resolution ($1.00)
  - Stop loss loser at $0.19 via FAK sell

Bet sizing: 10% of bankroll split 50/50.
"""

import asyncio
import json
import time
import os
import sys
from datetime import datetime, timezone

try:
    import aiohttp
except ImportError:
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "aiohttp", "-q"])
    import aiohttp

STARTING_BANKROLL = 100.0
BET_PCT = 0.10
SL_PRICE = 0.19
MAX_COMBINED_ASK = 1.08
MIN_SIDE_ASK = 0.40
MAX_SIDE_ASK = 0.55

LOG_FILE = "logs/paper_sol_omega.jsonl"
SUMMARY_FILE = "logs/paper_sol_omega_summary.json"
os.makedirs("logs", exist_ok=True)


def ts():
    return datetime.now(timezone.utc).strftime("%H:%M:%S")

def log_msg(msg):
    print(f"  [{ts()}] {msg}", flush=True)

def atomic_write_json(path, data):
    tmp_path = path + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)


class MarketFinder:
    def __init__(self):
        self.active_market = None

    async def refresh(self, offset=0):
        try:
            now = int(time.time())
            window_start = (now // 300) * 300 + offset
            slug = f"sol-updown-5m-{window_start}"
            async with aiohttp.ClientSession() as s:
                async with s.get(f"https://gamma-api.polymarket.com/markets?slug={slug}",
                                 timeout=aiohttp.ClientTimeout(total=10)) as r:
                    if r.status == 200:
                        data = await r.json()
                        if data and isinstance(data, list) and len(data) > 0:
                            m = data[0]
                            tokens = json.loads(m["clobTokenIds"]) if isinstance(m["clobTokenIds"], str) else m["clobTokenIds"]
                            outcomes = json.loads(m["outcomes"]) if isinstance(m["outcomes"], str) else m["outcomes"]
                            up = tokens[0] if outcomes[0] == "Up" else tokens[1]
                            down = tokens[1] if outcomes[0] == "Up" else tokens[0]
                            self.active_market = {
                                "up": up, "down": down,
                                "question": m.get("question", ""),
                                "window_start": window_start,
                            }
                            return True
        except Exception as e:
            log_msg(f"[MKT] {e}")
        return False


async def get_book(token_id):
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"https://clob.polymarket.com/book?token_id={token_id}",
                             timeout=aiohttp.ClientTimeout(total=5)) as r:
                if r.status == 200:
                    data = await r.json()
                    bids = data.get("bids", [])
                    asks = data.get("asks", [])
                    bb = max((float(b["price"]) for b in bids), default=0)
                    ba = min((float(a["price"]) for a in asks), default=0)
                    return {"bid": bb, "ask": ba}
    except Exception:
        pass
    return None


class PaperSolOmega:
    def __init__(self):
        self.mf = MarketFinder()
        self.bankroll = STARTING_BANKROLL
        self.peak = STARTING_BANKROLL
        self.max_dd = 0
        self.wins = 0
        self.losses = 0
        self.flat = 0
        self.trade_count = 0
        self.start_time = time.time()
        self.log_file = open(LOG_FILE, "a")
        self.both_win = 0
        self.one_win_one_sl = 0
        self.both_sl = 0
        self.unfilled = 0

    async def run(self):
        while True:
            try:
                now = time.time()
                nxt = (int(now) // 300 + 1) * 300
                wait = nxt - now

                if wait > 35:
                    await asyncio.sleep(wait - 30)

                found = await self.mf.refresh(offset=300)
                if not found:
                    found = await self.mf.refresh(offset=0)
                if not found:
                    log_msg(f"[MKT] No SOL market found — waiting")
                    await asyncio.sleep(30)
                    continue

                now = time.time()
                nxt = (int(now) // 300 + 1) * 300
                wait = nxt - now
                if wait > 0 and wait < 35:
                    await asyncio.sleep(wait)
                await asyncio.sleep(2)

                await self.mf.refresh(offset=0)
                if not self.mf.active_market:
                    continue

                up_tok = self.mf.active_market["up"]
                down_tok = self.mf.active_market["down"]
                question = self.mf.active_market["question"]

                await self._trade_window(up_tok, down_tok, question)

            except Exception as e:
                log_msg(f"[MAIN] {e}")
                await asyncio.sleep(5)

    async def _trade_window(self, up_tok, down_tok, question):
        up_book, down_book = await asyncio.gather(get_book(up_tok), get_book(down_tok))
        if not up_book or not down_book:
            return

        up_ask = up_book["ask"]
        down_ask = down_book["ask"]
        combined = up_ask + down_ask

        if combined > MAX_COMBINED_ASK:
            self.unfilled += 1
            log_msg(f"[SKIP] Combined ${combined:.2f} > ${MAX_COMBINED_ASK}: UP=${up_ask:.2f} DOWN=${down_ask:.2f}")
            return

        if up_ask <= 0 or down_ask <= 0:
            return
        if up_ask < MIN_SIDE_ASK or down_ask < MIN_SIDE_ASK:
            self.unfilled += 1
            return
        if up_ask > MAX_SIDE_ASK or down_ask > MAX_SIDE_ASK:
            self.unfilled += 1
            log_msg(f"[SKIP] Side too expensive: UP=${up_ask:.2f} DOWN=${down_ask:.2f} (max ${MAX_SIDE_ASK})")
            return

        # Maker limit bids at midpoint (0% fee)
        up_mid = round((up_book["bid"] + up_ask) / 2, 2) if up_book["bid"] > 0 else up_ask - 0.01
        down_mid = round((down_book["bid"] + down_ask) / 2, 2) if down_book["bid"] > 0 else down_ask - 0.01
        up_entry = min(up_mid, MAX_SIDE_ASK)
        down_entry = min(down_mid, MAX_SIDE_ASK)

        if up_entry + down_entry > MAX_COMBINED_ASK:
            self.unfilled += 1
            return

        half = min(self.bankroll * BET_PCT / 2, 200)
        up_sh = round(half / up_entry, 2)
        down_sh = round(half / down_entry, 2)
        if up_sh < 1 or down_sh < 1:
            return

        # MAKER entry: 0% fee
        total_cost = round(up_sh * up_entry + down_sh * down_entry, 4)
        self.trade_count += 1
        tid = self.trade_count

        log_msg(f"[BID] #{tid} SOL | UP ${up_entry:.2f} ({up_sh}sh) DOWN ${down_entry:.2f} ({down_sh}sh) "
                f"| SL ${SL_PRICE} | cost ${total_cost:.2f} | MAKER 0% fee")

        # Monitor every second for SL or resolution
        up_done = False
        down_done = False
        up_pnl = 0
        down_pnl = 0
        up_result = "pending"
        down_result = "pending"
        window_end = time.time() + 280

        while time.time() < window_end:
            up_book, down_book = await asyncio.gather(get_book(up_tok), get_book(down_tok))

            # UP side
            if not up_done and up_book:
                bid = up_book["bid"]
                if bid >= 0.99:
                    up_pnl = round(up_sh * (1.00 - up_entry), 4)
                    up_done = True
                    up_result = "WIN"
                    log_msg(f"[WIN] #{tid} UP resolved @ $1.00 | +${up_pnl:.2f}")
                elif bid <= SL_PRICE:
                    sl_fee = round(up_sh * SL_PRICE * 0.018, 4)
                    up_pnl = round(up_sh * (SL_PRICE - up_entry) - sl_fee, 4)
                    up_done = True
                    up_result = "SL"
                    log_msg(f"[SL] #{tid} UP stopped @ ${SL_PRICE} | ${up_pnl:.2f} (fee ${sl_fee:.2f})")

            # DOWN side
            if not down_done and down_book:
                bid = down_book["bid"]
                if bid >= 0.99:
                    down_pnl = round(down_sh * (1.00 - down_entry), 4)
                    down_done = True
                    down_result = "WIN"
                    log_msg(f"[WIN] #{tid} DOWN resolved @ $1.00 | +${down_pnl:.2f}")
                elif bid <= SL_PRICE:
                    sl_fee = round(down_sh * SL_PRICE * 0.018, 4)
                    down_pnl = round(down_sh * (SL_PRICE - down_entry) - sl_fee, 4)
                    down_done = True
                    down_result = "SL"
                    log_msg(f"[SL] #{tid} DOWN stopped @ ${SL_PRICE} | ${down_pnl:.2f} (fee ${sl_fee:.2f})")

            if up_done and down_done:
                break

            await asyncio.sleep(1)

        # Handle expiration — binary market: ONE side ALWAYS resolves to $1.00
        if not up_done or not down_done:
            for _wait in range(60):
                up_book, down_book = await asyncio.gather(get_book(up_tok), get_book(down_tok))
                if not up_done and up_book and up_book["bid"] >= 0.95:
                    up_pnl = round(up_sh * (1.00 - up_entry), 4)
                    up_done = True
                    up_result = "WIN"
                    log_msg(f"[WIN] #{tid} UP resolved late @ $1.00 | +${up_pnl:.2f}")
                if not down_done and down_book and down_book["bid"] >= 0.95:
                    down_pnl = round(down_sh * (1.00 - down_entry), 4)
                    down_done = True
                    down_result = "WIN"
                    log_msg(f"[WIN] #{tid} DOWN resolved late @ $1.00 | +${down_pnl:.2f}")
                if up_done and down_done:
                    break
                await asyncio.sleep(1)

        # If still not resolved, higher bid side is the winner
        if not up_done or not down_done:
            up_book = await get_book(up_tok)
            down_book = await get_book(down_tok)
            up_bid = up_book["bid"] if up_book else 0
            down_bid = down_book["bid"] if down_book else 0

            if not up_done:
                if up_bid > down_bid or (up_bid > 0.5 and down_done and "SL" in down_result):
                    up_pnl = round(up_sh * (1.00 - up_entry), 4)
                    up_result = "WIN-LATE"
                    log_msg(f"[WIN-LATE] #{tid} UP bid ${up_bid:.2f} | +${up_pnl:.2f}")
                else:
                    up_pnl = round(-up_sh * up_entry, 4)
                    up_result = "LOSS"
                    log_msg(f"[LOSS] #{tid} UP resolves $0 | ${up_pnl:.2f}")
                up_done = True

            if not down_done:
                if down_bid > up_bid or (down_bid > 0.5 and up_done and "SL" in up_result):
                    down_pnl = round(down_sh * (1.00 - down_entry), 4)
                    down_result = "WIN-LATE"
                    log_msg(f"[WIN-LATE] #{tid} DOWN bid ${down_bid:.2f} | +${down_pnl:.2f}")
                else:
                    down_pnl = round(-down_sh * down_entry, 4)
                    down_result = "LOSS"
                    log_msg(f"[LOSS] #{tid} DOWN resolves $0 | ${down_pnl:.2f}")
                down_done = True

        # P&L
        window_pnl = round(up_pnl + down_pnl, 4)
        self.bankroll = round(self.bankroll + window_pnl, 4)
        if self.bankroll > self.peak:
            self.peak = self.bankroll
        dd = (self.peak - self.bankroll) / self.peak * 100 if self.peak > 0 else 0
        if dd > self.max_dd:
            self.max_dd = dd

        if window_pnl > 0.01:
            self.wins += 1
        elif window_pnl < -0.01:
            self.losses += 1
        else:
            self.flat += 1

        # Categorize (SL and LOSS both count as losing side)
        up_lost = "SL" in up_result or "LOSS" in up_result
        up_won = "WIN" in up_result
        down_lost = "SL" in down_result or "LOSS" in down_result
        down_won = "WIN" in down_result
        if up_won and down_won:
            self.both_win += 1
        elif (up_won and down_lost) or (up_lost and down_won):
            self.one_win_one_sl += 1
        elif up_lost and down_lost:
            self.both_sl += 1

        total = self.wins + self.losses + self.flat
        wr = self.wins / total * 100 if total else 0

        log_msg(f"[DONE] #{tid} UP={up_result} DOWN={down_result} | "
                f"P&L ${window_pnl:+.2f} | bank ${self.bankroll:.2f} | "
                f"{self.wins}W/{self.losses}L ({wr:.0f}%)")

        try:
            self.log_file.write(json.dumps({
                "id": tid, "pnl": window_pnl, "bankroll": self.bankroll,
                "up_entry": up_entry, "down_entry": down_entry,
                "up_result": up_result, "down_result": down_result,
                "up_pnl": up_pnl, "down_pnl": down_pnl,
                "question": question,
                "time": datetime.now(timezone.utc).isoformat(),
            }) + "\n")
            self.log_file.flush()
        except Exception:
            pass
        self._write_summary()

    def _write_summary(self):
        elapsed = (time.time() - self.start_time) / 60
        total = self.wins + self.losses + self.flat
        wr = self.wins / total * 100 if total else 0
        summary = {
            "elapsed_minutes": round(elapsed, 1),
            "trades": total, "wins": self.wins, "losses": self.losses,
            "win_rate": round(wr, 1),
            "bankroll": round(self.bankroll, 2),
            "peak": round(self.peak, 2),
            "pnl_total": round(self.bankroll - STARTING_BANKROLL, 2),
            "max_dd": round(self.max_dd, 1),
            "both_win": self.both_win,
            "one_win_one_sl": self.one_win_one_sl,
            "both_sl": self.both_sl,
            "unfilled": self.unfilled,
            "updated": datetime.now(timezone.utc).isoformat(),
        }
        atomic_write_json(SUMMARY_FILE, summary)

    def print_status(self):
        elapsed = (time.time() - self.start_time) / 60
        total = self.wins + self.losses + self.flat
        wr = self.wins / total * 100 if total else 0
        pnl = self.bankroll - STARTING_BANKROLL
        bet = min(self.bankroll * BET_PCT / 2, 200)
        avg_entry = 0.50
        win_per_sh = 1.00 - avg_entry
        sl_per_sh = avg_entry - SL_PRICE
        net = win_per_sh - sl_per_sh
        print(f"\n  [{ts()}] {'='*60}")
        print(f"  PAPER SOL OMEGA | {elapsed:.0f}min")
        print(f"  Entry: MAKER limit bids (0% fee) | SL: FAK taker @ ${SL_PRICE} | TP: hold to $1.00")
        print(f"  Max side: ${MAX_SIDE_ASK} | Max combined: ${MAX_COMBINED_ASK}")
        print(f"  Win/sh: +${win_per_sh:.2f} | SL/sh: -${sl_per_sh:.2f} | Net 1W+1SL: +${net:.2f}/sh")
        print(f"  Bank: ${self.bankroll:.2f} (${pnl:+.2f}) | Peak: ${self.peak:.2f} | DD: {self.max_dd:.0f}%")
        print(f"  Bet: ${bet:.2f}/side | Trades: {total} ({self.wins}W/{self.losses}L) WR: {wr:.0f}%")
        print(f"  Outcomes: 1W+1SL={self.one_win_one_sl} | 2SL={self.both_sl} | 2W={self.both_win} | Skip={self.unfilled}")
        print()


async def run_status(bot):
    while True:
        await asyncio.sleep(60)
        bot.print_status()


async def main():
    print("=" * 65)
    print("  PAPER SOL OMEGA — Solana 5-min Both Sides")
    print("=" * 65)
    print(f"  Entry: MAKER limit bids (0% fee)")
    print(f"  Stop loss @ ${SL_PRICE} via FAK sell (taker)")
    print(f"  Take profit: hold to resolution ($1.00)")
    print(f"  Max side: ${MAX_SIDE_ASK} | Max combined: ${MAX_COMBINED_ASK}")
    print(f"  Bankroll: ${STARTING_BANKROLL} | Bet: {int(BET_PCT*100)}%")
    print()

    bot = PaperSolOmega()
    bot._write_summary()  # Write initial summary for dashboard

    now = time.time()
    nxt = (int(now) // 300 + 1) * 300
    wait = nxt - now
    log_msg(f"[SYNC] Waiting {wait:.0f}s for window boundary...")
    await asyncio.sleep(wait)
    log_msg(f"[SYNC] Aligned.")

    await asyncio.gather(bot.run(), run_status(bot))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStopped.")
