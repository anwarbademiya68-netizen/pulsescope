"""Market data and signal maths. Uses only public data; places no trades."""
import os, time, statistics, requests

CG = 'https://api.coingecko.com/api/v3'
BN = 'https://data-api.binance.vision/api/v3/klines'
GT = 'https://api.geckoterminal.com/api/v2/networks/new_pools'
SKIP = set('usdt usdc dai fdusd tusd usde pyusd usds usd1 busd usdd usdp gusd frax eurc eurt rlusd usdg susds susde bfusd wbtc weth steth wsteth weeth wbeth cbbtc xusd xaut paxg'.split())
STEP = 7200
S = requests.Session()

def get(url, params=None, headers=None):
    for attempt in range(3):
        try:
            r = S.get(url, params=params, headers=headers, timeout=25)
            if r.status_code in (400, 404):
                return None
            if r.status_code == 418:
                raise RuntimeError('Data provider blocked requests; wait before retrying')
            if r.status_code != 429 and r.status_code < 500:
                r.raise_for_status()
                return r.json()
        except (requests.ConnectionError, requests.Timeout):
            pass
        time.sleep(10 * (attempt + 1))
    raise RuntimeError('Data provider unavailable or rate limited')

def coingecko(path, params=None):
    data = get(CG + path, params, {'x-cg-demo-api-key': os.environ['COINGECKO_API_KEY']})
    if data is None:
        raise RuntimeError('CoinGecko rejected the request')
    return data

def universe():
    out = []
    for page in range(1, int(os.getenv('MAX_PAGES', '4')) + 1):
        data = coingecko('/coins/markets', {'vs_currency': 'usd', 'order': 'volume_desc', 'per_page': 250, 'page': page})
        out += [c for c in data if c.get('current_price') and c.get('symbol', '').lower() not in SKIP
                and not any(w in c['name'] for w in ('Tokenized', 'xStock'))
                and not (abs(c['current_price'] - 1) < 0.01 and abs(c.get('price_change_percentage_24h') or 0) < 0.5)]
        if len(data) < 250:
            break
        time.sleep(2)
    return out

def candles(symbol):
    """Closed 2h candles as (open_time, open, high, low, close, quote_volume)."""
    data = get(BN, {'symbol': symbol + 'USDT', 'interval': '2h', 'limit': 500}) or []
    now = time.time() * 1000
    return [(k[0] // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[7])) for k in data if k[6] < now]

def ema(values, n):
    out = [values[0]]
    for v in values[1:]:
        out.append(out[-1] + 2 / (n + 1) * (v - out[-1]))
    return out

def indicators(k):
    close = [c[4] for c in k]
    diff = [b - a for a, b in zip(close, close[1:])]
    up = sum(max(d, 0) for d in diff[:14]) / 14
    down = sum(max(-d, 0) for d in diff[:14]) / 14
    for d in diff[14:]:
        up, down = (up * 13 + max(d, 0)) / 14, (down * 13 + max(-d, 0)) / 14
    macd = [a - b for a, b in zip(ema(close, 12), ema(close, 26))]
    window = k[-85:-1]  # previous 7 days
    lows, highs = [c[3] for c in window], [c[2] for c in window]
    return {'rsi': round(100 * up / (up + down), 1) if up + down else 50,
            'macd': 'bullish' if macd[-1] > ema(macd, 9)[-1] else 'bearish',
            'support': min(lows),
            'resistance': max(highs)}

def rule(k, i):
    """Signal for candle i, using nothing after it."""
    usual = statistics.median(c[5] for c in k[i - 12:i])
    if usual <= 0 or k[i][5] < float(os.getenv('MIN_2H_VOLUME', '500000')):
        return None
    move, ratio = 100 * (k[i][4] / k[i][1] - 1), k[i][5] / usual
    mode = 'early' if -1 <= move <= 2 and ratio >= 2 else 'momentum' if move > 2 and ratio >= 1.3 else None
    return (mode, move, ratio) if mode else None

def backtest(k, totals):
    free_from = {'early': 0, 'momentum': 0}
    for i in range(35, len(k) - 12):
        ret = 100 * (k[i + 12][4] / k[i][4] - 1) - 0.3  # fees + slippage
        totals.setdefault('any time', []).append(ret)
        hit = rule(k, i)
        if hit and i >= free_from[hit[0]]:  # no overlapping trades
            totals.setdefault(hit[0], []).append(ret)
            free_from[hit[0]] = i + 12

def assess(coin, k, trending):
    hit = rule(k, len(k) - 1)
    if not hit:
        return None
    mode, move, ratio = hit
    x = indicators(k)
    cap, day = coin.get('market_cap') or 0, coin.get('price_change_percentage_24h') or 0
    score = min(35, (ratio - 1) * 15) + min(30, max(move, 0) * 6) + min(15, k[-1][5] / 1e6)
    score += 10 * (x['macd'] == 'bullish') + 10 * (coin['id'] in trending)
    risk = []
    for bad, text, cost in ((cap < 50e6, 'small or unknown cap', 8),
                            (cap and coin['total_volume'] > cap, 'possible wash trading', 12),
                            (abs(day) > 25, 'extreme 24h move', 10),
                            (ratio > 8, 'abnormal volume spike', 8),
                            (x['rsi'] > 75, 'overbought', 10)):
        if bad:
            risk.append(text); score -= cost
    return {'mode': mode, 'coin': coin['id'], 'symbol': coin['symbol'].upper(), 'name': coin['name'], 'price': k[-1][4],
            'move': round(move, 2), 'ratio': round(ratio, 2), 'score': round(max(score, 0), 1),
            'trending': coin['id'] in trending, 'risk': risk, **x}

def new_tokens():
    out = []
    for p in (get(GT) or {}).get('data', []):
        a = p['attributes']
        liquidity = float(a.get('reserve_in_usd') or 0)
        if liquidity >= 50000:
            out.append({'name': a.get('name'), 'network': p['relationships'].get('dex', {}).get('data', {}).get('id'),
                        'liquidity': round(liquidity), 'volume': round(float((a.get('volume_usd') or {}).get('h24') or 0))})
    return out[:10]
