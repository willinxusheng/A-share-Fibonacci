# -*- coding: utf-8 -*-
"""情绪数据 v 3 契约实证审计（R110 后深度挖掘）。仅标准库。"""
import json
import os
import sys
import datetime
import re

REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)
from gen_sentiment import _load_data, _label, _is_a_share_trading_day

SENT = os.path.join(REPO, "data", "sentiment.json")

problems = []

def chk(cond, msg):
    if not cond:
        problems.append(msg)

with open(SENT, encoding="utf-8") as f:
    S = json.load(f)

# 动态分位标尺（R122a）：today/history/forecast 的 label 必须按 scale.bounds 一致分档
_scale = S.get("scale") or {}
_bounds = _scale.get("bounds") or [20.0, 40.0, 60.0, 80.0]
chk(isinstance(_bounds, list) and len(_bounds) == 4, "scale.bounds 缺失或格式异常: %r" % _scale.get("bounds"))

# 1. schema
chk(S.get("schema") == "a-share-fib-sentiment/v3", "schema 不是 v3: %s" % S.get("schema"))

# 2. today
today = S.get("today") or {}
ts = today.get("score")
chk(ts is not None and 0 <= ts <= 100, "today.score 越界或缺失: %r" % ts)
if ts is not None:
    chk(today.get("label") == _label(ts, _bounds), "today.label 与 score 分档不一致(动态标尺): %s vs %s" % (today.get("label"), _label(ts, _bounds)))
    chk(isinstance(today.get("dims"), list) and len(today["dims"]) == 5, "today.dims 维度数异常: %r" % today.get("dims"))
    sc = today.get("sentimentChange") or {}
    chk("d5" in sc and "d20" in sc, "today.sentimentChange 缺 d5/d20(R123)")
    chk("zscore" in today, "today 缺 zscore 字段(R123)")

# 3. history
hist = S.get("history") or []
chk(len(hist) > 0, "history 为空")
# R143 契约硬守门：history 为累积序列（当前≈962 点，随时间增长），须防截断/空跑——
# 低于 900 视为异常（远小于常态即数据损坏或生成器未产出），非精确==962（会随年份自然增长而误报）。
chk(len(hist) >= 900, "history 点数异常偏低(截断/空跑?): %d（契约下限 900）" % len(hist))
dates_h = [h["date"] for h in hist]
for h in hist:
    for k in ("date", "score", "label"):
        chk(h.get(k) is not None, "history 缺字段 %s: %r" % (k, h))
    for kk in ("d5", "d20", "z"):
        chk(kk in h, "history 缺派生字段 %s(R123): %r" % (kk, h))
    if h.get("score") is not None:
        chk(0 <= h["score"] <= 100, "history score 越界: %r" % h)
        chk(h.get("label") == _label(h["score"], _bounds), "history label 与 score 不一致(动态标尺): %r" % h)
chk(all(re.match(r"^\d{4}-\d{2}-\d{2}$", d) for d in dates_h), "history 日期格式异常")
gaps = []
for i in range(1, len(dates_h)):
    a = datetime.datetime.strptime(dates_h[i-1], "%Y-%m-%d")
    b = datetime.datetime.strptime(dates_h[i], "%Y-%m-%d")
    delta = (b - a).days
    if delta < 1:
        gaps.append((dates_h[i-1], dates_h[i], "倒序/重复"))
    elif delta > 7:
        gaps.append((dates_h[i-1], dates_h[i], "缺口%d天(疑似异常)" % delta))
if any(g[2].startswith("倒序") for g in gaps):
    problems.append("history 连续性异常(倒序/重复): %r" % [g for g in gaps if g[2].startswith("倒序")])

