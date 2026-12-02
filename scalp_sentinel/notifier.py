"""Telegram paper signal delivery. Never log credentials."""
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo
import requests


def fmt_price(value, tick):
    digits = max(0, -Decimal(tick).as_tuple().exponent)
    return f"{value:,.{digits}f}"


def format_signal(signal, tz):
    if getattr(signal,'journal',{}).get('cost_model')=='paper-v2':
        return format_standard_signal(signal,tz)
    entry, stop = signal.entry, signal.stop
    risk_pct = abs(entry - stop) / entry * 100
    title = "🟢 LONG" if signal.side == "LONG" else "🔴 SHORT"
    standard = getattr(signal, "timeframe_ms", 60000) == 300000
    dt = datetime.fromtimestamp((signal.snapshot_ts + getattr(signal,"timeframe_ms",60000)) / 1000,
                                tz=timezone.utc).astimezone(ZoneInfo(tz))
    rows = [
        f"{title} | {signal.symbol}",
        f"Scalp Sentinel {getattr(signal, 'strategy_version', 'v1').upper()} | Teyit: {signal.score}/{len(signal.checks)} | {dt:%Y-%m-%d %H:%M} ({tz})",
        "",
        f"Giriş referansı: {fmt_price(entry, signal.tick_size)} USDT (son kapanmış {'5dk' if standard else '1dk'}, piyasa emri değildir)",
        f"Stop: {fmt_price(stop, signal.tick_size)} USDT | Fiyat riski: %{risk_pct:.2f}",
        f"TP1 (1.5R): {fmt_price(signal.tp1, signal.tick_size)} USDT",
        f"TP2 (2.5R): {fmt_price(signal.tp2, signal.tick_size)} USDT",
        "",
        "Teyitler:",
    ]
    rows.extend(f"{'✓' if ok else '✗'} {name}" for name, ok in signal.checks.items())
    if standard:
        rows.extend([f"Strateji: {signal.strategy_version}",
                     f"Teknik gerekçe: {signal.technical_reason}",
                     f"Risk/ödül: TP1 1.5R; TP2 2.5R"])
    rows.extend([
        "",
        f"5dk ATR: {fmt_price(signal.atr5, signal.tick_size)} | Göreli hacim: {signal.rvol:.2f}x",
        f"Spread: {signal.spread_bps:.2f} baz puan",
        "",
        "UYARI: Otomatik emir değildir. Giriş son kapanmış mum referansıdır; "
        "gerçek fiyat değişebilir. TP seviyeleri matematiksel R hedefleridir.",
    ])
    if not standard:
        rows.insert(rows.index(f"Spread: {signal.spread_bps:.2f} baz puan"),
                    f"Net taker hacmi 15dk: {signal.cvd3:,.0f} | OI 1 saat: %{signal.oi_change_pct:+.2f}")
    policy=getattr(signal,"journal",{})
    if policy.get("cost_model"):
        expires=datetime.fromtimestamp(policy["expires_at_ms"]/1000,tz=timezone.utc).astimezone(ZoneInfo(tz))
        rows.extend([
            "",
            f"Geçerlilik: {expires:%H:%M:%S} ({tz}); bu saatten sonra giriş yok.",
            f"Fiyat kontrol aralığı: {fmt_price(policy['price_min'],signal.tick_size)}–{fmt_price(policy['price_max'],signal.tick_size)}; aralık dışında fiyatı kovalamayın.",
            "Model: referans fiyattan limit giriş; girişten önce stop veya TP1 aşılırsa iptal.",
            "Çıkış modeli: TP1'de %50, kalan %50 TP2; TP1 sonrası kalan stop girişe taşınır.",
            f"Azami takip: {policy['max_hold_ms']//60000} dakika. Tahmini işlem maliyeti: {policy['estimated_cost_r']:.2f}R (funding hariç).",
            f"Maliyet varsayımı: her yönde {policy['fee_bps']:g} bp komisyon + {policy['slippage_bps']:g} bp kayma; gerçek borsa hesabınız farklı olabilir.",
        ])
    return "\n".join(rows)


