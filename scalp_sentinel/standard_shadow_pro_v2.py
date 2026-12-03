"""Professional v2 shadow scalp engine: RS vs BTC, MTF confluence, funding, micro-divergence, setup-specific scoring."""
from datetime import datetime, timezone
from math import isfinite

from .confluence import _rsi
from .engine import Signal, atr, candles, ema, price_round
from .standard_quality import regime_context
from .standard_shadow_pro import (
    FIVE_MINUTES,
    _btc_aligned,
    _daily_vwap,
    _htf_sweep_pools,
    _room_r,
    _taker_flow,
)

PRO_V2_COHORT = "standard-pro-v2"


def funding_schedule_metadata(premium_info):
    """Extract observed funding schedule metadata without altering selection gates."""
    if not premium_info or premium_info.get("next_funding_time_ms") is None:
        return {}
    try:
        next_ts = int(premium_info["next_funding_time_ms"])
    except (TypeError, ValueError, OverflowError):
        return {}
    if next_ts <= 0:
        return {}
    meta = {
        "funding_schedule_observed_ms": premium_info.get("premium_observed_ms"),
        "funding_next_time_ms": next_ts,
        "funding_expected_times": [next_ts],
    }
    if premium_info.get("funding_interval_hours") is not None:
        try:
            interval = int(premium_info["funding_interval_hours"])
            if 1 <= interval <= 24:
                meta["funding_interval_hours"] = interval
        except (TypeError, ValueError, OverflowError):
            pass
    if premium_info.get("funding_info_observed_ms") is not None:
        try:
            meta["funding_info_observed_ms"] = int(premium_info["funding_info_observed_ms"])
        except (TypeError, ValueError, OverflowError):
            pass
    return meta


def session_bucket(ts_ms):
    """Classify UTC timestamp into liquidity session buckets."""
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    minutes = dt.hour * 60 + dt.minute
    if minutes < 7 * 60:
        return "asia"
    if minutes < 12 * 60 + 30:
        return "london"
    if minutes < 20 * 60:
        return "ny"
    return "off_hours"


def rs_vs_btc_bps(snapshot, btc_snapshot):
    """Compute weighted 15m/1h relative strength of symbol vs BTC in basis points."""
    if not btc_snapshot or snapshot is btc_snapshot:
        return 0.0
    five = candles(snapshot.get("5m") or [])
    btc_five = candles(btc_snapshot.get("5m") or [])
    if len(five) < 15 or len(btc_five) < 15:
        return 0.0
    if five[-1].ts != btc_five[-1].ts:
        return 0.0
    s15 = (five[-1].c / five[-4].c - 1.0) * 10_000
    b15 = (btc_five[-1].c / btc_five[-4].c - 1.0) * 10_000
    s1h = (five[-1].c / five[-13].c - 1.0) * 10_000
    b1h = (btc_five[-1].c / btc_five[-13].c - 1.0) * 10_000
    return 0.6 * (s15 - b15) + 0.4 * (s1h - b1h)


def htf_confluence_context(side, entry, risk, zones):
    """Check whether 4h/1d divergence zones block the path or confirm an A+ MTF setup."""
    if not zones or risk <= 0:
        return "neutral", False
    sign = 1 if side == "LONG" else -1
    aligned = False
    for zone in zones:
        low, high, z_atr = zone["zone_low"], zone["zone_high"], zone["atr"]
        if zone["side"] != side:
            # Opposing 4h/1d zone directly ahead (or containing entry) blocks the trade.
            if low <= entry <= high:
                return "opposing_wall", True
            ahead = (low - entry) if sign == 1 else (entry - high)
            if 0 < ahead <= 1.0 * risk:
                return "opposing_wall", True
        else:
            dist = 0.0 if low <= entry <= high else (entry - high if entry > high else low - entry)
            if dist <= max(0.75 * z_atr, entry * 0.004):
                aligned = True
    return ("aligned_mtf" if aligned else "neutral"), False


