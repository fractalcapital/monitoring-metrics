"""Alert evaluation (hysteresis, term structure, velocity, recovery) and manual pushes."""
import datetime as dt
import json
import math
import os
from pathlib import Path

from .notify import send_bark, send_feishu_card

from .calendar import _close_minutes, _is_trading_day, _us_eastern_now
from .config import (
    ALERT_HISTORY_MAX,
    ALERT_THRESHOLDS,
    DAILY_PUSH_POSTMARKET_OFFSET_MIN,
    DAILY_PUSH_PREMARKET_WINDOW_ET,
    DASHBOARD_URL,
    DEFAULT_FETCH_NOTE,
    FETCH_ALERT_TEXT,
    FETCH_GROUPS,
    FETCH_SOURCES,
    HYSTERESIS_PCT,
    LEVEL_LABEL,
    LEVEL_SEVERITY,
    NODE_LABELS,
    OPTIONS_SIGNAL_CONFIG,
    RESEND_AFTER,
    STATUS_BANDS,
    _STATUS_SEV,
    _VERDICT_TITLES,
)
from .series import _atomic_write_json


def _level_for(value, spec):
    if spec.get("direction") == "below":
        if "critical" in spec and value < spec["critical"]:
            return "critical"
        if value < spec["warning"]:
            return "warning"
        return "normal"
    if "critical" in spec and value >= spec["critical"]:
        return "critical"
    if value >= spec["warning"]:
        return "warning"
    return "normal"


def _level_with_hysteresis(value, spec, old_level="normal"):
    """Level for value, holding a previously triggered level inside its band."""
    raw = _level_for(value, spec)
    old_level = old_level if old_level in LEVEL_SEVERITY else "normal"
    if LEVEL_SEVERITY[raw] >= LEVEL_SEVERITY[old_level]:
        return raw
    below = spec.get("direction") == "below"
    lvl = old_level
    while LEVEL_SEVERITY[lvl] > LEVEL_SEVERITY[raw]:
        thr = spec.get(lvl)
        if thr is None:
            break
        band = spec.get("hyst_abs", abs(thr) * HYSTERESIS_PCT)
        if (value < thr + band) if below else (value > thr - band):
            return lvl
        lvl = "warning" if lvl == "critical" else "normal"
    return raw


def _change_text(d):
    if d.get("change_pct") is not None:
        return "%+.2f%% vs %s" % (d["change_pct"], d.get("prev_date"))
    return "-"


def _fmt_bp(v):
    return "—" if v is None else "%+dbp" % round(v)


def _fmt_fixed(v, digits=2):
    """Round half away from zero to match JS Number(v).toFixed(digits)."""
    scale = 10 ** digits
    f = float(v)
    r = math.floor(abs(f) * scale + 0.5) / scale
    if f < 0 and r != 0:
        r = -r
    return "%.*f" % (digits, r)


def _fmt_signed_fixed(v, digits=1):
    s = _fmt_fixed(v, digits)
    return ("+" + s) if float(v) > 0 and not s.startswith("+") else s


def _hy_5d_change(hy):
    hist = [h.get("value") for h in (hy.get("history") or [])
            if isinstance(h, dict) and h.get("value") is not None]
    if len(hist) >= 6:
        return float(hist[-1]) - float(hist[-6])
    st = hy.get("stats") or {}
    return float(st["chg_5d"]) if st.get("chg_5d") is not None else None


def evaluate_options_window(payload, cfg=None):
    """Evaluate aggressive options-seller windows (Sell Put / Sell Call) from existing data."""
    cfg = cfg or OPTIONS_SIGNAL_CONFIG
    sp = cfg["sell_put"]
    sc = cfg["sell_call"]
    ind = payload.get("indicators") or {}
    if not ind.get("vix") or not ind.get("move") or not ind.get("hy_oas"):
        return None

    vix = ind["vix"]
    vix_val = float(vix["value"])
    vix_pct = float(vix["change_pct"]) if vix.get("change_pct") is not None else None
    vix_st = vix.get("stats") or {}
    vix_pr = float(vix_st["pct_rank"]) if vix_st.get("pct_rank") is not None else None
    vrp = float(vix_st["vrp"]) if vix_st.get("vrp") is not None else None

    vvix = ind.get("vvix") or {}
    vvix_pct = float(vvix["change_pct"]) if vvix.get("change_pct") is not None else None
    skew = ind.get("skew") or {}
    skew_val = float(skew["value"]) if skew.get("value") is not None else None

    move_val = float(ind["move"]["value"])
    hy = ind["hy_oas"]
    hy_val = float(hy["value_bp"])
    hy_d5 = _hy_5d_change(hy)

    ts = payload.get("term_structure") or {}
    term_ratio = (float(ts["vix"]) / float(ts["vix3m"])
                  if ts.get("vix") and ts.get("vix3m") else None)

    spx = payload.get("spx") or {}
    spx_pct = float(spx["change_pct"]) if spx.get("change_pct") is not None else None
    spx_st = spx.get("stats") or {}
    rsi = float(spx_st["rsi_14"]) if spx_st.get("rsi_14") is not None else None
    vs_ma200 = float(spx_st["vs_ma200_pct"]) if spx_st.get("vs_ma200_pct") is not None else None

    # --- 1. Sell Put (aggressive panic seller with systemic-crisis hard veto) ---
    veto_reasons = []
    if hy_val >= sp["veto_hy_bp"]:
        veto_reasons.append("HY OAS %dbp ≥ %dbp" % (round(hy_val), sp["veto_hy_bp"]))
    if hy_d5 is not None and hy_d5 >= sp["veto_hy_5d_bp"]:
        veto_reasons.append("HY 5日急扩 +%dbp" % round(hy_d5))
    if move_val >= sp["veto_move"] and vix_val >= sp["veto_move_vix"]:
        veto_reasons.append("股债极端共振（VIX %s / MOVE %s）"
                            % (_fmt_fixed(vix_val, 1), _fmt_fixed(move_val, 1)))
    if vrp is not None and vrp < sp["veto_vrp"]:
        veto_reasons.append("VRP %s 远低于实波" % _fmt_signed_fixed(vrp, 1))

    caution = "；".join(veto_reasons) if veto_reasons else None
    put_level = "normal"
    put_tag = ""
    put_parts = []

    if not veto_reasons:
        strong_vix_ok = (
            vix_val >= sp["strong_vix_min"]
            or (vix_pr is not None and vix_pr >= sp["strong_vix_pct_rank_min"]
                and vix_val >= sp["vix_min"])
        )
        strong_term_ok = term_ratio is not None and term_ratio >= sp["strong_term_ratio_min"]
        strong_vrp_ok = (
            vrp is None
            or vrp >= sp["strong_vrp_min"]
            or (vix_val >= sp["strong_panic_vix"] and vrp >= sp["strong_panic_vrp_min"])
        )
        strong_credit_bond_ok = (
            hy_val < sp["strong_hy_max"] and move_val < sp["strong_move_max"]
        )

        p1_vol = (
            vix_val >= sp["vix_min"]
            or (vix_pr is not None and vix_pr >= sp["vix_pct_rank_min"]
                and vix_val >= sp["oversold_vix_min"])
        )
        p1_vrp = vrp is None or vrp >= sp["vrp_min"]
        p1_trig = (
            (term_ratio is not None and term_ratio >= sp["term_ratio_min"])
            or (rsi is not None and rsi <= sp["rsi_max"])
            or (vix_pct is not None and vix_pct >= sp["vix_jump_pct"])
        )
        p2_oversold = (
            rsi is not None and rsi <= sp["oversold_rsi_max"]
            and vix_val >= sp["oversold_vix_min"]
        )

        if strong_vix_ok and strong_term_ok and strong_vrp_ok and strong_credit_bond_ok:
            put_level = "critical"
            put_tag = "高溢价黄金窗"
        elif (p1_vol and p1_vrp and p1_trig) or p2_oversold:
            put_level = "warning"
            put_tag = "恐慌卖方窗"

        if put_level != "normal":
            put_parts.append("VIX %s" % _fmt_fixed(vix_val, 2))
            if term_ratio is not None and term_ratio >= sp["term_ratio_min"]:
                put_parts.append("VIX/VIX3M %s%s" % (
                    _fmt_fixed(term_ratio, 2), " 倒挂" if term_ratio >= 1.0 else ""))
            if vrp is not None:
                put_parts.append("VRP %s" % _fmt_signed_fixed(vrp, 1))
            if rsi is not None and rsi <= sp["rsi_max"]:
                put_parts.append("SPX RSI %s" % _fmt_fixed(rsi, 1))
            if hy_val < sp["strong_hy_max"] and move_val < sp["strong_move_max"]:
                put_parts.append("债信暂稳")
            if (vix_pct is not None and vix_pct < 0) or (vvix_pct is not None and vvix_pct <= -3.0):
                put_parts.append("波动率现拐头，利于吃降波")
            elif vix_pct is not None and vix_pct >= 15.0:
                put_parts.append("仍在急升脉冲中，宜分批拉远行权价")

    # --- 2. Sell Call (overbought euphoria OR high-vol bounce fat Call IV) ---
    low_vol_overheat = (
        vix_val < sc.get("complacent_vix_max", 13.0)
        and term_ratio is not None
        and term_ratio < sc.get("complacent_term_max", 0.85)
    )
    call_veto = (
        (rsi is not None and rsi <= sc["veto_rsi_max"])
        or (term_ratio is not None and term_ratio >= sc["veto_term_ratio_min"]
            and (spx_pct is None or spx_pct < 0))
    )
    call_level = "normal"
    call_tag = ""
    call_parts = []

    if not call_veto:
        c1_strong = (
            rsi is not None and rsi >= sc["strong_rsi_min"]
            and vs_ma200 is not None and vs_ma200 >= sc["strong_ma200_min"]
        )
        c1_warn = (
            rsi is not None and rsi >= sc["overbought_rsi_min"]
            and (
                (vs_ma200 is not None and vs_ma200 >= sc["overbought_ma200_min"])
                or (skew_val is not None and skew_val >= sc["overbought_skew_min"])
                or low_vol_overheat
                or (spx_pct is not None and vix_pct is not None
                    and spx_pct >= sc["spot_up_spx_pct"]
                    and vix_pct >= sc["spot_up_vix_pct"])
            )
        )
        c2_strong = (
            vix_val >= sc["strong_bounce_vix_min"]
            and rsi is not None and sc["strong_bounce_rsi_min"] <= rsi <= sc["bounce_rsi_max"]
            and spx_pct is not None and spx_pct >= sc["strong_bounce_spx_pct_min"]
        )
        c2_warn = (
            vix_val >= sc["bounce_vix_min"]
            and rsi is not None and sc["bounce_rsi_min"] <= rsi <= sc["bounce_rsi_max"]
            and (
                (spx_pct is not None and spx_pct >= sc["bounce_spx_pct_min"])
                or (vs_ma200 is not None and vs_ma200 < 0 and rsi >= sc["strong_bounce_rsi_min"])
            )
        )

        if c1_strong:
            call_level = "critical"
            call_tag = "过热锁利窗"
            call_parts.append("SPX RSI %s" % _fmt_fixed(rsi, 1))
            call_parts.append("距MA200 %s%%" % _fmt_signed_fixed(vs_ma200, 1))
            if low_vol_overheat:
                call_parts.append("低波深度升水（VIX %s / 期限 %s，宜配领口保护）"
                                  % (_fmt_fixed(vix_val, 2), _fmt_fixed(term_ratio, 2)))
        elif c2_strong:
            call_level = "critical"
            call_tag = "肥波反抽窗"
            call_parts.append("VIX %s 权利金肥厚" % _fmt_fixed(vix_val, 2))
            call_parts.append("SPX 单日 %s%% / RSI %s"
                              % (_fmt_signed_fixed(spx_pct, 1), _fmt_fixed(rsi, 1)))
        elif c1_warn:
            call_level = "warning"
            call_tag = "高位收租窗"
            call_parts.append("SPX RSI %s" % _fmt_fixed(rsi, 1))
            if vs_ma200 is not None and vs_ma200 >= sc["overbought_ma200_min"]:
                call_parts.append("距MA200 %s%%" % _fmt_signed_fixed(vs_ma200, 1))
            if skew_val is not None and skew_val >= sc["overbought_skew_min"]:
                call_parts.append("SKEW %s 偏高" % _fmt_fixed(skew_val, 1))
            if low_vol_overheat:
                call_parts.append("低波深度升水（VIX %s / 期限 %s，宜配领口保护）"
                                  % (_fmt_fixed(vix_val, 2), _fmt_fixed(term_ratio, 2)))
            if (spx_pct is not None and vix_pct is not None
                    and spx_pct >= sc["spot_up_spx_pct"]
                    and vix_pct >= sc["spot_up_vix_pct"]):
                call_parts.append("股涨波升（逼空特征）")
        elif c2_warn:
            call_level = "warning"
            call_tag = "高波反抽窗"
            call_parts.append("VIX %s 仍偏高" % _fmt_fixed(vix_val, 2))
            if spx_pct is not None and spx_pct >= sc["bounce_spx_pct_min"]:
                call_parts.append("SPX 反抽 %s%%" % _fmt_signed_fixed(spx_pct, 1))
            call_parts.append("RSI %s" % _fmt_fixed(rsi, 1))

    put_reason = " · ".join(put_parts) if put_parts else (caution or "VIX 与波动率溢价未达恐慌卖方线")
    call_reason = " · ".join(call_parts) if call_parts else ("恐慌砸盘防地板卖飞" if call_veto else "未达高位过热或高波反抽窗口")

    if put_level != "normal" and call_level != "normal":
        action = "both"
        label = "双卖机会窗（Sell Put + Sell Call）"
        tone = "b-blue"
        summary = "Put 端：%s；Call 端：%s" % (put_reason, call_reason)
    elif put_level != "normal":
        action = "sell_put"
        label = "Sell Put · %s" % put_tag
        tone = "b-blue"
        summary = put_reason
    elif call_level != "normal":
        action = "sell_call"
        label = "Sell Call · %s" % call_tag
        tone = "b-blue"
        summary = call_reason
    elif caution:
        action = "caution"
        label = "慎卖 Put · 系统性风险熔断"
        tone = "b-red"
        summary = "%s；暂不提示恐慌卖 Put，防范尾部穿仓" % caution
    elif low_vol_overheat:
        action = "complacent"
        label = "低波过热 · 宜买保护 / 控仓"
        tone = "b-purple"
        summary = ("VIX %s · VIX/VIX3M %s 深度升水；隐波极低卖方性价比差，宜逢高锁利、配领口或廉价买 Put 对冲"
                   % (_fmt_fixed(vix_val, 2), _fmt_fixed(term_ratio, 2)))
    else:
        action = "neutral"
        label = "中性观望"
        tone = "b-grey"
        summary = "当前波动率与价格位置暂未进入激进卖方窗口（VIX %s）" % _fmt_fixed(vix_val, 2)

    return {
        "style": cfg.get("style", "aggressive"),
        "action": action,
        "label": label,
        "tone": tone,
        "caution": caution,
        "summary": summary,
        "sell_put": {"level": put_level, "tag": put_tag, "reason": put_reason},
        "sell_call": {"level": call_level, "tag": call_tag, "reason": call_reason},
    }


