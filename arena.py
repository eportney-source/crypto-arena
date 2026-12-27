import json, time, sqlite3, os, urllib.request, statistics, math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit
import base64, hmac, sys, csv
from decimal import Decimal, ROUND_DOWN
from urllib.parse import urlencode
from datetime import datetime
import requests
from nacl.signing import SigningKey
PASSWORD=os.getenv("ARENA_PASSWORD", "")
MODE=os.getenv("ARENA_MODE", "test")
RUN_ID=os.getenv("ARENA_RUN_ID", "v12-test")
DB=os.getenv('ARENA_DB','arena.db');
if not RUN_ID or not all(c.isalnum() or c in '-_' for c in RUN_ID): raise ValueError('Invalid run ID')
DB=os.path.join(os.path.dirname(DB), RUN_ID+'-'+os.path.basename(DB));
FEE=.004; SLIP=.001; INTERVAL=300; DURATION=30*86400
STRATEGIES=['Momentum','Contrarian','Volatility','Adaptive','Buy & Hold']
NAMES=[f'{platform} / {n}' for platform in ('Original','Robinhood') for n in STRATEGIES]
RH_PRODUCTS={}
ALIASES={'XBT':'BTC','XDG':'DOGE'}
def symbol(k): return ALIASES.get(k,k)+'-USD'
def rh_get(endpoint, params=None):
    key=os.environ['ROBINHOOD_API_KEY']; secret=SigningKey(base64.b64decode(os.environ['ROBINHOOD_PRIVATE_KEY'],validate=True))
    path=endpoint+('?' + urlencode(params) if params else '')
    stamp=str(int(time.time())); sig=secret.sign(f'{key}{stamp}{path}GET'.encode()).signature
    r=requests.get('https://trading.robinhood.com'+path,headers={'x-api-key':key,'x-timestamp':stamp,'x-signature':base64.b64encode(sig).decode()},timeout=12,allow_redirects=False)
    if r.status_code!=200: raise RuntimeError(f'Robinhood HTTP {r.status_code}')
    return r.json()
def products():
    # Follow pagination only on the known endpoint, never send credentials elsewhere.
    from urllib.parse import urlparse, parse_qsl
    endpoint='/api/v2/crypto/trading/trading_pairs/'; params=None; seen=set(); out={}
    for _ in range(30):
        d=rh_get(endpoint,params)
        for r in d['results']:
            if r.get('is_api_tradable') and r.get('status')=='tradable' and r.get('quote_code')=='USD': out[r['symbol']]=r
        nxt=d.get('next')
        if not nxt: return out
        u=urlparse(nxt)
        if u.path!=endpoint or u.netloc not in ('','trading.robinhood.com') or nxt in seen: raise RuntimeError('Unexpected product pagination')
        seen.add(nxt); params=parse_qsl(u.query)
    raise RuntimeError('Product pagination limit')
def estimate(k,qty,side):
    d=rh_get('/api/v2/crypto/trading/estimated_price/',{'symbol':symbol(k),'side':'both','quantity':format(Decimal(str(qty)),'f')})
    r=next(r for r in d['results'] if r['symbol']==symbol(k) and r['side']==side)
    stamp=datetime.fromisoformat(r['timestamp'].replace('Z','+00:00')).timestamp()
    if abs(time.time()-stamp)>60 or not math.isclose(float(r['quantity']),qty,rel_tol=1e-8,abs_tol=1e-12): raise ValueError('Stale or mismatched quote')
    return float(r['est_total_cost' if side=='ask' else 'est_total_credit']),float(r['est_fee']),float(r[side])

URL='https://api.kraken.com/0/public/'
def api(endpoint):
    with urllib.request.urlopen(URL+endpoint,timeout=30) as r: d=json.load(r)
    if d['error']: raise RuntimeError(str(d['error']))
    return d['result']
def connect(): return sqlite3.connect(DB,timeout=30)
def initial(): return {'start':None,'last':None,'universe':[],'history':{},'bots':{n:{'cash':300.,'positions':{},'fees':0.,'trades':0,'peak':300.,'drawdown':0.,'value':300.} for n in NAMES},'weights':[1/3]*3,'previous_scores':{},'previous_prices':{},'curve':[],'log':[],'reports':[],'status':'Waiting for first market snapshot','quote_failures':0,'quote_error':'','model':'live Robinhood estimates'}
def load():
    with connect() as c:
        c.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, data TEXT)'); r=c.execute('SELECT data FROM state WHERE id=1').fetchone()
    return json.loads(r[0]) if r else initial()
def save(s):
    with connect() as c: c.execute('INSERT OR REPLACE INTO state VALUES(1,?)',(json.dumps(s),))
