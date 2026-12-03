"""Bounded standard-strategy reports and durable at-most-once daily digest."""
import json
import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from .tracker import COLUMNS, ACTIVE
from .performance import summarize
from .notifier import send_telegram
from .journal import SCORE_LOW_COHORT

log=logging.getLogger('sentinel.forward')


def summarize_window(trades, scans, start, end):
    # Recommendations grouped by signal date, not actual account executions.
    selected=[t for t in trades if start <= t['sent_at_ms'] < end]
    rows=[dict(t, strategy_version=t['strategy_version']+'/'+
               (t.get('journal_json') or {}).get('strategy_revision','legacy')) for t in selected]
    def grouped(key):
        groups=defaultdict(list)
        for t in rows:
            groups[key(t)].append(t)
        result={}
        for name, group in sorted(groups.items()):
            normalized=[dict(t,strategy_version='ALL',symbol='ALL',side='ALL',
                journal_json=dict(t.get('journal_json') or {},regime='ALL')) for t in group]
            result[name]=summarize(normalized)[0]
        return result
    outcomes=Counter(t['status'] for t in rows)
    decisions=Counter(d['reason'] for s in scans for d in s.get('decisions',[]))
    blocked=Counter({k:v for k,v in decisions.items() if k not in ('sent','paper_recorded')})
    def avg(key):
        values=[t['journal_json'][key] for t in rows if (t.get('journal_json') or {}).get(key) is not None]
        return sum(values)/len(values) if values else None
    return dict(start_ms=start,end_ms=end,paper_only=True,
        scans=len(scans),symbol_evaluations=sum(s['symbols'] for s in scans),
        eligible=sum(s['eligible'] for s in scans),sent=len(rows),
        blocked=dict(blocked),gates=dict(sum((Counter(s.get('reasons',{})) for s in scans),Counter())),
        max_scan_ms=max((s.get('duration_ms',0) for s in scans),default=None),
        failed_symbols=sum(s.get('failed',0) for s in scans),outcomes=dict(outcomes),
        filled=sum(t.get('filled_at_ms') is not None for t in rows),
        no_entry_rate=sum(t['status'] in ('NO_ENTRY','INVALIDATED') for t in rows)/len(rows) if rows else None,
        active=sum(t['status'] in ACTIVE for t in rows),
        ambiguous=sum('AMBIGUOUS' in t['status'] for t in rows),
        tp1_observed=sum(t.get('tp1_at_ms') is not None for t in rows),
        tp2_observed=sum(t.get('tp2_at_ms') is not None for t in rows),
        mean_cost_r=avg('execution_cost_r'),mean_entry_drift_bps=avg('actual_entry_drift_bps'),
        mean_quote_age_ms=avg('quote_age_ms'),mean_candle_age_ms=avg('candle_age_ms'),
        total=grouped(lambda t:'ALL'),by_strategy=grouped(lambda t:t['strategy_version']),
        by_side=grouped(lambda t:t['side']),
        note='Signal-date cohort; active/incomplete excluded. Ambiguity is bounded, never called a win. No profitability claim.')


def score_comparison(trades,threshold=60):
    """Only prospectively tagged ideas; never mix old unfiltered recommendations."""
    selected=[t for t in trades if (t.get('journal_json') or {}).get('notification_policy')=='technical-score-v1'
              and t['journal_json'].get('score_threshold')==threshold]
    groups={}
    for group in ('above','below'):
        rows=[dict(t,strategy_version='ALL',symbol='ALL',side='ALL',
                   journal_json=dict(t['journal_json'],regime='ALL')) for t in selected
              if t['journal_json'].get('score_group')==group]
        groups[group]=summarize(rows)[0] if rows else {}
    return dict(threshold=threshold,groups=groups,
                first_observed_ms=min((t['sent_at_ms'] for t in selected),default=None),
                note='Independent paper ideas, not randomized trials. Silent timestamps are decision times; notified timestamps are send times.')


