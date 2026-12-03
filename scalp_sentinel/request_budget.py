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
        self.funding_large=deque()
        self.statistics=deque()
        self._inflight={}
        self._completed=deque()
        self._next_token=1
        self.header_weight=0
        self.header_at=-1e30
        self.post_header_completed_weight=0
        self.counts=Counter()
        self.latencies=deque(maxlen=512)

    @staticmethod
    def _expire(queue,now,window):
        while queue and queue[0][0]<=now-window:
            queue.popleft()

    def _inflight_weight_locked(self, now):
        expired=[tok for tok,(ts,_) in self._inflight.items() if now-ts>=60]
        for tok in expired:
            del self._inflight[tok]
        return sum(w for _,w in self._inflight.values())

    def _admit_locked(self, path, params, track_inflight):
        now=self.clock()
        weight=request_weight(path,params)
        self._expire(self.weights,now,60)
        self._expire(self._completed,now,60)
        self._expire(self.funding,now,300)
        self._expire(self.funding_large,now,300)
        self._expire(self.statistics,now,300)
        local=sum(v for _,v,_ in self.weights)
        inflight=self._inflight_weight_locked(now)
        header=(self.header_weight+inflight+self.post_header_completed_weight
                if now-self.header_at<60 else 0)
        is_funding_rate=path.endswith("/fundingRate")
        is_funding_info=path.endswith("/fundingInfo")
        large_funding=False
        if is_funding_rate:
            try:
                large_funding=int(params.get("limit",100))>200
            except (TypeError,ValueError):
                large_funding=True
        is_stats=path.startswith("/futures/data/")
        if (max(local,header)+weight>self.limit
                or ((is_funding_rate or is_funding_info) and len(self.funding)>=400)
                or (large_funding and len(self.funding_large)>=75)
                or (is_stats and len(self.statistics)>=400)):
            self.counts["budget_rejected"]+=1
            return None if track_inflight else False
        token=None
        if track_inflight:
            token=self._next_token
            self._next_token+=1
            self._inflight[token]=(now,weight)
        else:
            self._completed.append((now,weight,None))
            self.post_header_completed_weight+=weight
        self.weights.append((now,weight,token))
        if is_funding_rate or is_funding_info:
            self.funding.append((now,1))
        if large_funding:
            self.funding_large.append((now,1))
        if is_stats:
            self.statistics.append((now,1))
        self.counts["requests"]+=1
        self.counts["reserved_weight"]+=weight
        self.counts["path:"+path]+=1
        return token if track_inflight else True

    def admit(self,path,params):
        with self.lock:
            return bool(self._admit_locked(path,params,track_inflight=False))

    def acquire(self,path,params):
        with self.lock:
            return self._admit_locked(path,params,track_inflight=True)

    def release(self,token):
        if token is None:
            return
        with self.lock:
            entry=self._inflight.pop(token,None)
            if entry is not None:
                now=self.clock()
                _,weight=entry
                self._completed.append((now,weight,token))
                self.post_header_completed_weight+=weight

    def observe(self,headers,status,elapsed_ms,token=None):
        with self.lock:
            now=self.clock()
            self.counts["http:"+str(status)]+=1
            if isfinite(elapsed_ms) and elapsed_ms>=0:
                self.latencies.append(elapsed_ms)
            entry=self._inflight.pop(token,None) if token is not None else None
            try:
                value=int(headers.get("X-MBX-USED-WEIGHT-1M"))
            except (TypeError,ValueError):
                if entry is not None:
                    self._completed.append((now,entry[1],token))
                    self.post_header_completed_weight+=entry[1]
                return
            if value<0:
                if entry is not None:
                    self._completed.append((now,entry[1],token))
                    self.post_header_completed_weight+=entry[1]
                return
            self._expire(self._completed,now,60)
            sent_at=(entry[0] if entry is not None else
                     now-(max(0.0,elapsed_ms)/1000.0 if isfinite(elapsed_ms) else 0.0))
            completed_since_sent=sum(
                w for done_ts,w,tok in self._completed
                if done_ts>=sent_at and (token is None or tok!=token)
            )
            if now-self.header_at>=60:
                self.header_weight=value
                self.header_at=now
                self.post_header_completed_weight=completed_since_sent
            elif entry is not None:
                if value>self.header_weight:
                    self.header_weight=value
                    self.header_at=now
                    self.post_header_completed_weight=completed_since_sent
                else:
                    self._completed.append((now,entry[1],token))
                    if entry[0]>=self.header_at:
                        self.post_header_completed_weight+=entry[1]
            else:
                if value>self.header_weight:
                    self.header_weight=value
                    self.header_at=now
                    self.post_header_completed_weight=max(self.post_header_completed_weight,completed_since_sent)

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
            inflight=self._inflight_weight_locked(now)
            latency=sorted(self.latencies)
            return dict(self.counts,weight_last_60s=sum(v for _,v,_ in self.weights),
                        inflight_weight=inflight,
                        weight_limit=self.limit,server_header_weight=self.header_weight if now-self.header_at<60 else None,
                        latency_p95_ms=latency[min(len(latency)-1,int(.95*len(latency)))] if latency else None)
