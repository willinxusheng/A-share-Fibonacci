# -*- coding: utf-8 -*-
"""R911 广度历史 as-of 回归守门（确定性、无网络、不写 data/）。"""
import datetime
import os
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)
import gen_sentiment as g


def _check(name, cond):
    print(("  OK " if cond else "  FAIL ") + name)
    return bool(cond)


def _data():
    start = datetime.date(2026, 1, 1)
    dates = [(start + datetime.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(260)]
    closes = [100.0 + i * 0.1 for i in range(260)]
    return {"kline": {"dates": dates, "close": closes,
                      "volume": [1000.0 + i for i in range(260)]},
            "resonance": {"breadthAvailable": 1, "breadth": 0.0},
            "crossMarket": {"breadthAvailable": 1, "breadth": 0.0}}


def main():
    ok = True
    d = _data()
    obs = {
        "2026-01-10": {"raw": 0.0, "available": 2},
        "2026-09-20": {"raw": 1.0, "available": 2},
    }
    h0 = g._compute_history(d, obs)
    # 直接探测首观测前日期：必须中性，不得使用未来观测。
    _pre_raw, _pre_asof, _pre_avail = g._breadth_asof("2026-01-05", obs)
    ok &= _check("首个观测前使用中性广度", _pre_raw == 0.5 and _pre_asof is None)
    # 260 根自然日首点为 01-05，末点 09-16；构造一个末日前观测验证向前填充。
    obs2 = dict(obs)
    obs2["2026-09-10"] = {"raw": 0.8, "available": 1}
    h1 = g._compute_history(d, obs2)
    ok &= _check("as-of 向前填充", h1[-1]["breadthAsOf"] == "2026-09-10" and h1[-1]["breadthRaw"] == 0.8)

    # 改变今日广度快照不应改变同一份观测下的历史分数（旧 bug 会全序列改写）。
    d["resonance"]["breadth"] = 1.0
    d["crossMarket"]["breadth"] = 1.0
    h2 = g._compute_history(d, obs2)
    ok &= _check("今日广度不回流改写历史", [x["score"] for x in h1] == [x["score"] for x in h2])

    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "breadth.json")
        g._save_breadth_observations(obs2, path)
        loaded = g._load_breadth_observations(path)
        ok &= _check("观测持久化往返一致", loaded == obs2)

    print("R911 广度历史 as-of 守门" + ("全部通过" if ok else "失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