def evaluate_alerts(payload, prev_levels=None):
    """Return {key: {level, value, date, threshold, change}} for every alert key.

    prev_levels ({key: level} from alert_state.json) enables hysteresis.
    """
    prev_levels = prev_levels or {}
    ind = payload["indicators"]
    out = {}

    def _ev(level, value, date, threshold, change):
        return {"level": level, "value": value, "date": date,
                "threshold": threshold, "change": change}

    for key in ("vix", "vvix", "skew", "move"):
        spec = ALERT_THRESHOLDS[key]
        d = ind[key]
        level = _level_with_hysteresis(d["value"], spec, prev_levels.get(key, "normal"))
        threshold = spec["critical"] if level == "critical" else spec["warning"]
        out[key] = _ev(level, d["value"], d["date"], threshold, _change_text(d))

    # Symmetric low-vol complacency: VIX < 13 (warning) / < 11 (critical).
    spec_vix_low = ALERT_THRESHOLDS["vix_low"]
    d_vix = ind["vix"]
    lvl_vix_low = _level_with_hysteresis(
        d_vix["value"], spec_vix_low, prev_levels.get("vix_low", "normal"))
    thr_vix_low = spec_vix_low["critical"] if lvl_vix_low == "critical" else spec_vix_low["warning"]
    out["vix_low"] = _ev(lvl_vix_low, d_vix["value"], d_vix["date"], thr_vix_low, _change_text(d_vix))

    hy = ind["hy_oas"]
    spec = ALERT_THRESHOLDS["hy_oas"]
    level = _level_with_hysteresis(hy["value_bp"], spec, prev_levels.get("hy_oas", "normal"))
    threshold = spec["critical"] if level == "critical" else spec["warning"]
    out["hy_oas"] = _ev(level, hy["value_bp"], hy["date"], threshold,
                        "%+.0fbp vs %s" % (hy["change_bp"], hy.get("prev_date")))

    # Cross-check: VIX >= 30 AND (VVIX >= 140 OR MOVE >= 140). Once on, each
    # leg may sit HYSTERESIS_PCT lower before it clears.
    cross = ALERT_THRESHOLDS["cross"]
    f = (1 - HYSTERESIS_PCT) if prev_levels.get("cross", "normal") != "normal" else 1.0
    t_vix, t_vvix, t_move = (round(cross["vix"] * f, 1), round(cross["vvix"] * f, 1),
                             round(cross["move"] * f, 1))
    parts = []
    if ind["vvix"]["value"] >= t_vvix:
        parts.append("VVIX %s >= %g" % (ind["vvix"]["value"], t_vvix))
    if ind["move"]["value"] >= t_move:
        parts.append("MOVE %s >= %g" % (ind["move"]["value"], t_move))
    hit = ind["vix"]["value"] >= t_vix and bool(parts)
    change = ("VIX >= %g and %s" % (t_vix, ", ".join(parts))) if hit else "-"
    out["cross"] = _ev("warning" if hit else "normal", ind["vix"]["value"],
                       ind["vix"]["date"], cross["vix"], change)

    # VIX term structure: VIX / VIX3M > 1 = backwardation, < 0.85 = deep contango.
    ts = payload.get("term_structure") or {}
    spec = ALERT_THRESHOLDS["term"]
    if ts.get("vix") and ts.get("vix3m"):
        ratio = round(float(ts["vix"]) / float(ts["vix3m"]), 3)
        ts_date = ts.get("date") or ind["vix"]["date"]
        level = _level_with_hysteresis(ratio, spec, prev_levels.get("term", "normal"))
        threshold = spec["critical"] if level == "critical" else spec["warning"]
        change = "VIX %.2f / VIX3M %.2f" % (ts["vix"], ts["vix3m"])
        if ts.get("vix1d") is not None and ts.get("vix9d") is not None:
            change += "；VIX1D %.2f / VIX9D %.2f" % (ts["vix1d"], ts["vix9d"])
        if ts.get("date_mismatch"):
            change += "（各期限日期不一致）"
        out["term"] = _ev(level, ratio, ts_date, threshold, change)

        spec_ct = ALERT_THRESHOLDS["term_contango"]
        if float(d_vix["value"]) < spec_ct.get("vix_max", 20):
            lvl_ct = _level_with_hysteresis(ratio, spec_ct, prev_levels.get("term_contango", "normal"))
        else:
            lvl_ct = "normal"
        thr_ct = spec_ct["critical"] if lvl_ct == "critical" else spec_ct["warning"]
        out["term_contango"] = _ev(lvl_ct, ratio, ts_date, thr_ct, change)

        # Symmetric complacency / overheating combo: VIX < 13 AND VIX/VIX3M < 0.85
        # (critical when confirmed by SPX RSI >= 70 or SKEW >= 145).
        oh = ALERT_THRESHOLDS["overheat"]
        old_oh = prev_levels.get("overheat", "normal")
        oh_vix_thr = round(oh["vix"] + (oh.get("hyst_vix", 0.65) if old_oh != "normal" else 0.0), 2)
        oh_term_thr = round(oh["term"] + (oh.get("hyst_term", 0.02) if old_oh != "normal" else 0.0), 3)
        oh_core = float(d_vix["value"]) < oh_vix_thr and ratio < oh_term_thr
        spx_st = (payload.get("spx") or {}).get("stats") or {}
        rsi_val = float(spx_st["rsi_14"]) if spx_st.get("rsi_14") is not None else None
        skew_val = (float(ind["skew"]["value"])
                    if ind.get("skew") and ind["skew"].get("value") is not None else None)
        oh_rsi_thr = oh["rsi"] - (3.0 if old_oh == "critical" else 0.0)
        oh_skew_thr = oh["skew"] - (5.0 if old_oh == "critical" else 0.0)
        oh_confirms = []
        if rsi_val is not None and rsi_val >= oh_rsi_thr:
            oh_confirms.append("SPX RSI %s >= %g" % (_fmt_fixed(rsi_val, 1), oh_rsi_thr))
        if skew_val is not None and skew_val >= oh_skew_thr:
            oh_confirms.append("SKEW %s >= %g" % (_fmt_fixed(skew_val, 1), oh_skew_thr))
        if oh_core and oh_confirms:
            oh_level = "critical"
            oh_change = "VIX %.2f < %g 且 VIX/VIX3M %.3f < %g；%s" % (
                float(d_vix["value"]), oh_vix_thr, ratio, oh_term_thr, ", ".join(oh_confirms))
        elif oh_core:
            oh_level = "warning"
            oh_change = "VIX %.2f < %g 且 VIX/VIX3M %.3f < %g" % (
                float(d_vix["value"]), oh_vix_thr, ratio, oh_term_thr)
        else:
            oh_level = "normal"
            oh_change = "VIX %.2f / VIX/VIX3M %.3f" % (float(d_vix["value"]), ratio)
        out["overheat"] = _ev(oh_level, ratio, ts_date, oh["term"], oh_change)

    # Velocity: single-day VIX spike.
    spec = ALERT_THRESHOLDS["vix_jump"]
    v = ind["vix"]
    pct = v.get("change_pct")
    level = _level_for(pct, spec) if pct is not None else "normal"
    threshold = spec["critical"] if level == "critical" else spec["warning"]
    out["vix_jump"] = _ev(level, pct if pct is not None else 0, v["date"], threshold,
                          "VIX %s → %s（vs %s）" % (v.get("prev_close"), v["value"],
                                                   v.get("prev_date")))

    # Velocity: HY OAS fast widening (1-day or 5-day, bp).
    spec = ALERT_THRESHOLDS["hy_widen"]
    d1 = hy.get("change_bp")
    hist = [h.get("value") for h in (hy.get("history") or []) if h.get("value") is not None]
    d5 = (hist[-1] - hist[-6]) if len(hist) >= 6 else None
    hit = ((d1 is not None and d1 >= spec["warning"])
           or (d5 is not None and d5 >= spec["warning_5d"]))
    out["hy_widen"] = _ev("warning" if hit else "normal", d1 if d1 is not None else 0,
                          hy["date"], spec["warning"],
                          "单日 %s，5 日 %s（阈值：单日 +%dbp / 5 日 +%dbp）"
                          % (_fmt_bp(d1), _fmt_bp(d5), spec["warning"], spec["warning_5d"]))

    # Composite stress score (0-100): high-stress band (with hysteresis) + 5d surge.
    comp = payload.get("composite") or {}
    if comp.get("score") is not None:
        comp_score = int(comp["score"])
        comp_hist = comp.get("history") or []
        comp_date = (comp_hist[-1].get("date")
                     if comp_hist and isinstance(comp_hist[-1], dict) and comp_hist[-1].get("date")
                     else ind["vix"]["date"])
        spec = ALERT_THRESHOLDS["composite"]
        level = _level_with_hysteresis(
            comp_score, spec, prev_levels.get("composite", "normal"))
        c_parts = []
        if comp.get("change") is not None:
            c_parts.append("较前日 %+d" % int(comp["change"]))
        if comp.get("chg_5d") is not None:
            c_parts.append("5 日 %+d" % int(comp["chg_5d"]))
        comps = comp.get("components") or {}
        if comps:
            comp_names = (("vix", "VIX"), ("move", "MOVE"),
                          ("hy_oas", "HY"), ("vvix", "VVIX"))
            c_parts.append("分项 " + " / ".join(
                "%s %s%%" % (lbl, comps[k]) for k, lbl in comp_names if k in comps))
        out["composite"] = _ev(level, comp_score, comp_date, spec["warning"],
                               "；".join(c_parts) if c_parts else "-")

        spec_cl = ALERT_THRESHOLDS["composite_low"]
        lvl_cl = _level_with_hysteresis(
            comp_score, spec_cl, prev_levels.get("composite_low", "normal"))
        out["composite_low"] = _ev(lvl_cl, comp_score, comp_date, spec_cl["warning"],
                                   "；".join(c_parts) if c_parts else "-")

        spec_j = ALERT_THRESHOLDS["composite_jump"]
        chg_5d = comp.get("chg_5d")
        j_level = _level_for(chg_5d, spec_j) if chg_5d is not None else "normal"
        prev_5d = (comp_score - int(chg_5d)) if chg_5d is not None else None
        j_change = ("5 日 %+d 分（%s → %d）" % (int(chg_5d), prev_5d, comp_score)
                    if chg_5d is not None else "-")
        out["composite_jump"] = _ev(j_level, int(chg_5d) if chg_5d is not None else 0,
                                    comp_date, spec_j["warning"], j_change)

    # Aggressive options-seller opportunity windows (Sell Put / Sell Call).
    opt = payload.get("options_window") or evaluate_options_window(payload)
    if opt:
        sp_info = opt["sell_put"]
        sp_spec = ALERT_THRESHOLDS["opt_sell_put"]
        sp_thr = sp_spec["critical"] if sp_info["level"] == "critical" else sp_spec["warning"]
        out["opt_sell_put"] = _ev(
            sp_info["level"], ind["vix"]["value"], ind["vix"]["date"],
            sp_thr, sp_info["reason"],
        )
        sc_info = opt["sell_call"]
        sc_spec = ALERT_THRESHOLDS["opt_sell_call"]
        sc_thr = sc_spec["critical"] if sc_info["level"] == "critical" else sc_spec["warning"]
        spx_st = (payload.get("spx") or {}).get("stats") or {}
        sc_val = spx_st["rsi_14"] if spx_st.get("rsi_14") is not None else ind["vix"]["value"]
        out["opt_sell_call"] = _ev(
            sc_info["level"], sc_val, (payload.get("spx") or {}).get("date") or ind["vix"]["date"],
            sc_thr, sc_info["reason"],
        )

    if payload.get("intraday"):
        for key, ev in out.items():
            if key not in ("hy_oas", "hy_widen"):
                ev["intraday"] = True
    return out


