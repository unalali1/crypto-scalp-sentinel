"""V3 research protocol, independent of production rollout or order routing.

Only prospectively versioned, predeclared arms enter a promotion study.
A matched pair is an explicit opportunity ID, never a post-hoc nearest match.
Missing/expired observations veto promotion rather than becoming zero R.
"""
from collections import Counter, defaultdict
from math import isfinite
from random import Random

from .promotion import DAY_MS, ACTIVE, DECIDED_ZERO

VERSION="mature-all-ideas-v3"
MIN_DRAWS=5000


def _number(value):
    try:
        v=float(value)
        return v if isfinite(v) else None
    except (TypeError,ValueError,OverflowError):
        return None


def validate_plan(plan):
    required=("study_id","frozen_at_ms","start_ms","end_ms","horizon_ms",
              "commit","arms","attempted_hypotheses","regimes","seed","draws")
    if any(k not in plan for k in required):
        raise ValueError("incomplete preregistration")
    if not (plan["frozen_at_ms"]<plan["start_ms"]<plan["end_ms"]
            and plan["horizon_ms"]>0 and plan["draws"]>=MIN_DRAWS):
        raise ValueError("invalid study timing or bootstrap")
    arms=plan["arms"]
    trials=plan["attempted_hypotheses"]
    if (not isinstance(arms,dict) or len(arms)<2
            or not isinstance(trials,list) or len(trials)!=len(set(trials))
            or not set(arms)<=set(trials) or len(trials)<7):
        raise ValueError("all hypotheses including abandoned arms must be registered")
    if len(set(plan["regimes"]))<2 or not all(isinstance(v,dict) and
            all(isinstance(v.get(k),str) and v[k] for k in
                ("execution_version","decision_policy_version","selector_context_version"))
            for v in arms.values()):
        raise ValueError("regimes and version identities must be frozen")
    if not isinstance(plan["commit"],str) or len(plan["commit"])!=40 or any(
            x not in "0123456789abcdef" for x in plan["commit"]):
        raise ValueError("full frozen commit required")


def mature_rows(trades,plan,arm,asof_ms):
    """Common fixed observation horizon; recent ideas are not yet eligible."""
    end=min(plan["end_ms"],asof_ms-plan["horizon_ms"]+1)
    rows={}
    issues=Counter()
    recent=0
    for t in trades:
        p=t.get("journal_json") or {}
        if t.get("cohort",t.get("strategy_version"))!=arm:
            continue
        stamp=t.get("sent_at_ms")
        if not isinstance(stamp,int) or not plan["start_ms"]<=stamp<plan["end_ms"]:
            continue
        if stamp>=end:
            recent+=1
            continue
        key=p.get("paired_opportunity_id") or p.get("parent_setup") or p.get("setup_id")
        if not isinstance(key,str) or not key:
            issues["missing_opportunity_identity"]+=1
            continue
        if key in rows:
            issues["duplicate_opportunity"]+=1
            continue
        row=dict(key=key,symbol=t.get("symbol"),side=t.get("side"),sent_at_ms=stamp,
                 regime=p.get("regime","unknown"),status=t.get("status"),value=None,
                 stress=None,reason=None)
        rows[key]=row
        if any(p.get(k,"legacy")!=v for k,v in plan["arms"][arm].items()):
            row["reason"]="version_mismatch"
        elif not row["symbol"] or row["side"] not in ("LONG","SHORT"):
            row["reason"]="missing_identity"
        elif row["regime"] not in plan["regimes"]:
            row["reason"]="missing_or_unregistered_regime"
        elif row["status"] in ACTIVE:
            row["reason"]="expired_open"
        elif row["status"]=="DATA_GAP":
            row["reason"]="data_gap"
        elif (not isinstance(t.get("finished_at_ms"),int) or
                not stamp<=t["finished_at_ms"]<=min(asof_ms,stamp+plan["horizon_ms"])):
            row["reason"]="missing_or_outside_maturity_outcome"
        elif row["status"] in DECIDED_ZERO:
            row.update(value=0.0,stress=0.0)
        elif row["status"] not in ("STOPPED","TP2_HIT","TP1_THEN_BREAKEVEN","TP1_THEN_STOP",
                                   "TIMEOUT","TP1_TIMEOUT","AMBIGUOUS_ENTRY","AMBIGUOUS_EXIT",
                                   "TP1_AMBIGUOUS_EXIT"):
            row["reason"]="unknown_terminal_status"
        else:
            low=_number(p.get("net_r_low"))
            high=_number(p.get("net_r_high"))
            cost=_number(p.get("execution_cost_r_high",p.get("execution_cost_r")))
            embedded=_number(p.get("entry_friction_r",0.0))
            if p.get("entry_friction_embedded") and "entry_friction_r" not in p:
                embedded=None
            if (p.get("costs_complete") is not True or low is None or high is None or low>high
                    or cost is None or cost<0 or embedded is None or embedded<0):
                row["reason"]="incomplete_economics"
            else:
                # Subtract the largest possible additional execution allowance
                # from the conservative net lower bound. Funding unchanged.
                row.update(value=low,stress=low-cost-embedded)
        if row["reason"]:
            issues[row["reason"]]+=1
    return rows,issues,recent,end


