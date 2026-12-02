"""Opt-in public USD-M depth diagnostic. Never a strategy input.

Run separately from the scanner. No credentials, account access, orders,
or database writes. REST remains the execution research authority.
"""
from decimal import Decimal
from math import isfinite
import json
import re
import time

PUBLIC_WS="wss://fstream.binance.com/public/stream?streams="
MAX_SYMBOLS=2
MAX_SECONDS=60
MAX_LEVELS=5000


class DepthState:
    def __init__(self,symbol):
        self.symbol=symbol
        self.reset()
        self.gaps=0

    def reset(self):
        self.bids={}
        self.asks={}
        self.last=None
        self.ready=False
        self.event_ms=None

    def _fail(self):
        self.gaps+=1
        self.reset()
        return False

    @staticmethod
    def _apply(book,rows):
        for price,qty in rows:
            p,q=Decimal(str(price)),Decimal(str(qty))
            if not p.is_finite() or not q.is_finite() or p<=0 or q<0:
                raise ValueError("invalid depth level")
            if q==0:
                book.pop(p,None)
            else:
                book[p]=q

    def seed(self,snapshot):
        self.reset()
        try:
            self.last=int(snapshot["lastUpdateId"])
            self._apply(self.bids,snapshot["bids"])
            self._apply(self.asks,snapshot["asks"])
            if self.last<0 or not self.bids or not self.asks or max(self.bids)>=min(self.asks):
                raise ValueError("invalid snapshot")
        except (KeyError,ValueError,TypeError,ArithmeticError):
            return self._fail()
        return True

    def event(self,data):
        if self.last is None:
            return False
        try:
            if data.get("s")!=self.symbol or data.get("e")!="depthUpdate":
                return self._fail()
            first,last,prev,stamp=(int(data[k]) for k in ("U","u","pu","E"))
            if first>last or stamp<=0:
                return self._fail()
            if not self.ready and last<self.last:
                return False # buffered before REST snapshot
            if self.ready:
                if last<=self.last:
                    return False # obsolete or duplicate
                if prev!=self.last or stamp<self.event_ms:
                    return self._fail()
            elif not first<=self.last<=last:
                return self._fail()
            self._apply(self.bids,data["b"])
            self._apply(self.asks,data["a"])
            if (not self.bids or not self.asks or max(self.bids)>=min(self.asks)
                    or len(self.bids)+len(self.asks)>MAX_LEVELS):
                return self._fail()
            self.last=last
            self.event_ms=stamp
            self.ready=True
            return True
        except (KeyError,ValueError,TypeError,ArithmeticError):
            return self._fail()

    def quote(self,asof_ms,max_age_ms=2000):
        if not self.ready or not -1000<=asof_ms-self.event_ms<=max_age_ms:
            return None
        bid,ask=max(self.bids),min(self.asks)
        return dict(symbol=self.symbol,bidPrice=str(bid),askPrice=str(ask),
                    bidQty=str(self.bids[bid]),askQty=str(self.asks[ask]),
                    time=self.event_ms,source="diagnostic_depth_only")


def run_pilot(symbols,seconds,client,connect,clock=time.monotonic):
    symbols=tuple(dict.fromkeys(symbols))
    if not 1<=len(symbols)<=MAX_SYMBOLS or any(not re.fullmatch(r"[A-Z0-9]{3,30}USDT",s) for s in symbols):
        raise ValueError("pilot accepts one or two USDT symbols")
    if not 1<=seconds<=MAX_SECONDS:
        raise ValueError("pilot duration 1..60 seconds")
    from .exchange_clock import ExchangeClock
    exchange_clock=ExchangeClock.measure(client)
    states={s:DepthState(s) for s in symbols}
    metrics={s:dict(accepted=0,stale_quotes=0,resyncs=0) for s in symbols}
    deadline=clock()+seconds
    stream=PUBLIC_WS+"/".join(s.lower()+"@depth@100ms" for s in symbols)
    socket=connect(stream,timeout=min(3,seconds))
    try:
        # Socket is connected before the REST snapshot; queued events bridge.
        for s,state in states.items():
            if clock()+10>=deadline:
                break
            state.seed(client.get("/fapi/v1/depth",symbol=s,limit=1000))
        while clock()<deadline:
            socket.settimeout(max(.01,min(1,deadline-clock())))
            try:
                raw=socket.recv()
            except TimeoutError:
                continue
            except Exception:
                # A disconnected transport cannot carry a valid local book.
                for state in states.values():
                    state.reset()
                break
            if not raw:
                for state in states.values():
                    state.reset()
                break
            try:
                data=json.loads(raw)["data"]
                state=states.get(data.get("s"))
                if state is None:
                    continue
            except (ValueError,KeyError,TypeError,AttributeError):
                continue
            s=state.symbol
            if state.event(data):
                metrics[s]["accepted"]+=1
                if state.quote(exchange_clock.now()) is None:
                    metrics[s]["stale_quotes"]+=1
            if state.last is None and metrics[s]["resyncs"]<2 and clock()+10<deadline:
                metrics[s]["resyncs"]+=1
                state.seed(client.get("/fapi/v1/depth",symbol=s,limit=1000))
    finally:
        socket.close()
    return dict(mode="diagnostic_only",symbols={s:dict(metrics[s],gaps=state.gaps,
                ready_at_end=state.quote(exchange_clock.now()) is not None)
                for s,state in states.items()})


def main():
    import argparse
    import os
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols",default="BTCUSDT,ETHUSDT")
    parser.add_argument("--seconds",type=int,default=30)
    args=parser.parse_args()
    if os.getenv("DEPTH_PILOT_ENABLED","").lower() not in ("true","1"):
        parser.error("DEPTH_PILOT_ENABLED is disabled")
    from .binance_client import BinanceClient
    import websocket
    def connect(*a,**kw):
        raw=websocket.create_connection(*a,**kw)
        class Socket:
            def settimeout(self,t): raw.settimeout(t)
            def recv(self):
                try: return raw.recv()
                except websocket.WebSocketTimeoutException as exc: raise TimeoutError() from exc
            def close(self): raw.close()
        return Socket()
    print(json.dumps(run_pilot(args.symbols.upper().split(","),args.seconds,
                    BinanceClient("https://fapi.binance.com"),connect),indent=2))


if __name__=="__main__":
    main()