def load_alert_history(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("events"), list):
            return data
    except (OSError, ValueError):
        pass
    return {"updated_at_utc": None, "events": []}


def _append_alert_history(history_path, new_events, now_s):
    """Prepend new alert transition events to alert_history.json (capped at ALERT_HISTORY_MAX)."""
    if not new_events or not history_path:
        return
    doc = load_alert_history(history_path)
    existing = list(doc.get("events") or [])
    merged = list(reversed(new_events)) + existing
    _atomic_write_json(history_path, {
        "updated_at_utc": now_s,
        "events": merged[:ALERT_HISTORY_MAX],
    })


def load_alert_state(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("alerts"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"alerts": {}}


def _parse_utc(s):
    try:
        return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def format_alert_parts(key, ev):
    """Shared alert content for every channel: (title, body)."""
    spec = ALERT_THRESHOLDS[key]
    unit = spec.get("unit", "")
    level_cn = LEVEL_LABEL[ev["level"]]
    title = "【监控报警·%s】%s" % (level_cn, spec["label"])
    if key == "cross":
        title = "【监控报警·%s】综合预警" % level_cn
        body = ("触发条件：%s\n"
                "VIX 当前值：%s（日期 %s）" % (ev["change"], ev["value"], ev["date"]))
    elif key == "vix_low":
        title = "【过热预警·%s】%s" % (level_cn, spec["label"])
        body = ("当前值：%s（阈值 <%s，低波自满区，期权保护偏便宜、警惕波动率均值回归与阶段见顶）\n"
                "日期：%s\n变化：%s" % (ev["value"], ev["threshold"], ev["date"], ev["change"]))
    elif key == "term_contango":
        title = "【过热预警·%s】%s" % (level_cn, spec["label"])
        body = ("VIX / VIX3M：%.3f（阈值 <%.2f，深度 Contango 升水，近端过度自满、警惕短线见顶）\n"
                "%s\n日期：%s" % (ev["value"], ev["threshold"], ev["change"], ev["date"]))
    elif key == "overheat":
        title = "【过热预警·%s】%s" % (level_cn, spec["label"])
        body = ("触发条件：%s\n"
                "提示：极端低波 + 期限深度升水共振，市场高度自满，宜逢高控制仓位、考虑备兑 Sell Call 或廉价购入尾部保护（Buy Put / Collar）\n"
                "日期：%s" % (ev["change"], ev["date"]))
    elif key == "composite_low":
        title = "【过热预警·%s】%s" % (level_cn, spec["label"])
        body = ("当前情绪压力分：%s / 100（低波自满线 <%s，股债信用跨市场同步处于近一年极低分位）\n"
                "详情：%s\n日期：%s" % (ev["value"], ev["threshold"], ev["change"], ev["date"]))
    elif key == "term":
        body = ("VIX / VIX3M：%.3f（阈值 %.2f，>1 即近端高于远端，期限结构倒挂）\n"
                "%s\n日期：%s" % (ev["value"], ev["threshold"], ev["change"], ev["date"]))
    elif key == "vix_jump":
        body = ("VIX 单日涨幅：%+.2f%%（阈值 +%s%%）\n%s\n日期：%s"
                % (ev["value"], ev["threshold"], ev["change"], ev["date"]))
    elif key == "hy_widen":
        body = "HY OAS 走阔：%s\n日期：%s" % (ev["change"], ev["date"])
    elif key == "composite":
        body = ("当前情绪压力分：%s / 100（预警线 ≥%s，近一年分位加权）\n"
                "详情：%s\n日期：%s" % (ev["value"], ev["threshold"], ev["change"], ev["date"]))
    elif key == "composite_jump":
        body = ("情绪压力分 5 日急升：%+d 分（阈值 +%s 分）\n%s\n日期：%s"
                % (int(ev["value"]), ev["threshold"], ev["change"], ev["date"]))
    elif key == "opt_sell_put":
        tier_cn = "高溢价黄金窗" if ev["level"] == "critical" else "恐慌机会窗"
        title = "【期权提醒·%s】Sell Put 窗口" % tier_cn
        body = ("触发依据：%s\n"
                "提示：激进恐慌卖方模式，优先分批选择高 IV / 虚值行权价，下单前确认个股财报与事件日历\n"
                "日期：%s" % (ev["change"], ev["date"]))
    elif key == "opt_sell_call":
        tier_cn = "强信号" if ev["level"] == "critical" else "机会窗"
        title = "【期权提醒·%s】Sell Call 备兑窗口" % tier_cn
        body = ("触发依据：%s\n"
                "提示：适合对已有正股分批卖出虚值 Covered Call 收租锁利，避开财报/重大催化剂前夕\n"
                "日期：%s" % (ev["change"], ev["date"]))
    else:
        body = ("当前值：%s%s（阈值 %s%s）\n"
                "日期：%s\n"
                "变化：%s" % (ev["value"], unit, ev["threshold"], unit,
                                ev["date"], ev["change"]))
    if ev.get("intraday"):
        body += "\n（盘中读数，收盘前仍可能变化）"
    body = "%s\n查看仪表盘：%s" % (body, DASHBOARD_URL)
    return title, body


def format_recovery_parts(key, ev):
    """"解除" notice for a level alert that was pushed and has now cleared."""
    spec = ALERT_THRESHOLDS[key]
    unit = spec.get("unit", "")
    title = "【监控报警·解除】%s" % ("综合预警" if key == "cross" else spec["label"])
    if key == "cross":
        body = "综合预警条件已不再满足（VIX %s，日期 %s）" % (ev["value"], ev["date"])
    elif key == "vix_low":
        title = "【过热预警·解除】%s" % spec["label"]
        body = ("VIX 回升至 %s，已脱离 %s 下方低波自满带\n日期：%s"
                % (ev["value"], spec["warning"], ev["date"]))
    elif key == "term_contango":
        title = "【过热预警·解除】%s" % spec["label"]
        body = ("VIX / VIX3M 回升至 %.3f，已脱离 %.2f 下方深度升水自满带\n%s\n日期：%s"
                % (ev["value"], spec["warning"], ev["change"], ev["date"]))
    elif key == "overheat":
        title = "【过热预警·解除】%s" % spec["label"]
        body = ("低波过热见顶共振条件已解除（%s，日期 %s）"
                % (ev["change"], ev["date"]))
    elif key == "composite_low":
        title = "【过热预警·解除】%s" % spec["label"]
        body = ("综合情绪压力分回升至 %s / 100（已脱离 %s 下方极度自满带）\n日期：%s"
                % (ev["value"], spec["warning"], ev["date"]))
    elif key == "term":
        body = ("VIX / VIX3M 回到 %.3f，期限结构恢复升水\n%s\n日期：%s"
                % (ev["value"], ev["change"], ev["date"]))
    elif key == "composite":
        body = ("综合情绪压力分回落至 %s / 100（已脱离 %s 高压带）\n日期：%s"
                % (ev["value"], spec["warning"], ev["date"]))
    else:
        body = ("当前值：%s%s，已回落到预警线 %s%s 下方\n日期：%s"
                % (ev["value"], unit, spec["warning"], unit, ev["date"]))
    body = "%s\n查看仪表盘：%s" % (body, DASHBOARD_URL)
    return title, body


def _channel_should_send(old_level, new_level, old_sent_at, now_utc):
    """Shared dedup rule, applied per channel: send only on a new trigger,
    a level upgrade, or a same-level repeat after 24h."""
    if new_level == "normal":
        return False
    if old_level == "normal":
        return True
    if LEVEL_SEVERITY[new_level] > LEVEL_SEVERITY[old_level]:
        return True
    return old_sent_at is None or now_utc - old_sent_at >= RESEND_AFTER


def _write_state(state_path, state):
    _atomic_write_json(state_path, state)


def _channels_configured():
    return {
        "feishu": bool(os.environ.get("FEISHU_WEBHOOK_URL")),
        "bark": bool(os.environ.get("BARK_URL")),
    }


def _send_channel(ch, title, body, template, bark_level,
                  feishu_sender=None, bark_sender=None):
    if ch == "feishu":
        return (feishu_sender or send_feishu_card)(title, body, template)
    return (bark_sender or send_bark)(title, body, bark_level)


def _fetch_alert_send(key, label, detail, state, now_utc, source_key=None, feishu_sender=None, bark_sender=None):
    """Send a fetch-failure / freshness alert on Feishu + Bark with 24h dedup."""
    now_s = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    alerts = state.setdefault("alerts", {})
    old = alerts.get(key, {}) or {}
    old_level = old.get("level", "normal")
    old_channels = old.get("channels", {}) or {}
    channels_configured = _channels_configured()
    state["channels_configured"] = channels_configured
    text = FETCH_ALERT_TEXT.get(source_key or "", {})
    title = text.get("title", "【监控报警·预警】数据获取失败")
    body = ("数据源：%s\n%s：%s\n时间：%s\n%s\n查看仪表盘：%s"
            % (label, text.get("detail_label", "失败原因"), detail, now_s,
               text.get("note", DEFAULT_FETCH_NOTE), DASHBOARD_URL))
    channels = {}
    for ch in ("feishu", "bark"):
        ch_old = old_channels.get(ch, {}) or {}
        channels[ch] = {
            "last_sent_at_utc": ch_old.get("last_sent_at_utc"),
            "last_sent_value": ch_old.get("last_sent_value"),
        }
    entry = {
        "level": "warning",
        "level_label": "预警",
        "value": detail,
        "date": now_utc.date().isoformat(),
        "threshold": "-",
        "change": label,
        "last_sent_at_utc": old.get("last_sent_at_utc"),
        "last_sent_value": old.get("last_sent_value"),
        "channels": channels,
        "episode_sent": bool(old.get("episode_sent")) and old_level != "normal",
    }
    sent = []
    for ch in ("feishu", "bark"):
        ch_sent_at = _parse_utc(channels[ch].get("last_sent_at_utc"))
        if not _channel_should_send(old_level, "warning", ch_sent_at, now_utc):
            continue
        if not channels_configured[ch]:
            print("  fetch alert %s (no %s configured, not sent)" % (key, ch))
            continue
        if _send_channel(ch, title, body, "orange", "warning", feishu_sender, bark_sender):
            channels[ch] = {"last_sent_at_utc": now_s, "last_sent_value": detail}
            sent.append(ch)
    if sent:
        entry["last_sent_at_utc"] = max(c["last_sent_at_utc"] for c in channels.values()
                                        if c.get("last_sent_at_utc"))
        entry["last_sent_value"] = detail
        entry["episode_sent"] = True
    alerts[key] = entry
    return sent


def record_fetch_failure_in_state(source_key, detail, state, now_utc, feishu_sender=None, bark_sender=None):
    """Record a source failure in-memory and send fetch-failure alert (24h dedup)."""
    now_s = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    status = state.setdefault("fetch_status", {})
    prev = status.get(source_key, {}) or {}
    status[source_key] = {
        "ok": False,
        "last_error": detail,
        "last_failed_at_utc": now_s,
        "last_ok_at_utc": prev.get("last_ok_at_utc"),
    }
    sent = _fetch_alert_send(
        "fetch_" + source_key,
        FETCH_SOURCES.get(source_key, source_key),
        detail,
        state,
        now_utc,
        source_key=source_key,
        feishu_sender=feishu_sender,
        bark_sender=bark_sender,
    )
    print("  fetch failure %s: %s (alert sent via: %s)"
          % (source_key, detail, sent or "none"))
    return sent


def record_fetch_success(source_key, state, now_utc, detail=None, feishu_sender=None, bark_sender=None):
    """Mark a source healthy; clear its alert and send a recovery notice if
    a failure alert was pushed during this episode."""
    now_s = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    status = state.setdefault("fetch_status", {})
    prev = status.get(source_key, {}) or {}
    entry = {
        "ok": True,
        "last_error": None,
        "last_failed_at_utc": prev.get("last_failed_at_utc"),
        "last_ok_at_utc": now_s,
    }
    if detail:
        entry["provider"] = detail
    status[source_key] = entry
    key = "fetch_" + source_key
    alerts = state.setdefault("alerts", {})
    old = alerts.get(key, {}) or {}
    if old.get("level") != "normal":
        label = FETCH_SOURCES.get(source_key, source_key)
        alerts[key] = {
            "level": "normal",
            "level_label": "正常",
            "value": "ok",
            "date": now_utc.date().isoformat(),
            "threshold": "-",
            "change": label,
            "last_sent_at_utc": old.get("last_sent_at_utc"),
            "last_sent_value": old.get("last_sent_value"),
            "channels": old.get("channels", {}),
            "episode_sent": False,
        }
        if old.get("level") == "warning" and old.get("episode_sent"):
            title = "【监控恢复】%s" % ("数据已恢复更新" if source_key == "freshness"
                                      else "数据源已恢复")
            body = "数据源：%s\n恢复时间：%s\n查看仪表盘：%s" % (label, now_s, DASHBOARD_URL)
            configured = _channels_configured()
            got = [ch for ch in ("feishu", "bark")
                   if configured[ch] and _send_channel(ch, title, body, "green", "recovery", feishu_sender, bark_sender)]
            print("  fetch recovered %s (notice sent via: %s)" % (source_key, got or "none"))


def process_alerts(payload, state_path, now_utc, group_errors=None,
                   group_providers=None, feishu_sender=None, bark_sender=None,
                   history_path=None):
    """Evaluate, dedup and (maybe) send alerts on Feishu (card) + Bark."""
    group_errors = group_errors or {}
    group_providers = group_providers or {}
    state = load_alert_state(state_path)
    now_s = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    channels_configured = _channels_configured()
    resolved_history_path = (Path(history_path) if history_path is not None
                             else Path(state_path).with_name("alert_history.json"))
    prior_history_events = (load_alert_history(resolved_history_path).get("events") or [])
    new_history_events = []

    def _latest_history_for(k):
        for item in prior_history_events:
            if isinstance(item, dict) and item.get("key") == k:
                return item
        return None

    fetch_status = dict(state.get("fetch_status", {}) or {})
    fetch_status.pop("yahoo", None)
    state["fetch_status"] = fetch_status
    alerts = state.setdefault("alerts", {})
    alerts.pop("fetch_yahoo", None)
    for gkey in FETCH_GROUPS:
        if gkey in group_errors:
            record_fetch_failure_in_state(gkey, group_errors[gkey], state, now_utc, feishu_sender=feishu_sender, bark_sender=bark_sender)
        else:
            record_fetch_success(
                gkey, state, now_utc, detail=group_providers.get(gkey), feishu_sender=feishu_sender, bark_sender=bark_sender)

    alerts = state.setdefault("alerts", {})
    prev_levels = {k: (v or {}).get("level", "normal")
                   for k, v in alerts.items() if isinstance(v, dict)}
    evaluated = evaluate_alerts(payload, prev_levels)
    sent = []
    for key, ev in evaluated.items():
        spec = ALERT_THRESHOLDS[key]
        old = alerts.get(key, {}) or {}
        old_level = old.get("level", "normal")
        old_channels = old.get("channels", {}) or {}
        new_level = ev["level"]
        channels = {}
        for ch in ("feishu", "bark"):
            ch_old = old_channels.get(ch, {}) or {}
            channels[ch] = {
                "last_sent_at_utc": ch_old.get("last_sent_at_utc"),
                "last_sent_value": ch_old.get("last_sent_value"),
            }
        entry = {
            "level": new_level,
            "level_label": LEVEL_LABEL[new_level],
            "value": ev["value"],
            "date": ev["date"],
            "threshold": ev["threshold"],
            "change": ev["change"],
            "last_sent_at_utc": old.get("last_sent_at_utc"),
            "last_sent_value": old.get("last_sent_value"),
            "channels": channels,
            "episode_sent": (bool(old.get("episode_sent")) and old_level != "normal"
                             and new_level != "normal"),
        }

        if new_level == "normal":
            # "解除" notice: only for level alerts that were actually pushed.
            got = []
            if old_level != "normal" and old.get("episode_sent") and not spec.get("event"):
                title, body = format_recovery_parts(key, ev)
                for ch in ("feishu", "bark"):
                    if not channels_configured[ch]:
                        continue
                    if _send_channel(ch, title, body, "green", "recovery", feishu_sender, bark_sender):
                        channels[ch] = {"last_sent_at_utc": now_s,
                                        "last_sent_value": ev["value"]}
                        got.append(ch)
                if got:
                    entry["last_sent_at_utc"] = now_s
                    sent.append(key + ":resolved")
            if old_level != "normal" and not spec.get("event"):
                new_history_events.append({
                    "ts_utc": now_s,
                    "key": key,
                    "label": spec["label"],
                    "event": "resolved",
                    "from_level": old_level,
                    "to_level": "normal",
                    "value": ev["value"],
                    "unit": spec.get("unit", ""),
                    "threshold": ev["threshold"],
                    "date": ev["date"],
                    "change": ev["change"],
                    "channels": got,
                })
            alerts[key] = entry
            continue

        title, body = format_alert_parts(key, ev)
        if spec.get("kind") == "opportunity":
            template = "indigo" if new_level == "critical" else "blue"
            bark_level = "warning"  # maps to Bark "active" (never loud DND siren)
        elif spec.get("kind") == "overheat":
            template = "carmine" if new_level == "critical" else "purple"
            bark_level = "warning"  # maps to Bark "active" (non-panic overheating notice)
        else:
            template = {"warning": "orange", "critical": "red"}.get(new_level, "blue")
            bark_level = new_level
        sent_chs = []
        for ch in ("feishu", "bark"):
            ch_sent_at = _parse_utc(channels[ch].get("last_sent_at_utc"))
            if not _channel_should_send(old_level, new_level, ch_sent_at, now_utc):
                continue
            if not channels_configured[ch]:
                print("  alert %s=%s (no %s configured, not sent)"
                      % (key, new_level, ch))
                continue
            if _send_channel(ch, title, body, template, bark_level, feishu_sender, bark_sender):
                channels[ch] = {"last_sent_at_utc": now_s,
                                "last_sent_value": ev["value"]}
                sent_chs.append(ch)
        if sent_chs:
            entry["last_sent_at_utc"] = max(c["last_sent_at_utc"] for c in channels.values()
                                            if c.get("last_sent_at_utc"))
            entry["last_sent_value"] = ev["value"]
            entry["episode_sent"] = True
            sent.append(key)

        ev_kind = None
        if old_level == "normal":
            ev_kind = "triggered"
        elif LEVEL_SEVERITY[new_level] > LEVEL_SEVERITY[old_level]:
            ev_kind = "upgraded"
        elif spec.get("event"):
            prev_h = _latest_history_for(key)
            if not prev_h or prev_h.get("date") != ev["date"] or prev_h.get("to_level") != new_level:
                ev_kind = "triggered"
        if ev_kind:
            new_history_events.append({
                "ts_utc": now_s,
                "key": key,
                "label": spec["label"],
                "event": ev_kind,
                "from_level": old_level,
                "to_level": new_level,
                "value": ev["value"],
                "unit": spec.get("unit", ""),
                "threshold": ev["threshold"],
                "date": ev["date"],
                "change": ev["change"],
                "channels": sent_chs,
            })
        alerts[key] = entry

    new_state = {
        "updated_at_utc": now_s,
        "channels_configured": channels_configured,
        "fetch_status": state.get("fetch_status", {}),
        "alerts": alerts,
    }
    if isinstance(state.get("daily_push"), dict) and state["daily_push"]:
        new_state["daily_push"] = state["daily_push"]
    _write_state(state_path, new_state)
    _append_alert_history(resolved_history_path, new_history_events, now_s)
    return new_state, sent


def _in_range(v, rng):
    lo, hi = rng
    return (lo is None or v >= lo) and (hi is None or v < hi)


def status_label(key, value, change_pct=None, change_abs=None):
    """波动情况 label + class for one indicator (the page uses the same bands)."""
    spec = STATUS_BANDS[key]
    label, cls = spec["bands"][-1][1], spec["bands"][-1][2]
    for maximum, lab, c in spec["bands"]:
        if maximum is None or value < maximum:
            label, cls = lab, c
            break
    jump = spec.get("jump") or {}
    if _in_range(value, spec["calm"]):
        if ("pct" in jump and change_pct is not None
                and abs(change_pct) >= jump["pct"]):
            return {"label": "异动", "cls": "b-amber"}
        if ("abs" in jump and change_abs is not None
                and abs(change_abs) >= jump["abs"]):
            return {"label": "异动", "cls": "b-amber"}
    return {"label": label, "cls": cls}


def cross_market_attribution(payload):
    """Derive a structured cross-market attribution summary (equity vs bond vs credit)."""
    ind = payload["indicators"]
    hy = ind["hy_oas"]
    hy_pct = (hy["change_bp"] / hy["prev_value_bp"] * 100
              if hy.get("prev_value_bp") else None)
    st_vix = status_label("vix", ind["vix"]["value"], ind["vix"].get("change_pct"))
    st_move = status_label("move", ind["move"]["value"], ind["move"].get("change_pct"))
    st_hy = status_label("hy_oas", hy["value_bp"], hy_pct, hy.get("change_bp"))

    eq_hot = _STATUS_SEV[st_vix["cls"]] >= 1
    bond_hot = _STATUS_SEV[st_move["cls"]] >= 1
    credit_hot = _STATUS_SEV[st_hy["cls"]] >= 1

    ts = payload.get("term_structure") or {}
    term_ratio = (float(ts["vix"]) / float(ts["vix3m"])
                  if ts.get("vix") and ts.get("vix3m") else None)
    vix_low = float(ind["vix"]["value"]) < 13.0
    deep_contango = (term_ratio is not None and term_ratio < 0.85
                     and float(ind["vix"]["value"]) < 20.0)

    def _worst(*classes):
        return max(classes, key=lambda c: _STATUS_SEV[c])

    if eq_hot and bond_hot and credit_hot:
        regime = "股债信用三端共振"
        tone = _worst(st_vix["cls"], st_move["cls"], st_hy["cls"])
        summary = "权益波动、美债波动与高收益信用利差同步抬升，系统性风险特征显著"
    elif eq_hot and bond_hot:
        regime = "股债双升 · 信用暂稳"
        tone = _worst(st_vix["cls"], st_move["cls"])
        summary = "股市与美债波动同步走高，但高收益信用利差仍在常态，偏利率冲击主导"
    elif eq_hot and credit_hot:
        regime = "股信联动 · 债市平稳"
        tone = _worst(st_vix["cls"], st_hy["cls"])
        summary = "权益波动与高收益信用利差同向升温，企业违约担忧抬头，美债波动暂稳"
    elif eq_hot:
        regime = "权益单边波动 · 债信未确认"
        tone = st_vix["cls"]
        summary = "压力主要集中在股市端，美债波动与信用利差仍处常态，暂未演化为系统性危机"
    elif bond_hot and credit_hot:
        regime = "债信同步升温 · 股市平静"
        tone = _worst(st_move["cls"], st_hy["cls"])
        summary = "美债波动与信用利差率先走高，股市尚未充分定价，需警惕风险滞后传导"
    elif bond_hot:
        regime = "债市单边波动 · 股信平稳"
        tone = st_move["cls"]
        summary = "美债收益率波动率先抬升，股市与企业信用暂稳，留意利率压力向权益传导"
    elif credit_hot:
        regime = "信用率先走阔 · 股债平静"
        tone = st_hy["cls"]
        summary = "高收益信用利差走阔或异动，股债波动率仍处常态，需警惕信用面隐蔽压力"
    elif vix_low and deep_contango:
        regime = "低波自满 · 警惕过热见顶"
        tone = "b-purple"
        summary = "VIX 跌破 13 且期限结构深度升水，市场处于极端低波自满状态，尾部保护廉价但需防情绪反转与阶段见顶"
    elif vix_low:
        regime = "股市低波自满 · 债信平静"
        tone = "b-purple"
        summary = "VIX 处于 13 下方低波自满带，债市与信用利差平稳，市场乐观充分但保护偏薄"
    else:
        regime = "全市场整体平静"
        tone = "b-green"
        summary = "股、债、信用三端均处常态区间，跨市场暂无系统性风险信号"

    notes = []
    if term_ratio is not None:
        ratio_disp = math.floor(term_ratio * 100.0 + 0.5) / 100.0
        if term_ratio >= 1.0:
            notes.append("VIX 期限结构倒挂（VIX/VIX3M %.2f），近端恐慌集中" % ratio_disp)
        elif deep_contango:
            notes.append("VIX 期限结构深度升水（VIX/VIX3M %.2f < 0.85），近端过度乐观自满" % ratio_disp)
    vvix_val = (ind.get("vvix") or {}).get("value")
    if vvix_val is not None and float(vvix_val) >= 140:
        notes.append("VVIX 达 %.2f，波动率本身剧烈摆动" % float(vvix_val))
    skew_val = (ind.get("skew") or {}).get("value")
    if not (eq_hot or bond_hot or credit_hot) and skew_val is not None and float(skew_val) >= 140:
        notes.append("SKEW %.1f 偏高属平静期机构逢低买尾部保险，非当下恐慌" % float(skew_val))

    if notes:
        summary = "%s；%s。" % (summary, "；".join(notes))
    else:
        summary += "。"

    return {
        "regime": regime,
        "tone": tone,
        "summary": summary,
        "pillars": {
            "equity": {"label": st_vix["label"], "cls": st_vix["cls"], "hot": eq_hot},
            "bond": {"label": st_move["label"], "cls": st_move["cls"], "hot": bond_hot},
            "credit": {"label": st_hy["label"], "cls": st_hy["cls"], "hot": credit_hot},
        },
    }


def _signed(value, decimals=2):
    return "%s%.*f" % ("+" if value > 0 else "", decimals, value)


_CLS_TO_TEMPLATE = {
    "b-purple": "purple",
    "b-green": "green",
    "b-amber": "yellow",
    "b-orange": "orange",
    "b-red": "red",
}
_CLS_TO_TAG_COLOR = {
    "b-purple": "purple",
    "b-green": "green",
    "b-amber": "yellow",
    "b-orange": "orange",
    "b-red": "red",
    "b-blue": "blue",
    "b-grey": "neutral",
}
_CLS_TO_BG_STYLE = {
    "b-purple": "purple-50",
    "b-green": "green-50",
    "b-amber": "yellow-50",
    "b-orange": "orange-50",
    "b-red": "red-50",
    "b-blue": "blue-50",
    "b-grey": "grey",
}


def _collect_status_context(payload, stale=False):
    """Gather all derived metrics, labels and warnings shared by status pushes."""
    ind = payload["indicators"]
    hy = ind["hy_oas"]
    hy_pct = (hy["change_bp"] / hy["prev_value_bp"] * 100
              if hy.get("prev_value_bp") else None)
    st = {
        "vix": status_label("vix", ind["vix"]["value"], ind["vix"].get("change_pct")),
        "vvix": status_label("vvix", ind["vvix"]["value"], ind["vvix"].get("change_pct")),
        "skew": status_label("skew", ind["skew"]["value"], ind["skew"].get("change_pct")),
        "move": status_label("move", ind["move"]["value"], ind["move"].get("change_pct")),
        "hy_oas": status_label("hy_oas", hy["value_bp"], hy_pct, hy.get("change_bp")),
    }
    worst_cls = max((st[k]["cls"] for k in ("vix", "move", "hy_oas")),
                    key=lambda c: _STATUS_SEV[c])
    spx = payload["spx"]
    spx_abs = (spx["value"] - spx["prev_close"]
               if spx.get("prev_close") is not None else None)
    stale_labels = {
        "vix": "VIX", "vvix": "VVIX", "skew": "SKEW",
        "move": "MOVE", "hy_oas": "HY OAS", "spx": "标普 500",
        "vix1d": "VIX1D", "vix9d": "VIX9D", "vix3m": "VIX3M", "vix6m": "VIX6M",
    }
    stale_keys = set(payload.get("stale_indicators") or [])
    for k in ("vix", "vvix", "skew", "move"):
        if ind[k].get("stale"):
            stale_keys.add(k)
    if hy.get("stale"):
        stale_keys.add("hy_oas")
    if spx.get("stale"):
        stale_keys.add("spx")
    ts = payload.get("term_structure") or {}
    for tk in (ts.get("stale_tenors") or []):
        stale_keys.add(tk)
    has_stale = stale or bool(stale_keys)
    stale_notes = [stale_labels[k] for k in (
        "vix", "vvix", "skew", "move", "hy_oas", "spx",
        "vix1d", "vix9d", "vix3m", "vix6m",
    ) if k in stale_keys]
    lagging = [NODE_LABELS[k] for k in ("vix", "vvix", "skew", "move", "spx", "hy_oas")
               if (ind.get(k) or payload.get(k) or {}).get("lagging")]
    attr = payload.get("attribution") or cross_market_attribution(payload)
    opt = payload.get("options_window") or evaluate_options_window(payload)
    comp = payload.get("composite") or {}
    template = _CLS_TO_TEMPLATE[worst_cls]
    return {
        "ind": ind,
        "hy": hy,
        "hy_pct": hy_pct,
        "st": st,
        "worst_cls": worst_cls,
        "verdict": _VERDICT_TITLES[worst_cls],
        "spx": spx,
        "spx_abs": spx_abs,
        "ts": ts,
        "has_stale": has_stale,
        "stale_notes": stale_notes,
        "lagging": lagging,
        "attr": attr,
        "opt": opt,
        "comp": comp,
        "template": template,
    }


def _cn_change_color(val):
    """Chinese market convention: positive red, negative green, flat grey."""
    if val is None or val == 0:
        return "grey"
    return "red" if val > 0 else "green"


def _fmt_colored_pct(pct):
    if pct is None:
        return "<font color=\"grey\">—</font>"
    return "<font color=\"%s\">%s%%</font>" % (_cn_change_color(pct), _signed(pct))


def _fmt_colored_change(abs_val, pct_val, decimals=2, unit=""):
    if abs_val is None and pct_val is None:
        return "<font color=\"grey\">—</font>"
    ref = abs_val if abs_val is not None else pct_val
    color = _cn_change_color(ref)
    abs_s = ("%s%s" % (_signed(abs_val, decimals), unit)) if abs_val is not None else "—"
    if pct_val is not None:
        return "<font color=\"%s\">%s (%s%%)</font>" % (color, abs_s, _signed(pct_val))
    return "<font color=\"%s\">%s</font>" % (color, abs_s)


def _score_colors(score):
    """(tag_color, font_color) for the 0-100 composite stress score."""
    if score >= 85:
        return "red", "red"
    if score >= 70:
        return "orange", "orange"
    if score >= 50:
        return "yellow", "orange"
    if score < 15:
        return "purple", "purple"
    return "green", "green"


def _kpi_column(label, value_md, sub_md):
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "background_style": "grey",
        "vertical_align": "top",
        "vertical_spacing": "2px",
        "padding": "8px 10px 8px 10px",
        "elements": [
            {"tag": "markdown", "content": "<font color=\"grey\">%s</font>" % label,
             "text_size": "notation", "text_align": "left"},
            {"tag": "markdown", "content": value_md,
             "text_size": "heading-1", "text_align": "left"},
            {"tag": "markdown", "content": sub_md,
             "text_size": "notation", "text_align": "left"},
        ],
    }