def weakest_components(policy):
    labels={
        'trend':('Trend gücü',15),'structure':('Destek/dirence kadar alan',15),
        'volume':('Göreli hacim',10),'entry':('Giriş konumu',10),
        'liquidity':('Likidite',10),'volatility':('Piyasa rejimi',10),
        'net_reward_risk':('Yakın seviyeye göre net ödül/risk',10),
        'costs':('İşlem maliyeti',10),'btc':('BTC yön uyumu',5),
        'diversification':('Diğer önerilerden bağımsızlık',5)}
    values=[(value/labels[key][1],key,value) for key,value in
            policy.get('quality_components',{}).items() if key in labels]
    weakest=sorted(values,key=lambda item:(item[0],item[1]))[:2]
    return '; '.join(f'{labels[key][0]} {value:.1f}/{labels[key][1]}'
                     for _,key,value in weakest) or 'bileşen verisi yok'


def format_standard_signal(s,tz):
    p=s.journal
    price=lambda value: fmt_price(value,s.tick_size)
    expires=datetime.fromtimestamp(p['expires_at_ms']/1000,tz=timezone.utc).astimezone(ZoneInfo(tz))
    strategy='EMA Trend Pullback' if s.strategy_version=='ema-pullback' else 'Breakout & Retest'
    title='🟢 LONG' if s.side=='LONG' else '🔴 SHORT'
    reason=('15dk EMA21/50 trendi, 5dk EMA21 geri çekilmesi ve kapanmış tepki mumu.'
            if s.strategy_version=='ema-pullback' else 'Hacimle kırılan seviyeye geri test ve kapanmış teyit mumu.')
    lines=[f'{title} | {s.symbol} | {strategy}',
        'İşlem fikri • Sonucu sanal olarak izlenir; işleme girip girmemek size aittir.',
        f"Teknik uygunluk puanı: {p.get('quality_score',0):.1f}/100 (kazanma olasılığı değildir) | Rejim: {p.get('regime','?')}",
        f"Görece zayıf iki unsur: {weakest_components(p)}",
        reason,'',f'Limit giriş referansı: {price(s.entry)} USDT',
        f"Güncel bid / ask: {price(p['bid'])} / {price(p['ask'])}",
        f'Stop: {price(s.stop)} | Fiyat riski: %{abs(s.entry-s.stop)/s.entry*100:.2f}',
        f'TP1: {price(s.tp1)} (1,5R, %50) | TP2: {price(s.tp2)} (2,5R, %50)',
        'TP1 sonrası kalan stop girişe taşınır; komisyon sonrası başa baş garanti değildir.',
        f"Geçerlilik: {expires:%H:%M:%S} ({tz}) | Azami bekleme: {p['max_hold_ms']//60000} dk",
        f"Fiyat kontrol aralığı: {price(p['price_min'])}–{price(p['price_max'])}; fiyatı kovalamayın.",
        f"Spread: {p['spread_bps']:.2f} bp | Tahmini maliyet: {p['estimated_cost_r']:.3f}R (funding hariç)",
        f"Maliyet sonrası TP1 ödül/risk: {p['estimated_net_tp1_rr']:.2f}",
        f"Piyasa giriş senaryosu: {price(p['market_scenario']['entry'])}; limit girişten ayrı değerlendirilir.",
        '',f"Yalnızca boyutlandırma örneği: varsayımsal özkaynağın %{p['risk_pct']:.2f}'i risk kabul edilirse:",
        f"Pozisyon nominali ≈ özkaynak × {p['notional_equity_multiple']:.3f}.",
        f"Başlangıç teminatı: 10x için özkaynağın %{p['margin_equity_pct']['10']:.2f}'i; 15x için %{p['margin_equity_pct']['15']:.2f}'i.",
        'Otomatik emir değildir. Limit gerçekleşmesi garanti değildir. Ücret, funding ve fiyat boşlukları örnek risk bütçesini aşabilir.']
    return '\n'.join(lines)