def _micro_rsi_divergence(five, side):
    """Detect 5m bullish/bearish RSI divergence against the prior 30-bar swing extreme."""
    closes = [b.c for b in five]
    rsi_vals = _rsi(closes, 14)
    if len(five) < 40 or rsi_vals[-1] is None:
        return False
    start = len(five) - 32
    end = len(five) - 2
    if side == "LONG":
        ref_i = min(range(start, end), key=lambda i: five[i].l)
        swept = min(five[-1].l, five[-2].l) < five[ref_i].l
        return bool(swept and rsi_vals[ref_i] is not None and rsi_vals[-1] > rsi_vals[ref_i] + 1.5)
    ref_i = max(range(start, end), key=lambda i: five[i].h)
    swept = max(five[-1].h, five[-2].h) > five[ref_i].h
    return bool(swept and rsi_vals[ref_i] is not None and rsi_vals[-1] < rsi_vals[ref_i] - 1.5)


def _wick_rejection_ratio(bars, side):
    """Measure the strongest rejection wick share across the sweep/reclaim bars."""
    best = 0.0
    for b in bars:
        span = b.h - b.l
        if span <= 0:
            continue
        wick = (min(b.o, b.c) - b.l) if side == "LONG" else (b.h - max(b.o, b.c))
        best = max(best, wick / span)
    return best


def _build_v2_signal(symbol, side, strategy, five, a5, rvol, spread, tick, stop_raw,
                     checks, reason, d1, d3, ctx, room, tp1_r, tp2_r, tp1_fraction,
                     hold_minutes, entry_at_book, cfg, extra_research):
    sign = 1 if side == "LONG" else -1
    entry = five[-1].c
    stop = price_round(stop_raw, tick, up=sign == -1)
    risk = sign * (entry - stop)
    risk_ok = (isfinite(entry) and entry > 0 and risk > 0
               and 0.55 <= risk / a5 <= 2.50
               and risk / entry <= 0.015 and 0.001 <= a5 / entry <= 0.025)
    checks["ATR / stop / volatility"] = bool(risk_ok)
    checks["structure room"] = room >= 1.15
    tp1 = price_round(entry + sign * tp1_r * risk, tick, up=sign == 1)
    tp2 = price_round(entry + sign * tp2_r * risk, tick, up=sign == 1)
    eligible = all(checks.values())
    sig = Signal(symbol, side, sum(checks.values()), checks, entry, stop, tp1, tp2,
                 a5, rvol, d1, d3, 0.0, spread, tick, five[-1].ts, entry, eligible)
    sig.strategy_version = strategy
    sig.setup_id = f"{symbol}:{side}:{strategy}:{five[-1].ts}"
    sig.timeframe_ms = FIVE_MINUTES
    sig.technical_reason = reason
    sig.tp1_r = tp1_r
    sig.tp2_r = tp2_r
    sig.tp1_fraction = tp1_fraction
    sig.cost_adjusted_be = True
    sig.entry_at_book = entry_at_book
    sig.max_cost_r_override = cfg.pro_max_cost_r
    sig.max_hold_minutes_override = hold_minutes
    sig.max_spread_bps_override = getattr(cfg, "pro_max_spread_bps", 5.0)
    sig.research = dict(
        ctx,
        pro_setup=strategy,
        taker_delta_1=round(d1, 4),
        taker_delta_3=round(d3, 4),
        room_to_structure_r=round(room, 3),
        session=session_bucket(five[-1].ts + FIVE_MINUTES),
        strategy_revision="standard-pro-v2",
    )
    sig.research.update(extra_research)
    return sig