def _callout_box(bg_style, md_elements):
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "background_style": bg_style,
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "background_style": bg_style,
                "vertical_align": "top",
                "vertical_spacing": "4px",
                "padding": "8px 10px 8px 10px",
                "elements": md_elements,
            }
        ],
    }


_STATUS_PUSH_TITLES = {
    "manual": "【手动推送】市场监控状态",
    "premarket": "【盘前播报】市场监控状态",
    "postmarket": "【盘后播报】市场监控状态",
}
_STATUS_PUSH_SUBTITLE_PREFIX = {
    "premarket": "美股盘前",
    "postmarket": "美股盘后",
}


def build_status_feishu_card(payload, stale=False, session="manual"):
    """Build a Feishu Card JSON 2.0 dict for the status push (manual / premarket / postmarket).

    Layout:
      1. Coloured header with verdict & stress-score tags + attribution subtitle
      2. 3-column KPI strip (Stress Score or HY OAS | VIX | S&P 500)
      3. Tinted cross-market attribution & options-window callout(s)
      4. Native 5-column indicator table with red/green deltas & option pills
      5. Native VChart VIX term-structure line chart (when tenors present)
      6. Footnote (data dates, stale/lagging/intraday notes) + dashboard button
    """
    ctx = _collect_status_context(payload, stale=stale)
    ind = ctx["ind"]
    hy = ctx["hy"]
    hy_pct = ctx["hy_pct"]
    st = ctx["st"]
    spx = ctx["spx"]
    spx_abs = ctx["spx_abs"]
    ts = ctx["ts"]
    attr = ctx["attr"]
    opt = ctx["opt"]
    comp = ctx["comp"]

    # --- 1. Header ---
    subtitle_parts = []
    if session in _STATUS_PUSH_SUBTITLE_PREFIX:
        subtitle_parts.append(_STATUS_PUSH_SUBTITLE_PREFIX[session])
    if attr and attr.get("regime"):
        subtitle_parts.append("跨市场归因：%s" % attr["regime"])
    else:
        subtitle_parts.append("综合判断：%s" % ctx["verdict"])
    if payload.get("intraday"):
        subtitle_parts.append("盘中实时")
    text_tags = [
        {
            "tag": "text_tag",
            "text": {"tag": "plain_text", "content": ctx["verdict"]},
            "color": _CLS_TO_TAG_COLOR.get(ctx["worst_cls"], "blue"),
        }
    ]
    if comp.get("score") is not None:
        score_tag_c, _ = _score_colors(int(comp["score"]))
        text_tags.append({
            "tag": "text_tag",
            "text": {"tag": "plain_text", "content": "压力分 %d/100" % int(comp["score"])},
            "color": score_tag_c,
        })
    if payload.get("intraday"):
        text_tags.append({
            "tag": "text_tag",
            "text": {"tag": "plain_text", "content": "盘中"},
            "color": "blue",
        })
    elif ctx["has_stale"]:
        text_tags.append({
            "tag": "text_tag",
            "text": {"tag": "plain_text", "content": "部分缓存"},
            "color": "orange",
        })

    header = {
        "title": {"tag": "plain_text", "content": _STATUS_PUSH_TITLES.get(session, _STATUS_PUSH_TITLES["manual"])},
        "subtitle": {"tag": "plain_text", "content": " · ".join(subtitle_parts)},
        "text_tag_list": text_tags[:3],
        "template": ctx["template"],
        "padding": "12px 12px 12px 12px",
    }

    elements = []

    # --- 2. 3-Column KPI Strip ---
    if comp.get("score") is not None:
        score_int = int(comp["score"])
        _, score_font_c = _score_colors(score_int)
        comp_sub_parts = []
        if comp.get("change") is not None:
            comp_sub_parts.append("较前日 %s" % _signed(comp["change"], 0))
        if comp.get("chg_5d") is not None:
            comp_sub_parts.append("5日 %s" % _signed(comp["chg_5d"], 0))
        comp_sub = " · ".join(comp_sub_parts) if comp_sub_parts else "近一年分位加权"
        kpi_col_1 = _kpi_column(
            "情绪压力分",
            "<font color=\"%s\">**%d**</font> <font color=\"grey\">/ 100</font>"
            % (score_font_c, score_int),
            "<font color=\"grey\">%s</font>" % comp_sub,
        )
    else:
        kpi_col_1 = _kpi_column(
            "HY OAS 信用利差",
            "**%sbp**" % hy["value_bp"],
            "%s · <font color=\"grey\">%s</font>"
            % (_fmt_colored_pct(hy_pct), st["hy_oas"]["label"]),
        )

    vix_st = ind["vix"].get("stats") or {}
    vix_sub_parts = [_fmt_colored_pct(ind["vix"].get("change_pct"))]
    if vix_st.get("vrp") is not None:
        vix_sub_parts.append("<font color=\"grey\">VRP %+.1f</font>" % float(vix_st["vrp"]))
    else:
        vix_sub_parts.append("<font color=\"grey\">%s</font>" % st["vix"]["label"])
    kpi_col_2 = _kpi_column(
        "VIX 恐慌指数",
        "**%s**" % ind["vix"]["value"],
        " · ".join(vix_sub_parts),
    )

    spx_st = spx.get("stats") or {}
    spx_sub_parts = [_fmt_colored_pct(spx.get("change_pct"))]
    if spx_st.get("rsi_14") is not None:
        spx_sub_parts.append("<font color=\"grey\">RSI %.1f</font>" % float(spx_st["rsi_14"]))
    kpi_col_3 = _kpi_column(
        "标普 500",
        "**%s**" % format(spx["value"], ","),
        " · ".join(spx_sub_parts),
    )

    elements.append({
        "tag": "column_set",
        "flex_mode": "trisect",
        "background_style": "default",
        "horizontal_spacing": "8px",
        "columns": [kpi_col_1, kpi_col_2, kpi_col_3],
    })

    # --- 3. Attribution & Options Window Callout ---
    if attr and attr.get("regime"):
        tone_cls = attr.get("tone", ctx["worst_cls"])
        tone_bg = _CLS_TO_BG_STYLE.get(tone_cls, "grey")
        tone_tag = _CLS_TO_TAG_COLOR.get(tone_cls, "neutral")
        attr_els = [
            {
                "tag": "markdown",
                "content": "**跨市场归因** <text_tag color=\"%s\">%s</text_tag>"
                % (tone_tag, attr["regime"]),
                "text_size": "normal_v2",
                "text_align": "left",
            }
        ]
        pillars = attr.get("pillars") or {}
        pillar_tags = []
        for pkey, plabel in (("equity", "股"), ("bond", "债"), ("credit", "信")):
            pinfo = pillars.get(pkey)
            if isinstance(pinfo, dict) and pinfo.get("label"):
                pcolor = _CLS_TO_TAG_COLOR.get(pinfo.get("cls"), "neutral")
                pillar_tags.append("%s <text_tag color=\"%s\">%s</text_tag>"
                                   % (plabel, pcolor, pinfo["label"]))
        if pillar_tags:
            attr_els.append({
                "tag": "markdown",
                "content": "  ".join(pillar_tags),
                "text_size": "notation",
                "text_align": "left",
            })
        if attr.get("summary"):
            attr_els.append({
                "tag": "markdown",
                "content": "<font color=\"grey\">%s</font>" % attr["summary"],
                "text_size": "notation",
                "text_align": "left",
            })
        elements.append(_callout_box(tone_bg, attr_els))

    if opt and opt.get("label"):
        opt_tag_color = _CLS_TO_TAG_COLOR.get(opt.get("tone"), "neutral")
        if opt.get("action") and opt.get("action") != "neutral":
            opt_bg = _CLS_TO_BG_STYLE.get(opt.get("tone"), "blue-50")
            elements.append(_callout_box(opt_bg, [
                {
                    "tag": "markdown",
                    "content": "**期权卖方窗口** <text_tag color=\"%s\">%s</text_tag>"
                    % (opt_tag_color, opt["label"]),
                    "text_size": "normal_v2",
                    "text_align": "left",
                },
                {
                    "tag": "markdown",
                    "content": "<font color=\"grey\">%s</font>" % opt.get("summary", ""),
                    "text_size": "notation",
                    "text_align": "left",
                },
            ]))
        else:
            elements.append({
                "tag": "markdown",
                "content": "**期权卖方窗口** <text_tag color=\"%s\">%s</text_tag> <font color=\"grey\">%s</font>"
                % (opt_tag_color, opt["label"], opt.get("summary", "")),
                "text_size": "notation",
                "text_align": "left",
            })

    if ctx["has_stale"]:
        elements.append(_callout_box("orange-50", [
            {
                "tag": "markdown",
                "content": "<font color=\"orange\">**注意**：部分数据源本次拉取失败，相应项保留上次成功数据</font>",
                "text_size": "notation",
                "text_align": "left",
            }
        ]))

    # --- 4. Core Indicators Native Table (top-level only) ---
    short_names = {
        "vix": "**VIX** 恐慌",
        "vvix": "**VVIX** 波动",
        "skew": "**SKEW** 黑天鹅",
        "move": "**MOVE** 债市",
    }
    rows = []
    for k in ("vix", "vvix", "skew", "move"):
        d = ind[k]
        abs_chg = (d["value"] - d["prev_close"]) if d.get("prev_close") is not None else None
        extra_parts = []
        d_st = d.get("stats") or {}
        if k == "vix" and d_st.get("rv20") is not None and d_st.get("vrp") is not None:
            extra_parts.append("RV20 %.1f / VRP %+.1f" % (float(d_st["rv20"]), float(d_st["vrp"])))
        if d_st.get("pct_rank") is not None:
            extra_parts.append("P%d" % int(round(float(d_st["pct_rank"]))))
        rows.append({
            "metric": short_names[k],
            "value": "**%s**" % d["value"],
            "change": _fmt_colored_change(abs_chg, d.get("change_pct"), decimals=2),
            "status": [{"text": st[k]["label"],
                        "color": _CLS_TO_TAG_COLOR.get(st[k]["cls"], "neutral")}],
            "extra": ("<font color=\"grey\">%s</font>" % " · ".join(extra_parts)
                      if extra_parts else "<font color=\"grey\">—</font>"),
        })

    hy_st = hy.get("stats") or {}
    hy_extra = ("<font color=\"grey\">P%d</font>" % int(round(float(hy_st["pct_rank"])))
                if hy_st.get("pct_rank") is not None else "<font color=\"grey\">—</font>")
    rows.append({
        "metric": "**HY OAS** 信用",
        "value": "**%sbp**" % hy["value_bp"],
        "change": _fmt_colored_change(hy.get("change_bp"), hy_pct, decimals=0, unit="bp"),
        "status": [{"text": st["hy_oas"]["label"],
                    "color": _CLS_TO_TAG_COLOR.get(st["hy_oas"]["cls"], "neutral")}],
        "extra": hy_extra,
    })

    spx_extra_parts = []
    if spx_st.get("rsi_14") is not None:
        spx_extra_parts.append("RSI %.1f" % float(spx_st["rsi_14"]))
    if spx_st.get("vs_ma200_pct") is not None:
        spx_extra_parts.append("距MA200 %+.1f%%" % float(spx_st["vs_ma200_pct"]))
    if spx_st.get("vs_ma200_pct") is not None:
        spx_above = float(spx_st["vs_ma200_pct"]) >= 0
        spx_status_opt = [{"text": "MA200上方" if spx_above else "MA200下方",
                           "color": "green" if spx_above else "orange"}]
    else:
        spx_status_opt = [{"text": "基准指数", "color": "neutral"}]
    rows.append({
        "metric": "**标普 500**",
        "value": "**%s**" % format(spx["value"], ","),
        "change": _fmt_colored_change(spx_abs, spx.get("change_pct"), decimals=2),
        "status": spx_status_opt,
        "extra": ("<font color=\"grey\">%s</font>" % " · ".join(spx_extra_parts)
                  if spx_extra_parts else "<font color=\"grey\">—</font>"),
    })

    elements.append({
        "tag": "table",
        "page_size": 10,
        "row_height": "low",
        "header_style": {
            "text_align": "left",
            "text_size": "normal",
            "background_style": "grey",
            "text_color": "default",
            "bold": True,
            "lines": 1,
        },
        "columns": [
            {"name": "metric", "display_name": "指标", "data_type": "lark_md",
             "width": "auto", "horizontal_align": "left", "vertical_align": "center"},
            {"name": "value", "display_name": "最新值", "data_type": "lark_md",
             "width": "auto", "horizontal_align": "right", "vertical_align": "center"},
            {"name": "change", "display_name": "日变动", "data_type": "lark_md",
             "width": "auto", "horizontal_align": "right", "vertical_align": "center"},
            {"name": "status", "display_name": "状态", "data_type": "options",
             "width": "auto", "horizontal_align": "center", "vertical_align": "center"},
            {"name": "extra", "display_name": "补充", "data_type": "lark_md",
             "width": "auto", "horizontal_align": "left", "vertical_align": "center"},
        ],
        "rows": rows,
    })

    # --- 5. VIX Term Structure Native Line Chart ---
    ts_vals = [ts.get(k) for k in ("vix1d", "vix9d", "vix3m", "vix6m")]
    if all(v is not None for v in ts_vals):
        vix_mid = ts.get("vix") if ts.get("vix") is not None else ind["vix"].get("value")
        ratio = (float(vix_mid) / float(ts["vix3m"])
                 if (vix_mid is not None and ts.get("vix3m")) else None)
        inverted = ratio is not None and ratio > 1.0
        deep_contango = (ratio is not None and ratio < 0.85
                         and vix_mid is not None and float(vix_mid) < 20.0)
        ts_header = "**VIX 期限结构**"
        if ratio is not None:
            ts_tag_color = "red" if inverted else ("purple" if deep_contango else "green")
            ts_tag_text = "倒挂" if inverted else ("深度升水(自满)" if deep_contango else "升水")
            ts_header += " <text_tag color=\"%s\">%s</text_tag> <font color=\"grey\">VIX/VIX3M %.2f</font>" % (
                ts_tag_color,
                ts_tag_text,
                ratio,
            )
        if ts.get("date_mismatch"):
            ts_header += " <font color=\"orange\">（各期限日期不一致）</font>"
        elements.append({
            "tag": "markdown",
            "content": ts_header,
            "text_size": "normal_v2",
            "text_align": "left",
        })
        chart_points = [
            {"tenor": "1D", "value": round(float(ts["vix1d"]), 2)},
            {"tenor": "9D", "value": round(float(ts["vix9d"]), 2)},
        ]
        if vix_mid is not None:
            chart_points.append({"tenor": "VIX(30D)", "value": round(float(vix_mid), 2)})
        chart_points.extend([
            {"tenor": "3M", "value": round(float(ts["vix3m"]), 2)},
            {"tenor": "6M", "value": round(float(ts["vix6m"]), 2)},
        ])
        elements.append({
            "tag": "chart",
            "aspect_ratio": "2:1",
            "color_theme": "brand",
            "preview": True,
            "chart_spec": {
                "type": "line",
                "data": [{"id": "vixTerm", "values": chart_points}],
                "xField": "tenor",
                "yField": "value",
                "color": ["#d83931" if inverted else ("#7c3aed" if deep_contango else "#3370ff")],
                "point": {"visible": True},
                "label": {"visible": True},
                "axes": [
                    {"orient": "bottom", "type": "band"},
                    {"orient": "left", "type": "linear", "zero": False},
                ],
            },
        })

    # --- 6. Footer & Action Button ---
    elements.append({"tag": "hr"})
    foot_lines = [
        "<font color=\"grey\">数据日期：VIX %s · MOVE %s · HY OAS %s</font>"
        % (ind["vix"]["date"], ind["move"]["date"], hy["date"])
    ]
    if ctx["stale_notes"]:
        foot_lines.append(
            "<font color=\"orange\">%s 为上次缓存值，本次未拉到</font>"
            % " / ".join(ctx["stale_notes"])
        )
    if ctx["lagging"]:
        foot_lines.append(
            "<font color=\"orange\">%s 收盘日期落后于最近交易日 %s</font>"
            % (" / ".join(ctx["lagging"]), payload.get("expected_close_date", ""))
        )
    if payload.get("intraday"):
        foot_lines.append("<font color=\"grey\">当前为盘中读数，收盘前仍可能变化</font>")
    elements.append({
        "tag": "markdown",
        "content": "\n".join(foot_lines),
        "text_size": "notation",
        "text_align": "left",
    })
    elements.append({
        "tag": "button",
        "text": {"tag": "plain_text", "content": "打开仪表盘"},
        "type": "primary",
        "width": "default",
        "size": "medium",
        "behaviors": [{"type": "open_url", "default_url": DASHBOARD_URL,
                       "pc_url": "", "ios_url": "", "android_url": ""}],
    })

    return {
        "schema": "2.0",
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
        },
        "header": header,
        "body": {
            "direction": "vertical",
            "vertical_spacing": "10px",
            "padding": "12px 12px 12px 12px",
            "elements": elements,
        },
    }


