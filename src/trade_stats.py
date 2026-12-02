#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
成交统计：一单结单 → 往飞书【多维表格】写一行（用户 2026-09-13 定的方案）

设计要点（按用户要求）：
  1. **只统计已结单的**：持仓中的不写，结单那一刻才写一行。
  2. **整单一一行**：多档止盈也合成一行；结单时间 = 最后一档平完的时刻。
  3. 收益率 = **净盈亏 ÷ 保证金**（含 3 倍杠杆）。
  4. **手续费计入**：开仓/止盈/止损/手动平仓分别按真实费率 maker 万2 / taker 万5 累计。
  5. 落地只到**飞书多维表格**一个地方（用户明确只需要一个地方能看见）。

放在机器人**同一个进程里调用**（结单时直接调），不新起进程、不常驻 →
对这台 2C4G 的额外内存开销≈0，不影响开单。

配置（**只看 .env / 环境变量**，见 src/config.py 头部）：
  `BITABLE_APP_TOKEN` = 多维表格 URL 里 /base/ 后面那串
  `BITABLE_TABLE_ID`  = URL 里 table= 后面那串 tblXXXX
  `FEISHU_APP_ID` / `FEISHU_APP_SECRET` = 自建应用凭据（换 tenant_access_token 用）
未配置时只写日志、不报错，机器人照常运行。
"""
import json
import time
import datetime
import urllib.parse
import urllib.request
import urllib.error

# .env 由 config 统一加载（见 config.py 文件头）
import config

BASE = config.base()
FEISHU = "https://open.feishu.cn/open-apis"
CST = datetime.timezone(datetime.timedelta(hours=8))

DEFAULT_MARGIN = 300.0

_TOKEN = {"v": None, "exp": 0.0}


def _cfg():
    """多维表格配置 —— 从环境变量（含 .env）读：`BITABLE_APP_TOKEN` / `BITABLE_TABLE_ID`。

    返回 `(btable, {})`：第二个元素是历史遗留的占位，无用途。
    """
    return config.bitable(), {}


# 字段定义：名称 -> (Bitable 类型, property)  —— 顺序即表里的从左到右顺序
# 🆕 2026-12-02 用户定稿（v2 实盘订单台账）：
#   · 删除：持仓时长 / 名义U / 数量 / 毛盈亏U / 手续费+资金费U / 信号消息ID / 记录状态
#   · 盈亏口径：**和交易所一致**（income 的 REALIZED_PNL+COMMISSION+FUNDING_FEE 合计）
#   · 结单方式要写清「T几之后止损」
#   · 没成交的信号（限价 4h 未成交 / 价差 >3% 放弃）也要写进来，平仓方式=未成交·放弃
#   · 手工仓要记录（归属=手工仓，数据来源=交易所对账补录）
MONEY = {"formatter": "0.00"}
INTFMT = {"formatter": "0"}


def _opt(*names):
    return {"options": [{"name": n} for n in names]}


FIELDS = [
    # ⚠️ 第 1 列在多维表格里是【主列】，建表时就要定好、之后不能删不能换位置
    ("订单编号", 1, None),
    ("归属", 3, _opt("跟单仓", "手工仓")),
    ("来源", 3, _opt("ltt公会", "UA群", "手工", "其它")),
    ("币种", 1, None),
    ("方向", 3, _opt("做多", "做空")),
    ("开仓时间", 1, None),
    ("平仓时间", 1, None),
    ("保证金U", 2, MONEY),
    ("杠杆", 2, INTFMT),
    ("开仓均价", 1, None),
    ("首次止损价", 1, None),
    ("止损来源", 3, _opt("博主价", "5%临止损", "成本损", "手工设定", "未知")),
    ("TP1", 1, None),
    ("TP2", 1, None),
    ("TP3", 1, None),
    ("平仓均价", 1, None),
    ("平仓方式", 3, _opt("全TP", "止盈平仓", "TP1后止损", "TP2后止损", "未到TP止损",
                         "保本止损", "手动平仓", "博主指令平仓", "交易所已平仓", "未成交·放弃", "其它")),
    ("净盈亏U", 2, MONEY),
    ("净收益率%", 1, None),
    ("盈亏比R", 1, None),
    ("信号时间", 1, None),
    ("信号原文", 1, None),
    ("数据来源", 3, _opt("机器人自动", "手工补录", "交易所对账补录")),
    ("备注", 1, None),
]


def ensure_fields(log=print):
    """把缺的列按 FIELDS 的顺序建出来（已存在的跳过）"""
    bt, _ = _cfg()
    app_token, table_id = (bt.get("app_token") or "").strip(), (bt.get("table_id") or "").strip()
    if not app_token or not table_id:
        log("[统计] 未配置 bitable.app_token / table_id → 跳过建列")
        return False
    d, err = _api("GET", "/bitable/v1/apps/%s/tables/%s/fields?page_size=200" % (app_token, table_id))
    if err:
        log("[统计] 读字段失败：%s" % err)
        return False
    have = {f.get("field_name") for f in (d.get("data") or {}).get("items", [])}
    made = []
    for name, ftype, prop in FIELDS:
        if name in have:
            continue
        payload = {"field_name": name, "type": ftype}
        if prop:
            payload["property"] = prop
        _, e2 = _api("POST", "/bitable/v1/apps/%s/tables/%s/fields" % (app_token, table_id), payload)
        if e2:
            log("[统计] 建列 %s 失败：%s" % (name, e2))
        else:
            made.append(name)
    log("[统计] 字段就绪（新建 %d 列：%s）" % (len(made), "、".join(made) or "无"))
    return True


def _price_text(v):
    """价格转文本：保留原值、去掉多余的 0（0.8521 就是 0.8521；77000 就是 77000）"""
    if v is None or v == "":
        return None
    try:
        s = ("%.10f" % float(v)).rstrip("0")
        if s.endswith("."):
            s = s[:-1]
        return s
    except Exception:
        return str(v)


def _time_text(ts):
    if not ts:
        return None
    try:
        return datetime.datetime.fromtimestamp(int(ts), CST).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _pct_text(v, digits=0):
    """收益率/点数 -> '835%' 这种（用户要求带 % 且不要小数）"""
    if v is None:
        return None
    try:
        return ("%." + str(digits) + "f%%") % float(v)
    except Exception:
        return None



def _token():
    """tenant_access_token，缓存到过期前 5 分钟"""
    if _TOKEN["v"] and time.time() < _TOKEN["exp"] - 300:
        return _TOKEN["v"]
    # 飞书凭据：变量名与来源只在 config 里定义一次（只读 .env / 环境变量）
    _a = config.app_creds()
    aid, sec = _a["app_id"], _a["app_secret"]
    if not aid or not sec:
        return None
    body = json.dumps({"app_id": aid, "app_secret": sec}).encode()
    req = urllib.request.Request(FEISHU + "/auth/v3/tenant_access_token/internal",
                                data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.loads(r.read().decode())
        if d.get("code") == 0:
            _TOKEN["v"] = d["tenant_access_token"]
            _TOKEN["exp"] = time.time() + int(d.get("expire", 7200))
            return _TOKEN["v"]
        return None
    except Exception:
        return None


def _api(method, path, payload=None, token=None, timeout=20):
    tk = token or _token()
    if not tk:
        return None, "没有可用的 tenant_access_token（缺 FEISHU_APP_ID / FEISHU_APP_SECRET，或换取失败）"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(FEISHU + path, data=data, method=method,
                                headers={"Authorization": "Bearer " + tk,
                                         "Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode()), None
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            raw = json.loads(raw)
        except Exception:
            pass
        return None, "HTTP %s: %s" % (e.code, raw)
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, e)


def _hold_text(sec):
    try:
        sec = int(max(0, sec))
    except Exception:
        return "-"
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    if d:
        return "%d天%d小时" % (d, h)
    if h:
        return "%d小时%d分" % (h, m)
    return "%d分钟" % m


def open_ts(tr):
    """取开仓时刻（Unix 秒）。开单时必写 `t_open_ts`（见 `dryrun_bot2.finalize_pending`）。

    ⚠️ 不再兼容"只有无年份 `t_open` 字符串"的旧记录 —— 本项目未上线，不存在这种数据。
    """
    try:
        return int(tr.get("t_open_ts"))
    except (TypeError, ValueError):
        return None


def _stop_src_label(src):
    s = str(src or "")
    if ("消息" in s) or ("卡片" in s) or ("博主" in s):
        return "博主价"
    if ("5%" in s) or ("临止损" in s) or ("临时" in s):
        return "5%临止损"
    if ("成本" in s) or ("保本" in s):
        return "成本损"
    if "手工" in s:
        return "手工设定"
    return "未知"


def _src_of(tr):
    g = str(tr.get("group") or "")
    low = g.lower()
    # ⚠️ 只有「明确标记 owner=manual」或来源写"手工"才算手工仓。
    #    历史记录里有 group 为空的机器人单 —— 那是"来源未知"，不能算成你的手工仓（会让复盘口径错）。
    if str(tr.get("owner") or "") == "manual" or low == "手工":
        return "手工"
    if not g or low in ("none", "null"):
        return "其它"
    if "ltt" in low:
        return "ltt公会"
    if "ua" in low:
        return "UA群"
    return "其它"


def _close_kind(tr):
    """结单方式 —— 用户 2026-12-02 要求：明确写「T几之后止损」。"""
    why = str(tr.get("exit_why") or "")
    filled = tr.get("filled") or []
    n = len(filled) if isinstance(filled, (list, tuple)) else 0
    if tr.get("unfilled"):
        return "未成交·放弃"
    if "全部止盈" in why:
        return "全TP"
    if why.startswith("止盈"):
        return "止盈平仓"
    if "博主" in why:
        return "博主指令平仓"
    if "手动" in why:
        return "手动平仓"
    if "保本" in why:
        return "保本止损"
    if "止损" in why:
        if n >= 2:
            return "TP2后止损"
        if n == 1:
            return "TP1后止损"
        return "未到TP止损"
    if "交易所已平仓" in why:
        return "交易所已平仓"
    return "其它"


def _order_no(tr):
    if tr.get("order_no"):
        return str(tr["order_no"])
    try:
        t = int(tr.get("t_close_ts") or time.time())
        d = datetime.datetime.fromtimestamp(t, CST).strftime("%Y%m%d")
        hm = datetime.datetime.fromtimestamp(t, CST).strftime("%H%M%S")
    except Exception:
        d, hm = "00000000", "000000"
    return "%s-%s-%s" % (d, str(tr.get("coin") or "?").upper(), hm)


def build_row(tr, margin=None):
    """把一笔已结单的记录变成多维表格的一行（整单一一行）。"""
    margin = float(margin or tr.get("margin") or DEFAULT_MARGIN)
    lev = int(tr.get("lev") or 3)
    entry = tr.get("entry") or 0.0
    gross = float(tr.get("realized") or 0.0)
    fee = float(tr.get("fee") or 0.0)
    # 🆕 盈亏以**交易所**为准：x_net 由调用方用 income（含手续费/资金费）算好；
    #    没有 x_net 才退回本地估算（gross - fee），并在备注里标明。
    if isinstance(tr.get("x_net"), (int, float)):
        net = float(tr["x_net"])
    else:
        net = gross - fee
    sl = tr.get("sl_initial") if tr.get("sl_initial") else tr.get("sl")
    risk = None
    if sl and entry:
        try:
            risk = abs(float(sl) - float(entry)) / float(entry) * (margin * lev)
        except Exception:
            risk = None
    tps = list(tr.get("tps") or [])[:3]
    _src_label = tr.get("stop_src_label") or _stop_src_label(tr.get("stop_src"))
    if _src_label == "未知" and str(tr.get("owner") or "") == "manual":
        _src_label = "手工设定"      # 手工仓的止损是你自己在交易所设的
    row = {
        "订单编号": _order_no(tr),
        "归属": "手工仓" if str(tr.get("owner") or "") == "manual" else "跟单仓",
        "来源": _src_of(tr),
        "币种": str(tr.get("coin") or "").upper(),
        "方向": "做多" if str(tr.get("dir")).upper() == "LONG" else "做空",
        # 时间/价格用文本 → 精确到秒、小数点不被列宽截断（用户 2026-09-13 定的规矩）
        "开仓时间": _time_text(open_ts(tr)),
        "平仓时间": _time_text(tr.get("t_close_ts")),
        "保证金U": round(margin, 2),
        "杠杆": lev,
        "开仓均价": _price_text(entry) if entry else None,
        "首次止损价": _price_text(sl) if sl else None,
        "止损来源": _src_label,
        "平仓均价": _price_text(tr["exit"]) if isinstance(tr.get("exit"), (int, float)) else None,
        "平仓方式": _close_kind(tr),
        "净盈亏U": round(net, 2),
        "净收益率%": _pct_text(net / margin * 100) if margin else None,
        "盈亏比R": ("%.2f" % (net / risk)) if risk else None,
        "信号时间": _time_text(tr.get("signal_ts")),
        "信号原文": (str(tr.get("text") or "")[:200] or None),
        "数据来源": "交易所对账补录" if str(tr.get("owner") or "") == "manual" else "机器人自动",
        "备注": tr.get("note"),
    }
    for i in range(3):
        row["TP%d" % (i + 1)] = (_price_text(tps[i])
                                 if i < len(tps) and isinstance(tps[i], (int, float)) else None)
    return {k: v for k, v in row.items() if v is not None}


def build_unfilled_row(coin, src, dirc, signal_ts=None, text="", reason="", when_ts=None,
                       owner=None, note=None):
    """未成交的信号（限价 4h 未成交 / 价差 >3% 放弃 等）也记一行。

    用户 2026-12-02：「没成交的也要写进去」。这类行没有仓位，所以保证金/价格留空、
    净盈亏记 0（不能记 None，否则统计平均值会被拉空）。
    """
    ts = int(when_ts or time.time())
    d = datetime.datetime.fromtimestamp(ts, CST).strftime("%Y%m%d")
    hm = datetime.datetime.fromtimestamp(ts, CST).strftime("%H%M%S")
    row = {
        "订单编号": "%s-%s-%s" % (d, str(coin or "?").upper(), hm),
        "归属": "手工仓" if str(owner or "") == "manual" else "跟单仓",
        "来源": src or "其它",
        "币种": str(coin or "").upper(),
        "方向": "做多" if str(dirc or "LONG").upper() == "LONG" else "做空",
        "平仓方式": "未成交·放弃",
        "净盈亏U": 0.0,
        "净收益率%": "0%",
        "信号时间": _time_text(signal_ts),
        "信号原文": (str(text or "")[:200] or None),
        "数据来源": "机器人自动",
        "备注": ("未成交原因：" + str(reason)) if reason else (note or None),
    }
    return {k: v for k, v in row.items() if v is not None}


def push_close(tr, log=print):
    """结单时调用：往多维表格写一行。未配置就只记日志，绝不影响交易。"""
    bt, _ = _cfg()
    app_token, table_id = (bt.get("app_token") or "").strip(), (bt.get("table_id") or "").strip()
    if not app_token or not table_id:
        log("[统计] 未配置多维表格 → 本单不写表（结单时间已存进本地记录，可事后补录）")
        return False
    row = build_row(tr)
    d, err = _api("POST", "/bitable/v1/apps/%s/tables/%s/records" % (app_token, table_id),
                  {"fields": row})
    if err:
        log("[统计] ❌ 写多维表格失败：%s" % err)
        return False
    log("[统计] ✅ 已写入台账：%s %s 净%+.2fU（%s）结单方式=%s"
        % (row.get("币种"), row.get("方向"), row.get("净盈亏U") or 0,
           row.get("净收益率%") or "-", row.get("平仓方式")))
    return True


def push_unfilled(coin, src, dirc, signal_ts=None, text="", reason="", when_ts=None, log=print):
    """未成交/放弃的信号也写一行（结单后统一入表，避免污染盈亏统计）。"""
    bt, _ = _cfg()
    app_token, table_id = (bt.get("app_token") or "").strip(), (bt.get("table_id") or "").strip()
    if not app_token or not table_id:
        log("[统计] 未配置多维表格 → 未成交信号不写表")
        return False
    row = build_unfilled_row(coin, src, dirc, signal_ts=signal_ts, text=text,
                             reason=reason, when_ts=when_ts)
    d, err = _api("POST", "/bitable/v1/apps/%s/tables/%s/records" % (app_token, table_id),
                  {"fields": row})
    if err:
        log("[统计] ❌ 写未成交记录失败：%s" % err)
        return False
    log("[统计] ✅ 已写入未成交记录：%s %s（%s）" % (coin, dirc, reason))
    return True


if __name__ == "__main__":
    import sys
    if "--ensure" in sys.argv:
        print("检查/新建多维表格列…")
        ensure_fields()
    elif "--test" in sys.argv:
        demo = {"coin": "BTC", "dir": "SHORT", "entry": 77000.0, "sl": 77500.0,
                "tps": [74500.0, 70500.0], "realized": 29.2, "fee": 0.63,
                "t_open_ts": int(time.time()) - 98000, "t_close_ts": int(time.time()),
                "exit": 74500.0, "exit_why": "全部止盈", "group": "机器人开单通知",
                "entry_src": "市价成交", "stop_src": "消息文字", "text": "测试行"}
        print(json.dumps(build_row(demo), ensure_ascii=False, indent=1))
        print("\n推送测试行：")
        push_close(demo)
    else:
        print(__doc__)