def format_pro_signal(s, tz):
    """Format a [SHADOW TEST] Telegram alert for standard-pro-v1 or standard-pro-v2."""
    p = s.journal
    price = lambda value: fmt_price(value, s.tick_size)
    expires = datetime.fromtimestamp(p['expires_at_ms'] / 1000, tz=timezone.utc).astimezone(ZoneInfo(tz))
    cohort = p.get('strategy_revision', 'standard-pro-v1')
    is_v2 = cohort == 'standard-pro-v2'
    setup_names = {
        'pro-sfp-reclaim': 'SFP Likidite Süpürme & Reclaim',
        'pro-vcp-trend': 'VCP Trend Sıkışma Kırılımı',
        'pro-sfp-v2': 'SFP Likidite Süpürme & Emilim (v2)',
        'pro-vcp-v2': 'VCP Trend Sıkışma Kırılımı (v2)',
    }
    setup_name = setup_names.get(s.strategy_version, s.strategy_version)
    title = '🟢 LONG' if s.side == 'LONG' else '🔴 SHORT'
    vwap_line = f"Daily VWAP: {price(p['daily_vwap'])} (z={p.get('vwap_z', 0):+.2f})" if p.get('daily_vwap') else "Daily VWAP: —"
    pools = ', '.join(p.get('swept_pools') or [])
    pool_line = f"Süpürülen HTF Havuz: {pools}" if pools else f"Likidite katmanı: {p.get('liquidity_tier', 'trend')}"
    tp1_pct = int(round(p.get('tp1_fraction', 0.5) * 100))
    tp2_pct = 100 - tp1_pct
    lines = [
        f"🧪 [SHADOW TEST] {title} | {s.symbol} | {setup_name}",
        f"Kohort: {cohort} | Puan: {p.get('quality_score', 0):.1f}/100 | Rejim: {p.get('regime', '?')}",
        f"Taker Delta (5dk/15dk): {p.get('taker_delta_1', 0):+.2f} / {p.get('taker_delta_3', 0):+.2f} | RVOL: {s.rvol:.2f}x",
        f"{vwap_line} | {pool_line}",
    ]
    if is_v2:
        mtf = '⭐ 4H/1D Uyumlu' if p.get('mtf_confluence') == 'aligned_mtf' else 'Nötr'
        div_txt = '✓ 5dk RSI Uyumsuzluğu' if p.get('micro_rsi_div') else '—'
        lines.append(
            f"RS/BTC: {p.get('rs_vs_btc_bps', 0):+.1f} bp | Funding: %{p.get('funding_rate', 0) * 100:+.4f} | MTF: {mtf}"
        )
        lines.append(f"Seans: {p.get('session', '?')} | Mikro Uyumsuzluk: {div_txt}")
    be_txt = f" | Maliyet-dahil BE: {price(p['be_stop_price'])}" if p.get('cost_adjusted_be') and p.get('be_stop_price') else ""
    lines.extend([
        "",
        f"Limit giriş referansı: {price(s.entry)} USDT (bid/ask: {price(p['bid'])} / {price(p['ask'])})",
        f"Stop: {price(s.stop)} | Risk: %{abs(s.entry - s.stop) / s.entry * 100:.2f}{be_txt}",
        f"TP1 ({p.get('tp1_r', 1.1):g}R, %{tp1_pct}): {price(s.tp1)} | TP2 ({p.get('tp2_r', 2.0):g}R, %{tp2_pct}): {price(s.tp2)}",
        f"Geçerlilik: {expires:%H:%M:%S} ({tz}) | Azami takip: {p['max_hold_ms'] // 60000} dk",
        f"Spread: {p['spread_bps']:.2f} bp | Tahmini maliyet: {p['estimated_cost_r']:.3f}R | Net TP1 R:R: {p['estimated_net_tp1_rr']:.2f}",
        "",
        "Bu yeni stratejinin canlı test (shadow) bildirimidir; sonuçları veritabanında izlenir.",
    ])
    return "\n".join(lines)


class TelegramRejected(RuntimeError):
    """Explicit Telegram API rejection, as opposed to unknown delivery."""


def send_telegram(token, chat_id, message):
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message, "disable_web_page_preview": True},
            timeout=15,
        )
        data = response.json()
        if not isinstance(data,dict):
            raise RuntimeError("Telegram malformed response")
        if data.get("ok") is False and 400<=response.status_code<500 and response.status_code!=408:
            raise TelegramRejected(f"Telegram rejected sendMessage: HTTP {response.status_code}")
        if response.status_code != 200 or data.get("ok") is not True:
            raise RuntimeError(f"Telegram sendMessage delivery unknown: HTTP {response.status_code}")
    except (requests.RequestException, ValueError):
        raise RuntimeError("Telegram connection failed") from None