# 4. forecast（核心：是否含周末/非交易日；补班日虽在周末仍交易，须与生成器同源口径）
fcst = S.get("forecast") or []
chk(len(fcst) > 0, "forecast 为空")
# R143 契约硬守门 → R905 结构化改造（2026-11-20）：
#   forecast 点数由「今日→子浪ⅴ锚点日」的交易日数派生，随浪型目标日漂移
#   （实测序列 53→87→79→72→95），固定容差窗 [40,65] 的前提（"常态≈53"）早已失效，
#   连续误报属告警疲劳。改为【结构性自洽校验】——严格性强于魔法窗：
#   ① len == [首点,末点] 闭区间内交易日数（无缺口、无多余、无周末/假期混入）；
#   ② 保留粗界 [40,150] 只拦灾难性漂移（0/空/截断/误生成数百点）。
if fcst:
    _d0 = datetime.datetime.strptime(fcst[0]["date"], "%Y-%m-%d")
    _d1 = datetime.datetime.strptime(fcst[-1]["date"], "%Y-%m-%d")
    _n_expect = 0
    _cur = _d0
    while _cur <= _d1:
        if _is_a_share_trading_day(_cur.strftime("%Y-%m-%d")):
            _n_expect += 1
        _cur += datetime.timedelta(days=1)
    chk(len(fcst) == _n_expect,
        "forecast 点数 %d != 首末日间交易日数 %d（缺口/截断/混入非交易日）" % (len(fcst), _n_expect))
chk(40 <= len(fcst) <= 150, "forecast 点数灾难性漂移: %d（合理粗界[40,150]）" % len(fcst))
dates_f = [c["date"] for c in fcst]
bad_fcst_day = [d for d in dates_f if not _is_a_share_trading_day(d)]
chk(len(bad_fcst_day) == 0, "forecast 含 %d 个非交易日(周末/长假,补班日除外): %r" % (len(bad_fcst_day), bad_fcst_day[:10]))
for c in fcst:
    for k in ("date", "score", "label"):
        chk(c.get(k) is not None, "forecast 缺字段 %s: %r" % (k, c))
    if c.get("score") is not None:
        chk(0 <= c["score"] <= 100, "forecast score 越界: %r" % c)
        chk(c.get("label") == _label(c["score"], _bounds), "forecast label 与 score 不一致(动态标尺): %r" % c)

