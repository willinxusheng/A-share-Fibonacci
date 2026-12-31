# -*- coding: utf-8 -*-
"""R906: 情绪 forecast 准确率回测 harness（纯标准库，不 import 生产模块）。

背景：R905 修了动量衔接量纲分裂后，首点跳变一度 11.0→5.8；但 11-27 情绪跌到
24.1 冰点时跳变反弹到 12.6，突破软审计阈值 12。上轮决策「不拍脑袋改校准栈，
先建 harness 用数据决定」。本脚本即该 harness。

数据源（trust-but-verify，全部真实可溯源）：
  - 预测值：git 历史中 data/sentiment.json 的 75 个版本（按 asOf 去重 = 75 个
    独立 forecast 快照），每个快照的 forecast[] = 当时对未来的情绪分预测。
  - 真值  ：R914 起主口径为「point-in-time 真值」——该快照之后第一个已发布快照的
     history[] 中对应日 score（当时算法、当时口径、当时已实现），而非最终版 history。
  - 对齐  ：forecast[].date 命中 point-in-time history[].date 才算成熟点；未命中剔除。
  - 对照  ：最终版 history（R913 符号广度口径）单列为「口径混池对照」，仅监控不决策。

注意口径边界（诚实标注）：
  1) R914 实证：用最终版 history 做真值会被后续代码版本改写污染——R911 的 as-of
     修复、R913 的符号广度口径变更都改写了历史分。配对 86 个 T+1 样本中
     final-truth 命中 74.4%，point-in-time 真值仅 53.5%（20 例翻转，且 PIT 实际
     方向 43 涨/43 跌，alwaysUp 基线 50%）；MAE 17.49(final) vs 19.98(PIT)，
     即新口径抬高历史真值令旧口径 forecast 显得「更准」，属假改善。故主结论必须
     使用与 forecast 同代码版本/同口径的 point-in-time 真值。
  2) 快照非每个交易日都有（CI 每日多次重建，按 asOf 去重后约每 1-3 日一个），
     成熟点在同一快照内高度相关，故同时报「按点」与「按快照」两种聚合。
  3) 基线 A=今日分恒定延续；基线 B=快照当时 history 近 20 日均值；
     基线 C=首点跳变归零（pred0 := today.score，检验 R905 后剩余校准栈跳变
     是否有预测价值 —— 这是本 harness 的核心决策实验）。

输出：控制台结构化摘要 + /tmp/r906_forecast_harness.json（仓库外，不写生产数据契约文件）。
"""
import collections
import json
import math
import os
import statistics
import subprocess

REPO = os.path.dirname(os.path.abspath(__file__))

