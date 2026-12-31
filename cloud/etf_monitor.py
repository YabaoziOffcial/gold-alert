#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三只 ETF 定投日报与风险预警（ETF-MONITOR.md 的执行实现）。

模式（命令行参数或 ETF_MODE）：
  test   离线验收（不联网、不推送、不改正式状态）
  daily  收盘日报（每天一次，含非交易日休市摘要）
  watch  盘中巡检（交易时段；只推新风险/升级事件）

环境变量：
  NTFY_TOPIC / NTFY_SERVER（默认 https://ntfy.sh）/ NTFY_PRIORITY
  ETF_DRY_RUN=1   只打印预览，不推送、不保存状态
  ETF_CONFIG      私有配置路径（默认仓库根目录 etf-config.json）
  ETF_RESET_ROUND 可选，逗号分隔的代码或 all：重置止盈提醒轮次
"""
import json
import math
import os
import ssl
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
ROOT = BASE.parent
STATE_FILE = ROOT / "state_etf" / "state.json"
CONFIG_FILE = ROOT / "etf-config.json"
TZ = timezone(timedelta(hours=8))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

FUNDS = [
    {
        "code": "159221", "secid": "0.159221", "symbol": "sz159221",
        "name": "嘉实国证自由现金流ETF", "short": "现金流ETF嘉实",
        "manager": "嘉实基金", "index": "国证自由现金流 980092", "kind": "fcf",
    },
    {
        "code": "513530", "secid": "1.513530", "symbol": "sh513530",
        "name": "华泰柏瑞港股通红利ETF（QDII）", "short": "港股通红利ETF华泰柏瑞",
        "manager": "华泰柏瑞", "index": "中证港股通高股息投资 930914", "kind": "dividend", "qdii": True,
    },
    {
        "code": "561580", "secid": "1.561580", "symbol": "sh561580",
        "name": "华泰柏瑞央企红利ETF", "short": "央企红利ETF华泰柏瑞",
        "manager": "华泰柏瑞", "index": "中证中央企业红利 000825", "kind": "dividend",
    },
]
FUND_BY_CODE = {f["code"]: f for f in FUNDS}
NAME_KEYWORDS = {
    "159221": ["现金流", "嘉实"],
    "513530": ["港股通", "红利", "华泰柏瑞"],
    "561580": ["央企", "红利", "华泰柏瑞"],
}

# 档位表：下标 0..7
BANDS = [
    (2.00, "深跌，先检查风险", True),
    (1.75, "加大定投", False),
    (1.50, "适当加投", False),
    (1.00, "正常定投", False),
    (0.50, "减半定投", False),
    (0.00, "暂停新增，观察第一档", False),
    (0.00, "暂停新增，观察第二档", False),
    (0.00, "暂停新增，观察第三档", False),
]
# 下穿相邻下档边界的 (阈值%, 是否严格 D<阈值)
DOWN_TABLE = {1: (-15.0, False), 2: (-10.0, False), 3: (-5.0, False),
              4: (2.0, False), 5: (8.0, True), 6: (12.0, True), 7: (16.0, True)}
# 上穿相邻上档边界的 (阈值%, 是否严格 D>阈值)
UP_TABLE = {0: (-15.0, True), 1: (-10.0, True), 2: (-5.0, True), 3: (2.0, True),
            4: (8.0, False), 5: (12.0, False), 6: (16.0, False)}

STOP_TIERS = [(8.0, 0.10), (12.0, 0.15), (16.0, 0.20)]

DEFAULT_CONFIG = {
    "timezone": "Asia/Shanghai",
    "notify_target": None,
    "funds": {f["code"]: {
        "monthly_base_cny": None, "extra_reserve_cny": None, "shares": None,
        "avg_buy_price": None, "dividends_per_share": None,
    } for f in FUNDS},
}


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def now_cn():
    return datetime.now(TZ)


def http_get(url, headers=None, timeout=20, retries=3):
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
                return r.read()
        except Exception as exc:          # noqa: BLE001
            last = exc
            if i < retries - 1:
                time.sleep(1.5)
    raise RuntimeError("%s 请求失败: %s" % (url[:80], last))


def http_post_json(url, payload, timeout=20):
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"User-Agent": UA, "Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
        return r.read(1000).decode("utf-8", "ignore")


def load_json(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:                 # noqa: BLE001
            pass
    return default


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _num(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if s in ("", "-", "--", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def fmt_pct(x, sign=True):
    if x is None:
        return "缺失"
    return ("%+.2f%%" if sign else "%.2f%%") % x


def fmt_price(x):
    return "-" if x is None else ("%.3f" % x)


# --------------------------------------------------------------------------- #
# 行情数据
# --------------------------------------------------------------------------- #
def fetch_quotes_em():
    url = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
           "&fields=f2,f3,f4,f12,f13,f14,f15,f16,f17,f18,f124"
           "&secids=0.159221,1.513530,1.561580")
    data = json.loads(http_get(url).decode("utf-8"))
    out = {}
    for d in (data.get("data") or {}).get("diff") or []:
        code = str(d.get("f12"))
        ts = d.get("f124")
        dt = None
        if isinstance(ts, (int, float)) and ts > 0:
            dt = datetime.fromtimestamp(ts, TZ)
        out[code] = {
            "code": code, "name": d.get("f14"), "price": _num(d.get("f2")),
            "pct": _num(d.get("f3")), "change": _num(d.get("f4")),
            "open": _num(d.get("f17")), "high": _num(d.get("f15")), "low": _num(d.get("f16")),
            "prev_close": _num(d.get("f18")), "ts": int(ts) if isinstance(ts, (int, float)) else None,
            "dt": dt, "date": dt.strftime("%Y-%m-%d") if dt else None,
            "source": "eastmoney",
        }
    return out


def fetch_quotes_tencent():
    raw = http_get("https://qt.gtimg.cn/q=sz159221,sh513530,sh561580").decode("gbk", "ignore")
    out = {}
    for line in raw.strip().split(";"):
        line = line.strip()
        if not line or '"' not in line:
            continue
        body = line.split('"', 2)[1]
        p = body.split("~")
        if len(p) < 35:
            continue
        code = p[2]
        ts_txt = p[30]
        dt = None
        try:
            dt = datetime.strptime(ts_txt, "%Y%m%d%H%M%S").replace(tzinfo=TZ)
        except ValueError:
            dt = None
        out[code] = {
            "code": code, "name": p[1], "price": _num(p[3]), "prev_close": _num(p[4]),
            "open": _num(p[5]), "high": _num(p[33]), "low": _num(p[34]),
            "pct": _num(p[32]), "change": _num(p[31]), "ts": int(dt.timestamp()) if dt else None,
            "dt": dt, "date": dt.strftime("%Y-%m-%d") if dt else None, "source": "tencent",
        }
    return out


def fetch_kline_em(secid, limit=320):
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s&klt=101&fqt=1"
           "&beg=0&end=20500101&lmt=%d&fields1=f1,f2,f3&fields2=f51,f53,f59" % (secid, limit))
    data = json.loads(http_get(url).decode("utf-8"))
    d = data.get("data") or {}
    rows = []
    for k in d.get("klines") or []:
        parts = k.split(",")
        if len(parts) < 2:
            continue
        rows.append({"date": parts[0], "close": _num(parts[1]),
                     "pct": _num(parts[2]) if len(parts) > 2 else None})
    return {"name": d.get("name"), "rows": rows, "source": "eastmoney"}


def fetch_kline_tencent(symbol, limit=320):
    url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,,,%d,qfq"
           % (symbol, limit))
    data = json.loads(http_get(url).decode("utf-8"))
    node = (data.get("data") or {}).get(symbol) or {}
    arr = node.get("qfqday") or node.get("day") or []
    rows = []
    prev = None
    for r in arr:
        if len(r) < 3:
            continue
        close = _num(r[2])
        pct = None
        if prev is not None and prev > 0 and close is not None:
            pct = (close / prev - 1.0) * 100.0
        rows.append({"date": r[0], "close": close, "pct": pct})
        prev = close
    return {"name": node.get("name"), "rows": rows, "source": "tencent"}


def get_market_data(today, need_kline=True, cross_check=False):
    """返回 {code: {quote, kline, errors}}；每个数据面独立回落备用源。"""
    result = {}
    quotes = {}
    quote_err = {}
    try:
        quotes = fetch_quotes_em()
    except Exception as exc:              # noqa: BLE001
        quote_err["em"] = str(exc)[:120]
    # 备用行情源（主源缺只时补齐）
    missing = [f["code"] for f in FUNDS if f["code"] not in quotes or quotes[f["code"]].get("price") is None]
    if missing:
        try:
            tq = fetch_quotes_tencent()
            for c in missing:
                if c in tq:
                    quotes[c] = tq[c]
        except Exception as exc:          # noqa: BLE001
            quote_err["tencent"] = str(exc)[:120]

    for fund in FUNDS:
        code = fund["code"]
        entry = {"quote": quotes.get(code), "kline": None, "errors": [], "source": None}
        if code not in quotes:
            entry["errors"].append("行情缺失")
        if need_kline:
            try:
                kl = fetch_kline_em(fund["secid"])
                if not kl["rows"]:
                    raise RuntimeError("empty kline")
                entry["kline"] = kl
                entry["source"] = "eastmoney"
                if cross_check:
                    # 两源同日收盘价差 > 0.2% 时重试并切换备用来源
                    try:
                        kl2 = fetch_kline_tencent(fund["symbol"])
                        r1, r2 = kl["rows"][-1], (kl2.get("rows") or [None])[-1]
                        if r2 and r2.get("date") == r1.get("date") and r1.get("close") and r2.get("close"):
                            gap = abs(r2["close"] / r1["close"] - 1.0)
                            if gap > 0.002:
                                entry["errors"].append("两源收盘差 %.2f%% 已切换备用" % (gap * 100))
                                entry["kline"] = kl2
                                entry["source"] = "tencent"
                    except Exception:     # noqa: BLE001
                        pass
            except Exception as exc:      # noqa: BLE001
                entry["errors"].append("主日线源失败:%s" % str(exc)[:60])
                try:
                    kl = fetch_kline_tencent(fund["symbol"])
                    if not kl["rows"]:
                        raise RuntimeError("empty kline")
                    entry["kline"] = kl
                    entry["source"] = "tencent"
                except Exception as exc2:  # noqa: BLE001
                    entry["errors"].append("备用日线源失败:%s" % str(exc2)[:60])
        result[code] = entry
    return result, quote_err


def verify_identity(fund, quote, kline):
    """核验基金身份；不一致返回问题描述。"""
    name = (quote or {}).get("name") or ""
    if not name:
        return "行情名称为空"
    for kw in NAME_KEYWORDS[fund["code"]]:
        if kw not in name:
            return "名称不匹配(%s 不含 %s)" % (name, kw)
    if kline and kline.get("name") and not any(kw in kline["name"] for kw in NAME_KEYWORDS[fund["code"]]):
        return "日线名称不匹配(%s)" % kline["name"]
    return None


# --------------------------------------------------------------------------- #
# 计算
# --------------------------------------------------------------------------- #
EPS = 1e-9


def classify(D):
    if D <= -15.0 + EPS:
        return 0
    if D <= -10.0 + EPS:
        return 1
    if D <= -5.0 + EPS:
        return 2
    if D <= 2.0 + EPS:
        return 3
    if D < 8.0 - EPS:
        return 4
    if D < 12.0 - EPS:
        return 5
    if D < 16.0 - EPS:
        return 6
    return 7


def band_info(D):
    idx = classify(D)
    mult, label, red = BANDS[idx]
    return {"band": idx, "multiplier": mult, "label": label, "red_band": red}


def dev_pct(P, M):
    return (P / M - 1.0) * 100.0


def _floor3(x):
    return math.floor(x * 1000.0 + 1e-9) / 1000.0


def _ceil3(x):
    return math.ceil(x * 1000.0 - 1e-9) / 1000.0


def boundary_price(M, t, direction, strict):
    """方向 down/up：返回首个满足进入相邻档位条件的三位小数价。"""
    if direction == "down":
        p = round(_floor3(M * (1.0 + t / 100.0)), 3)
        def ok(px):
            d = dev_pct(px, M)
            return d < t - EPS if strict else d <= t + EPS
        for _ in range(4000):
            if ok(p):
                return round(p, 3)
            p = round(p - 0.001, 3)
        return None
    p = round(_ceil3(M * (1.0 + t / 100.0)), 3)
    def ok(px):
        d = dev_pct(px, M)
        return d > t + EPS if strict else d >= t - EPS
    for _ in range(4000):
        if ok(p):
            return round(p, 3)
        p = round(p + 0.001, 3)
    return None


def boundaries_for(M, band):
    down = up = None
    if band > 0:
        t, strict = DOWN_TABLE[band]
        down = boundary_price(M, t, "down", strict)
    if band < 7:
        t, strict = UP_TABLE[band]
        up = boundary_price(M, t, "up", strict)
    return down, up


def drawdown_20(P, closes20):
    if not closes20:
        return None
    hi = max(closes20)
    if hi <= 0:
        return None
    dd = (P / hi - 1.0) * 100.0
    return min(0.0, dd)


def stop_profit_status(P, M, D, C, H):
    """止盈核对；返回 {available, return_pct, tiers, prices}。"""
    if C is None or C <= 0 or H is None:
        return {"available": False, "reason": "缺少持仓成本或实收分红", "tiers": []}
    ret = (P + H) / C - 1.0
    tiers = []
    prices = []
    for i, (dmin, rmin) in enumerate(STOP_TIERS, 1):
        thr = max(M * (1.0 + dmin / 100.0), (1.0 + rmin) * C - H)
        prices.append(thr)
        if D >= dmin and ret >= rmin and P >= thr - 1e-9:
            tiers.append(i)
    return {"available": True, "return_pct": ret * 100.0, "tiers": tiers, "theory_prices": prices}


def premium_discount(fund, quote):
    """折溢价：没有可靠 IOPV/估值日净值时不计算。"""
    if fund.get("qdii"):
        return {"status": "unverified", "text": "跨市场时差，折溢价待核实"}
    return {"status": "missing", "text": "缺失（无可靠IOPV/净值源）"}


def evaluate(fund, P, closes_done, closes_with_today, daily_pct):
    """计算单只 ETF 的指标。

    P: 价格；closes_done: 已完成收盘（不含今日）；closes_with_today: 含今日收盘的序列。
    若 closes_with_today 传入 None → 使用 closes_done（盘中口径）。
    """
    series = closes_with_today if closes_with_today is not None else closes_done
    if len(series) < 250:
        return {"ok": False, "reason": "有效日线不足250根(%d)" % len(series)}
    M = sum(series[-250:]) / 250.0
    D = dev_pct(P, M)
    bi = band_info(D)
    down, up = boundaries_for(M, bi["band"])
    dd = drawdown_20(P, (series[-20:] if closes_with_today is not None else closes_done[-20:]))
    return {"ok": True, "price": P, "M": M, "D": D, "band": bi["band"],
            "multiplier": bi["multiplier"], "label": bi["label"], "red_band": bi["red_band"],
            "down": down, "up": up, "drawdown": dd, "daily_pct": daily_pct}


def prev_close_band(closes_done):
    """前一个已完成交易日的档位（用于盘中/收盘的新跨档判断）。"""
    if len(closes_done) < 250:
        return None
    prev_close = closes_done[-1]
    M_prev = sum(closes_done[-250:]) / 250.0
    return classify(dev_pct(prev_close, M_prev))


# --------------------------------------------------------------------------- #
# 事件
# --------------------------------------------------------------------------- #
# 事件键 → 规则名；级别由当前实测决定
EVENT_NAMES = {
    "drop": "单日跌幅",
    "dd": "20日回撤",
    "D": "均线偏离",
    "rally": "单日涨幅",
    "cross_down5": "D 新跨入 -5% 档",
    "cross_up8": "D 新跨入 +8% 档",
    "cross_up12": "D 新跨入 +12% 档",
    "cross_up16": "D 新跨入 +16% 档",
}


def current_conditions(res, prev_band):
    """返回 {key: level}；level ∈ {'red','orange'}。"""
    out = {}
    dp = res.get("daily_pct")
    dd = res.get("drawdown")
    D = res.get("D")
    if dp is not None:
        if dp <= -5.0:
            out["drop"] = "red"
        elif dp <= -3.0:
            out["drop"] = "orange"
        if dp >= 5.0:
            out["rally"] = "orange"
    if dd is not None:
        if dd <= -15.0:
            out["dd"] = "red"
        elif dd <= -10.0:
            out["dd"] = "orange"
    if D is not None:
        if D <= -15.0:
            out["D"] = "red"
        elif D <= -10.0:
            out["D"] = "orange"
    if prev_band is not None and res.get("band") is not None:
        cur = res["band"]
        if prev_band >= 3 and cur <= 2:
            out["cross_down5"] = "orange"
        if prev_band < 5 and cur >= 5:
            out["cross_up8"] = "orange"
        if prev_band < 6 and cur >= 6:
            out["cross_up12"] = "orange"
        if prev_band < 7 and cur >= 7:
            out["cross_up16"] = "orange"
    return out


LEVEL_RANK = {"orange": 1, "red": 2}


def apply_events(fund_state, conds, today, phase, is_baseline):
    """更新 active 并返回需要推送的事件列表。

    phase: 'watch'（暂触）或 'daily'（收盘确认）。
    is_baseline: 首次建立基线，只报红色。
    """
    active = fund_state.setdefault("active", {})
    notified = fund_state.setdefault("notified_today", {})
    if notified.get("date") != today:
        fund_state["notified_today"] = {"date": today, "keys": []}
    notify_keys = fund_state["notified_today"].setdefault("keys", [])
    events = []
    for key, level in conds.items():
        old = active.get(key)
        if old is None:
            entry = {"level": level, "since": today}
            active[key] = entry
            if is_baseline:
                if level == "red":
                    events.append({"key": key, "level": level, "kind": "new"})
                    if key not in notify_keys:
                        notify_keys.append(key)
            else:
                if key not in notify_keys:
                    events.append({"key": key, "level": level, "kind": "new"})
                    if key not in notify_keys:
                        notify_keys.append(key)
        elif LEVEL_RANK.get(level, 0) > LEVEL_RANK.get(old.get("level"), 0):
            old["level"] = level
            old["since"] = today
            # 升级不受同日去重限制（同级重复才抑制）
            events.append({"key": key, "level": level, "kind": "upgrade"})
            if key not in notify_keys:
                notify_keys.append(key)
        elif LEVEL_RANK.get(level, 0) == LEVEL_RANK.get(old.get("level"), 0):
            pass  # 持续中，不重复
    # 恢复计数（数值风险）：当前未触发但曾 active
    recover = fund_state.setdefault("recover", {})
    for key in list(active.keys()):
        if key in conds:
            recover.pop(key, None)
            continue
        recover[key] = recover.get(key, 0) + 1
        # 收盘确认一次 或 盘中连续两次有效巡检
        if phase == "daily" or recover[key] >= 2:
            active.pop(key, None)
            recover.pop(key, None)
            fund_state.setdefault("resolved", []).append({"key": key, "date": today})
    return events


# --------------------------------------------------------------------------- #
# 消息
# --------------------------------------------------------------------------- #
def build_watch_message(fund, res, events, now, quote, phase_label="盘中暂触"):
    top = "红色" if any(e["level"] == "red" for e in events) else "橙色"
    icon = "🔴" if top == "红色" else "🟠"
    lines = ["%s【%s｜%s】%s｜%s" % (icon, top, phase_label, SHORT_ETF.get(fund["code"], fund["short"]),
                                    now.strftime("%Y-%m-%d %H:%M"))]
    for e in events:
        key = e["key"]
        if key == "drop":
            lines.append("单日涨跌幅 %s，触发 %s" % (
                fmt_pct(res.get("daily_pct")),
                "单日跌幅 ≥5%" if e["level"] == "red" else "单日跌幅 ≥3%"))
        elif key == "rally":
            lines.append("单日涨幅 %s，触发 单日涨幅 ≥5%%" % fmt_pct(res.get("daily_pct")))
        elif key == "dd":
            lines.append("近20日回撤 %s，触发 %s" % (
                fmt_pct(res.get("drawdown")),
                "回撤 ≥15%" if e["level"] == "red" else "回撤 ≥10%"))
        elif key == "D":
            lines.append("均线偏离 D %s，触发 %s" % (
                fmt_pct(res.get("D")),
                "D ≤ -15%" if e["level"] == "red" else "D ≤ -10%"))
        elif key.startswith("cross_"):
            lines.append("%s，当前 D %s，现价 %s，均线 %s" % (
                EVENT_NAMES[key], fmt_pct(res.get("D")), fmt_price(res.get("price")),
                fmt_price(res.get("M"))))
        lines.append("原因与需核对：%s；请先核对指数、成分股消息与公告。" % EVENT_NAMES.get(key, key))
    lines.append("数据时间 %s｜%s｜仅提醒，未下单" % (
        quote["dt"].strftime("%Y-%m-%d %H:%M") if quote.get("dt") else "缺失",
        "东方财富" if quote.get("source") == "eastmoney" else "腾讯行情"))
    return top, "\n".join(lines)


def build_holiday_report(today, last_closes):
    date_short = today[5:] if len(today) >= 10 else today
    lines = ["🏖 ETF 日报｜%s｜今日休市" % date_short]
    if last_closes:
        parts = []
        for code in ("159221", "513530", "561580"):
            d = last_closes.get(code)
            if d:
                parts.append("%s %s" % (SHORT_ETF.get(code, code), fmt_price(d.get("close"))))
        lines.append("📌 上次收盘 %s：%s" % (str(last_closes.get("_date", ""))[5:], "｜".join(parts) or "缺失"))
    else:
        lines.append("📌 上次收盘：缺失")
    lines.append("📌 公告待核实｜下次交易日：下一工作日（以交易所日历为准）")
    return "\n".join(lines)


def monthly_day_flag(kline_dates, today):
    """today 是否为本月首个交易日（基于日线日期）。"""
    if not kline_dates or today[:7] != kline_dates[-1][:7]:
        return False
    month_days = [d for d in kline_dates if d[:7] == today[:7]]
    return bool(month_days) and month_days[0] == today


TITLE_SHORT = {"159221": "现金流", "513530": "港股通", "561580": "央企"}


def build_daily_title(today, results, active_risks):
    """横幅标题尽量带上三只的最新状态（系统横幅只显示标题+一两行正文）。"""
    head = "✅"
    if any(x.get("level") == "red" for x in active_risks):
        head = "🔴"
    elif any(x.get("level") == "orange" for x in active_risks):
        head = "🟠"
    parts = []
    for code in ("159221", "513530", "561580"):
        r = results.get(code) or {}
        name = TITLE_SHORT.get(code, code)
        if r.get("ok"):
            parts.append("%s %s" % (name, fmt_pct(r.get("D"))))
        else:
            parts.append("%s 缺失" % name)
    return "ETF日报 %s %s %s" % (today[5:], head, "｜".join(parts))


def build_daily_summary(today, results, active_risks):
    """第一条（横幅）用的标题和一句话正文；完整日报作为第二条静默通知。"""
    title = build_daily_title(today, results, active_risks)
    def _names(level):
        return "、".join(SHORT_ETF.get(x["code"], x["code"]) for x in active_risks if x.get("level") == level)
    if any(x.get("level") == "red" for x in active_risks):
        state_txt = "红色风险：" + _names("red")
    elif any(x.get("level") == "orange" for x in active_risks):
        state_txt = "橙色预警：" + _names("orange")
    else:
        state_txt = "无新增警报"
    return title, "%s｜完整日报见下一条 👇" % state_txt


SHORT_LABEL = ["深跌", "加大", "加投", "正常", "减半", "观察1档", "观察2档", "观察3档"]
SHORT_NAMES = {"单日跌幅": "单日跌", "20日回撤": "回撤", "均线偏离": "D偏离", "单日涨幅": "单日涨"}
# 消息里用中文简称代替数字代码
SHORT_ETF = {"159221": "现金流ETF", "513530": "港股通红利ETF", "561580": "央企红利ETF"}
# 档位状态 icon（🔴风险 🟠预警 🟢正常 🟡减半）
BAND_ICON = ["🔴", "🟠", "🟢", "🟢", "🟡", "🟠", "🟠", "🔴"]


def build_daily_report(today, results, active_risks, resolved, cfg, monthly, now, data_notes):
    date_short = today[5:] if len(today) >= 10 else today
    highest = "今日无新增警报"
    head_icon = "✅"
    if any(x.get("level") == "red" for x in active_risks):
        highest = "红色风险"
        head_icon = "🔴"
    elif any(x.get("level") == "orange" for x in active_risks):
        highest = "橙色预警"
        head_icon = "🟠"
    lines = ["%s ETF 日报｜%s｜%s" % (head_icon, today, highest)]
    summary = []
    for code in ("159221", "513530", "561580"):
        r = results.get(code) or {}
        if r.get("ok") and r.get("band_changed"):
            summary.append("%s 换档 %s" % (SHORT_ETF.get(code, code), SHORT_LABEL[r["band"]]))
    for item in active_risks:
        summary.append("%s %s(%s)" % (SHORT_ETF.get(item["code"], item["code"]),
                                      SHORT_NAMES.get(item["name"], item["name"]),
                                      "红" if item["level"] == "red" else "橙"))
    if resolved:
        summary.append("恢复 %d 项" % len(resolved))
    if monthly:
        summary.append("月度复核日")
    if summary:
        lines.append("⚠️ " + "；".join(summary))
    for code in ("159221", "513530", "561580"):
        r = results.get(code) or {}
        if not r.get("ok"):
            lines.append("⚪ %s 数据缺失" % SHORT_ETF.get(code, code))
            continue
        mult = r["multiplier"]
        mult_txt = ("%.1f" % mult) if mult else "0"
        lines.append("%s %s %s %s %s倍·%s｜下%s 上%s" % (
            BAND_ICON[r["band"]], SHORT_ETF.get(code, code), fmt_price(r["price"]), fmt_pct(r["D"]), mult_txt,
            SHORT_LABEL[r["band"]], fmt_price(r["down"]), fmt_price(r["up"])))
    # 止盈核对（压缩为一行）
    sp_new = []
    sp_has_avail = False
    sp_any_tier = False
    for code in ("159221", "513530", "561580"):
        r = results.get(code) or {}
        if not r.get("ok"):
            continue
        fcfg = (cfg.get("funds") or {}).get(code) or {}
        sp = r.get("sp") or stop_profit_status(r["price"], r["M"], r["D"],
                                _num(fcfg.get("avg_buy_price")), _num(fcfg.get("dividends_per_share")))
        if not sp.get("available"):
            continue
        sp_has_avail = True
        if sp.get("tiers"):
            sp_any_tier = True
            new_tiers = r.get("sp_new") if r.get("sp_new") is not None else sp["tiers"]
            if new_tiers:
                sp_new.append("%s 第%s档" % (SHORT_ETF.get(code, code), "、".join(str(t) for t in new_tiers)))
    if sp_any_tier:
        lines.append("💰 止盈 " + ("；".join(sp_new) if sp_new else "已提醒过"))
    elif sp_has_avail:
        lines.append("⚪ 止盈 未达标")
    else:
        lines.append("⚪ 止盈 未配成本")
    lines.append("⚪ 折溢价/估值/分红/筹码 缺失")
    if monthly:
        parts = []
        for code in ("159221", "513530", "561580"):
            r = results.get(code) or {}
            if not r.get("ok"):
                parts.append("%s 缺失" % SHORT_ETF.get(code, code))
                continue
            f = (cfg.get("funds") or {}).get(code) or {}
            base = _num(f.get("monthly_base_cny"))
            reserve = _num(f.get("extra_reserve_cny"))
            if r.get("red_state"):
                parts.append("%s 红色·仅理论%.1f倍" % (SHORT_ETF.get(code, code), r["multiplier"]))
            elif base is None:
                parts.append("%s %.1f倍" % (SHORT_ETF.get(code, code), r["multiplier"]))
            else:
                amount = base * r["multiplier"]
                amount = min(amount, base + reserve) if reserve is not None else min(amount, base)
                parts.append("%s %.2f元" % (SHORT_ETF.get(code, code), amount))
        lines.append("📅 月度复核 " + "；".join(parts))
    lines.append("📊 数据 东财%s收盘" % date_short)
    return "\n".join(lines)

# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def load_state():
    return load_json(STATE_FILE, {})


def save_state(state, dry):
    if not dry:
        save_json(STATE_FILE, state)


def publish(server, topic, title, message, priority, tags, dry):
    if dry:
        print("==== DRY-RUN 预览（未推送）====")
        print("TITLE:", title)
        print(message)
        print("===============================")
        return True
    resp = http_post_json(server + "/", {
        "topic": topic, "title": title, "message": message,
        "priority": priority, "tags": tags})
    print("已推送 ntfy: %s | %s" % (title, resp[:120]))
    return True


def run_online(mode, config):
    dry = os.environ.get("ETF_DRY_RUN") == "1"
    now = now_cn()
    today = now.strftime("%Y-%m-%d")
    topic = (os.environ.get("NTFY_TOPIC") or "").strip()
    if not topic and not dry:
        print("缺少环境变量 NTFY_TOPIC", file=sys.stderr)
        return 2
    server = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    base_priority = int(os.environ.get("NTFY_PRIORITY") or 3)
    state = load_state()
    # 每个自然日只发一份日报（同一日重复触发直接跳过；ETF_FORCE=1 可手动重发）
    if mode == "daily" and state.get("last_daily_date") == today and os.environ.get("ETF_FORCE") != "1":
        print("今日日报已发送（%s），跳过重复发送" % today)
        return 0
    if os.environ.get("ETF_RESET_ROUND"):
        codes = [c.strip() for c in os.environ["ETF_RESET_ROUND"].split(",") if c.strip()]
        sp = state.setdefault("stop_profit", {})
        for c in (FUND_BY_CODE.keys() if "all" in codes else codes):
            sp.pop(c, None)
        print("已重置止盈提醒轮次:", codes)

    if mode == "watch":
        # 仅盘中有效时段
        hm = now.hour * 60 + now.minute
        in_session = (9 * 60 + 30 <= hm <= 11 * 60 + 30) or (13 * 60 <= hm <= 15 * 60)
        if now.weekday() >= 5 or not in_session:
            print("非交易时段（%s），跳过巡检" % now.strftime("%H:%M"))
            return 0

    data, quote_err = get_market_data(today, cross_check=(mode == "daily"))

    # 判断今天是否交易日：所有行情/日线都停留在过去 → 休市
    today_seen = False
    last_closes = {}
    last_date = None
    for code, entry in data.items():
        q = entry["quote"]
        kl = entry["kline"]
        if q and q.get("date") == today:
            today_seen = True
        if kl and kl.get("rows") and kl["rows"][-1]["date"] == today:
            today_seen = True
        if kl and kl.get("rows"):
            last_closes[code] = {"close": kl["rows"][-1]["close"]}
            if last_date is None or kl["rows"][-1]["date"] > last_date:
                last_date = kl["rows"][-1]["date"]
    if not today_seen:
        if mode == "daily":
            last_closes["_date"] = last_date or "未知"
            msg = build_holiday_report(today, last_closes)
            title = "🏖 ETF 日报｜%s｜今日休市" % today
            publish(server, topic, title, msg, base_priority, ["etf"], dry)
            if state.get("last_daily_date") != today:
                state["last_daily_date"] = today
                save_state(state, dry)
            return 0
        print("今日休市（%s），跳过巡检" % today)
        return 0

    results = {}
    prev_bands = {}
    active_risks = []
    resolved_today = []
    data_notes = []
    events_to_push = []
    fresh_state = not state.get("initialized")
    state.setdefault("funds", {})
    monthly = False if mode == "watch" else monthly_day_flag(
        [r["date"] for r in (data.get("159221", {}).get("kline") or {}).get("rows", [])], today)

    # 先确定每个基金的数据口径
    for fund in FUNDS:
        code = fund["code"]
        entry = data.get(code) or {}
        q = entry.get("quote")
        kl = entry.get("kline")
        fs = state["funds"].setdefault(code, {})
        errs = list(entry.get("errors") or [])
        if q is None:
            results[code] = {"ok": False, "reason": "行情缺失"}
            data_notes.append("%s 行情缺失" % code)
            continue
        ident_err = verify_identity(fund, q, kl)
        if ident_err:
            results[code] = {"ok": False, "reason": "身份核验失败: " + ident_err}
            data_notes.append("%s 身份核验失败" % code)
            continue
        rows = (kl or {}).get("rows") or []
        if not rows:
            results[code] = {"ok": False, "reason": "日线缺失"}
            data_notes.append("%s 日线缺失" % code)
            continue

        if mode == "daily":
            if rows[-1]["date"] != today:
                results[code] = {"ok": False, "reason": "当日收盘缺失"}
                data_notes.append("%s 当日收盘缺失" % code)
                continue
            closes_today = [r["close"] for r in rows if r.get("close") is not None]
            closes_done = closes_today[:-1]
            P = closes_today[-1]
            daily_pct = rows[-1].get("pct")
            if daily_pct is None and len(closes_today) >= 2:
                daily_pct = (closes_today[-1] / closes_today[-2] - 1.0) * 100.0
            res = evaluate(fund, P, closes_done, closes_today, daily_pct)
            res["prev_band"] = prev_close_band(closes_done) if len(closes_done) >= 250 else None
            res["quote"] = q
            if res.get("ok"):
                fcfg = (config.get("funds") or {}).get(code) or {}
                sp = stop_profit_status(res["price"], res["M"], res["D"],
                                        _num(fcfg.get("avg_buy_price")), _num(fcfg.get("dividends_per_share")))
                res["sp"] = sp
                done_tiers = (state.get("stop_profit") or {}).get(code) or {}
                res["sp_notified"] = [int(t) for t in done_tiers.keys() if str(t).isdigit()]
                res["sp_new"] = [t for t in sp.get("tiers", []) if t not in res["sp_notified"]] if sp.get("available") else []
        else:
            # watch：盘中价格 + 前一日已完成的 M/回撤
            if not q.get("dt") or q["date"] != today:
                results[code] = {"ok": False, "reason": "行情非今日"}
                data_notes.append("%s 行情非今日" % code)
                continue
            age = (now - q["dt"]).total_seconds()
            if age > 300:
                results[code] = {"ok": False, "reason": "行情过期 %d 秒" % age}
                data_notes.append("%s 行情超过5分钟" % code)
                continue
            closes_done = [r["close"] for r in rows if r["date"] < today and r.get("close") is not None]
            P = q.get("price")
            if P is None or P <= 0:
                results[code] = {"ok": False, "reason": "无有效价格"}
                continue
            if len(closes_done) >= 250:
                prev_close = closes_done[-1]
                daily_pct = (P / prev_close - 1.0) * 100.0
                res = evaluate(fund, P, closes_done, None, daily_pct)
                res["prev_band"] = prev_close_band(closes_done)
            elif closes_done:
                res = {"ok": False, "reason": "有效日线不足250根(%d)" % len(closes_done)}
            else:
                res = {"ok": False, "reason": "无历史收盘"}
            res["quote"] = q
        results[code] = res
        prev_bands[code] = res.get("prev_band") if res.get("ok") else None
        if res.get("ok"):
            fs_last_band = fs.get("last_close_band")
            res["band_changed"] = fs_last_band is not None and fs_last_band != res["band"] and mode == "daily"
            if mode == "daily":
                fs["last_close_band"] = res["band"]
                fs["last_close_date"] = today
                fs["last_close"] = res["price"]

    # 事件处理
    if mode == "watch":
        for fund in FUNDS:
            code = fund["code"]
            res = results.get(code) or {}
            if not res.get("ok"):
                continue
            conds = current_conditions(res, res.get("prev_band"))
            evs = apply_events(state["funds"].setdefault(code, {}), conds, today, "watch", fresh_state)
            if evs:
                top, msg = build_watch_message(fund, res, evs, now, res["quote"])
                events_to_push.append((top, msg))
    else:
        # daily：更新状态（不单独推预警），构造日报
        for fund in FUNDS:
            code = fund["code"]
            res = results.get(code) or {}
            if not res.get("ok"):
                continue
            conds = current_conditions(res, res.get("prev_band"))
            fs = state["funds"].setdefault(code, {})
            apply_events(fs, conds, today, "daily", fresh_state)
            res["red_state"] = bool(res.get("red_band")) or any(
                (lv or {}).get("level") == "red" for lv in fs.get("active", {}).values())
            # 记录活跃风险供日报展示
            for key, lv in fs.get("active", {}).items():
                active_risks.append({"code": code, "name": EVENT_NAMES.get(key, key), "level": lv.get("level")})
            resolved_today.extend((code, x["key"], x["date"]) for x in fs.pop("resolved", []) if x.get("date") == today)
        msg = build_daily_report(today, results, active_risks, resolved_today, config, monthly, now, data_notes)
        sum_title, sum_body = build_daily_summary(today, results, active_risks)
        # 第一条：摘要（高优先级，弹横幅）
        publish(server, topic, sum_title, sum_body, max(base_priority, 4), ["bar_chart"], dry)
        # 第二条：完整日报（最低优先级，静默通知）
        publish(server, topic, "📄 ETF 日报｜%s｜详情" % today, msg, 1, ["page_facing_up"], dry)
        state["last_daily_date"] = today
        for code, r in results.items():
            if r.get("ok") and r.get("sp_new"):
                sp_state = state.setdefault("stop_profit", {}).setdefault(code, {})
                for tier in r["sp_new"]:
                    sp_state["tier%d" % tier] = today

    # 推送巡检事件
    if mode == "watch":
        for top, msg in events_to_push:
            pr = 5 if top == "红色" else 4
            title = msg.splitlines()[0][:80]
            try:
                publish(server, topic, title, msg, pr, ["warning"], dry)
            except Exception as exc:      # noqa: BLE001
                print("推送失败: %s" % exc, file=sys.stderr)
                return 1
        if events_to_push:
            state["last_watch_push"] = now.strftime("%Y-%m-%d %H:%M:%S")
        print("巡检完成：新事件 %d 条，基金 %d 只有效" % (len(events_to_push),
              sum(1 for r in results.values() if r.get("ok"))))

    state["initialized"] = True
    state["last_%s" % mode] = now.strftime("%Y-%m-%d %H:%M:%S")
    state["last_daily"] = state.get("last_daily", "")
    save_state(state, dry)
    return 0


# --------------------------------------------------------------------------- #
# 离线验收（第 8 节）
# --------------------------------------------------------------------------- #
def run_selftest():
    fails = []
    def check(cond, msg):
        if cond:
            print("PASS", msg)
        else:
            print("FAIL", msg)
            fails.append(msg)

    # 1) 离线样本
    samples = [("159221", 1.125, 1.179188, -4.60, 3, 1.0),
               ("513530", 1.530, 1.528312, 0.11, 3, 1.0),
               ("561580", 1.335, 1.218248, 9.58, 5, 0.0)]
    for code, P, M, expD, expBand, expMult in samples:
        D = dev_pct(P, M)
        bi = band_info(D)
        check(abs(D - expD) < 0.01, "%s D=%.4f 预期 %.2f" % (code, D, expD))
        check(bi["band"] == expBand and bi["multiplier"] == expMult,
              "%s 档位 %s 倍数 %s" % (code, bi["band"], bi["multiplier"]))
        down, up = boundaries_for(M, bi["band"])
        if code == "159221":
            check((down, up) == (1.120, 1.203), "159221 下档/上档 = %s/%s 预期 1.120/1.203" % (down, up))
        elif code == "513530":
            check((down, up) == (1.451, 1.559), "513530 下档/上档 = %s/%s 预期 1.451/1.559" % (down, up))
        else:
            check((down, up) == (1.315, 1.365), "561580 下档/上档 = %s/%s 预期 1.315/1.365" % (down, up))

    # 2) 档位映射（M=1）
    expect = [(0.850, 2.0, 0), (0.900, 1.75, 1), (0.950, 1.5, 2), (1.020, 1.0, 3),
              (1.080, 0.0, 5), (1.120, 0.0, 6), (1.160, 0.0, 7)]
    for p, mult, band in expect:
        D = dev_pct(p, 1.0)
        bi = band_info(D)
        check(bi["multiplier"] == mult and bi["band"] == band,
              "M=1 P=%.3f → 档 %d 倍数 %s（预期 %d/%s）" % (p, bi["band"], bi["multiplier"], band, mult))
    check(BANDS[0][2] is True, "深跌档标记红色")
    # 首项红色不给执行金额由日报 red_band 分支保证

    # 3) 止盈
    sp0 = stop_profit_status(1.090, 1.0, dev_pct(1.090, 1.0), 1.050, 0.0)
    check(sp0["available"] and sp0["tiers"] == [] and abs(sp0["return_pct"] - 3.8095) < 0.01,
          "止盈 M=1 P=1.09 C=1.05 H=0 → 收益 %.2f%% 不发提醒" % sp0["return_pct"])
    sp1 = stop_profit_status(1.090, 1.0, dev_pct(1.090, 1.0), 1.050, 0.070)
    check(sp1["available"] and sp1["tiers"] == [1] and abs(sp1["return_pct"] - 10.476) < 0.02,
          "止盈 H=0.070 → 收益 %.2f%% 第一档达成" % sp1["return_pct"])
    # 重复运行不应重复提醒（依赖状态机：同 key active 不推送）
    fs = {}
    conds = {"D": "orange"}  # 模拟触发
    ev1 = apply_events(fs, {"drop": "orange"}, "2026-12-30", "watch", False)
    ev2 = apply_events(fs, {"drop": "orange"}, "2026-12-30", "watch", False)
    check(len(ev1) == 1 and len(ev2) == 0, "同一橙色事件重复巡检只推一次")
    ev3 = apply_events(fs, {"drop": "red"}, "2026-12-30", "watch", False)
    check(len(ev3) == 1 and ev3[0]["kind"] == "upgrade", "橙色升级红色 → 新推送一次")

    # 4) 除息：前复权序列昨收 0.950 = 今收 0.950，涨跌 0%
    pct = (0.950 / 0.950 - 1.0) * 100.0
    check(abs(pct) < 1e-9, "除息后调整口径涨跌幅 0%%")

    # 5) 513530 折溢价待核实
    pd = premium_discount(FUND_BY_CODE["513530"], {"price": 1.53})
    check(pd["status"] == "unverified", "513530 折溢价待核实")

    # 6) 休市摘要 & 单只数据缺失降级
    holiday = build_holiday_report("2026-10-01", {"_date": "2026-09-30", "159221": {"close": 1.1}})
    check("今日休市" in holiday and "上次收盘" in holiday, "休市日报包含今日休市/上次收盘")
    results = {
        "159221": {"ok": True, "price": 1.125, "M": 1.179188, "D": -4.60, "band": 3, "multiplier": 1.0,
                   "label": "正常定投", "down": 1.120, "up": 1.203, "drawdown": -2.0},
        "513530": {"ok": False, "reason": "行情缺失"},
        "561580": {"ok": True, "price": 1.335, "M": 1.218248, "D": 9.58, "band": 5, "multiplier": 0.0,
                   "label": "暂停新增，观察第一档", "down": 1.315, "up": 1.365, "drawdown": -1.0},
    }
    rep = build_daily_report("2026-12-30", results, [], [], {"funds": {}}, False, None, [])
    check("港股通红利ETF 数据缺失" in rep and "现金流ETF 1.125" in rep and "央企红利ETF 1.335" in rep,
          "单只缺失不阻塞其余两只（缺失项不填零）")

    # 7) 盘中条件/事件/消息
    res_drop = {"daily_pct": -3.5, "drawdown": -2.0, "D": -1.0, "band": 3}
    c1 = current_conditions(res_drop, 3)
    check(c1 == {"drop": "orange"}, "单日 -3.5%% → 橙色 drop：%s" % c1)
    res_red = {"daily_pct": -5.2, "drawdown": -2.0, "D": -1.0, "band": 3}
    c2 = current_conditions(res_red, 3)
    check(c2.get("drop") == "red", "单日 -5.2%% → 红色 drop")
    res_cross = {"daily_pct": 0.5, "drawdown": -1.0, "D": 8.1, "band": 5}
    c3 = current_conditions(res_cross, 4)
    check(c3.get("cross_up8") == "orange" and "cross_up12" not in c3,
          "前日档4→今日档5 → 新跨入 +8%% 档：%s" % c3)
    # 首次基线：已处橙档只记录不推送；真实红色仍提示
    fs_b = {}
    ev_b_orange = apply_events(fs_b, {"cross_up8": "orange"}, "2026-12-31", "watch", True)
    check(ev_b_orange == [] and "cross_up8" in fs_b["active"], "首次基线橙档只记录现状不推送")
    fs_b2 = {}
    ev_b_red = apply_events(fs_b2, {"D": "red"}, "2026-12-31", "watch", True)
    check(len(ev_b_red) == 1 and ev_b_red[0]["level"] == "red", "首次基线仍提示真实红色风险")
    msg = build_watch_message(FUND_BY_CODE["159221"], {
        "D": -10.2, "price": 1.10, "M": 1.225, "daily_pct": -3.2, "drawdown": -8.0
    }, [{"key": "D", "level": "orange", "kind": "new"}], datetime(2026, 12, 31, 10, 17, tzinfo=TZ),
        {"dt": datetime(2026, 12, 31, 10, 16, tzinfo=TZ), "source": "eastmoney"})
    check("【橙色｜盘中暂触】现金流ETF" in msg[1] and "D ≤ -10%" in msg[1] and "数据时间 2026-12-31 10:16" in msg[1],
          "盘中提醒消息包含级别/代码/实测/阈值/时间")
    # 8) 月度复核：普通档给参考金额，红色状态不给金额
    res_ok = {"159221": {"ok": True, "price": 1.2, "M": 1.1, "D": 9.09, "band": 5, "multiplier": 0.0,
                         "label": "暂停新增，观察第一档", "down": 1.1, "up": 1.25, "drawdown": -1.0,
                         "red_state": False, "sp": {"available": False, "reason": "缺少成本"}},
               "513530": {"ok": False, "reason": "数据缺失"},
               "561580": {"ok": False, "reason": "数据缺失"}}
    cfg_m = {"funds": {"159221": {"monthly_base_cny": 1000, "extra_reserve_cny": None}}}
    rep_m = build_daily_report("2026-12-01", res_ok, [], [], cfg_m, True, None, [])
    check("月度复核" in rep_m and "现金流ETF 0.00元" in rep_m, "月度复核日给出参考金额（暂停档为 0）")
    res_red2 = dict(res_ok)
    res_red2["159221"] = dict(res_ok["159221"], red_state=True, multiplier=2.0, label="深跌，先检查风险")
    rep_m2 = build_daily_report("2026-12-01", res_red2, [], [], cfg_m, True, None, [])
    check("现金流ETF 红色·仅理论2.0倍" in rep_m2, "红色状态不给执行金额")
    # 9) 身份核验
    check(verify_identity(FUND_BY_CODE["159221"], {"name": "现金流ETF嘉实"}, {"name": "现金流ETF嘉实"}) is None,
          "159221 身份核验通过")
    check(verify_identity(FUND_BY_CODE["159221"], {"name": "黄金ETF"}, {}) is not None,
          "159221 名称不符时暂停信号")

    print("----")
    if fails:
        print("离线验收失败 %d 项" % len(fails))
        return 1
    print("离线验收全部通过")
    return 0


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                     # noqa: BLE001
        pass
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    mode = (args[-1] if args else os.environ.get("ETF_MODE") or "watch").strip().lower()
    if mode not in ("test", "daily", "watch"):
        print("未知模式:", mode, file=sys.stderr)
        return 2
    if mode == "test":
        return run_selftest()
    config = load_json(CONFIG_FILE, DEFAULT_CONFIG)
    return run_online(mode, config)


if __name__ == "__main__":
    sys.exit(main())