# 4b. #666 预测置信带：forecast 点须含 lo/hi 且 lo<=score<=hi；顶层须有 forecastBand 元信息
chk("forecastBand" in S, "#666 forecastBand 元信息缺失")
_fb = S.get("forecastBand") or {}
if _fb:
    for _kk in ("method", "level", "baseStd", "baseStdGlobal", "baseStdRecent60", "regime", "regimeMult", "horizonScale", "revertCenter", "revertTau", "revertCap", "regimeBiasCenter", "regimeBiasW", "extremeBiasW", "extremeBiasMethod", "revertTauEff", "driftMult", "stateBiasW", "stateBiasMethod", "momWinEff", "maRevertTau", "pathVolMultMax", "pathVolMethod", "consensusConf", "confMult", "inertiaTau", "inertiaMaxPts", "inertiaMethod", "inertiaPosGain", "inertiaNegGain", "verdict", "verdictMult", "regimeWinN", "posPctUsed", "breadthHistoryMode", "breadthObsCount", "breadthCoverageStart", "breadthAsOf"):
        chk(_kk in _fb, "#666 forecastBand 缺字段 %s" % _kk)
    chk(_fb.get("regime") in ("bear", "bull"), "#666 forecastBand.regime 异常: %r" % _fb.get("regime"))
    # R129 方向修正守门：权重须∈[0,1]、分regime中枢(若有)须∈[0,100]，防过拟合/过度修正
    if _fb.get("regimeBiasW") is not None:
        chk(0.0 <= _fb["regimeBiasW"] <= 1.0, "R129 regimeBiasW 越界[0,1]: %r" % _fb.get("regimeBiasW"))
    if _fb.get("extremeBiasW") is not None:
        chk(0.0 <= _fb["extremeBiasW"] <= 1.0, "R129 extremeBiasW 越界[0,1]: %r" % _fb.get("extremeBiasW"))
    if _fb.get("regimeBiasCenter") is not None:
        chk(0.0 <= _fb["regimeBiasCenter"] <= 100.0, "R129 regimeBiasCenter 越界[0,100]: %r" % _fb.get("regimeBiasCenter"))
    # R130 预测自适应增强守门：数据驱动时标∈[10,80]、漂移带宽倍率∈[1,1.5]、漂移期回归上限∈[0.3,0.5]、
    # 状态偏置权重∈[0,1]、方法说明非空——防超参越界/过度修正
    if _fb.get("revertTauEff") is not None:
        chk(10.0 <= _fb["revertTauEff"] <= 80.0, "R130 revertTauEff 越界[10,80]: %r" % _fb.get("revertTauEff"))
    if _fb.get("driftMult") is not None:
        chk(1.0 <= _fb["driftMult"] <= 1.5, "R130 driftMult 越界[1,1.5]: %r" % _fb.get("driftMult"))
    if _fb.get("revertCap") is not None:
        chk(0.3 <= _fb["revertCap"] <= 0.5, "R130 revertCap(漂移自适应) 越界[0.3,0.5]: %r" % _fb.get("revertCap"))
    if _fb.get("stateBiasW") is not None:
        chk(0.0 <= _fb["stateBiasW"] <= 1.0, "R130 stateBiasW 越界[0,1]: %r" % _fb.get("stateBiasW"))
    chk(isinstance(_fb.get("stateBiasMethod"), str) and len(_fb.get("stateBiasMethod") or "") > 0,
        "R130 stateBiasMethod 缺失或非字符串")
    # R131 路径派生诚实化守门：动量窗口∈[5,60]、均线回归时标∈[30,120]、路径波动上限∈[1,2]、方法说明非空
    if _fb.get("momWinEff") is not None:
        chk(5 <= _fb["momWinEff"] <= 60, "R131 momWinEff 越界[5,60]: %r" % _fb.get("momWinEff"))
    if _fb.get("maRevertTau") is not None:
        chk(30.0 <= _fb["maRevertTau"] <= 120.0, "R131 maRevertTau 越界[30,120]: %r" % _fb.get("maRevertTau"))
    if _fb.get("pathVolMultMax") is not None:
        chk(1.0 <= _fb["pathVolMultMax"] <= 2.0, "R131 pathVolMultMax 越界[1,2]: %r" % _fb.get("pathVolMultMax"))
    chk(isinstance(_fb.get("pathVolMethod"), str) and len(_fb.get("pathVolMethod") or "") > 0,
        "R131 pathVolMethod 缺失或非字符串")
    # R132 经验信号调制守门：共识置信度∈[0,1]、调制倍率∈[0.5,1.5]、惯性时标∈[5,40]、
    # 惯性最大偏置∈[1,15]、方法说明非空——防超参越界/过度调制
    if _fb.get("consensusConf") is not None:
        chk(0.0 <= _fb["consensusConf"] <= 1.0, "R132 consensusConf 越界[0,1]: %r" % _fb.get("consensusConf"))
    if _fb.get("confMult") is not None:
        chk(0.5 <= _fb["confMult"] <= 1.5, "R132 confMult 越界[0.5,1.5]: %r" % _fb.get("confMult"))
    if _fb.get("inertiaTau") is not None:
        chk(5.0 <= _fb["inertiaTau"] <= 40.0, "R132 inertiaTau 越界[5,40]: %r" % _fb.get("inertiaTau"))
    if _fb.get("inertiaMaxPts") is not None:
        chk(1.0 <= _fb["inertiaMaxPts"] <= 15.0, "R132 inertiaMaxPts 越界[1,15]: %r" % _fb.get("inertiaMaxPts"))
    chk(isinstance(_fb.get("inertiaMethod"), str) and len(_fb.get("inertiaMethod") or "") > 0,
        "R132 inertiaMethod 缺失或非字符串")
    # R911：广度历史必须 as-of 稳定，不能把今日单值回填全部历史。
    chk(isinstance(_fb.get("breadthObsCount"), int) and _fb["breadthObsCount"] > 0,
        "R911 breadthObsCount 须为非空观测数: %r" % _fb.get("breadthObsCount"))
    chk("as-of" in str(_fb.get("breadthHistoryMode") or ""),
        "R911 breadthHistoryMode 未声明 as-of 口径")
    _bad_breadth = [h for h in hist if h.get("breadthAsOf") is not None and h["breadthAsOf"] > h["date"]]
    chk(not _bad_breadth, "R911 history 广度观测日期晚于历史日(未来值污染): %r" % _bad_breadth[:3])
    if hist:
        chk(hist[-1].get("breadthAsOf") == hist[-1]["date"],
            "R911 history 末点须使用当日广度观测，保证与 today 同口径: %r" % hist[-1])
    # R913：符号广度 ∈[-1,1] 口径守门，防 (b-0.5)*2 的 [0,1] 假设回归。
    _bdim = next((x for x in (today.get("dims") or []) if x.get("name") == "breadth"), None)
    if _bdim is not None:
        _bvals = [_bdim.get(k) for k in ("domestic", "cross_market") if _bdim.get(k) is not None]
        if _bvals:
            _bexp = max(-1.0, min(1.0, sum(float(v) for v in _bvals) / len(_bvals)))
            chk(abs(float(_bdim.get("sub") or 0.0) - _bexp) < 0.051,
                "R913 breadth.sub 与符号广度原始均值不一致(疑似 [0,1] 归一化回归): %r" % _bdim)
        chk(-1.0 <= float(_bdim.get("sub") or 0.0) <= 1.0,
            "R913 breadth.sub 越界[-1,1]: %r" % _bdim.get("sub"))
    _bad_scale = [h for h in hist if h.get("breadthRaw") is not None
                  and not (-1.0 <= h["breadthRaw"] <= 1.0)]
    chk(not _bad_scale, "R913 history.breadthRaw 越界[-1,1]: %r" % _bad_scale[:3])
    # R914：对外 note 的方法说明必须与生产口径同步，防旧 [0,1] 归一化文案回归误导看板用户。
    _note = str(S.get("note") or "")
    chk("R913" in _note, "R914 note 未声明 R913 符号广度口径（对外说明与生产口径脱节）")
    chk("(b-0.5)*2 映射回" not in _note, "R914 note 残留 (b-0.5)*2 旧归一化说明")
    chk("缺失日期中性0.5" not in _note, "R914 note 残留旧中性 0.5 说明")
    # R133 信号方向调制守门：verdict 须为合法三值之一或 None、调制倍率∈[0.5,1]、regimeWinN 非负 int 或 None、
    # posPctUsed∈[0,1]——防方向调制越界/口径漂移
    if _fb.get("verdict") is not None:
        chk(_fb["verdict"] in ("共振(逆势有效)", "共振(顺势有效)", "背离(信号分裂)"),
            "R133 verdict 异常: %r" % _fb.get("verdict"))
    if _fb.get("verdictMult") is not None:
        chk(0.5 <= _fb["verdictMult"] <= 1.0, "R133 verdictMult 越界[0.5,1]: %r" % _fb.get("verdictMult"))
    if _fb.get("regimeWinN") is not None:
        chk(isinstance(_fb["regimeWinN"], int) and _fb["regimeWinN"] >= 0,
            "R133 regimeWinN 须为非负 int: %r" % _fb.get("regimeWinN"))
    if _fb.get("posPctUsed") is not None:
        chk(0.0 <= _fb["posPctUsed"] <= 1.0, "R133 posPctUsed 越界[0,1]: %r" % _fb.get("posPctUsed"))
    # R134 单一真值增强：元信息须与「生成器实际生效值」独立重算一致，防公式/口径漂移——
    # ① confMult 须 = clamp(0.5+2*(consensusConf-0.5), 0.5, 1.5)（用未 round 原始比值，非展示值）；
    # ② posPctUsed 须 = regimeWin.posPct（N>=20 时）否则 = stateSignal.posPct（N>=20 时）。
    _cc = _fb.get("consensusConf")
    if _cc is not None:
        _exp_mult = max(0.5, min(1.5, 0.5 + 2.0 * (_cc - 0.5)))
        chk(abs((_fb.get("confMult") or 0) - _exp_mult) < 0.011,
            "R134 confMult 与 consensusConf 重算不一致: 存储%s vs 重算%.2f" % (_fb.get("confMult"), _exp_mult))
    else:
        chk(_fb.get("confMult") in (None, 1.0),
            "R134 consensusConf=None 时 confMult 应为 1.0: %r" % _fb.get("confMult"))
    _stSig = (today.get("contra") or {}).get("stateSignal") or {}
    _rw2 = _stSig.get("regimeWin") or {}
    if (_rw2.get("posPct") is not None and (_rw2.get("n") or 0) >= 20):
        _exp_pp = _rw2.get("posPct")
    elif (_stSig.get("posPct") is not None and (_stSig.get("n") or 0) >= 20):
        _exp_pp = _stSig.get("posPct")
    else:
        _exp_pp = None
    if _exp_pp is not None:
        chk(_fb.get("posPctUsed") is not None and abs((_fb.get("posPctUsed") or 0) - _exp_pp) < 0.011,
            "R134 posPctUsed(%s) 与 stateSignal/regimeWin 派生(%s) 不一致"
            % (_fb.get("posPctUsed"), _exp_pp))