def build_status_message(payload, stale=False, session="manual"):
    """(title, body, template) for a status push (manual / premarket / postmarket)."""
    ctx = _collect_status_context(payload, stale=stale)
    ind = ctx["ind"]
    hy = ctx["hy"]
    hy_pct = ctx["hy_pct"]
    st = ctx["st"]
    spx = ctx["spx"]
    spx_abs = ctx["spx_abs"]
    ts = ctx["ts"]
    attr = ctx["attr"]
    opt = ctx["opt"]
    comp = ctx["comp"]

    lines = ["综合判断：%s" % ctx["verdict"]]
    if attr and attr.get("regime"):
        lines.append("跨市场归因：%s（%s）" % (attr["regime"], attr["summary"].rstrip("。")))
    if opt and opt.get("label"):
        lines.append("期权卖方窗口：%s（%s）" % (opt["label"], opt["summary"]))
    if comp.get("score") is not None:
        comp_extra = []
        if comp.get("change") is not None:
            comp_extra.append("较前日 %s" % _signed(comp["change"], 0))
        if comp.get("chg_5d") is not None:
            comp_extra.append("5日 %s" % _signed(comp["chg_5d"], 0))
        suffix = ("，" + "，".join(comp_extra)) if comp_extra else ""
        lines.append("情绪压力分：%s / 100（近一年分位加权%s）" % (comp["score"], suffix))
    if ctx["has_stale"]:
        lines.append("注意：部分数据源本次拉取失败，相应项保留上次成功数据")
    for k in ("vix", "vvix", "skew", "move"):
        extra = ""
        if k == "vix":
            vst = ind["vix"].get("stats") or {}
            if vst.get("rv20") is not None and vst.get("vrp") is not None:
                extra = " · RV20 %.1f / VRP %+.1f" % (float(vst["rv20"]), float(vst["vrp"]))
        lines.append("%s %s（%s，%s%%）· %s%s" % (
            ALERT_THRESHOLDS[k]["label"],
            ind[k]["value"],
            _signed(ind[k]["value"] - ind[k]["prev_close"]),
            _signed(ind[k]["change_pct"]), st[k]["label"], extra))
    lines.append("%s %sbp（%sbp，%s%%）· %s" % (
        ALERT_THRESHOLDS["hy_oas"]["label"],
        hy["value_bp"], _signed(hy["change_bp"], 0),
        _signed(hy_pct) if hy_pct is not None else "—", st["hy_oas"]["label"]))
    spx_st = spx.get("stats") or {}
    spx_extra_parts = []
    if spx_st.get("rsi_14") is not None:
        spx_extra_parts.append("RSI %.1f" % float(spx_st["rsi_14"]))
    if spx_st.get("vs_ma200_pct") is not None:
        spx_extra_parts.append("距MA200 %+.1f%%" % float(spx_st["vs_ma200_pct"]))
    spx_extra = (" · " + " · ".join(spx_extra_parts)) if spx_extra_parts else ""
    lines.append("标普 500 %s（%s，%s%%）%s" % (
        format(spx["value"], ","),
        _signed(spx_abs) if spx_abs is not None else "—",
        _signed(spx["change_pct"]),
        spx_extra))
    ts_vals = [ts.get(k) for k in ("vix1d", "vix9d", "vix3m", "vix6m")]
    if all(v is not None for v in ts_vals):
        ts_line = "期限结构：1D %.2f / 9D %.2f / 3M %.2f / 6M %.2f" % tuple(ts_vals)
        if ts.get("vix") and ts.get("vix3m"):
            ratio = ts["vix"] / ts["vix3m"]
            ts_state = ("倒挂" if ratio > 1
                        else ("深度升水(自满)" if (ratio < 0.85 and float(ts["vix"]) < 20.0) else "升水"))
            ts_line += "（VIX/VIX3M %.2f，%s）" % (ratio, ts_state)
        if ts.get("date_mismatch"):
            ts_line += "（各期限日期不一致）"
        lines.append(ts_line)
    lines.append("数据：VIX %s，MOVE %s，HY OAS %s" % (
        ind["vix"]["date"], ind["move"]["date"], hy["date"]))
    if ctx["stale_notes"]:
        lines.append("（%s 为上次缓存值，本次未拉到）" % " / ".join(ctx["stale_notes"]))
    if ctx["lagging"]:
        lines.append("（%s 收盘日期落后于最近交易日 %s）"
                     % (" / ".join(ctx["lagging"]), payload.get("expected_close_date", "")))
    if payload.get("intraday"):
        lines.append("（当前为盘中读数，收盘前仍可能变化）")
    lines.append("查看仪表盘：%s" % DASHBOARD_URL)
    title = _STATUS_PUSH_TITLES.get(session, _STATUS_PUSH_TITLES["manual"])
    return title, "\n".join(lines), ctx["template"]


