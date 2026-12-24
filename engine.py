"""Plan-weighted scores, independent risk gate and paper trading. No live orders."""
import os, time, json, statistics
import market

START, FEE, SLIP = 10000.0, 0.001, 0.0005
BLOCK = {'possible wash trading', 'extreme 24h move', 'overbought'}

def atr(k):
    return sum(max(c[2] - c[3], abs(c[2] - p[4]), abs(c[3] - p[4])) for p, c in zip(k[-15:], k[-14:])) / 14

def width(closes):
    return statistics.pstdev(closes) / statistics.fmean(closes)

def score(p, k, coin, btc):
    close = [c[4] for c in k]
    e9, e21, e50, e200 = (market.ema(close, n)[-1] for n in (9, 21, 50, 200))
    today = [c for c in k if c[0] // 86400 == k[-1][0] // 86400]
    volume = sum(c[5] for c in today)
    vwap = sum((c[2] + c[3] + c[4]) / 3 * c[5] for c in today) / volume if volume else close[-1]
    btc_close = [c[4] for c in btc]
    calm = btc_close[-1] > market.ema(btc_close, 50)[-1]
    if p['mode'] == 'early':
        widths = [width(close[i - 20:i]) for i in range(len(close) - 100, len(close))]
        squeezed = sum(w < widths[-1] for w in widths) < 40
        strength = close[-1] / close[-13] > btc_close[-1] / btc_close[-13]
        cap, fdv = coin.get('market_cap') or 0, coin.get('fully_diluted_valuation') or 0
        parts = [('Volume expansion', 20, min(20, p['ratio'] * 5)), ('Price compression', 15, 15 * squeezed),
                 ('Liquidity growth', 15, None), ('Stronger than BTC (24h)', 10, 10 * strength),
                 ('Holder growth', 10, None), ('On-chain activity', 10, None),
                 ('Fundamentals', 10, 5 * (cap >= 5e7) + 5 * bool(cap and fdv and fdv <= 2 * cap)),
                 ('BTC market trend', 10, 10 * calm)]
    else:
        parts = [('Volume confirmation', 20, min(20, p['ratio'] * 7)),
                 ('Trend (4-day and 16-day)', 20, 10 * (close[-1] > e50) + 10 * (e50 > e200)),
                 ('RSI / MACD', 15, 7 * (50 <= p['rsi'] <= 75) + 8 * (p['macd'] == 'bullish')),
                 ('EMA alignment', 15, 5 * ((close[-1] > e9) + (e9 > e21) + (e21 > e50))),
                 ('Breakout', 15, 15 * (close[-1] > max(c[2] for c in k[-21:-1]))),
                 ('Above VWAP', 10, 10 * (close[-1] > vwap)), ('BTC market trend', 5, 5 * calm)]
    total = round(sum(v or 0 for _, _, v in parts), 1)
    blocked = bool(BLOCK & set(p['risk']))
    band = 'Blocked by risk' if blocked else 'Strong' if total >= 80 else 'Promising' if total >= 65 else 'Watchlist' if total >= 50 else 'Weak'
    p.update(score=total, band=band, blocked=blocked, coverage=sum(w for _, w, v in parts if v is not None),
             security='UNKNOWN', stop=k[-1][4] - 1.5 * atr(k), target=k[-1][4] + 3 * atr(k),
             reasons=[[n, None if v is None else round(v, 1), w] for n, w, v in parts])
    return p

def paper(con, picks, cache, candle):
    con.executescript('''CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, candle INT, symbol TEXT, mode TEXT,
      entry REAL, stop REAL, target REAL, size REAL, closed INT, exit REAL, pnl REAL);
    CREATE TABLE IF NOT EXISTS reasons(candle INT, symbol TEXT, body TEXT, PRIMARY KEY(candle,symbol));''')
    for p in picks:  # first record wins, so history is never rewritten
        con.execute('INSERT OR IGNORE INTO reasons VALUES(?,?,?)', (candle, p['symbol'], json.dumps(p)))
    for tid, opened, symbol, entry, stop, target, size in con.execute(
            'SELECT id,candle,symbol,entry,stop,target,size FROM trades WHERE closed IS NULL').fetchall():
        for c in cache.get(symbol) or market.candles(symbol):
            if c[0] <= opened:
                continue
            price = (min(stop, c[1]) if c[3] <= stop else target if c[2] >= target  # stop assumed first
                     else c[4] if c[0] - opened >= 12 * market.STEP else None)
            if price:
                exit_price = price * (1 - SLIP)
                pnl = size * (exit_price / entry - 1) - size * FEE * (1 + exit_price / entry)
                con.execute('UPDATE trades SET closed=?,exit=?,pnl=? WHERE id=?', (c[0] + market.STEP, exit_price, pnl, tid))
                break
    if time.time() - candle - market.STEP > 900:  # never fill at an old price
        return
    minimum = float(os.getenv('PAPER_MIN_SCORE', '50'))
    for p in sorted(picks, key=lambda x: -x['score']):
        balance = START + con.execute('SELECT COALESCE(SUM(pnl),0) FROM trades').fetchone()[0]
        today = con.execute('SELECT COALESCE(SUM(pnl),0) FROM trades WHERE closed>=?', (candle // 86400 * 86400,)).fetchone()[0]
        held = [r[0] for r in con.execute('SELECT symbol FROM trades WHERE closed IS NULL')]
        seen = con.execute('SELECT 1 FROM trades WHERE candle=? AND symbol=?', (candle, p['symbol'])).fetchone()
        entry = p['price'] * (1 + SLIP)
        risk = (entry - p['stop']) / entry
        if (p['blocked'] or p['score'] < minimum or p['symbol'] in held or seen or len(held) >= 3
                or today <= -0.03 * balance or risk <= 0 or p['stop'] <= 0):
            continue
        size = min(balance * 0.01 / risk, balance / 3)
        con.execute('INSERT INTO trades(candle,symbol,mode,entry,stop,target,size) VALUES(?,?,?,?,?,?,?)',
                    (candle, p['symbol'], p['mode'], entry, p['stop'], p['target'], size))

def report(con):
    pnl = [r[0] for r in con.execute('SELECT pnl FROM trades WHERE closed IS NOT NULL ORDER BY closed,id')]
    gain, loss = sum(x for x in pnl if x > 0), -sum(x for x in pnl if x < 0)
    equity = peak = START
    worst = 0
    for x in pnl:
        equity += x
        peak = max(peak, equity)
        worst = max(worst, 100 * (peak - equity) / peak)
    return {'balance': round(equity, 2), 'trades': len(pnl),
            'win': round(100 * sum(x > 0 for x in pnl) / len(pnl), 1) if pnl else None,
            'factor': round(gain / loss, 2) if loss else None,
            'expectancy': round(sum(pnl) / len(pnl), 2) if pnl else None, 'drawdown': round(worst, 2),
            'open': [{'symbol': s, 'entry': e, 'stop': a, 'target': t, 'size': round(z)} for s, e, a, t, z in
                     con.execute('SELECT symbol,entry,stop,target,size FROM trades WHERE closed IS NULL')]}