_missing_band = [c for c in fcst if c.get("lo") is None or c.get("hi") is None]
chk(len(_missing_band) == 0, "#666 forecast 有 %d 点缺 lo/hi 置信带" % len(_missing_band))
_bad_band = [c for c in fcst if c.get("lo") is not None and c.get("hi") is not None
             and not (c["lo"] <= c["score"] <= c["hi"])]
chk(len(_bad_band) == 0, "#666 forecast 有 %d 点 lo/score/hi 不满足 lo<=score<=hi" % len(_bad_band))

# 5. 今日点衔接：history 末点日期 == data.js kline 末根
data = _load_data()
kdates = [str(x) for x in ((data.get("kline") or {}).get("dates") or [])]
last_k = kdates[-1] if kdates else None
last_h = dates_h[-1] if dates_h else None
chk(last_h == last_k, "history 末点(%s) != data.js kline 末根(%s)" % (last_h, last_k))

# 6. forecast 首点 vs history 末点 score 跳变（R907 改审计「可解释残差」）
# 历史教训（勿重蹈）：
#   - R905 前：固定阈值 8/12 → 11-27 跳变 12.6 误报（极端升温日惯性层满格）
#   - R906：按 |Δ20| 分档 8/12/16 → 12-04 跳变 12.3（Δ20=6.6，档阈值12）再次误报。
#     用 git 历史 68 快照回测：跳变与 Δ20 相关性很弱（平静档中位5.55却max11.0，
#     极端档中位6.15却max23.0），分档是伪规律；插桩证明 12-04 跳变主因是 R140
#     regime 位移（regime_center−raw_path≈34−22=12 × W=0.317≈+8.2），与当日 Δ20 无关。
# R907 正确修法：审计「残差」而非「原始跳变」——forecast 首点含设计内校准栈
#   （R140位移 + R132b惯性等），本就与 today（纯实现温度计）有语义差；这些层参数
#   已在 forecastBand 全部透明输出，可复算预期位移上界，只报警无法解释的真断层：
#     上界 = |regimeBiasCenter - 22| × levelWMod          （R140：raw_path 典型 18~22，取22保守）
#          + min(|Δ20|/10, 1) × inertiaMaxPts × confMult  （R132b：满格惯性）
#   残差 = 跳变 - 上界；> 5 分才报警（R905 后 11 快照残差中位+0.1、max+5.4，
#   仅 R905 刚落地过渡期的 11-26 残差+5.4 擦线，当前 12-04 残差仅+0.6）。
# 诚实边界：本判据职责=抓「当前版本无法由透明参数解释的断层」，不负责回溯抓 R905 前的
#   历史 bug（回放 R905 前 58 快照仅 3 报警——旧版 forecastBand 无 levelWMod 等参数、
#   R905 的 +11 恒定跳变是跨版本特征，靠单日残差抓不到）。防 R905 回归靠结构性断言
#   （momWinEff 恒定=40，见 forecastBand 契约），不靠本残差审计。
_fb = S.get("forecastBand") or {}
_d20 = abs(((today.get("sentimentChange") or {}).get("d20") or 0.0))
_rc = _fb.get("regimeBiasCenter")
if _rc is not None:
    _disp_bound = abs(_rc - 22.0) * (_fb.get("levelWMod") or 0.35)
    _iner_bound = min(_d20 / 10.0, 1.0) * (_fb.get("inertiaMaxPts") or 8.0) * (_fb.get("confMult") or 1.0)
    _jump_bound = _disp_bound + _iner_bound