def daily_push_due(session, now_utc, state=None, channels=("feishu", "bark")):
    """Check whether a scheduled daily status digest (premarket/postmarket/auto) is due.

    Returns (due: bool, resolved_session: str | None, reason: str).
    DST-aware via US Eastern time and skips NYSE weekends/holidays. When `state` is
    supplied, deduplicates per ET trading day per channel so each trading day sends
    at most once pre-market and once post-market.
    """
    session = (session or "").strip().lower()
    if session not in ("premarket", "postmarket", "auto"):
        return False, None, "invalid session %r" % (session,)
    et_now = _us_eastern_now(now_utc)
    et_date = et_now.date()
    et_iso = et_date.isoformat()
    if not _is_trading_day(et_date):
        return False, None, "non-trading day %s (ET)" % et_iso

    et_mins = et_now.hour * 60 + et_now.minute
    pre_lo, pre_hi = DAILY_PUSH_PREMARKET_WINDOW_ET
    post_lo = _close_minutes(et_date) + DAILY_PUSH_POSTMARKET_OFFSET_MIN
    in_pre = pre_lo <= et_mins < pre_hi
    in_post = et_mins >= post_lo

    if session == "premarket":
        if not in_pre:
            return False, None, "ET %02d:%02d outside premarket window" % (et_now.hour, et_now.minute)
        target = "premarket"
    elif session == "postmarket":
        if not in_post:
            return False, None, "ET %02d:%02d outside postmarket window" % (et_now.hour, et_now.minute)
        target = "postmarket"
    else:
        if in_pre:
            target = "premarket"
        elif in_post:
            target = "postmarket"
        else:
            return False, None, "ET %02d:%02d outside daily push windows" % (et_now.hour, et_now.minute)

    if isinstance(state, dict):
        dp_entry = (state.get("daily_push") or {}).get(target) or {}
        ch_state = dp_entry.get("channels") or {}
        pending = [ch for ch in channels
                   if (ch_state.get(ch) or {}).get("last_sent_date") != et_iso]
        if not pending:
            return False, target, "already sent %s for %s" % (target, et_iso)
    return True, target, "ok"