def assess_pro_v2(symbol, snapshot, tick_size, btc_snapshot, cfg,
                  premium_info=None, confluence_zones=None, context_decision_ms=None):
    """Evaluate professional v2 shadow setups (pro-sfp-v2 and pro-vcp-v2)."""
    strict=getattr(cfg,"pro_strict_context_enabled",False)
    context={}
    if strict:
        from .pro_context import validate_context
        reasons,context=validate_context(symbol,snapshot,btc_snapshot,premium_info,
                                         confluence_zones,context_decision_ms)
        if reasons:
            return [],reasons
    if snapshot.get("asof_ms") is not None:
        now = snapshot["asof_ms"]
        for tf, duration in (("5m", 300000), ("15m", 900000)):
            rows = snapshot[tf]
            if any(int(r[6]) + 250 > now for r in rows) or int(rows[-1][0]) != now // duration * duration - duration:
                raise ValueError("unclosed_or_stale_candles")
    five = candles(snapshot["5m"])
    fifteen = candles(snapshot["15m"])
    if len(five) < 60 or len(fifteen) < 60:
        raise ValueError("insufficient_closed_candles")
    book = snapshot["book"]
    bid = float(book["bidPrice"])
    ask = float(book["askPrice"])
    quote_volume = float(snapshot["ticker"]["quoteVolume"])
    if not all(isfinite(v) and v > 0 for v in (bid, ask, quote_volume)) or ask <= bid:
        raise ValueError("invalid_book_or_volume")
    spread = (ask - bid) / ((ask + bid) / 2) * 10_000
    min_vol = getattr(cfg, "pro_min_quote_volume_usdt", 25_000_000.0)
    max_spread = getattr(cfg, "pro_max_spread_bps", 5.0)
    prefilter = []
    if quote_volume < min_vol:
        prefilter.append("pro2_quote_volume")
    if spread > max_spread:
        prefilter.append("pro2_spread")
    if len(snapshot.get("taker") or []) < 6:
        prefilter.append("pro2_missing_taker")
    if "bidQty" in book and "askQty" in book:
        try:
            top_notional = min(bid * float(book["bidQty"]), ask * float(book["askQty"]))
            if not isfinite(top_notional) or top_notional < 2500.0:
                prefilter.append("pro2_thin_book")
        except (TypeError, ValueError):
            prefilter.append("pro2_thin_book")
    if prefilter:
        return [], prefilter

    a5 = atr(five)
    if not isfinite(a5) or a5 <= 0:
        raise ValueError("invalid_atr")
    ctx = regime_context(snapshot)
    if ctx["regime"] == "SHOCK":
        return [], ["pro2_shock_regime"]

    closes5 = [b.c for b in five]
    closes15 = [b.c for b in fifteen]
    e9_5, e21_5 = ema(closes5, 9)[-1], ema(closes5, 21)[-1]
    e21_15, e50_15 = ema(closes15, 21)[-1], ema(closes15, 50)[-1]
    hourly_rows = snapshot.get("1h") or []
    hour = candles(hourly_rows) if len(hourly_rows) >= 30 else []
    e21_1h = ema([b.c for b in hour], 21)[-1] if hour else None
    atr_1h = atr(hour) if hour else 0.0

    avg_vol = sum(b.v for b in five[-21:-1]) / 20
    last5 = five[-1]
    rvol = last5.v / avg_vol if avg_vol > 0 else 0.0
    span = last5.h - last5.l
    close_loc = (last5.c - last5.l) / span if span > 0 else 0.5
    body_ratio = abs(last5.c - last5.o) / span if span > 0 else 0.0

    prior_ranges = sorted(b.h - b.l for b in five[-9:-1])
    median_prior_range = (prior_ranges[3] + prior_ranges[4]) / 2
    dvwap, dvwap_std = (context['vwap'],context['vwap_std']) if strict else _daily_vwap(snapshot)
    vwap_z = (last5.c - dvwap) / dvwap_std if dvwap is not None and dvwap_std > 0 else 0.0
    rs_bps = 0.0 if symbol == "BTCUSDT" else rs_vs_btc_bps(snapshot, btc_snapshot)
    funding_rate = float((premium_info or {}).get("funding_rate", 0.0))
    premium_bps = float((premium_info or {}).get("premium_bps", 0.0))
    funding_observation = funding_schedule_metadata(premium_info)

    output = []
    for side in ("LONG", "SHORT"):
        sign = 1 if side == "LONG" else -1
        btc_ok, btc_reason = _btc_aligned(side, symbol, btc_snapshot)
        dir_body = sign * (last5.c - last5.o) > 0

        # Setup A: High-conviction Liquidity Sweep & Absorption Reclaim (pro-sfp-v2)
        prior_box = five[-32:-2]
        sweep_ref = min(b.l for b in prior_box) if sign == 1 else max(b.h for b in prior_box)
        htf_pools = _htf_sweep_pools(snapshot, side)
        if strict:
            htf_pools=[(name,level) for name,level in htf_pools if name in ('15m_pivot','1h_pivot')]
            names=('PDL','Monday_LOW') if side=='LONG' else ('PDH','Monday_HIGH')
            htf_pools.extend((name,context['levels'][name]) for name in names if name in context['levels'])
        wick_low = min(b.l for b in five[-2:])
        wick_high = max(b.h for b in five[-2:])
        swept_pools = [
            name for name, lvl in htf_pools
            if (wick_low < lvl - 0.10 * a5 and last5.c > lvl + 0.03 * a5
                if sign == 1 else wick_high > lvl + 0.10 * a5 and last5.c < lvl - 0.03 * a5)
        ]
        if sign == 1:
            local_swept = wick_low < sweep_ref - 0.12 * a5 and last5.c > sweep_ref + 0.03 * a5
            sfp_stop = wick_low - 0.15 * a5
            close_strong = close_loc >= 0.65
        else:
            local_swept = wick_high > sweep_ref + 0.12 * a5 and last5.c < sweep_ref - 0.03 * a5
            sfp_stop = wick_high + 0.15 * a5
            close_strong = close_loc <= 0.35
        wick_ratio = _wick_rejection_ratio(five[-2:], side)
        micro_div = _micro_rsi_divergence(five, side)
        sfp_vol = max(five[-1].v, five[-2].v) >= 1.35 * avg_vol if avg_vol > 0 else False
        flow_sfp, d1_s, d3_s = _taker_flow(snapshot, side, 0.06, None)
        not_runaway = ctx["regime"] == "RANGE" or sign * ctx["slope_atr"] >= -0.20
        sfp_risk = max(1e-12, abs(last5.c - sfp_stop))
        sfp_room = _room_r(side, last5.c, sfp_risk, snapshot)
        mtf_sfp, mtf_sfp_blocked = htf_confluence_context(side, last5.c, sfp_risk, confluence_zones)
        crowded_flush = (sign * funding_rate) <= -0.0003
        sfp_checks = {
            "liquidity sweep": bool((local_swept or swept_pools) and dir_body and (close_strong or wick_ratio >= 0.35)),
            "sweep volume": bool(sfp_vol),
            "taker flow": bool(flow_sfp),
            "btc alignment": bool(btc_ok),
            "regime alignment": bool(not_runaway),
            "mtf confluence clear": not mtf_sfp_blocked,
        }
        tier = "htf_pool" if any(p in ("PDL", "PDH", "Monday_LOW", "Monday_HIGH", "1h_pivot") for p in swept_pools) else (
            "15m_pool" if swept_pools else "local_5m")
        output.append(_build_v2_signal(
            symbol, side, "pro-sfp-v2", five, a5, rvol, spread, tick_size, sfp_stop,
            sfp_checks, f"v2 sweep & absorption; tier={tier}; btc={btc_reason}",
            d1_s, d3_s, ctx, sfp_room, tp1_r=1.0, tp2_r=1.8, tp1_fraction=0.60,
            hold_minutes=cfg.pro_max_hold_minutes, entry_at_book=False, cfg=cfg,
            extra_research={
                "daily_vwap": round(dvwap, 8) if dvwap is not None else None,
                "vwap_z": round(vwap_z, 3),
                "liquidity_tier": tier,
                "swept_pools": sorted(set(swept_pools)),
                "local_5m_swept": bool(local_swept),
                "btc_direction_reason": btc_reason,
                "wick_ratio": round(wick_ratio, 3),
                "close_loc": round(close_loc, 3),
                "micro_rsi_div": micro_div,
                "rs_vs_btc_bps": round(rs_bps, 2),
                **funding_observation,
                "funding_rate": round(funding_rate, 6),
                "premium_bps": round(premium_bps, 2),
                "crowded_flush": crowded_flush,
                "mtf_confluence": mtf_sfp,
            },
        ))

        # Setup B: Balanced Volatility Squeeze -> Trend Expansion Breakout (pro-vcp-v2)
        trend_15m = sign * (fifteen[-1].c - e21_15) > 0 and sign * (e21_15 - e50_15) > 0
        hour_ok = True if e21_1h is None or atr_1h <= 0 else sign * (hour[-1].c - e21_1h) >= -0.35 * atr_1h
        vwap_ok = True if dvwap is None else (sign * (last5.c - dvwap) > 0 and (dvwap_std <= 0 or abs(vwap_z) <= 2.5))
        ema_squeeze = abs(e9_5 - e21_5) <= 0.85 * a5
        compressed = median_prior_range <= 1.05 * a5 or ema_squeeze
        consolidation = five[-11:-1]
        break_level = max(b.h for b in consolidation) if sign == 1 else min(b.l for b in consolidation)
        broke = sign * (last5.c - break_level) >= 0.05 * a5
        strong_bar = ((close_loc >= 0.68 if sign == 1 else close_loc <= 0.32)
                      and body_ratio >= 0.42 and dir_body)
        not_extended = abs(last5.c - e21_5) <= 2.4 * a5
        flow_vcp, d1_v, d3_v = _taker_flow(snapshot, side, 0.06, 0.0)
        rs_ok = symbol == "BTCUSDT" or sign * rs_bps >= -5.0
        not_crowded = sign * funding_rate < 0.0004
        vcp_stop = (min(b.l for b in five[-4:]) - 0.15 * a5 if sign == 1
                    else max(b.h for b in five[-4:]) + 0.15 * a5)
        vcp_risk = max(1e-12, abs(last5.c - vcp_stop))
        vcp_room = _room_r(side, last5.c, vcp_risk, snapshot)
        mtf_vcp, mtf_vcp_blocked = htf_confluence_context(side, last5.c, vcp_risk, confluence_zones)
        vcp_checks = {
            "trend regime": bool(ctx["regime"] == "TREND" and trend_15m and hour_ok),
            "daily vwap": bool(vwap_ok),
            "volatility compression": bool(compressed),
            "expansion breakout": bool(broke and strong_bar and not_extended),
            "breakout volume": bool(rvol >= 1.25),
            "taker flow": bool(flow_vcp),
            "btc alignment": bool(btc_ok),
            "rs vs btc": bool(rs_ok),
            "funding not crowded": bool(not_crowded),
            "mtf confluence clear": not mtf_vcp_blocked,
        }
        output.append(_build_v2_signal(
            symbol, side, "pro-vcp-v2", five, a5, rvol, spread, tick_size, vcp_stop,
            vcp_checks, f"v2 TREND+VWAP+RS squeeze breakout; btc={btc_reason}",
            d1_v, d3_v, ctx, vcp_room, tp1_r=1.2, tp2_r=2.4, tp1_fraction=0.45,
            hold_minutes=max(120, cfg.pro_max_hold_minutes), entry_at_book=True, cfg=cfg,
            extra_research={
                "daily_vwap": round(dvwap, 8) if dvwap is not None else None,
                "vwap_z": round(vwap_z, 3),
                "compression_ratio": round(median_prior_range / a5, 3),
                "ema_squeeze": ema_squeeze,
                "rs_vs_btc_bps": round(rs_bps, 2),
                **funding_observation,
                "funding_rate": round(funding_rate, 6),
                "premium_bps": round(premium_bps, 2),
                "mtf_confluence": mtf_vcp,
            },
        ))

    if strict:
        for sig in output:
            sig.research.update(selector_context_version=context['selector_context_version'],
                                context_asof_ms=context['context_asof_ms'],
                                utc_reference_levels=context['levels'])
    return output, []