else:
    _jump_bound = 8.0  # 参数缺失时退回保守固定阈值
jump = None
_residual = None
if hist and fcst:
    jump = abs(fcst[0]["score"] - hist[-1]["score"])
    _residual = jump - _jump_bound
    chk(_residual <= 5.0, "forecast 首点(%s,%s) 与 history 末点(%s,%s) score 跳变 %.1f，可解释上界%.1f，残差%+.1f（>5 需排查口径分裂）" % (
        fcst[0]["date"], fcst[0]["score"], hist[-1]["date"], hist[-1]["score"], jump, _jump_bound, _residual))

# 7. 重复日期
chk(len(set(dates_f)) == len(dates_f), "forecast 存在重复日期")
chk(len(set(dates_h)) == len(dates_h), "history 存在重复日期")

# 7b. R124 预测力增强字段结构审计（contra 下独立诊断字段，不改 dims/今日展示）
contra = today.get("contra") or {}
if contra:
    hs = contra.get("horizonScan") or {}
    chk(hs.get("optimalHorizon") in (5, 10, 20, 40, 60), "R124 horizonScan.optimalHorizon 异常: %r" % hs.get("optimalHorizon"))
    chk(isinstance(hs.get("horizons"), list) and len(hs.get("horizons") or []) == 5, "R124 horizonScan.horizons 应为5个窗口")
    st = contra.get("stateSignal") or {}
    chk(st.get("n") is not None and st.get("fwd20") is not None and st.get("posPct") is not None,
        "R124 stateSignal 缺 n/fwd20/posPct")
    if st.get("posPct") is not None:
        chk(0 <= st["posPct"] <= 1, "R124 stateSignal.posPct 超出[0,1]: %r" % st.get("posPct"))
    rc = contra.get("recency") or {}
    chk(rc.get("equalWtd") is not None and rc.get("decayWtd") is not None and isinstance(rc.get("drift"), bool),
        "R124 recency 缺 equalWtd/decayWtd/drift")