def process_daily_push(payload, state_path, now_utc, session, stale=False,
                       channels=("feishu", "bark"), feishu_sender=None, bark_sender=None):
    """Send scheduled premarket / postmarket status digest once per trading day per channel."""
    state = load_alert_state(state_path)
    due, target, reason = daily_push_due(session, now_utc, state=state, channels=channels)
    if not due:
        print("  daily push (%s) skipped: %s" % (session, reason))
        return []

    et_iso = _us_eastern_now(now_utc).date().isoformat()
    now_s = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    configured = _channels_configured()
    dp_all = state.setdefault("daily_push", {})
    dp_entry = dict(dp_all.get(target) or {})
    ch_state = dict(dp_entry.get("channels") or {})

    title, body, template = build_status_message(payload, stale=stale, session=target)
    feishu_card = build_status_feishu_card(payload, stale=stale, session=target)

    sent = []
    for ch in channels:
        if (ch_state.get(ch) or {}).get("last_sent_date") == et_iso:
            continue
        if not configured.get(ch):
            print("  daily push %s (no %s configured, not sent)" % (target, ch))
            continue
        if ch == "feishu":
            ok = (feishu_sender or send_feishu_card)(title, body, template, feishu_card)
        else:
            ok = (bark_sender or send_bark)(title, body, "warning")
        if ok:
            ch_state[ch] = {"last_sent_date": et_iso, "last_sent_at_utc": now_s}
            sent.append(ch)

    if sent:
        dp_all[target] = {
            "date": et_iso,
            "last_sent_at_utc": now_s,
            "channels": ch_state,
        }
        state["updated_at_utc"] = now_s
        state["channels_configured"] = configured
        _write_state(state_path, state)
    print("  daily push %s (%s): sent=%s" % (target, et_iso, sent if sent else "none"))
    return sent