# R909：R905（2026-11-20）修复了预测动量衔接量纲分裂。此前快照含已知 bug，
# 不能与当前代码快照混池做参数决策；所有 A/B 必须同时给出当前代码子集。
CURRENT_CODE_CUTOFF = "2026-11-20"
# R910：生产惯性层改为非对称（升温日关闭、降温日保留）。R905~R909 快照是对称惯性版，
# 用作“非对称改造”的验证样本；R910+ 快照是实盘版，单独监控，禁止混池。
INERTIA_ASYM_CUTOFF = "2026-12-19"


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def git_snapshots():
    """从 git 历史提取 forecast 快照，按 asOf 去重（首遇=最新提交）。"""
    out = subprocess.check_output(
        ["git", "-C", REPO, "log", "--format=%H %ad", "--date=short", "--", "data/sentiment.json"],
        text=True,
    )
    snaps = {}
    for line in out.strip().splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        h, ad = parts[0], parts[1]
        try:
            raw = subprocess.check_output(
                ["git", "-C", REPO, "show", "%s:data/sentiment.json" % h],
                text=True, stderr=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError:
            continue
        try:
            d = json.loads(raw)
        except Exception:
            continue
        asof = d.get("asOf") or (d.get("today") or {}).get("date")
        fc = d.get("forecast") or []
        hist = d.get("history") or []
        if not asof or not fc or not hist:
            continue
        td = asof[:10]
        if td in snaps:
            continue
        fb = d.get("forecastBand") or {}
        snaps[td] = {
            "asof": td,
            "commit": h[:8],
            "today": (d.get("today") or {}).get("score"),
            "d20": ((d.get("today") or {}).get("sentimentChange") or {}).get("d20"),
            "inertiaMaxPts": fb.get("inertiaMaxPts"),
            "confMult": fb.get("confMult"),
            "inertiaTau": fb.get("inertiaTau"),
            "forecast": [(f.get("date"), f.get("score")) for f in fc if f.get("date") and f.get("score") is not None],
            "hist_tail20": [h0.get("score") for h0 in hist[-20:] if h0.get("score") is not None],
            # R914：该快照自身 history，作为「之后快照」的 point-in-time 真值来源。
            "hist": {str(h0.get("date")): h0.get("score") for h0 in hist
                     if h0.get("date") and h0.get("score") is not None},
        }
    return snaps


def build_pit_getter(snaps):
    """返回 point-in-time 真值查询器：只取 asof 之后第一个已发布快照的 history。

    这是真实 OOS：预测在 td 发出，真值在其后某次 CI 发布时才首次成为 history。
    禁止用当前（可能被后续代码版本改写口径的）最终版 history 反填。
    """
    days = sorted(snaps)
    cache = {}

    def getter(asof, date):
        key = (asof, date)
        if key in cache:
            return cache[key]
        val = None
        started = False
        for d in days:
            if not started:
                if d == asof:
                    started = True
                continue
            v = snaps[d]["hist"].get(date)
            if v is not None:
                val = v
                break
        cache[key] = val
        return val

    return getter


def wilson(k, n, z=1.96):
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    den = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - m) / den, (c + m) / den)


def mae(xs):
    return sum(abs(x) for x in xs) / len(xs) if xs else None


def binom_two_sided(b, c):
    """McNemar 型配对检验：b=预测对/基线错，c=预测错/基线对，H0: b~Binom(b+c,0.5)。"""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    return min(1.0, 2.0 * tail)


def direction_stats(firsts, snaps):
    """方向命中 + 同口径基线配对检验。返回可直接写证据 JSON 的字典。"""
    hit = 0
    valid = 0
    actual_signs = []
    forecast_signs = []
    d20_signs = []
    for p in firsts:
        _, _, pred, actual, today, *_ = p
        pd_sign = 1 if pred > today else (-1 if pred < today else 0)
        ad_sign = 1 if actual > today else (-1 if actual < today else 0)
        if pd_sign == 0 or ad_sign == 0:
            continue
        valid += 1
        actual_signs.append(ad_sign)
        forecast_signs.append(pd_sign)
        d20 = snaps[p[0]].get("d20")
        if d20 not in (None, 0):
            d20_signs.append((1 if d20 > 0 else -1, ad_sign))
        if pd_sign == ad_sign:
            hit += 1
    up = sum(s == 1 for s in actual_signs)
    down = sum(s == -1 for s in actual_signs)
    d20hit = sum(a == b for a, b in d20_signs)
    baselines = {
        "alwaysUp": {"n": valid, "hit": up, "sign": 1},
        "alwaysDown": {"n": valid, "hit": down, "sign": -1},
        "d20Persistence": {"n": len(d20_signs), "hit": d20hit, "sign": None},
    }
    # 配对检验只在同分母常量基线上做（d20Persistence n 可能少 1，单列不参与）
    same_n = ["alwaysUp", "alwaysDown"]
    best_name = max(same_n, key=lambda nm: baselines[nm]["hit"])
    bs = baselines[best_name]
    b = sum(1 for fs, as_ in zip(forecast_signs, actual_signs)
            if fs == as_ and bs["sign"] != as_)
    c = sum(1 for fs, as_ in zip(forecast_signs, actual_signs)
            if fs != as_ and bs["sign"] == as_)
    p_val = binom_two_sided(b, c)
    edge = hit - bs["hit"]
    lo, hi = wilson(hit, valid)
    if edge > 0 and p_val < 0.05:
        verdict = "显著优于最强同口径基线"
    elif edge > 0:
        verdict = "略优于基线但不显著（无预测增量）"
    elif edge == 0:
        verdict = "与最强同口径基线持平（无预测增量）"
    else:
        verdict = "劣于最强同口径基线"
    return {
        "hit": hit, "valid": valid, "ci95": [round(lo, 4), round(hi, 4)],
        "actualSigns": {"up": up, "down": down},
        "baselines": baselines, "bestBaseline": best_name,
        "edgeVsBest": edge, "pairedB": b, "pairedC": c,
        "pairedP": round(p_val, 4), "verdict": verdict,
        "vs50Random": "显著优于50%随机" if valid and lo > 0.5 else "与50%随机不可区分",
    }