def rank_pro_v2(signal, cfg):
    """Compute setup-specific 0-100 quality score (SFP mean-reversion vs VCP trend)."""
    p = signal.journal
    sign = 1 if signal.side == "LONG" else -1
    clip = lambda x: max(0.0, min(1.0, x))
    cost = float(p.get("estimated_cost_r", cfg.pro_max_cost_r))
    room = float(p.get("room_to_structure_r", 1.5))
    rs_signed = sign * float(p.get("rs_vs_btc_bps", 0.0))
    mtf = p.get("mtf_confluence", "neutral")
    mtf_pts = 10.0 if mtf == "aligned_mtf" else 4.0

    if signal.strategy_version == "pro-sfp-v2":
        tier = p.get("liquidity_tier", "local_5m")
        tier_pts = 25.0 if tier == "htf_pool" else 18.0 if tier == "15m_pool" else 10.0
        wick = float(p.get("wick_ratio", 0.0))
        cl = float(p.get("close_loc", 0.5))
        cl_strength = cl if sign == 1 else (1.0 - cl)
        rejection_pts = 15.0 * (0.5 * clip(wick / 0.55) + 0.5 * clip((cl_strength - 0.5) / 0.45))
        d1_signed = sign * float(p.get("taker_delta_1", 0.0))
        flow_pts = 10.0 * clip(d1_signed / 0.25) + (5.0 if p.get("micro_rsi_div") else 0.0)
        vwap_stretch = -sign * float(p.get("vwap_z", 0.0))
        vwap_pts = 10.0 * clip((vwap_stretch + 0.5) / 2.5)
        room_pts = 10.0 * clip(room / 2.0)
        cost_pts = 10.0 * clip(1.0 - cost / cfg.pro_max_cost_r)
        funding_rs_pts = (3.0 if p.get("crowded_flush") else 1.0) + 2.0 * clip((rs_signed + 20.0) / 60.0)
        components = {
            "liquidity_tier": tier_pts,
            "rejection": rejection_pts,
            "flow_divergence": flow_pts,
            "vwap_stretch": vwap_pts,
            "structure": room_pts,
            "costs": cost_pts,
            "mtf_confluence": mtf_pts,
            "funding_rs": funding_rs_pts,
        }
    else:
        slope_signed = sign * float(p.get("slope_atr", 0.0))
        eff = float(p.get("efficiency", 0.0))
        trend_pts = 20.0 * clip(slope_signed / 0.45) * (0.5 + 0.5 * clip(eff / 0.6))
        rs_pts = 15.0 * clip((rs_signed + 10.0) / 50.0)
        d1_signed = sign * float(p.get("taker_delta_1", 0.0))
        vol_flow_pts = 8.0 * clip(signal.rvol / 2.2) + 7.0 * clip(d1_signed / 0.25)
        comp_ratio = float(p.get("compression_ratio", 1.0))
        squeeze_pts = 10.0 * clip(1.2 - comp_ratio)
        room_pts = 15.0 * clip(room / 2.2)
        cost_pts = 10.0 * clip(1.0 - cost / cfg.pro_max_cost_r)
        session_pts = 5.0 if p.get("session") in ("london", "ny", "asia") else 2.0
        components = {
            "trend": trend_pts,
            "rs_vs_btc": rs_pts,
            "volume_flow": vol_flow_pts,
            "squeeze": squeeze_pts,
            "structure": room_pts,
            "costs": cost_pts,
            "mtf_confluence": mtf_pts,
            "session": session_pts,
        }

    components = {k: round(v, 3) for k, v in components.items()}
    signal.quality_score = round(sum(components.values()), 2)
    p.update(
        quality_score=signal.quality_score,
        quality_components=components,
        quality_model="pro-v2-setup-specific",
    )
    return signal.quality_score