def calendar_block_lower(rows,alpha,draws,seed,block_days=1):
    """Resample contiguous circular UTC calendar blocks including empty days."""
    if not rows or not 0<alpha<1 or draws<MIN_DRAWS or block_days<1:
        return None
    start=min(r["sent_at_ms"]//DAY_MS for r in rows)
    end=max(r["sent_at_ms"]//DAY_MS for r in rows)
    n=end-start+1
    if n<block_days or n>3660:
        return None
    values=[0.0]*n
    counts=[0]*n
    for r in rows:
        day=r["sent_at_ms"]//DAY_MS-start
        values[day]+=r["value"]
        counts[day]+=1
    rng=Random(seed)
    means=[]
    for _ in range(draws):
        total=count=0
        remaining=n
        while remaining:
            i=rng.randrange(n)
            length=min(block_days,remaining)
            for k in range(length):
                j=(i+k)%n
                total+=values[j]
                count+=counts[j]
            remaining-=length
        if count:
            means.append(total/count)
    # Degenerate sparse samples cannot quietly disappear.
    if len(means)!=draws:
        return None
    means.sort()
    return means[max(0,int(alpha*len(means))-1)]


def _concentration(rows):
    symbols=defaultdict(float)
    days=defaultdict(float)
    total=0.0
    for r in rows:
        gain=max(0.0,r["value"])
        symbols[r["symbol"]]+=gain
        days[r["sent_at_ms"]//DAY_MS]+=gain
        total+=gain
    return max(max(symbols.values(),default=0),max(days.values(),default=0))/total if total else None


def ledger_coverage(rows,events,plan,arm,end):
    """Match every mature recorded ledger event to its exact outcome."""
    if events is None:
        return dict(complete=False,reason="opportunity_ledger_not_supplied")
    expected=set()
    invalid=0
    for event in events:
        if event.get("cohort")!=arm or event.get("stage")!="recorded":
            continue
        stamp=event.get("observed_ms")
        if not isinstance(stamp,int):
            invalid+=1
            continue
        if not plan["start_ms"]<=stamp<end:
            continue
        p=event.get("details") or {}
        key=p.get("paired_opportunity_id") or event.get("opportunity_id")
        if not isinstance(key,str) or not key or (key,stamp) in expected:
            invalid+=1
        else:
            expected.add((key,stamp))
    observed={(key,row["sent_at_ms"]) for key,row in rows.items()}
    missing=expected-observed
    orphan=observed-expected
    return dict(complete=not (missing or orphan or invalid),
                expected=len(expected),observed=len(observed),
                missing_outcomes=len(missing),unregistered_outcomes=len(orphan),
                invalid_ledger_events=invalid)


def cohort_report(trades,plan,arm,asof_ms,control_export=None,opportunity_events=None):
    validate_plan(plan)
    if arm not in plan["arms"]:
        raise ValueError("unregistered arm")
    trades=list(trades)
    rows,issues,recent,end=mature_rows(trades,plan,arm,asof_ms)
    complete=[r for r in rows.values() if r["value"] is not None]
    n=len(complete)
    coverage=ledger_coverage(rows,opportunity_events,plan,arm,end)
    unresolved=sum(issues.values())
    regimes=Counter(r["regime"] for r in complete)
    span=(max(r["sent_at_ms"] for r in complete)-min(r["sent_at_ms"] for r in complete))/DAY_MS if n else 0
    alpha=.05/len(plan["attempted_hypotheses"])
    mean=sum(r["value"] for r in complete)/n if n else None
    stress=sum(r["stress"] for r in complete)/n if n else None
    concentration=_concentration(complete)
    gap_rate=issues["data_gap"]/len(rows) if rows else None
    reasons=[]
    if n<150:
        reasons.append("insufficient_matured_resolved_ideas")
    if span<56:
        reasons.append("insufficient_calendar_span")
    if sum(regimes[k]>=20 for k in plan["regimes"])<2:
        reasons.append("insufficient_preregistered_regimes")
    if unresolved:
        reasons.append("matured_ideas_unresolved")
    if not coverage["complete"]:
        reasons.append("opportunity_ledger_coverage_not_verified")
    if gap_rate is None or gap_rate>=.02:
        reasons.append("data_gap_rate")
    if stress is None or stress<=0:
        reasons.append("double_cost_not_positive")
    if concentration is None or concentration>=.25:
        reasons.append("positive_return_concentration")
    bounds={}
    for days in (1,3,7):
        bounds[str(days)]=calendar_block_lower(complete,alpha,plan["draws"],plan["seed"],days) if n>=150 and span>=56 else None
    if any(x is None or x<=0 for x in bounds.values()):
        reasons.append("block_lower_bound_not_positive")
    # Independent matched random/inverted controls are mandatory. Never
    # infer them from the observed candidate returns.
    null=matched_null_report(trades,plan,arm,asof_ms,control_export)
    if not null["passed"]:
        reasons.append("matched_null_controls_not_verified")
    if asof_ms<plan["end_ms"]+plan["horizon_ms"]:
        reasons.append("preregistered_window_not_mature")
    return dict(protocol=VERSION,study_id=plan["study_id"],arm=arm,
                window_start_ms=plan["start_ms"],mature_cutoff_exclusive_ms=end,
                matured_ideas=len(rows),recent_ideas=recent,resolved=n,
                no_entry=sum(r["status"] in DECIDED_ZERO for r in complete),
                unresolved_reasons=dict(issues),observed_span_days=span,
                regime_counts=dict(regimes),alpha_per_hypothesis=alpha,
                complete_case_mean_low_r=mean,
                primary_all_idea_mean_low_r=mean if not unresolved and coverage["complete"] else None,
                double_cost_mean_low_r=stress if not unresolved and coverage["complete"] else None,
                opportunity_coverage=coverage,
                block_lower_bounds=bounds,positive_gain_concentration=concentration,
                data_gap_rate=gap_rate,matched_null=null,reasons=reasons,
                numeric_gates_pass=not reasons,
                pass_all=False,
                promotion_review_required=True,
                external_control_provenance_requires_review=True,
                note="Research only; no automatic promotion or release gate.")


def paired_report(trades,plan,left,right,asof_ms,opportunity_events=None):
    validate_plan(plan)
    if left==right or left not in plan["arms"] or right not in plan["arms"]:
        raise ValueError("distinct registered arms required")
    trades=list(trades)
    a,ai,_,end=mature_rows(trades,plan,left,asof_ms)
    b,bi,_,_=mature_rows(trades,plan,right,asof_ms)
    ac=ledger_coverage(a,opportunity_events,plan,left,end)
    bc=ledger_coverage(b,opportunity_events,plan,right,end)
    deltas=[]
    mismatches=0
    incomplete=0
    for key in sorted(a.keys()&b.keys()):
        x,y=a[key],b[key]
        if (x["symbol"],x["side"],x["regime"],x["sent_at_ms"])!=(y["symbol"],y["side"],y["regime"],y["sent_at_ms"]):
            mismatches+=1
        elif x["value"] is None or y["value"] is None:
            incomplete+=1
        else:
            deltas.append(dict(sent_at_ms=x["sent_at_ms"],symbol=x["symbol"],
                               value=y["value"]-x["value"]))
    missing=len(a.keys()^b.keys())
    issues=sum(ai.values())+sum(bi.values())
    complete=not (missing or mismatches or incomplete or issues) and ac["complete"] and bc["complete"]
    alpha=.05/len(plan["attempted_hypotheses"])
    daily=defaultdict(lambda:{"pairs":0,"delta_total_r":0.0})
    for d in deltas:
        bucket=daily[d["sent_at_ms"]//DAY_MS]
        bucket["pairs"]+=1
        bucket["delta_total_r"]+=d["value"]
    return dict(protocol=VERSION,left=left,right=right,
                matched_resolved=len(deltas),unmatched_ideas=missing,
                identity_mismatches=mismatches,incomplete_pairs=incomplete,
                left_issues=dict(ai),right_issues=dict(bi),
                left_opportunity_coverage=ac,right_opportunity_coverage=bc,
                complete_pair_coverage=complete,
                complete_case_mean_delta=sum(d["value"] for d in deltas)/len(deltas) if deltas else None,
                paired_mean_delta=sum(d["value"] for d in deltas)/len(deltas) if deltas and complete else None,
                paired_lower_bounds={str(k):calendar_block_lower(deltas,alpha,plan["draws"],plan["seed"],k)
                                     if len(deltas)>=150 and complete else None for k in (1,3,7)},
                paired_daily=[dict(day_ms=k*DAY_MS,**v) for k,v in sorted(daily.items())])


def matched_null_report(trades,plan,arm,asof_ms,control_export):
    """Evaluate offline independently generated directional control outcomes.

    Each registered opportunity must have BOTH direction counterfactuals,
    simulated by the same frozen selection/execution policy. This function
    checks matching and arithmetic, not authenticity of external evidence.
    One random sign flip per UTC-day cluster preserves the original\n    intraday side pattern and shared shocks.
    """
    validate_plan(plan)
    result=dict(verified_match=False,random_p=None,inverted_mean_r=None,
                passed=False,reason=None)
    def reject(reason):
        result["reason"]=reason
        return result
    if not isinstance(control_export,dict):
        return reject("missing_control_export")
    if (control_export.get("study_id")!=plan["study_id"]
            or control_export.get("commit")!=plan["commit"]
            or control_export.get("arm")!=arm
            or control_export.get("method")!="matched-direction-replay-v1"
            or control_export.get("selection_execution_versions")!=plan["arms"][arm]
            or control_export.get("untouched_window") is not True):
        return reject("control_provenance_mismatch")
    candidates,issues,_,_=mature_rows(trades,plan,arm,asof_ms)
    if issues or len(candidates)<150:
        return reject("candidate_sample_incomplete")
    controls={}
    control_rows=control_export.get("rows")
    if not isinstance(control_rows,list):
        return reject("invalid_control_rows")
    for row in control_rows:
        if not isinstance(row,dict):
            return reject("invalid_control_rows")
        key=row.get("key")
        if not isinstance(key,str) or key in controls:
            return reject("duplicate_or_missing_control_key")
        controls[key]=row
    if set(candidates)!=set(controls):
        return reject("control_opportunity_coverage_mismatch")
    by_day=defaultdict(lambda:[0.0,0.0])
    inverted=observed=0.0
    for key,candidate in candidates.items():
        control=controls[key]
        if any(control.get(k)!=candidate[k] for k in ("symbol","regime","sent_at_ms")):
            return reject("control_context_mismatch")
        values={}
        for side in ("LONG","SHORT"):
            outcome=control.get(side)
            if not isinstance(outcome,dict) or outcome.get("costs_complete") is not True:
                return reject("unresolved_control_outcome")
            if outcome.get("status") in DECIDED_ZERO:
                values[side]=0.0
            elif outcome.get("status") in ACTIVE or outcome.get("status")=="DATA_GAP":
                return reject("unresolved_control_outcome")
            elif outcome.get("status") in ("STOPPED","TP2_HIT","TP1_THEN_BREAKEVEN",
                    "TP1_THEN_STOP","TIMEOUT","TP1_TIMEOUT","AMBIGUOUS_ENTRY",
                    "AMBIGUOUS_EXIT","TP1_AMBIGUOUS_EXIT"):
                value=_number(outcome.get("net_r_low"))
                if value is None:
                    return reject("unresolved_control_outcome")
                values[side]=value
            else:
                return reject("unknown_control_status")
        if abs(values[candidate["side"]]-candidate["value"])>1e-8:
            return reject("candidate_replay_mismatch")
        opposite="SHORT" if candidate["side"]=="LONG" else "LONG"
        observed+=candidate["value"]
        inverted+=values[opposite]
        day=by_day[candidate["sent_at_ms"]//DAY_MS]
        day[0]+=values[candidate["side"]]
        day[1]+=values[opposite]
    if len(by_day)<56:
        return reject("insufficient_independent_day_clusters")
    rng=Random(plan["seed"])
    blocks=list(by_day.values())
    exceed=sum(sum(x[rng.randrange(2)] for x in blocks)>=observed-1e-12
               for _ in range(plan["draws"]))
    n=len(candidates)
    p=(exceed+1)/(plan["draws"]+1)
    alpha=.05/len(plan["attempted_hypotheses"])
    result.update(verified_match=True,random_p=p,inverted_mean_r=inverted/n,
                  observed_mean_r=observed/n,clusters=len(by_day),
                  passed=p<alpha and observed>inverted,
                  reason=None if p<alpha and observed>inverted else "matched_null_not_passed")
    return result


def read_study_inputs(conn,plan):
    """Call inside a read-only repeatable-read transaction; no schema writes."""
    validate_plan(plan)
    arms=list(plan["arms"])
    bounds=(arms,plan["start_ms"],plan["end_ms"])
    outcomes=conn.execute("""SELECT cohort,trade FROM scalp_shadow_outcomes
        WHERE cohort=ANY(%s) AND sent_at_ms >= %s AND sent_at_ms < %s
        ORDER BY sent_at_ms,cohort,setup_id LIMIT 100001""",bounds).fetchall()
    events=conn.execute("""SELECT cohort,opportunity_id,stage,observed_ms,details
        FROM scalp_opportunity_events WHERE cohort=ANY(%s) AND observed_ms >= %s
        AND observed_ms < %s AND stage='recorded'
        ORDER BY observed_ms,cohort,opportunity_id LIMIT 100001""",bounds).fetchall()
    if len(outcomes)>100000 or len(events)>100000:
        raise ValueError("study exceeds bounded export capacity")
    return ([dict(t,cohort=cohort) for cohort,t in outcomes],
            [dict(zip(("cohort","opportunity_id","stage","observed_ms","details"),r)) for r in events])


def main():
    """Run a bounded read-only offline study from frozen JSON inputs."""
    import argparse
    import json
    from pathlib import Path
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export",help="JSON with plan, asof_ms, trades, ledger and optional controls")
    parser.add_argument("--database",action="store_true",help="Read outcomes and ledger using DATABASE_URL; no writes")
    args=parser.parse_args()
    file=Path(args.export)
    if file.stat().st_size>100_000_000:
        parser.error("study export exceeds 100 MB")
    payload=json.loads(file.read_text(encoding="utf-8"))
    plan=payload["plan"]
    validate_plan(plan)
    asof=payload["asof_ms"]
    controls=payload.get("controls",{})
    if args.database:
        import os
        import psycopg
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            trades,events=read_study_inputs(conn,plan)
    else:
        trades=payload["trades"]
        events=payload.get("opportunity_events")
    if not isinstance(trades,list) or len(trades)>100000:
        parser.error("invalid or oversized trade list")
    arms=list(plan["arms"])
    report=dict(protocol=VERSION,plan=plan,asof_ms=asof,
                arms=[cohort_report(trades,plan,arm,asof,controls.get(arm),events) for arm in arms],
                paired=[paired_report(trades,plan,left,right,asof,events)
                        for i,left in enumerate(arms) for right in arms[i+1:]],
                release_authorization=False,automatic_promotion=False)
    print(json.dumps(report,indent=2,allow_nan=False))


if __name__=="__main__":
    main()
