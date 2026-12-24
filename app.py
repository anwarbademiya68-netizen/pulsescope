import os, json, time, sqlite3, logging, secrets, threading
from pathlib import Path
from flask import Flask, Response, jsonify, render_template, request
from waitress import serve

ROOT = Path(__file__).parent
if (ROOT / '.env').exists():
    for line in (ROOT / '.env').read_text(encoding='utf-8-sig').splitlines():
        if '=' in line and not line.startswith('#'):
            key, value = line.split('=', 1)
            os.environ.setdefault(key.strip(), value.strip())
import market, engine

app = Flask(__name__)
DB = os.getenv('DB_PATH', str(ROOT / 'data' / 'crypto.db'))
PASSWORD = os.getenv('DASHBOARD_PASSWORD', '')
failures, wake, status = {}, threading.Event(), {'error': None, 'running': False}

def db():
    os.makedirs(os.path.dirname(os.path.abspath(DB)), exist_ok=True)
    con = sqlite3.connect(DB, timeout=20)
    con.executescript('''CREATE TABLE IF NOT EXISTS signals(candle INT, coin TEXT, symbol TEXT, mode TEXT, price REAL, ret24 REAL, PRIMARY KEY(candle,coin));
    CREATE TABLE IF NOT EXISTS latest(id INT PRIMARY KEY, body TEXT);''')
    return con

def scan():
    coins = market.universe()
    trending = {c['item']['id'] for c in market.coingecko('/search/trending').get('coins', [])}
    picks, totals, cache, seen, newest = [], {}, {}, set(), 0
    btc = market.candles('BTC')
    if len(btc) < 100:
        raise RuntimeError('No BTC data received')
    for c in coins:
        symbol = c['symbol'].upper()
        if len(cache) >= int(os.getenv('TOP_COINS', '150')):
            break
        if symbol in seen or not symbol.isascii() or not symbol.isalnum():
            continue
        seen.add(symbol)
        k = market.candles(symbol)
        # skip short history, stale pairs and different coins sharing a ticker
        if len(k) < 100 or time.time() - k[-1][0] > 3 * market.STEP or abs(k[-1][4] / c['current_price'] - 1) > 0.05:
            continue
        cache[symbol] = k
        newest = max(newest, k[-1][0])
        market.backtest(k, totals)
        found = market.assess(c, k, trending)
        if found:
            picks.append(engine.score(found, k, c, btc))
        time.sleep(0.1)
    if not cache:
        raise RuntimeError('No Binance data received')
    picks = [p for mode in ('early', 'momentum')
             for p in sorted((x for x in picks if x['mode'] == mode), key=lambda x: -x['score'])[:5]]
    con = db()
    try:
        with con:
            con.executemany('INSERT OR IGNORE INTO signals VALUES(?,?,?,?,?,NULL)',
                            [(newest, p['coin'], p['symbol'], p['mode'], p['price']) for p in picks])
            due = con.execute('SELECT rowid,candle,symbol,price FROM signals WHERE ret24 IS NULL AND candle<=?', (newest - 86400,)).fetchall()
            for rowid, candle, symbol, price in due:
                k = cache.get(symbol) or market.candles(symbol)
                later = next((x[4] for x in k if x[0] == candle + 86400), None)
                if later:
                    con.execute('UPDATE signals SET ret24=? WHERE rowid=?', (100 * (later / price - 1), rowid))
            engine.paper(con, picks, cache, newest)
            record = con.execute('SELECT COUNT(ret24), AVG(ret24>0)*100, AVG(ret24) FROM signals').fetchone()
            body = {'time': int(time.time()), 'checked': len(cache), 'picks': picks, 'record': record, 'paper': engine.report(con),
                    'backtest': {m: {'n': len(v), 'win': round(100 * sum(r > 0 for r in v) / len(v), 1),
                                     'avg': round(sum(v) / len(v), 2)} for m, v in totals.items()}}
            try:
                body['new_tokens'] = market.new_tokens()
            except Exception:
                logging.exception('New token lookup failed')
                body['new_tokens'] = []
            con.execute('INSERT OR REPLACE INTO latest VALUES(1,?)', (json.dumps(body),))
    finally:
        con.close()

def worker():
    while True:
        status['running'] = True
        try:
            scan()
            status['error'] = None
        except Exception as exc:
            logging.exception('Scan failed')
            status['error'] = type(exc).__name__ + ': last scan failed, showing older results'
        status['running'] = False
        wake.clear()
        time.sleep(600)
        # next run just after a 2h candle closes, or when asked
        wake.wait(max(0, market.STEP - time.time() % market.STEP + 60))

@app.before_request
def guard():
    if request.path == '/health':
        return None
    ip, now, auth = request.remote_addr, time.time(), request.authorization
    recent = [t for t in failures.get(ip, []) if now - t < 900]
    if len(recent) >= 5:
        return Response('Too many attempts. Try again in 15 minutes.', 429)
    if auth and auth.username == 'viewer' and secrets.compare_digest((auth.password or '').encode(), PASSWORD.encode()):
        failures.pop(ip, None)
        return None
    if auth:
        failures[ip] = recent + [now]
    return Response('Login required', 401, {'WWW-Authenticate': 'Basic realm="Watchlist"'})

@app.after_request
def headers(r):
    r.headers.update({'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer',
                      'Content-Security-Policy': "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"})
    return r

@app.get('/')
def home():
    return render_template('index.html')

@app.get('/api/latest')
def latest():
    con = db()
    row = con.execute('SELECT body FROM latest WHERE id=1').fetchone()
    con.close()
    return jsonify({**(json.loads(row[0]) if row else {}), **status})

@app.post('/api/scan')
def scan_now():
    if request.headers.get('X-Requested-With') != 'watchlist':  # blocks cross-site requests
        return {'error': 'forbidden'}, 403
    wake.set()
    return {'queued': True}, 202

@app.get('/health')
def health():
    return {'status': 'running'}

if __name__ == '__main__':
    if not os.getenv('COINGECKO_API_KEY') or len(PASSWORD) < 12:
        raise SystemExit('Set COINGECKO_API_KEY and a DASHBOARD_PASSWORD of 12+ characters')
    if os.getenv('TRUST_PROXY') == '1':
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)
    threading.Thread(target=worker, daemon=True).start()
    serve(app, host=os.getenv('HOST', '127.0.0.1'), port=int(os.getenv('PORT', '8080')), threads=4)