def add_review_readiness(result,now_ms):
    first=result['first_observed_ms']
    result['elapsed_days']=(now_ms-first)/86400000 if first is not None else 0
    result['review_ready']=(result['elapsed_days']>=7 and result['groups']['above'].get('resolved',0)>=100)
    return result


def read_score_study(conn,now_ms,threshold=60):
    # A bounded 30-day review window; source histories remain durable.
    start=now_ms-30*86400000
    rows=conn.execute('SELECT '+','.join(COLUMNS)+''' FROM scalp_signal_outcomes
        WHERE sent_at_ms >= %s AND sent_at_ms < %s
        AND journal_json->>'notification_policy'='technical-score-v1' ''',(start,now_ms)).fetchall()
    trades=[dict(zip(COLUMNS,row)) for row in rows]
    trades += [r[0] for r in conn.execute('''SELECT trade FROM scalp_shadow_outcomes
        WHERE cohort=%s AND sent_at_ms >= %s AND sent_at_ms < %s''',
        (SCORE_LOW_COHORT,start,now_ms)).fetchall()]
    conn.commit()
    return add_review_readiness(score_comparison(trades,threshold),now_ms)


def _median(values):
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    return (s[(n - 1) // 2] + s[n // 2]) / 2


def pro_cohort_diagnostics(trades, cohort):
    """Break down a pro shadow cohort by setup, side, session and median MFE/MAE."""
    selected = [t for t in trades if t.get('cohort') == cohort or t.get('strategy_version') == cohort]
    if not selected:
        return {}
    def _group(fn):
        buckets = defaultdict(list)
        for t in selected:
            buckets[fn(t)].append(t)
        out = {}
        for key, group in sorted(buckets.items()):
            norm = [dict(t, strategy_version='ALL', symbol='ALL', side='ALL',
                         journal_json=dict(t.get('journal_json') or {}, regime='ALL')) for t in group]
            summary = summarize(norm)[0]
            mfes = [t['journal_json']['mfe_r'] for t in group if (t.get('journal_json') or {}).get('mfe_r') is not None]
            maes = [t['journal_json']['mae_r'] for t in group if (t.get('journal_json') or {}).get('mae_r') is not None]
            summary['median_mfe_r'] = round(_median(mfes), 3) if mfes else None
            summary['median_mae_r'] = round(_median(maes), 3) if maes else None
            out[key] = summary
        return out
    return {
        'cohort': cohort,
        'total': _group(lambda _t: 'ALL').get('ALL', {}),
        'by_setup': _group(lambda t: (t.get('journal_json') or {}).get('pro_setup', 'unknown')),
        'by_side': _group(lambda t: t.get('side', 'unknown')),
        'by_session': _group(lambda t: (t.get('journal_json') or {}).get('session', 'unknown')),
        'by_tier': _group(lambda t: (t.get('journal_json') or {}).get('liquidity_tier', 'trend')),
    }


def experiment_diagnostics(trades):
    """Descriptive results only; pool tags overlap and are not independent arms."""
    groups=defaultdict(list)
    for t in trades:
        p=t.get("journal_json") or {}
        if p.get("experiment_version")!="pro-paired-v1":
            continue
        arm=t.get("cohort",t.get("strategy_version"))
        groups[(arm,"ALL")].append(t)
        if p.get("experiment_family")=="sfp-direction-veto":
            tags=set(p.get("swept_pools") or [])
            if p.get("local_5m_swept"):
                tags.add("local_5m")
            for tag in tags or {"unknown"}:
                groups[(arm,tag)].append(t)
    out=[]
    for (arm,tag),rows in sorted(groups.items()):
        valid=[t for t in rows if t["status"] in ("NO_ENTRY","INVALIDATED")
               or (t["status"] not in ACTIVE and t["status"]!="DATA_GAP"
                   and (t.get("journal_json") or {}).get("costs_complete") is True
                   and (t.get("journal_json") or {}).get("net_r_low") is not None)]
        values=[0.0 if t["status"] in ("NO_ENTRY","INVALIDATED") else t["journal_json"]["net_r_low"]
                for t in valid]
        markouts={str(n):[t["journal_json"]["markout_r"][str(n)] for t in rows
                           if t.get("journal_json",{}).get("markout_state")=="complete"]
                  for n in (1,5,15)}
        delays=[t["journal_json"]["realized_proxy_delay_ms"] for t in rows
                if t.get("journal_json",{}).get("realized_proxy_delay_ms") is not None]
        out.append(dict(arm=arm,pool=tag,ideas=len(rows),resolved=len(valid),
            no_entry=sum(t["status"] in ("NO_ENTRY","INVALIDATED") for t in rows),
            unresolved=len(rows)-len(valid),
            complete_case_mean_low_r=sum(values)/len(values) if values else None,
            mean_proxy_delay_ms=sum(delays)/len(delays) if delays else None,
            markout_counts={k:len(v) for k,v in markouts.items()},
            mean_markout_r={k:sum(v)/len(v) if v else None for k,v in markouts.items()},
            note="Descriptive only; pool tags overlap; market minute-open proxy is not observed executable quote."))
    return out


def confluence_diagnostics(conn,start,end):
    """Read context-only event metrics; no paper trade/return inference."""
    events=conn.execute("""SELECT symbol,delivery,context_details FROM scalp_price_zone_alerts
        WHERE alert_type='htf-proximity' AND detected_ms >= %s AND detected_ms < %s
        ORDER BY detected_ms LIMIT 100001""",(start,end)).fetchall()
    if len(events)>100000:
        return {"available":False,"reason":"window_exceeds_report_capacity"}
    groups=defaultdict(list)
    for symbol,delivery,details in events:
        groups[(details.get("timeframe","unknown"),details.get("side","unknown"))].append((symbol,delivery,details))
    result=[]
    for (tf,side),rows in sorted(groups.items()):
        distances=[d["distance_pct"] for _,_,d in rows if isinstance(d.get("distance_pct"),(int,float))]
        result.append(dict(timeframe=tf,side=side,alerts=len(rows),symbols=len({s for s,_,_ in rows}),
            delivery_counts=dict(Counter(status for _,status,_ in rows)),
            zone_inside=sum(d.get("distance")==0 for _,_,d in rows),
            structural_overlap=sum(bool(d.get("structural_sources")) for _,_,d in rows),
            mean_distance_pct=sum(distances)/len(distances) if distances else None))
    # Cumulative state counters, not a reconstruction of past daily counts.
    state=conn.execute("""SELECT count(*),COALESCE(sum(rearm_count),0),COALESCE(sum(observation_count),0)
        FROM scalp_price_zone_state WHERE zone_key LIKE '%%:4h:%%' OR zone_key LIKE '%%:1d:%%'""").fetchone()
    return dict(available=True,groups=result,cumulative_state=dict(zones=state[0],
        rearms=int(state[1]),observations=int(state[2])),
        note="Context-only alerts; state counters cumulative, not period-specific; no trading returns.")


def read_window(conn,start,end,threshold=60):
    rows=conn.execute('SELECT '+','.join(COLUMNS)+''' FROM scalp_signal_outcomes
        WHERE sent_at_ms >= %s AND sent_at_ms < %s
        AND strategy_version IN ('ema-pullback','breakout-retest')''',(start,end)).fetchall()
    trades=[dict(zip(COLUMNS,row)) for row in rows]
    scans=[r[0] for r in conn.execute('SELECT metrics FROM scalp_standard_scans WHERE observed_ms >= %s AND observed_ms < %s ORDER BY observed_ms',(start,end)).fetchall()]
    shadows=[r[0] for r in conn.execute("SELECT trade FROM scalp_shadow_outcomes WHERE cohort LIKE 'standard-%%' AND sent_at_ms >= %s AND sent_at_ms < %s",(start,end)).fetchall()]
    context=confluence_diagnostics(conn,start,end)
    conn.commit()
    report=summarize_window(trades,scans,start,end)
    report["htf_context_diagnostics"]=context
    low=[t for t in shadows if t.get('journal_json',{}).get('score_group')=='below'
         and t.get('journal_json',{}).get('notification_policy')=='technical-score-v1']
    paired=[t for t in shadows if t not in low]
    report['score_comparison']=score_comparison(trades+low,threshold)
    report['paired_shadows']=summarize([dict(t,symbol='ALL',side='ALL',journal_json=dict(t.get('journal_json') or {},regime='ALL')) for t in paired])
    report['pro_v1_diagnostics']=pro_cohort_diagnostics(paired,'standard-pro-v1')
    report['pro_v2_diagnostics']=pro_cohort_diagnostics(paired,'standard-pro-v2')
    report['pro_paired_experiments']=experiment_diagnostics(paired)
    return report


def format_digest(day, report):
    total=report['total'].get('ALL',{})
    fmt=lambda n: 'henüz yok' if n is None else f'{n:.3f}'
    lines=[f'Scalp Sentinel — {day} günlük paper özeti',
        f"Tarama {report['scans']} | Parite değerlendirmesi {report['symbol_evaluations']}",
        f"Uygun aday {report['eligible']} | Gönderim {report['sent']} | Varsayılan giriş {report['filled']}",
        f"Sonuçlar: {json.dumps(report['outcomes'],ensure_ascii=False)}",
        f"Açık {report['active']} | Belirsiz {report['ambiguous']} | Maliyeti tamamlanan {total.get('resolved',0)}",
        f"Net R (alt sınır): {fmt(total.get('mean_net_r_low'))} | PF: {fmt(total.get('profit_factor_low'))}",
        f"Azami düşüş: {fmt(total.get('max_drawdown_r_low'))}R | Kayıp serisi: {total.get('max_loss_streak',0)}",
        f"Engeller: {json.dumps(report['blocked'],ensure_ascii=False)}"]
    for name,result in report['by_strategy'].items():
        lines.append(f"{name}: {result['signals']} sinyal, {result['resolved']} sonuç, net R {fmt(result['mean_net_r_low'])}")
    comparison=report.get('score_study',report.get('score_comparison',{}))
    if comparison:
        lines.append('Puan karşılaştırması — '+('son 30 gün' if 'score_study' in report else 'rapor dönemi'))
    for group,result in comparison.get('groups',{}).items():
        label='Bildirim alan' if group=='above' else 'Sessiz izlenen'
        filled=result.get('filled',0); total_ideas=result.get('signals',0)
        lines.append(f"{label} (eşik {comparison['threshold']:g}): {total_ideas} fikir, {result.get('resolved',0)} sonuç; "
                     f"giriş {filled}/{total_ideas}, net R {fmt(result.get('mean_net_r_low'))}, PF {fmt(result.get('profit_factor_low'))}")
    if 'review_ready' in comparison:
        lines.append(f"İlk karşılaştırma için 7 gün ve 100 tamamlanmış {comparison['threshold']:g}+ işlem: "+
                     ('hazır (kârlılık kanıtı değildir).' if comparison['review_ready'] else 'henüz tamamlanmadı.'))
    for shadow in report.get('paired_shadows') or []:
        ver = shadow.get('version')
        if ver in ('standard-pro-v1', 'standard-pro-v2'):
            diag_key = 'pro_v2_diagnostics' if ver == 'standard-pro-v2' else 'pro_v1_diagnostics'
            diag = report.get(diag_key) or {}
            tot = diag.get('total') or {}
            mfe_mae = ''
            if tot.get('median_mfe_r') is not None or tot.get('median_mae_r') is not None:
                mfe_mae = f" | MFE/MAE {fmt(tot.get('median_mfe_r'))}/{fmt(tot.get('median_mae_r'))}R"
            lines.append(f"Shadow ({ver}): {shadow['signals']} fikir, {shadow['resolved']} sonuç; "
                         f"giriş {shadow['filled']}/{shadow['signals']}, net R {fmt(shadow.get('mean_net_r_low'))}, PF {fmt(shadow.get('profit_factor_low'))}{mfe_mae}")
            for setup_name, sres in (diag.get('by_setup') or {}).items():
                lines.append(f"  · {setup_name}: {sres['signals']} fikir, {sres['resolved']} sonuç, net R {fmt(sres.get('mean_net_r_low'))}, MFE/MAE {fmt(sres.get('median_mfe_r'))}/{fmt(sres.get('median_mae_r'))}R")
    lines.append('Sanal eşit risk hesabı; gerçek hesap getirisi değildir. Açık/eksik sonuç başarı sayılmaz.')
    return '\n'.join(lines)[:3900]


def maintain_reports(runner, now_ms):
    conn=runner.journal.conn
    if conn is None:
        return
    if runner.last_report != now_ms//3600000:
        report=read_window(conn,now_ms-86400000,now_ms,runner.cfg.standard_min_score)
        # Separate bounded log lines remain readable in hosted logs.
        log.info('standard_forward_24h %s',json.dumps({k:v for k,v in report.items() if k not in ('paired_shadows','pro_v1_diagnostics','pro_v2_diagnostics')},ensure_ascii=False))
        log.info('standard_paired_shadows %s',json.dumps(report['paired_shadows'],ensure_ascii=False))
        if report.get('pro_v2_diagnostics'):
            log.info('standard_pro_v2_diagnostics %s',json.dumps(report['pro_v2_diagnostics'],ensure_ascii=False))
        if report.get('pro_v1_diagnostics'):
            log.info('standard_pro_v1_diagnostics %s',json.dumps(report['pro_v1_diagnostics'],ensure_ascii=False))
        log.info('standard_score_study %s',json.dumps(read_score_study(conn,now_ms,runner.cfg.standard_min_score),ensure_ascii=False))
        runner.last_report=now_ms//3600000
    local=datetime.fromtimestamp(now_ms/1000,tz=ZoneInfo(runner.cfg.timezone))
    if local.hour >= runner.cfg.daily_summary_hour:
        end=local.replace(hour=0,minute=0,second=0,microsecond=0)
        start=end-timedelta(days=1)
        day=start.strftime('%Y-%m-%d')+' '+runner.cfg.timezone
        existing=conn.execute('SELECT delivery FROM scalp_daily_reports WHERE report_day=%s',(day,)).fetchone()
        conn.commit()
        if existing is None:
            report=read_window(conn,int(start.timestamp()*1000),int(end.timestamp()*1000),runner.cfg.standard_min_score)
            report['score_study']=read_score_study(conn,now_ms,runner.cfg.standard_min_score)
            status='reserved' if runner.cfg.daily_summary_enabled else 'disabled'
            row=conn.execute('''INSERT INTO scalp_daily_reports VALUES (%s,%s::jsonb,%s,%s)
                ON CONFLICT DO NOTHING RETURNING report_day''',(day,json.dumps(report),now_ms,status)).fetchone()
            conn.commit()
            if row and runner.cfg.daily_summary_enabled:
                try:
                    send_telegram(runner.cfg.telegram_token,runner.cfg.telegram_chat_id,format_digest(day,report))
                    status='sent'
                except Exception as exc:
                    status='uncertain'
                    log.warning('daily_summary_uncertain kind=%s',type(exc).__name__)
                conn.execute('UPDATE scalp_daily_reports SET delivery=%s WHERE report_day=%s',(status,day))
                conn.commit()
                log.info('standard_daily_summary day=%s delivery=%s',day,status)
    if runner.last_prune != now_ms//3600000:
        runner.journal.prune(now_ms,runner.cfg.archive_days)
        runner.last_prune=now_ms//3600000