# 7c. R125 预测力再增强字段结构审计（contra 下独立诊断字段，不改 dims/今日展示）
er = contra.get("extremeReversal") or {}
if er:
    chk(er.get("current") in (None, "panic", "euphoria"), "R125 extremeReversal.current 异常: %r" % er.get("current"))
    for _kk in ("panic", "euphoria"):
        _row = er.get(_kk) or {}
        for _nn in ("rev5", "rev20", "rev60"):
            _v = _row.get(_nn)
            chk(_v is None or (0 <= _v <= 1), "R125 extremeReversal.%s.%s 越界: %r" % (_kk, _nn, _v))
    chk(isinstance(er.get("bounds"), list) and len(er.get("bounds") or []) == 2, "R125 extremeReversal.bounds 异常")
hs2 = contra.get("horizonScan") or {}
_cs = hs2.get("consensus") or {}
if _cs:
    chk(_cs.get("verdict") in ("共振(逆势有效)", "共振(顺势有效)", "背离(信号分裂)"),
        "R125 consensus.verdict 异常: %r" % _cs.get("verdict"))
    chk((_cs.get("agree") or 0) + (_cs.get("split") or 0) == (_cs.get("total") or 0),
        "R125 consensus agree+split != total")
st2 = contra.get("stateSignal") or {}
_rw = st2.get("regimeWin")
if _rw is not None:
    chk(_rw.get("regime") in ("bear", "bull"), "R125 regimeWin.regime 异常: %r" % _rw.get("regime"))
    if _rw.get("posPct") is not None:
        chk(0 <= _rw["posPct"] <= 1, "R125 regimeWin.posPct 越界: %r" % _rw.get("posPct"))

