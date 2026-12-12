"""Read-only matched SFP research. No live scanner, order, or notifier imports."""
from __future__ import annotations
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
from json import dumps
from math import isfinite
import os
import random
from statistics import mean

PREFIX = "standard-pro-sfp-study-v1-"
ARMS = ("control30", "control60", "control120", "room30", "flow30", "pool30")
MAX_WINDOW_MS = 366 * 86400000
MAX_ROWS = 15000


def num(value):
    return float(value) if type(value) in (int, float) and isfinite(value) else None


def classify(trade):
    p = trade.get("journal_json") or {}
    state = trade.get("status")
    veto = bool(p.get("policy_veto"))
    filled = trade.get("filled_at_ms") is not None
    if state in ("INVALIDATED", "NO_ENTRY"):
        return dict(kind="veto" if veto else "no_fill", net=0.0, gross=None, cost=None,
                    funding_high=None, filled=False, state=state)
    net = num(p.get("net_r_low")) if p.get("costs_complete") else None
    return dict(kind="settled" if net is not None else "pending", net=net,
                gross=num(p.get("gross_r_low")) if net is not None else None,
                cost=num(p.get("execution_cost_r")) if net is not None else None,
                funding_high=num(p.get("funding_r_high")) if net is not None else None,
                filled=filled, state=state)


def avg(v):
    v = [a for a in v if a is not None]
    return round(mean(v), 6) if v else None


def stats(values):
    values = list(values)
    counts = Counter(x["kind"] for x in values)
    settled = [x for x in values if x["kind"] == "settled"]
    filled = [x for x in settled if x["filled"]]
    ambiguous = sum("AMBIGUOUS" in (x["state"] or "") for x in settled)
    return dict(ideas=len(values), veto=counts["veto"], no_fill=counts["no_fill"],
                settled=len(settled), pending=counts["pending"], filled_settled=len(filled),
                ambiguous_settled=ambiguous,
                net_per_decided=avg(x["net"] for x in values),
                net_per_settled=avg(x["net"] for x in settled),
                net_per_filled=avg(x["net"] for x in filled),
                gross_per_settled=avg(x["gross"] for x in settled),
                cost_per_settled=avg(x["cost"] for x in settled),
                funding_high_per_settled=avg(x["funding_high"] for x in settled))


def benchmark(grouped, k, observed):
    # Uniform draws of the same count from this paired sample. This is
    # descriptive, not a promotion p-value; it does not condition on regime.
    if not k or not grouped or observed is None or k > len(grouped):
        return None
    rng = random.Random(20261212)
    sims = sorted(mean(xs) for xs in (rng.sample(grouped, k) for _ in range(10000)))
    return dict(draws=len(sims), mean=round(mean(sims),6), lo_5=round(sims[499],6),
                hi_95=round(sims[9499],6),
                fraction_at_least_observed=round(sum(x>=observed-1e-10 for x in sims)/len(sims),4))


def analyze(rows):
    paired = defaultdict(dict)
    for cohort, setup, sent, trade in rows:
        arm = cohort.removeprefix(PREFIX)
        if arm not in ARMS or arm in paired[setup]:
            raise ValueError("unexpected or duplicate arm")
        paired[setup][arm] = (sent, trade)
    complete, output = [], []
    incomplete = 0
    for setup, group in sorted(paired.items(), key=lambda item: min(t[0] for t in item[1].values())):
        if set(group) != set(ARMS):
            incomplete += 1
            continue
        when, baseline = group["control30"]
        per = {k: classify(v[1]) for k, v in group.items()}
        output.append(dict(idea=sha256(str(setup).encode()).hexdigest()[:12],
                           sent_ms=when, symbol=baseline.get("symbol"), side=baseline.get("side"),
                           arms=per))
        complete.append(per)
    p = "pool30"
    b = "control30"
    comparable = [r for r in complete if r[p]["net"] is not None and r[b]["net"] is not None]
    accepted = [r for r in comparable if r[p]["kind"] != "veto"]
    rejected = [r for r in comparable if r[p]["kind"] == "veto"]
    matched_b = avg(r[b]["net"] for r in accepted)
    matched_p = avg(r[p]["net"] for r in accepted)
    return dict(
        opportunities=len(paired), groups_complete=len(complete), groups_incomplete=incomplete,
        comparable_pool_control=len(comparable), unmatched_or_pending_pool_control=len(complete)-len(comparable),
        arms={name:stats(r[name] for r in complete) for name in ARMS},
        pool=dict(accepted=len(accepted), rejected=len(rejected),
                  its_own_accepted=stats(r[p] for r in accepted),
                  control_same_accepted=stats(r[b] for r in accepted),
                  control_rejected=stats(r[b] for r in rejected),
                  paired_delta=round(matched_p-matched_b,6) if matched_p is not None and matched_b is not None else None,
                  random_same_k_control=benchmark([r[b]["net"] for r in comparable],
                                                 len(accepted),matched_b)),
        rows=output,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start-ms", type=int, required=True)
    parser.add_argument("--end-ms", type=int, required=True)
    args = parser.parse_args()
    if not 0 < args.end_ms - args.start_ms <= MAX_WINDOW_MS:
        raise ValueError("unexpected date window")
    import psycopg
    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10,
                          application_name="sfp_research_audit_readonly",
                          options="-c default_transaction_read_only=on -c statement_timeout=18000") as conn:
        with conn.cursor() as cur:
            cur.execute("SHOW transaction_read_only")
            if cur.fetchone() != ("on",):
                raise RuntimeError("read-only transaction required")
            cur.execute("""SELECT cohort,setup_id,sent_at_ms,trade
                FROM scalp_shadow_outcomes
                WHERE cohort = ANY(%s) AND sent_at_ms >= %s AND sent_at_ms < %s
                ORDER BY sent_at_ms, setup_id, cohort LIMIT %s""",
                ([PREFIX + arm for arm in ARMS], args.start_ms, args.end_ms, MAX_ROWS+1))
            rows = cur.fetchall()
    if len(rows) > MAX_ROWS:
        raise RuntimeError("requested row limit exceeded")
    analysis = analyze(rows)
    details = analysis.pop("rows")
    for row in details:
        print(dumps(dict(event="sfp_pair_row", **row), separators=(",", ":")), flush=True)
    print(dumps(dict(event="sfp_pair_audit", start_ms=args.start_ms, end_ms=args.end_ms,
                     readonly=True, **analysis), separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
