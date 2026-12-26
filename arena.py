import json, time, sqlite3, os, urllib.request, statistics, math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
DB=os.getenv('ARENA_DB','arena.db'); FEE=.004; SLIP=.001; INTERVAL=300; DURATION=30*86400
NAMES=['Momentum','Contrarian','Volatility','Adaptive','Buy & Hold']
URL='https://api.kraken.com/0/public/'
def api(endpoint):
    with urllib.request.urlopen(URL+endpoint,timeout=30) as r: d=json.load(r)
    if d['error']: raise RuntimeError(str(d['error']))
    return d['result']
def connect(): return sqlite3.connect(DB,timeout=30)
def initial(): return {'start':None,'last':None,'universe':[],'history':{},'bots':{n:{'cash':300.,'positions':{},'fees':0.,'trades':0,'peak':300.,'drawdown':0.,'value':300.} for n in NAMES},'weights':[1/3]*3,'previous_scores':{},'previous_prices':{},'curve':[],'log':[],'reports':[],'status':'Waiting for first market snapshot'}
def load():
    with connect() as c:
        c.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, data TEXT)'); r=c.execute('SELECT data FROM state WHERE id=1').fetchone()
    return json.loads(r[0]) if r else initial()
def save(s):
    with connect() as c: c.execute('INSERT OR REPLACE INTO state VALUES(1,?)',(json.dumps(s),))
def snapshot(s):
    pairs=api('AssetPairs'); ticks=api('Ticker'); candidates=[]; prices={}
    excluded={'USDT','USDC','DAI','TUSD','PYUSD','USDE','USDG','EUR','GBP','AUD','CAD','CHF','JPY','XAUT','PAXG','RLUSD','USDS','FDUSD','USDQ','EURQ'}
    for k,p in pairs.items():
        if k not in ticks or not p.get('wsname','').endswith('/USD') or p.get('status')!='online': continue
        base=p['wsname'].split('/')[0]; t=ticks[k]; price=float(t['c'][0]); bid=float(t['b'][0]); ask=float(t['a'][0]); volume=float(t['v'][1])*float(t['p'][1]);
        if price<=0 or bid<=0 or ask<bid: continue
        prices[base]=[price,bid,ask]
        if base not in excluded: candidates.append((volume,base))
    if not s['universe']: s['universe']=[b for _,b in sorted(candidates,reverse=True)[:20]]
    if len(s['universe'])!=20 or any(b not in prices for b in s['universe']): raise RuntimeError('Incomplete universe snapshot; no trades executed')
    return {b:prices[b] for b in s['universe']}
def signals(h):
    p=h[-1]; avg=statistics.mean(h[-12:]); sd=statistics.pstdev(h[-12:]); mom=p/h[-12]-1; z=(p-avg)/sd if sd else 0; breakout=p/max(h[-12:-1])-1
    return [max(-1,min(1,mom/.025)),max(-1,min(1,-z/2.5)),max(-1,min(1,breakout/.01))]
def value(b,q): return b['cash']+sum(v*q[k][0] for k,v in b['positions'].items())
def trade(s,n,k,qty,q,now):
    b=s['bots'][n]; price=q[k][2]*(1+SLIP) if qty>0 else q[k][1]*(1-SLIP); gross=abs(qty)*price; fee=gross*FEE
    if qty>0 and gross+fee>b['cash']+1e-8: return
    b['cash']-=qty*price+fee; b['positions'][k]=b['positions'].get(k,0)+qty
    if b['positions'][k]<1e-10: b['positions'].pop(k,None)
    b['fees']+=fee; b['trades']+=1; s['log'].append({'time':now,'bot':n,'asset':k,'side':'BUY' if qty>0 else 'SELL','usd':round(gross,2),'fee':round(fee,4)})
def tick(s):
    now=int(time.time()); q=snapshot(s)
    if s['start'] and now>=s['start']+DURATION:
        s['status']='Competition complete; final recorded marks frozen'; save(s); return
    for k,v in q.items(): s['history'][k]=(s['history'].get(k,[])+[v[0]])[-48:]
    if min(map(len,s['history'].values()))<12: s['status']='Warming up: collecting 12 five-minute observations'; s['last']=now; save(s); return
    if s['start'] is None: s['start']=now
    scores={k:signals(h) for k,h in s['history'].items()}
    if s['previous_scores']:
        rewards=[statistics.mean(s['previous_scores'][k][i]*(q[k][0]/s['previous_prices'][k]-1) for k in scores) for i in range(3)]
        w=[max(.05,w*math.exp(max(-2,min(2,20*r)))) for w,r in zip(s['weights'],rewards)]; s['weights']=[x/sum(w) for x in w]
    s['previous_scores']=scores; s['previous_prices']={k:v[0] for k,v in q.items()}
    for i,n in enumerate(NAMES):
        b=s['bots'][n]; equity=value(b,q); b['peak']=max(b['peak'],equity); dd=1-equity/b['peak']; b['drawdown']=max(b['drawdown'],dd)
        if i==4:
            if not b['trades']:
                for k in q: trade(s,n,k,300*.98/20/(q[k][2]*(1+SLIP)*(1+FEE)),q,now)
        else:
            score={k:(sum(x*y for x,y in zip(s['weights'],v)) if i==3 else v[i]) for k,v in scores.items()}; selected=set(sorted(score,key=score.get,reverse=True)[:5]); selected={k for k in selected if score[k]>.25}
            if dd>=.15 or b.get('halted'): b['halted']=True; selected=set()
            for k,qty in list(b['positions'].items()):
                if k not in selected and (score[k]<.05 or b.get('halted')): trade(s,n,k,-qty,q,now)
            for k in sorted(selected,key=score.get,reverse=True):
                if k in b['positions'] or len(b['positions'])>=5: continue
                budget=min(equity*.12,b['cash']-equity*.25)
                if budget>=10: trade(s,n,k,budget/(q[k][2]*(1+SLIP)*(1+FEE)),q,now)
        b['value']=value(b,q)
    s['last']=now; s['status']='Running'; s['curve'].append({'time':now,**{n:b['value'] for n,b in s['bots'].items()}})
    day=(now-s['start'])//86400
    if day>len(s['reports']): s['reports'].append({'day':day,'time':now,'bots':{n:{k:b[k] for k in ['value','fees','trades','drawdown']} for n,b in s['bots'].items()}})
    save(s)
def worker():
    while True:
        s=load()
        try:
            if s['start'] and time.time()>=s['start']+DURATION:
                s['status']='Competition complete; final recorded marks frozen'; save(s); return
            if not s['last'] or time.time()-s['last']>=INTERVAL: tick(s)
        except Exception as e: s=load(); s['status']='Market data unavailable; retrying: '+str(e); save(s)
        time.sleep(15)
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path=='/api/state': data=json.dumps(load()).encode(); typ='application/json'
        elif self.path=='/': data=open(os.path.join(os.path.dirname(__file__),'index.html'),'rb').read(); typ='text/html'
        else: self.send_error(404); return
        self.send_response(200); self.send_header('Content-Type',typ); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(data)
if __name__=='__main__':
    Thread(target=worker,daemon=True).start(); ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','8080'))),Handler).serve_forever()