def send_manual_push(mode, payload=None, stale=False,
                     channels=("feishu", "bark"), feishu_sender=None, bark_sender=None):
    """Send a manual push on the given channels. No dedup, no state writes.

    Stdout format matches api/src/runner.rs's parse_push_results:
        manual push <mode> (<channels>): feishu=<bool> bark=<bool>
    """
    now_bj = dt.datetime.now(
        dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    feishu_card = None
    if mode == "test":
        title = "【测试】监控报警通道测试"
        body = ("这是一条测试消息，飞书和 Bark 通道已接通。\n"
                "时间：%s（北京时间）\n查看仪表盘：%s"
                % (now_bj, DASHBOARD_URL))
        template = "blue"
    elif mode in ("status", "premarket", "postmarket"):
        sess = "manual" if mode == "status" else mode
        title, body, template = build_status_message(payload, stale=stale, session=sess)
        feishu_card = build_status_feishu_card(payload, stale=stale, session=sess)
    else:
        return False
    results = {}
    if "feishu" in channels:
        sender = feishu_sender or send_feishu_card
        if feishu_card is not None:
            results["feishu"] = sender(title, body, template, feishu_card)
        else:
            results["feishu"] = sender(title, body, template)
    if "bark" in channels:
        results["bark"] = (bark_sender or send_bark)(title, body, "warning")
    print("  manual push %s (%s): %s"
          % (mode, ",".join(channels),
             " ".join("%s=%s" % (k, v) for k, v in results.items())))
    return bool(any(results.values()))