def snapshot(s):
    pairs=api('AssetPairs'); ticks=api('Ticker'); candidates=[]; prices={}
    excluded={'USDT','USDC','DAI','TUSD','PYUSD','USDE','USDG','EUR','GBP','AUD','CAD','CHF','JPY','XAUT','PAXG','RLUSD','USDS','FDUSD','USDQ','EURQ','EURC','EURS','EURT','EURI','USDP','GUSD','USDD','FRAX','LUSD','USD0','USDX','USDL','USDA','USDB','USDK','USD1','USYC','BUIDL','UST','USTC','XSGD','GYEN','PAX','DAI','SDAI','SUSDE','USDF','USDH','USDT0'}
    for k,p in pairs.items():
        if k not in ticks or not p.get('wsname','').endswith('/USD') or p.get('status')!='online': continue
        base=p['wsname'].split('/')[0]; t=ticks[k]; price=float(t['c'][0]); bid=float(t['b'][0]); ask=float(t['a'][0]); volume=float(t['v'][1])*float(t['p'][1]);
        if price<=0 or bid<=0 or ask<bid: continue
        prices[base]=[price,bid,ask]
        if base not in excluded: candidates.append((volume,base))
    if not RH_PRODUCTS: RH_PRODUCTS.update(products())
    if not s['universe']: s['universe']=list(dict.fromkeys(b for _,b in sorted(candidates,reverse=True) if symbol(b) in RH_PRODUCTS))[:20]
    if len(s['universe'])!=20 or any(b not in prices for b in s['universe']): raise RuntimeError('Incomplete universe snapshot; no trades executed')
    return {b:prices[b] for b in s['universe']}
def signals(h):
    p=h[-1]; avg=statistics.mean(h[-12:]); sd=statistics.pstdev(h[-12:]); mom=p/h[-12]-1; z=(p-avg)/sd if sd else 0; breakout=p/max(h[-12:-1])-1
    return [max(-1,min(1,mom/.025)),max(-1,min(1,-z/2.5)),max(-1,min(1,breakout/.01))]
def value(b,q): return b['cash']+sum(v*q[k][0] for k,v in b['positions'].items())
def trade(s,n,k,qty,q,now,budget=None, historical=False):
    b=s['bots'][n]; buy=qty>0; qty=abs(qty)
    if not buy: qty=min(qty,b['positions'].get(k,0))
    if qty<=0: return False
    rh=n.startswith('Robinhood')
    if rh:
        try:
            if historical:
                if buy and budget is not None: qty=min(qty,budget/(q[k][2]*1.0095))
                price=q[k][2 if buy else 1]; fee=qty*price*.0095; total=qty*price+(fee if buy else -fee)
            else:
                product=RH_PRODUCTS[symbol(k)]; inc=Decimal(product['asset_increment']); qty=float((Decimal(str(qty))/inc).to_integral_value(rounding=ROUND_DOWN)*inc)
                if qty<=0 or qty>float(product['max_order_size']): return False
                total,fee,price=estimate(k,qty,'ask' if buy else 'bid')
                if buy and budget is not None and total>budget:
                    qty=float((Decimal(str(qty*budget/total*.999))/inc).to_integral_value(rounding=ROUND_DOWN)*inc)
                    if qty<=0: return False
                    total,fee,price=estimate(k,qty,'ask')
                if qty*price<float(product['min_order_amount']): return False
        except Exception as e:
            s['quote_failures']+=1; s['quote_error']=str(e) if isinstance(e,RuntimeError) else type(e).__name__; return False
    else:
        price=q[k][2]*(1+SLIP) if buy else q[k][1]*(1-SLIP); fee=qty*price*FEE; total=qty*price+(fee if buy else -fee)
    if not all(math.isfinite(x) and x>=0 for x in (total,fee,price)) or price<=0 or total<=0: return False
    if not math.isclose(total,qty*price+(fee if buy else -fee),rel_tol=1e-5,abs_tol=.02): return False
    if buy and total>min(b['cash'],budget if budget is not None else b['cash'])+1e-8: return False
    b['cash']+=-total if buy else total
    b['positions'][k]=b['positions'].get(k,0)+(qty if buy else -qty)
    if b['positions'][k]<1e-12: b['positions'].pop(k,None)
    b['fees']+=fee; b['trades']+=1
    s['log'].append({'time':now,'bot':n,'asset':k,'side':'BUY' if buy else 'SELL','usd':qty*price,'fee':fee,'total':total,'qty':qty,'price':price,'mark':q[k][0]})
    return True