print("===== 情绪 v3 实证审计 =====")
print("schema        = %s" % S.get("schema"))
print("today         = %s (%s)" % (today.get("score"), today.get("label")))
print("history 点数  = %d  末点 %s" % (len(hist), dates_h[-1] if dates_h else None))
print("forecast点数  = %d  首点 %s 末点 %s" % (len(fcst), dates_f[0] if dates_f else None, dates_f[-1] if dates_f else None))
print("forecast非交易日= %d" % len(bad_fcst_day))
if bad_fcst_day:
    print("  bad samples: %s" % bad_fcst_day[:12])
print("history缺口    = %r" % (gaps[:5] if gaps else "无"))
print("data.js末根    = %s" % last_k)
print("forecast首末跳变= %s（|Δ20|=%.1f，可解释上界%.1f，残差%s）" % (
    ("%.1f" % jump) if jump is not None else "N/A", _d20, _jump_bound,
    ("%+.1f" % _residual) if _residual is not None else "N/A"))
if contra:
    _hs = contra.get("horizonScan") or {}
    _st = contra.get("stateSignal") or {}
    _rc = contra.get("recency") or {}
    print("R124最优窗口   = %s" % (_hs.get("optimalHorizon")))
    print("R124组合状态   = %s%s (N=%s, fwd20=%s, pos=%s)" % (
        _st.get("level"), _st.get("dir"), _st.get("n"), _st.get("fwd20"), _st.get("posPct")))
    print("R124稳健对照   = 等权%s vs 衰减%s drift=%s" % (_rc.get("equalWtd"), _rc.get("decayWtd"), _rc.get("drift")))
print("===== 问题清单 (%d) =====" % len(problems))
for p in problems:
    print("  X %s" % p)
if not problems:
    print("  OK 全部契约项通过")
else:
    # R144 反假绿收尾：R143 加了 history/forecast 硬守门 chk() 断言，但脚本末尾漏了
    # 把「problems 非空」翻译成非零退出码——此前即便收集到 X 问题也 EXIT=0，
    # CI 软门禁(continue-on-error)连 ::warning:: 都不发、静默吞掉，属假绿漏洞。
    # 此处显式 EXIT=1：CI 因 continue-on-error 不阻断部署，但会发黄色 ::warning:: 透明可见；
    # 本地/CI 均能真实感知契约失败（与 R85 反假绿纪律一致）。
    print("::warning::情绪契约审计发现 %d 项问题，详见上方 X 清单（软门禁不阻断部署，仅告警）" % len(problems))
    sys.exit(1)
