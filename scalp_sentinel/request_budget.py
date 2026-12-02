"""Conservative process-local public REST admission control.

Rolling windows deliberately overestimate exchange fixed-window consumption.
Server weight headers can include other clients sharing the IP. Never use
a lower header to refund in-flight reservations.
"""
from collections import Counter, deque
from threading import Lock
from math import isfinite
import time


def request_weight(path, params):
    if path.endswith("/klines"):
        n=int(params.get("limit",500))
        return 1 if n<100 else 2 if n<500 else 5 if n<=1000 else 10
    if path.endswith("/aggTrades"):
        return 20
    if path.endswith("/depth"):
        n=int(params.get("limit",500))
        return 2 if n<=50 else 5 if n<=100 else 10 if n<=500 else 20
    if path.endswith("/ticker/24hr"):
        return 1 if params.get("symbol") else 40
    if path.endswith("/ticker/bookTicker"):
        return 2 if params.get("symbol") else 5
    if path.endswith("/premiumIndex"):
        return 1 if params.get("symbol") else 10
    if path.endswith("/fundingRate") or path.endswith("/fundingInfo") or path.startswith("/futures/data/"):
        return 1  # local conservative allowance, independent IP quota below
    if path.endswith("/exchangeInfo") or path.endswith("/time"):
        return 1
    return 40  # unknown public read: conservative local allowance


class RequestBudget:
    def __init__(self, limit=1800, clock=time.monotonic):
        self.limit=limit
        self.clock=clock
        self.lock=Lock()
        self.weights=deque()
        self.funding=deque()
        self.statistics=deque()
        self.header_weight=0
        self.header_at=-1e30
        self.post_header_weight=0
        self.counts=Counter()
        self.latencies=deque(maxlen=512)

    @staticmethod
    def _expire(queue,now,window):
        while queue and queue[0][0]<=now-window:
            queue.popleft()

    def admit(self,path,params):
        now=self.clock()
        weight=request_weight(path,params)
        with self.lock:
            self._expire(self.weights,now,60)
            self._expire(self.funding,now,300)
            self._expire(self.statistics,now,300)
            local=sum(v for _,v in self.weights)
            header=(self.header_weight+self.post_header_weight
                    if now-self.header_at<60 else 0)
            group=(self.funding if path.endswith(("/fundingRate","/fundingInfo")) else
                   self.statistics if path.startswith("/futures/data/") else None)
            if max(local,header)+weight>self.limit or (group is not None and len(group)>=400):
                self.counts["budget_rejected"]+=1
                return False
            self.weights.append((now,weight))
            if group is not None:
                group.append((now,1))
            self.post_header_weight+=weight
            self.counts["requests"]+=1
            self.counts["reserved_weight"]+=weight
            self.counts["path:"+path]+=1
            return True

    def observe(self,headers,status,elapsed_ms):
        with self.lock:
            self.counts["http:"+str(status)]+=1
            if isfinite(elapsed_ms) and elapsed_ms>=0:
                self.latencies.append(elapsed_ms)
            try:
                value=int(headers.get("X-MBX-USED-WEIGHT-1M"))
            except (TypeError,ValueError):
                return
            now=self.clock()
            # Keep worst recent observed header and add requests admitted
            # since it, even when some requests are counted twice.
            if value>=0 and (now-self.header_at>=60 or value>self.header_weight):
                self.header_weight=value
                self.header_at=now
                self.post_header_weight=0

    def set_exchange_limit(self,rate_limits):
        with self.lock:
            for r in rate_limits:
                if r.get("rateLimitType")=="REQUEST_WEIGHT" and r.get("interval")=="MINUTE" and r.get("intervalNum")==1:
                    try:
                        limit=int(r["limit"])
                        if limit>0:
                            self.limit=min(self.limit,max(1,int(limit*.75)))
                    except (TypeError,ValueError,KeyError):
                        pass

    def snapshot(self):
        with self.lock:
            now=self.clock()
            self._expire(self.weights,now,60)
            latency=sorted(self.latencies)
            return dict(self.counts,weight_last_60s=sum(v for _,v in self.weights),
                        weight_limit=self.limit,server_header_weight=self.header_weight if now-self.header_at<60 else None,
                        latency_p95_ms=latency[min(len(latency)-1,int(.95*len(latency)))] if latency else None)