def bucket_jump(j):
    if j <= 3:
        return "跳变<=3"
    if j <= 6:
        return "跳变3-6"
    if j <= 10:
        return "跳变6-10"
    return "跳变>10"


def bucket_h(h):
    if h <= 1:
        return "T+1"
    if h <= 5:
        return "T+2~5"
    if h <= 10:
        return "T+6~10"
    if h <= 20:
        return "T+11~20"
    return "T+21+"


def main():
    cur = load_json(os.path.join(REPO, "data", "sentiment.json"))
    truth_asof_stable = "as-of" in str((cur.get("forecastBand") or {}).get("breadthHistoryMode") or "")
    if not truth_asof_stable:
        print("!! 严重口径警告：当前 history 尚无 R911 as-of 广度字段，真值可能被今日广度改写；")
        print("   本轮回测只能作旧口径监控，不能用于结论或参数决策。请先由 CI 重建 sentiment。")
    # R913：真值口径版本分层。历史快照的 forecast 由旧 [0,1] 广度口径生成，
    # 当前 history 若为修复后的符号广度口径，两者混池（R909 教训）不可直接比较结论。
    truth_scale_signed = "符号广度" in str((cur.get("forecastBand") or {}).get("breadthHistoryMode") or "")
    if truth_scale_signed:
        print("!! 口径版本提示：最终版 history 为 R913 符号广度口径，历史快照 forecast 仍为 [0,1] 旧口径；")
        print("   主结论已改用 point-in-time 同口径真值；final-truth 仅作混池对照，不与历史报告直接比较。")
    hist = cur["history"]
    hmap = {x["date"]: x["score"] for x in hist}
    hidx = {x["date"]: i for i, x in enumerate(hist)}
    snaps = git_snapshots()
    pit_truth = build_pit_getter(snaps)

    # 成熟点池：每条 = (asof, horizon, pred, actual_pit, today, base_mean, jump, pred0)
    # R914：p[3] 恒为 point-in-time 同口径真值；final-truth 另存对照池。
    points = []
    final_points = []
    inertia_points = []      # R908 全历史混合代码版：(pred, actual, bump, horizon)
    inertia_validation = []  # R905~R909 对称惯性版，用于验证 R910 非对称改造
    inertia_live = []        # R910+ 非对称惯性实盘版，单独监控
    snap_stats = []
    for td, s in sorted(snaps.items()):
        today = s["today"]
        if today is None or td not in hidx:
            continue
        base_mean = statistics.mean(s["hist_tail20"]) if s["hist_tail20"] else today
        fc = s["forecast"]
        if not fc:
            continue
        jump = abs(fc[0][1] - today)
        d20 = s.get("d20")
        imp = s.get("inertiaMaxPts") or 8.0
        cm = s.get("confMult") or 1.0
        tau = s.get("inertiaTau") or 15.0
        edge = max(-1.0, min(1.0, d20 / 10.0)) if d20 is not None else 0.0
        local = []
        for k, (d, pred) in enumerate(fc):
            actual = pit_truth(td, d)
            if actual is None:
                continue
            h = hidx[d] - hidx[td] if d in hidx else k + 1
            if h <= 0:
                continue
            local.append((td, h, pred, actual, today, base_mean, jump, fc[0][1]))
            # R914 对照：同一预测点改用最终版 history 真值（可能已被后续代码版本改写口径）
            if d in hmap:
                final_points.append((td, h, pred, hmap[d], today, base_mean, jump, fc[0][1]))
            # R908：惯性层在代码中是线性叠加且参数透明，可精确反事实
            bump = edge * imp * cm * math.exp(-(k + 1) / tau)
            inertia_points.append((pred, actual, bump, h))
            if CURRENT_CODE_CUTOFF <= td < INERTIA_ASYM_CUTOFF:
                inertia_validation.append((pred, actual, bump, h, d20))
            elif td >= INERTIA_ASYM_CUTOFF:
                # R910 实盘：升温日增益 0，降温日保留原 bump
                live_bump = 0.0 if (d20 or 0.0) > 0 else bump
                inertia_live.append((pred, actual, live_bump, h, d20))
        if not local:
            continue
        snap_stats.append({"asof": td, "jump": jump, "n": len(local),
                           "mae": mae([abs(p[2] - p[3]) for p in local])})
        points.extend(local)

    print("=" * 74)
    print("R906 情绪 forecast 准确率回测 harness")
    print("=" * 74)
    print("快照 %d 个（有成熟点 %d）｜成熟预测点 %d 个｜真值 history %d 天"
          % (len(snaps), len(snap_stats), len(points), len(hist)))
    if not points:
        print("无成熟点，终止。")
        return

    # 1) 整体：三种预测口径的 MAE
    e_pred = [p[2] - p[3] for p in points]
    e_today = [p[4] - p[3] for p in points]
    e_mean = [p[5] - p[3] for p in points]
    # 反事实：仅首点跳变归零（forecast0 := today），其余不动 —— 检验剩余校准栈跳变是否有预测价值
    e_nosmooth = []
    for p in points:
        _, h, pred, actual, today, base_mean, jump, pred0 = p
        delta = today - pred0  # 需要平移到 today 的量
        # 保守反事实：仅对首点平移（h==1），其余不动 —— 检验「首点跳变是否有预测价值」
        adj = pred + (delta if h == 1 else 0.0)
        e_nosmooth.append(adj - actual)

    def report(label, errs):
        m = mae(errs)
        bias = sum(errs) / len(errs)
        print("  %-22s MAE=%5.2f  偏差=%+5.2f  n=%d" % (label, m, bias, len(errs)))
        return m

    print("\n── 1. 整体误差（越低越好；偏差=预测-实际，正=高估）──")
    m_pred = report("forecast 实际预测", e_pred)
    m_today = report("基线A 今日分延续", e_today)
    m_mean = report("基线B 近20日均值", e_mean)
    m_nosm = report("反事实 首点跳变归零", e_nosmooth)
    print("  → forecast vs 基线A: %+.2f 分（%s）"
          % (m_pred - m_today, "forecast 更准 ✅" if m_pred < m_today else "不如今日延续 ❌"))
    print("  → forecast vs 基线B: %+.2f 分（%s）"
          % (m_pred - m_mean, "forecast 更准 ✅" if m_pred < m_mean else "不如均值 ❌"))
    print("  → 首点归零反事实: %+.2f 分（%s）"
          % (m_nosm - m_pred, "平滑更准 → 支持削跳变 ✅" if m_nosm < m_pred else "平滑更差 → 保留跳变 ❌"))

    # 2) 按 horizon 分层
    print("\n── 2. 按预测距离分层 ──")
    byh = collections.defaultdict(list)
    for p in points:
        byh[bucket_h(p[1])].append(p)
    for k in ["T+1", "T+2~5", "T+6~10", "T+11~20", "T+21+"]:
        ps = byh.get(k, [])
        if not ps:
            continue
        print("  %-8s n=%4d  forecast MAE=%5.2f  今日延续 MAE=%5.2f  %s"
              % (k, len(ps), mae([p[2] - p[3] for p in ps]), mae([p[4] - p[3] for p in ps]),
                 "✅" if mae([p[2] - p[3] for p in ps]) < mae([p[4] - p[3] for p in ps]) else "❌"))

    # 3) 按跳变分层（核心决策实验）
    print("\n── 3. 按首点跳变分层（核心：跳变大是否=预测更差？）──")
    byj = collections.defaultdict(list)
    for p in points:
        byj[bucket_jump(p[6])].append(p)
    for k in ["跳变<=3", "跳变3-6", "跳变6-10", "跳变>10"]:
        ps = byj.get(k, [])
        if not ps:
            continue
        e = [p[2] - p[3] for p in ps]
        e0 = [p[4] - p[3] for p in ps]
        print("  %-10s n=%4d  forecast MAE=%5.2f  今日延续 MAE=%5.2f  forecast优势=%+.2f"
              % (k, len(ps), mae(e), mae(e0), mae(e) - mae(e0)))

    # 4) 首点方向命中（预测相对今日的涨跌方向 vs 实际相对今日的涨跌方向）
    # R914 修判定 bug：旧版只跟 50% 随机比，单边行情下「永远看涨」天然高分会被
    # 误读成预测能力；现改为同口径基线 + McNemar 型配对检验，以基线判定为准。
    print("\n── 4. 首点方向命中（T+1 预测方向 vs 实际方向）──")
    ds = direction_stats([p for p in points if p[1] == 1], snaps)
    hit, valid = ds["hit"], ds["valid"]
    lo, hi = ds["ci95"]
    print("  n=%d 命中 %d = %.1f%%（95%%CI %.1f–%.1f）相对50%%随机：%s"
          % (valid, hit, 100.0 * hit / valid if valid else 0, 100 * lo, 100 * hi, ds["vs50Random"]))
    print("  实际方向分布：涨 %d / 跌 %d" % (ds["actualSigns"]["up"], ds["actualSigns"]["down"]))
    for name, b0 in ds["baselines"].items():
        r0 = b0["hit"] / b0["n"] if b0["n"] else None
        print("  基线 %-16s %d/%d = %s" % (
            name, b0["hit"], b0["n"], ("%.1f%%" % (100 * r0)) if r0 is not None else "N/A"))
    print("  相对最强同口径基线 %s：%+d 个点（配对 b=%d / c=%d，双侧 p=%.4f）→ %s"
          % (ds["bestBaseline"], ds["edgeVsBest"], ds["pairedB"], ds["pairedC"],
             ds["pairedP"], ds["verdict"]))

    # 5) 按快照聚合（消除同快照内相关性的虚增）
    print("\n── 5. 按快照聚合（每快照一个 MAE，n=%d）──" % len(snap_stats))
    sms = [s["mae"] for s in snap_stats if s["mae"] is not None]
    print("  快照 MAE 中位数=%.2f  均值=%.2f  最差=%.2f"
          % (statistics.median(sms), statistics.mean(sms), max(sms)))

    # 6) R908/R909/R910 惯性层 A/B：线性叠加且参数透明，可精确反事实 forecast'=pred−λ*bump。
    # 版本隔离：R905 前旧代码不用于决策；R905~R909 对称惯性版验证 R910 非对称改造；
    # R910+ 实盘版单独监控，绝不混池。
    print("\n── 6. 惯性阻尼 A/B（λ=0 保留当前层；λ>0 逐步削弱惯性层）──")
    lambdas = [0.0, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5]

    def scan_inertia(rows):
        base = mae([abs(p - a) for p, a, b, h in rows])
        scan = [(lam, mae([abs(p - lam * b - a) for p, a, b, h in rows])) for lam in lambdas]
        best_lam, best = min(scan, key=lambda x: x[1])
        return base, best_lam, best, scan

    base_mae, best_lam, best_mae, inertia_scan = scan_inertia(inertia_points)
    print("  全历史混合代码版 n=%d：λ=0 MAE=%.3f，最优 λ=%.2f MAE=%.3f"
          % (len(inertia_points), base_mae, best_lam, best_mae))
    for lam, mm in inertia_scan:
        print("    λ=%4.2f  MAE=%6.3f  相对λ=0 %+6.3f" % (lam, mm, mm - base_mae))

    val_base, val_best_lam, val_best, val_scan = scan_inertia(
        [(p, a, b, h) for p, a, b, h, d in inertia_validation])
    print("  R905~R909 对称惯性验证版 n=%d：λ=0 MAE=%.3f，最优 λ=%.2f MAE=%.3f"
          % (len(inertia_validation), val_base, val_best_lam, val_best))

    # R910 非对称候选：升温日关闭惯性、降温日保留（对称版验证样本上的精确反事实）
    def mae_asym(rows):
        if not rows:
            return None
        err = 0.0
        for p, a, b, h, d in rows:
            adj = p - b if (d or 0.0) > 0 else p
            err += abs(adj - a)
        return err / len(rows)

    asym_mae = mae_asym(inertia_validation)
    if asym_mae is not None:
        print("  R910 非对称候选（升温关/降温留）MAE=%.3f，相对对称版 %+6.3f"
              % (asym_mae, asym_mae - val_base))
        if len(inertia_validation) >= 200 and asym_mae < val_base:
            print("  → 验证样本足够且支持 R910 非对称改造 ✅")
        else:
            print("  ⚠️ 验证样本不足或方向未确认，非对称改造不可作为定论")

    print("  R910+ 实盘非对称版 n=%d：MAE=%s（单独监控，不与历史版混池）"
          % (len(inertia_live), ("%.3f" % mae([abs(p - a) for p, a, b, h, d in inertia_live]))
             if inertia_live else "N/A"))

    # 7) R914 真值口径对照：最终版 history 混池版仅作监控，绝不用于结论/参数决策
    print("\n── 7. 真值口径对照（final-truth 混池版，仅监控）──")
    f_pred = mae([p[2] - p[3] for p in final_points]) or 0.0
    f_today = mae([p[4] - p[3] for p in final_points]) or 0.0
    fds = direction_stats([p for p in final_points if p[1] == 1], snaps)
    print("  point-in-time 同口径：forecast MAE=%.2f，今日延续 MAE=%.2f，T+1方向 %d/%d=%.1f%%"
          % (m_pred, m_today, hit, valid, 100.0 * hit / valid if valid else 0.0))
    print("  final-truth 混池版：  forecast MAE=%.2f，今日延续 MAE=%.2f，T+1方向 %d/%d=%.1f%%（基线 alwaysUp %.1f%%）"
          % (f_pred, f_today, fds["hit"], fds["valid"],
             100.0 * fds["hit"] / fds["valid"] if fds["valid"] else 0.0,
             100.0 * fds["baselines"]["alwaysUp"]["hit"] / fds["baselines"]["alwaysUp"]["n"]
             if fds["baselines"]["alwaysUp"]["n"] else 0.0))
    print("  差值 forecast MAE %+.2f（final 更%s）；口径差令旧口径 forecast 看似更准，属假改善"
          % (f_pred - m_pred, "低" if f_pred < m_pred else "高"))
    print("  → 本 harness 主结论以 point-in-time 同口径真值为准。")

    # 保存证据文件
    out = {
        "asOf": cur.get("asOf"),
        "snapshots": len(snaps),
        "maturedSnapshots": len(snap_stats),
        "maturedPoints": len(points),
        "mae": {
            "forecast": round(m_pred, 3),
            "baseToday": round(m_today, 3),
            "baseMean20": round(m_mean, 3),
            "counterfactualNoJump": round(m_nosm, 3),
        },
        "truthAsOfStable": truth_asof_stable,
        "truthScaleSigned": truth_scale_signed,
        "truthMode": (cur.get("forecastBand") or {}).get("breadthHistoryMode"),
        # R914：主真值口径 = point-in-time（之后第一个已发布快照的 history，同代码版本/同口径）
        "truthBasis": "point-in-time",
        "firstDirHit": {"n": valid, "hit": hit, "ci95": [round(lo, 4), round(hi, 4)],
                        "vs50Random": ds["vs50Random"], "verdict": ds["verdict"],
                        "bestBaseline": ds["bestBaseline"], "edgeVsBest": ds["edgeVsBest"],
                        "pairedB": ds["pairedB"], "pairedC": ds["pairedC"], "pairedP": ds["pairedP"]},
        "firstDirBaselines": {
            name: {"n": b0["n"], "hit": b0["hit"],
                   "rate": round(b0["hit"] / b0["n"], 4) if b0["n"] else None}
            for name, b0 in ds["baselines"].items()
        },
        "finalTruthComparison": {
            "note": "仅监控：最终版 history 口径已被后续代码版本改写，不可用于结论或参数决策",
            "n": len(final_points),
            "forecastMAE": round(f_pred, 3), "baseTodayMAE": round(f_today, 3),
            "firstDirHit": fds["hit"], "firstDirValid": fds["valid"],
            "firstDirBaselines": {name: {"n": b0["n"], "hit": b0["hit"]}
                                  for name, b0 in fds["baselines"].items()},
        },
        "byJump": {k: {"n": len(byj.get(k, [])), "mae": round(mae([p[2] - p[3] for p in byj.get(k, [])]), 3) if byj.get(k) else None} for k in ["跳变<=3", "跳变3-6", "跳变6-10", "跳变>10"]},
        "inertiaDampingAB": {
            "mixedCodeVersions": {
                "n": len(inertia_points), "baseMAE": round(base_mae, 3),
                "bestLambda": best_lam, "bestMAE": round(best_mae, 3),
                "scan": [{"lambda": l, "mae": round(m, 3)} for l, m in inertia_scan],
            },
            "validationSymmetricInertia": {
                "since": CURRENT_CODE_CUTOFF, "untilExclusive": INERTIA_ASYM_CUTOFF,
                "n": len(inertia_validation), "baseMAE": round(val_base, 3),
                "bestLambda": val_best_lam, "bestMAE": round(val_best, 3),
                "scan": [{"lambda": l, "mae": round(m, 3)} for l, m in val_scan],
            },
            "asymmetricProposal": {
                "n": len(inertia_validation), "mae": round(asym_mae, 3) if asym_mae is not None else None,
                "deltaVsSymmetric": round(asym_mae - val_base, 3) if asym_mae is not None else None,
                "sufficientForDecision": len(inertia_validation) >= 200,
            },
            "liveAsymmetricInertia": {
                "since": INERTIA_ASYM_CUTOFF, "n": len(inertia_live),
                "mae": round(mae([abs(p - a) for p, a, b, h, d in inertia_live]), 3)
                       if inertia_live else None,
            },
        },
    }
    # 铁律：data/ 由 CI 独家写盘，本地只读。证据文件写到 /tmp，不进仓库、不碰 data/。
    op = "/tmp/r906_forecast_harness.json"
    with open(op, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("\n证据文件: %s（仓库外，不碰 data/）" % op)


if __name__ == "__main__":
    main()