def tick(s, q=None, now=None, persist=True, historical=False):
    now=int(time.time()) if now is None else now
    q=snapshot(s) if q is None else q
    store=save if persist else lambda s: None
    if s['start'] and now>=s['start']+DURATION:
        s['status']='Competition complete; final recorded marks frozen'; store(s); return
    for k,v in q.items(): s['history'][k]=(s['history'].get(k,[])+[v[0]])[-48:]
    if min(map(len,s['history'].values()))<12: s['status']='Warming up: collecting 12 five-minute observations'; s['last']=now; store(s); return
    if s['start'] is None: s['start']=now
    scores={k:signals(h) for k,h in s['history'].items()}
    if s['previous_scores']:
        rewards=[statistics.mean(s['previous_scores'][k][i]*(q[k][0]/s['previous_prices'][k]-1) for k in scores) for i in range(3)]
        w=[max(.05,w*math.exp(max(-2,min(2,20*r)))) for w,r in zip(s['weights'],rewards)]; s['weights']=[x/sum(w) for x in w]
    s['previous_scores']=scores; s['previous_prices']={k:v[0] for k,v in q.items()}
    for i,n in enumerate(NAMES):
        i=i%5
        b=s['bots'][n]; equity=value(b,q); b['peak']=max(b['peak'],equity); dd=1-equity/b['peak']; b['drawdown']=max(b['drawdown'],dd)
        if i==4:
            for k in q:
                if k not in b['positions']:
                    budget=300*.98/20
                    trade(s,n,k,budget/(q[k][2]*(1+SLIP)*(1+FEE)),q,now,budget,historical)
        else:
            score={k:(sum(x*y for x,y in zip(s['weights'],v)) if i==3 else v[i]) for k,v in scores.items()}; selected=set(sorted(score,key=score.get,reverse=True)[:5]); selected={k for k in selected if score[k]>.25}
            if dd>=.15 or b.get('halted'): b['halted']=True; selected=set()
            for k,qty in list(b['positions'].items()):
                if k not in selected and (score[k]<.05 or b.get('halted')): trade(s,n,k,-qty,q,now,historical=historical)
            for k in sorted(selected,key=score.get,reverse=True):
                if k in b['positions'] or len(b['positions'])>=5: continue
                budget=min(equity*.12,b['cash']-equity*.25)
                if budget>=10: trade(s,n,k,budget/(q[k][2]*(1+SLIP)*(1+FEE)),q,now,budget,historical)
        b['value']=value(b,q)
    s['last']=now; s['status']='Running (quote failures recorded)' if s['quote_failures'] else 'Running'; s['curve'].append({'time':now,**{n:b['value'] for n,b in s['bots'].items()}})
    day=(now-s['start'])//86400
    if day>0 and (not s['reports'] or day>s['reports'][-1]['day']): s['reports'].append({'day':day,'time':now,'bots':{n:{k:b[k] for k in ['value','fees','trades','drawdown']} for n,b in s['bots'].items()}})
    store(s)
def worker():
    while True:
        s=load()
        try:
            if s['start'] and time.time()>=s['start']+DURATION:
                s['status']='Competition complete; final recorded marks frozen'; save(s); return
            if not s['last'] or time.time()-s['last']>=INTERVAL: tick(s)
        except Exception as e: s=load(); s['status']='Market data unavailable; retrying: '+(str(e) if isinstance(e,RuntimeError) else type(e).__name__); save(s)
        time.sleep(15)
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path=urlsplit(self.path).path
        if path=='/health':
            self.send_response(200); self.end_headers(); self.wfile.write(b'OK'); return
        expected='Basic '+base64.b64encode(('arena:'+PASSWORD).encode()).decode()
        if not PASSWORD or not hmac.compare_digest(self.headers.get('Authorization','').encode(),expected.encode()):
            self.send_response(401); self.send_header('WWW-Authenticate','Basic realm="Crypto Arena"'); self.send_header('Cache-Control','no-store'); self.end_headers(); return
        if path=='/api/state': data=json.dumps(load()).encode(); typ='application/json'
        elif path=='/': data=open(os.path.join(os.path.dirname(__file__),'index.html'),'rb').read(); typ='text/html'
        else: self.send_error(404); return
        self.send_response(200); self.send_header('Content-Type',typ); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(data)
def backtest(path):
    # CSV: time,asset,price,bid,ask; complete synchronized 5-minute snapshots.
    groups={}
    with open(path,newline='') as f:
        for r in csv.DictReader(f):
            t=int(r['time']); k=r['asset']; p,b,a=[float(r[x]) for x in ('price','bid','ask')]
            if not (0<b<=p<=a) or not all(map(math.isfinite,(p,b,a))): raise ValueError('Invalid quote')
            if k in groups.setdefault(t,{}): raise ValueError('Duplicate quote')
            groups[t][k]=[p,b,a]
    s=initial(); s['model']='Historical approximation: 0.95% Robinhood fee, CSV bid/ask'; times=sorted(groups)
    if len(times)<13: raise ValueError('Need at least 13 snapshots')
    s['universe']=sorted(groups[times[0]])
    if len(s['universe'])!=20: raise ValueError('Need 20 assets')
    for i,t in enumerate(times):
        if set(groups[t])!=set(s['universe']) or (i and t-times[i-1]!=INTERVAL): raise ValueError('Incomplete or nonconsecutive snapshots')
        tick(s,groups[t],t,False,True)
        if s['status'].startswith('Competition complete'): break
    return s
if __name__=='__main__':
    if len(sys.argv)==3 and sys.argv[1]=='backtest':
        print(json.dumps(backtest(sys.argv[2]),indent=2)); sys.exit(0)
    if MODE not in ('test','official','paused'): raise ValueError('Invalid ARENA_MODE')
    if MODE=='official' and (not PASSWORD or not RUN_ID.startswith('official-')): raise ValueError('Official mode requires password and official run ID')
    if not PASSWORD: raise ValueError('ARENA_PASSWORD required')
    if MODE=='paused': Thread(target=lambda: None,daemon=True).start()
    else: Thread(target=worker,daemon=True).start()
    ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','8080'))),Handler).serve_forever()
