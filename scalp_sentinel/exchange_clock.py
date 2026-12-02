"""Conservative exchange-time interval, independent of local wall-clock jumps."""
from dataclasses import dataclass
import time


@dataclass(frozen=True)
class ExchangeClock:
    server_ms: int
    sent_mono: float
    received_mono: float
    wall_at_receipt_ms: int

    @classmethod
    def measure(cls, client):
        start=time.monotonic()
        server=int(client.get("/fapi/v1/time")["serverTime"])
        end=time.monotonic()
        return cls(server,start,end,int(time.time()*1000))

    def bounds(self, monotonic_now=None):
        now=time.monotonic() if monotonic_now is None else monotonic_now
        if now<self.received_mono or self.received_mono<self.sent_mono:
            raise ValueError("invalid monotonic observation")
        # Server timestamp sampled somewhere between request and response.
        return (self.server_ms+int((now-self.received_mono)*1000),
                self.server_ms+int((now-self.sent_mono)*1000+0.999999))

    def now(self):
        return self.bounds()[0]

    @property
    def uncertainty_ms(self):
        return int((self.received_mono-self.sent_mono)*1000+0.999999)

    @property
    def offset_ms(self):
        return self.server_ms+self.uncertainty_ms/2-self.wall_at_receipt_ms

    def closed(self, close_ms, safety_ms=250, monotonic_now=None):
        return close_ms+safety_ms<=self.bounds(monotonic_now)[0]

    def quote_fresh(self, source_ms, max_age_ms=15000, future_ms=2000, monotonic_now=None):
        low,high=self.bounds(monotonic_now)
        return low-source_ms>=-future_ms and high-source_ms<=max_age_ms
