# -*- coding: utf-8 -*-
"""R906: 情绪 forecast 准确率回测 harness（纯标准库，不 import 生产模块）。

背景：R905 修了动量衔接量纲分裂后，首点跳变一度 11.0→5.8；但 11-27 情绪跌到
24.1 冰点时跳变反弹到 12.6，突破软审计阈值 12。上轮决策「不拍脑袋改校准栈，
先建 harness 用数据决定」。本脚本即该 harness。

数据源（trust-but-verify，全部真实可溯源）：
  - 预测值：git 历史中 data/sentiment.json 的 75 个版本（按 asOf 去重 = 75 个
    独立 forecast 快照），每个快照的 forecast[] = 当时对未来的情绪分预测。
  - 真值  ：当前 data/sentiment.json 的 history[]（逐日回算的已实现情绪分）。
  - 对齐  ：forecast[].date 命中 history[].date 才算成熟点；未命中（未来）剔除。

注意口径边界（诚实标注）：
  1) history 是「当前算法逐日回算」的已实现分，而老快照 forecast 是「当时算法」
     生成的预测 —— 这是真实 out-of-sample：当时的预测 vs 统一口径的已实现分。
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
        }
    return snaps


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
        print("!! 口径版本提示：当前真值为 R913 符号广度口径，历史快照 forecast 仍为 [0,1] 旧口径；")
        print("   混合版 MAE 含口径差，不可与 R913 前报告直接比较；R913 后快照需单独积累分层评估。")
    hist = cur["history"]
    hmap = {x["date"]: x["score"] for x in hist}
    hidx = {x["date"]: i for i, x in enumerate(hist)}
    snaps = git_snapshots()

    # 成熟点池：每条 = (asof, horizon, pred, actual, today, base_mean, jump, pred0)
    points = []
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
            if d not in hmap:
                continue
            actual = hmap[d]
            h = hidx[d] - hidx[td]
            if h <= 0:
                continue
            local.append((td, h, pred, actual, today, base_mean, jump, fc[0][1]))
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
    print("\n── 4. 首点方向命中（T+1 预测方向 vs 实际方向）──")
    firsts = [p for p in points if p[1] == 1]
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
    lo, hi = wilson(hit, valid)
    print("  n=%d 命中 %d = %.1f%%（95%%CI %.1f–%.1f）%s"
          % (valid, hit, 100.0 * hit / valid if valid else 0, 100 * lo, 100 * hi,
             "✅优于随机" if valid and lo > 0.5 else "❌与随机不可区分"))
    # R911：随机不是唯一对照。单边行情里「永远看涨/永远看跌」或 Δ20 延续可能天然高分；
    # 不与这些同口径基线比较，就会把样本方向分布误当成预测能力。
    direction_baselines = {
        "alwaysUp": sum(s == 1 for s in actual_signs),
        "alwaysDown": sum(s == -1 for s in actual_signs),
        "d20Persistence": sum(a == b for a, b in d20_signs),
    }
    direction_baseline_ns = {"alwaysUp": valid, "alwaysDown": valid,
                             "d20Persistence": len(d20_signs)}
    for name, k0 in direction_baselines.items():
        n0 = direction_baseline_ns[name]
        r0 = k0 / n0 if n0 else None
        print("  基线 %-16s %d/%d = %s" % (
            name, k0, n0, ("%.1f%%" % (100 * r0)) if r0 is not None else "N/A"))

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
        "firstDirHit": {"n": valid, "hit": hit, "ci95": [round(lo, 4), round(hi, 4)]},
        "firstDirBaselines": {
            name: {"n": direction_baseline_ns[name], "hit": direction_baselines[name],
                   "rate": round(direction_baselines[name] / direction_baseline_ns[name], 4)
                           if direction_baseline_ns[name] else None}
            for name in direction_baselines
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
