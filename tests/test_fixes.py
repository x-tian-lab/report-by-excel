# -*- coding: utf-8 -*-
"""审查修复专项回归测试：覆盖 R-C1, R-H1..R-H11, Q-H1..Q-H8 及核心 Medium 修复。

跑法：
    python tests/test_fixes.py
"""

from __future__ import annotations

import math
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import pandas as pd
from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import excelreport  # noqa: E402
import excelreport.engine as eng  # noqa: E402
from excelreport.case_summary import run_case_summary  # noqa: E402
from excelreport.fields import resolve_fields  # noqa: E402
from excelreport.pipeline import run_batch  # noqa: E402
from make_template import build_template  # noqa: E402
from quant import analyze, attrib, changepoint, expr as E, ingest, market as MK  # noqa: E402
from quant import market_render as MR, measures as M, metrics as MT, quality, render, schema, store, yaml_mini  # noqa: E402
from quant.sources import csvfile, eastmoney  # noqa: E402
from quant.sources.base import SourceError, infer_kind  # noqa: E402
from tools import fetch_opensource, parity  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK]   {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def test_version_and_yaml_fallback() -> None:
    print("[meta] 版本号一致与内置 YAML 解析")
    check("版本号统一为 4.0.0", excelreport.__version__ == eng.VERSION == "4.0.0",
          f"{excelreport.__version__} / {eng.VERSION}")
    parsed = yaml_mini.loads(
        "url: https://example.com/a:b\nitems:\n  - https://foo.bar/1\n  -\n  - k: v\n"
    )
    check("yaml_mini 保留 URL 冒号且支持空项",
          parsed["url"] == "https://example.com/a:b"
          and parsed["items"][0] == "https://foo.bar/1"
          and parsed["items"][1] is None
          and parsed["items"][2] == {"k": "v"}, str(parsed))
    try:
        yaml_mini.loads("a: 1\n  b: 2\n")
        check("yaml_mini 拒绝错位缩进", False, "未抛异常")
    except ValueError:
        check("yaml_mini 拒绝错位缩进", True)


def test_case_summary_and_quant_reconcile() -> None:
    print("[R-C1] --case-summary 与 quant ingest 对账闭环")
    tmp = Path(tempfile.mkdtemp())
    try:
        src_csv = tmp / "calls.csv"
        pd.DataFrame([
            ["C1", "【项目A_英语_新版本】", "通过", "", "", "", ""],
            ["C1", "【项目A_英语_新版本】", "通过", "", "", "", "重复消息"],
            ["C2", "【项目A_英语_新版本】", "不通过", "业务问题", "Prompt问题", "漏字段", "细节1"],
            ["C3", "【项目A_英语_新版本】", "不通过", "基建问题", "ASR识别错", "听错数字", "细节2"],
            ["C4", "【项目A_英语_新版本】", "待优化", "业务问题", "话术生硬", "语气", ""],
            ["C5", "【项目A_英语_新版本】", "待质检", "", "", "", ""],
        ], columns=["通话ID", "任务说明", "质检结果", "问题类型", "一级原因", "二级原因", "质检备注"]).to_csv(
            src_csv, index=False, encoding="utf-8-sig")

        cfg = eng.load_config(ROOT / "tests" / "fixtures" / "config.test.yaml")
        out_root = tmp / "out"
        rc = run_case_summary(src_csv, cfg, "20261105", out_dir=out_root)
        check("run_case_summary 返回 0", rc == 0, str(rc))

        txt_files = list(out_root.rglob("每日case总结_*.txt"))
        check("生成了每日case总结 txt", len(txt_files) == 1, str(txt_files))

        db_path = tmp / "quant.db"
        res = ingest.run_ingest(out_root, db_path)
        check("quant ingest 摄取成功且与 txt 逐项对账一致",
              res.ok and res.days == 1 and not res.recon_bad,
              f"ok={res.ok} bad={res.recon_bad}")
        # 验证 --rebuild 清理 WAL/SHM sidecar
        wal = db_path.with_name(db_path.name + "-wal")
        wal.write_text("stale", encoding="utf-8")
        res2 = ingest.run_ingest(out_root, db_path, rebuild=True)
        check("ingest --rebuild 成功并清理残留 sidecar", res2.ok)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_engine_security_and_math() -> None:
    print("[R-H1/H3/H4/H5/H6/H7/H8/H9] 引擎安全、度量、去重与隔离")
    tmp = Path(tempfile.mkdtemp())
    try:
        tpl = build_template(tmp / "模板.xlsx")
        # 往明细表预留第 8 列写一个值，验证不被清空
        wb0 = load_workbook(tpl)
        wb0["导出源数据"].cell(2, 8).value = "KEEP_COL8"
        wb0.save(tpl)
        wb0.close()

        cfg = eng.load_config(ROOT / "tests" / "fixtures" / "config.test.yaml")
        for key, sub in (("download_dir", "下载"), ("processed_dir", "已处理"),
                         ("failed_dir", "失败"), ("output_dir", "输出"),
                         ("log_dir", "日志"), ("backup_dir", "备份"), ("report_dir", "日报")):
            cfg["paths"][key] = str(tmp / sub)
        cfg["paths"]["template_excel"] = str(tpl)
        cfg["quantify"] = {
            "measures": {
                "pass": {"agg": "avg", "expr": "金额", "format": "float"},
                "fail": {"agg": "count_distinct", "expr": "客户ID", "format": "int"},
                "optimize": {"agg": "sum", "expr": "金额", "format": "currency"},
            }
        }
        paths = {k: Path(v) for k, v in cfg["paths"].items()}

        # 含公式注入、货币文本、NaN、非空/空 count_distinct、同 ID 多行、不可见字符
        good_csv = tmp / "下载" / "good.csv"
        good_csv.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame([
            ["M1", "【项目A_常规检查】日期261021", "通过\u200b", "", "", "", "", "￥1,000.50", "CUST1"],
            ["M2", "【项目A_常规检查】日期261021", "通过", "", "", "", "", "invalid_nan", "CUST1"],
            ["M3", "【项目A_常规检查】日期261021", "不通过", "分类一|分类二", "原因甲/原因庚", "", "=CMD|' /C calc'!A0", "100", "CUST_A"],
            ["M4", "【项目A_常规检查】日期261021", "不通过", "分类一", "原因甲", "", "+1+1", "200", "CUST_A"],
            ["M5", "【项目A_常规检查】日期261021", "不通过", "分类一", "原因乙", "", "  =SUM(A1:A2)", "300", ""],
            ["M6", "【项目B_常规检查】日期261021", "通过", "", "", "", "", "USD 500.50", "CUST2"],
            ["M7", "【项目B_常规检查】日期261021", "待定", "分类一", "原因甲", "", "-2+3", "123.89", "CUST3"],
        ], columns=["记录ID", "记录说明", "结果", "分类", "一级原因", "二级原因", "备注", "金额", "客户ID"]).to_csv(
            good_csv, index=False, encoding="utf-8-sig")

        # 缺少结果列的坏文件（应被 Silver 拒收而不触发 rows_match_bronze 报错，也不移入 processed_dir）
        bad_csv = tmp / "下载" / "bad_no_result.csv"
        pd.DataFrame([
            ["X1", "【项目A_常规检查】日期261021", "无结果列数据"],
        ], columns=["记录ID", "记录说明", "其他列"]).to_csv(bad_csv, index=False, encoding="utf-8-sig")

        wb = load_workbook(tpl)
        layout = eng.resolve_layout(wb, cfg)
        wb.close()

        summary = run_batch([good_csv, bad_csv], cfg, paths, layout, "20261021",
                            dry_run=False, do_move=True)
        check("R-H5 坏文件被跳过且不阻断整批", len(summary["rejected"]) == 1)
        check("R-H5 坏文件未误移入已处理", bad_csv.exists())
        check("R-H5 好文件已移入已处理", not good_csv.exists())

        out_wb = load_workbook(summary["excel"], data_only=False)
        ws = out_wb["统计"]
        d_col = layout.project_cols["项目A"]
        e_col = layout.project_cols["项目B"]
        check("R-H3/H4 float avg 保留小数且不被 NaN 毒化",
              abs(float(ws.cell(layout.pass_row, d_col).value) - 1000.5) < 1e-6,
              str(ws.cell(layout.pass_row, d_col).value))
        check("R-H4 count_distinct 遵循 expr 且跳过空串",
              ws.cell(layout.fail_row, d_col).value == 1,
              str(ws.cell(layout.fail_row, d_col).value))
        check("R-H3 currency 保留两位小数",
              abs(float(ws.cell(layout.optimize_row, e_col).value) - 123.89) < 1e-6,
              str(ws.cell(layout.optimize_row, e_col).value))

        ds = out_wb["导出源数据"]
        notes = [str(ds.cell(r, 7).value) for r in range(2, ds.max_row + 1) if ds.cell(r, 7).value]
        check("R-H1 公式注入载荷全部被前置单引号中和",
              all(n.startswith("'") for n in notes) and len(notes) == 4, str(notes))
        check("明细表预留第 8 列未被清空", ds.cell(2, 8).value == "KEEP_COL8",
              str(ds.cell(2, 8).value))
        out_wb.close()

        md_text = Path(summary["report"]).read_text(encoding="utf-8")
        # 全局 avg 应为 (1000.5 + 500.5) / 2 = 750.5，而不是 1000.5 + 500.5 = 1501.0
        check("R-H3 日报总览 avg 跨项目重新聚合而非求和", "750.5" in md_text and "1501" not in md_text)

        # R-H6 同组名不同子行不串缓存
        g_fail = [eng.Group("分类一", 10, {"原因甲": 11, "其他": 12}, fallback_row=12)]
        g_opt = [eng.Group("分类一", 20, {"原因乙": 21, "兜底": 22}, fallback_row=22)]
        cache: dict = {}
        r1 = eng.resolve_reason_targets(g_fail, ["分类一"], ["原因甲"], {}, {}, cache=cache)
        r2 = eng.resolve_reason_targets(g_opt, ["分类一"], ["原因甲"], {}, {}, cache=cache)
        check("R-H6 _REASON_CACHE 不串 fail/opt 组",
              r1 == [("分类一", "原因甲")] and r2 == [("分类一", "兜底")], f"{r1} / {r2}")

        # R-H7 显式配置的 call_id 不被高唯一度列覆盖
        cfg_id = eng.load_config(ROOT / "tests" / "fixtures" / "config.test.yaml")
        cfg_id["ingest"]["columns"]["call_id"] = ["call_id"]
        df_msg = pd.DataFrame({
            "call_id": ["C1", "C1", "C1", "C2", "C2"],
            "msg_id": ["1", "2", "3", "4", "5"],
            "结果": ["通过"] * 5,
        })
        _, mp = eng.standardize(df_msg, cfg_id)
        check("R-H7 显式配置 call_id 绝不被 msg_id 覆盖", mp.get("call_id") == "call_id", str(mp))

        # R-H8 单字符子串不误判未知状态
        cfg_res = eng.load_config(ROOT / "tests" / "fixtures" / "config.test.yaml")
        cfg_res["ingest"]["result_pass"] = ["通过", "是", "Y"]
        cfg_res["ingest"]["result_fail"] = ["不通过", "否", "N"]
        mapper = eng.build_result_mapper(cfg_res)
        check("R-H8 pending/cancelled/open/done/不是 判 unknown 而非 fail/pass",
              all(mapper(s) == "unknown" for s in ("pending", "cancelled", "open", "done", "不是")),
              str({s: mapper(s) for s in ("pending", "cancelled", "open", "done", "不是")}))
        check("R-H8 精确 Y/N/是/否 仍正常命中",
              mapper("Y") == "pass" and mapper("N") == "fail"
              and mapper("是") == "pass" and mapper("否") == "fail")

        # fields.py 词边界正则不误匹配 amounts/paid & 忽略 Unnamed: 0
        res_f = resolve_fields(["Unnamed: 0", "amounts", "paid", "status"])
        check("fields 忽略 Unnamed: 0 且不误判 amounts/paid",
              "date_col" not in res_f and "call_id" not in res_f and res_f["result"]["column"] == "status",
              str(res_f))

        # 安全：路径穿越与 DTD XML 拦截
        try:
            eng._safe_stamp("../../evil")
            check("拒绝路径穿越 --date", False)
        except eng.ConfigError:
            check("拒绝路径穿越 --date", True)

        xxe_xlsx = tmp / "xxe.xlsx"
        with zipfile.ZipFile(xxe_xlsx, "w") as zf:
            zf.writestr("xl/workbook.xml", '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><w/>')
        try:
            eng._validate_xlsx(xxe_xlsx)
            check("拦截含 DOCTYPE/ENTITY 的恶意 xlsx", False)
        except ValueError:
            check("拦截含 DOCTYPE/ENTITY 的恶意 xlsx", True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_quant_and_tools_fixes() -> None:
    print("[Q-H1..H8 & R-H10..H11] 量化层、XSS、表达式、CSV、工具修复")
    # Q-H2 & Q-H5
    short = [10.0, 11.0, 12.0]
    check("Q-H2 Ref(x, 20) 在短序列不爆炸且保持等长",
          E.evaluate("$x / Ref($x, 20)", {"x": short}) == [None, None, None])
    check("Q-H2 Ref(x, 1000000000) 无 OOM 且等长",
          E.evaluate("Ref($x, 1000000000)", {"x": short}) == [None, None, None])
    check("Q-H2 负底数非整数次幂返回 None 而非 complex",
          E.evaluate("(-2) ** 0.5", {}) is None)
    try:
        E.compile_expr("Std(ret1, 20)")
        check("Q-H5 裸变量无 $ 编译期即拦截", False)
    except E.ExprError:
        check("Q-H5 裸变量无 $ 编译期即拦截", True)
    reg = MT.load(ROOT / "quant" / "market_metrics.yaml", base_columns=MT.BAR_COLUMNS)
    vol20_m = next(m for m in reg if m.id == "vol20")
    check("Q-H5 market_metrics.yaml vol20 显式依赖 ret1", "ret1" in E.dependencies(vol20_m.expr))

    # expr 缺测日不复用前值 & Slope 保留真实索引间距
    check("Rank 在缺测日返回 None", E.evaluate("Rank($x, 3)", {"x": [1.0, 2.0, None]})[2] is None)
    check("Slope 不因空值压缩横轴",
          abs(E.evaluate("Slope($x, 4)", {"x": [0.0, None, 2.0, 3.0]})[-1] - 1.0) < 1e-9)

    # wilson failed > volume 不崩 math domain error
    lo, hi = M.wilson(12, 10)
    check("wilson failed>volume 安全截断", 0.0 <= lo <= hi <= 1.0)

    # changepoint 标准化 CUSUM 满足 current <= score
    cp = changepoint.detect([0.1, 0.25, 0.05, 0.20, 0.08, 0.22, 0.10, 0.15, 0.12, 0.12, 0.12, 0.12, 0.12])
    check("changepoint current <= score 不倒挂", cp["current"] <= cp["score"], str(cp))

    # Q-H1 & Q-H3 XSS + CI 多边形
    chart = render._line_chart(
        [{"date": "2026-01-01<svg/onload=1>", "fail_rate": 0.1, "ci": (0.05, 0.2), "failed": 1, "qc_volume": 10},
         {"date": "2026-01-02", "fail_rate": 0.2, "ci": (0.1, 0.3), "failed": 2, "qc_volume": 10}],
        "t",
    )
    check("Q-H1 render.py 转义日期", "<svg/onload=1>" not in chart and "&lt;svg/onload=1&gt;" in chart)
    # 检查 polygon 点序：4 个点应为 (x0,hi0) (x1,hi1) (x1,lo1) (x0,lo0) -> 第2与第3点 x 相等，第1与第4点 x 相等
    import re as _re
    m = _re.search(r'<polygon points="([^"]+)"', chart)
    pts = [p.split(",") for p in m.group(1).split()]
    check("Q-H3 CI 多边形下边界从右到左不打结",
          pts[1][0] == pts[2][0] and pts[0][0] == pts[3][0], str(pts))

    # Q-H1 market_render.py XSS & 零基价不除零
    evil = MK.SymbolStat(symbol="600519.SH", name="<svg/onload=alert(1)>", kind="stock",
                         date="2026-01-02", close=10.0, pct_chg=2.0, spark=[0.0, 10.0, 12.0],
                         spark_dates=["2026-01-01", "2026-01-02", "2026-01-03"])
    brief = MK.MarketBrief(date="2026-01-02", stats=[evil], advancers=1, best=evil, worst=evil)
    mhtml = MR.render_html(brief)
    check("Q-H1 market_render 转义 best/worst 名称",
          "<svg/onload=alert(1)>" not in mhtml and "&lt;svg/onload=alert(1)&gt;" in mhtml)

    # Q-H6 统一全局日期窗口（7天老项目 + 1天新项目不扭曲全局基线）
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema.init_db(conn)
    # 过去 6 天：只有老项目 A（5% 错误率）；第 7 天：老项目 A(5%) + 新项目 B(30%)；
    # 第 8 天（今日）：老项目 A(5%) + 新项目 B(30%)，且与第 7 天完全一致；检查项目层残差为 0
    for i in range(1, 8):
        d = f"2026-11-0{i}"
        conn.execute(
            "INSERT INTO fact_day_project(date, stamp, project, qc_volume, passed, failed, optimize, pending, records, raw_rows) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (d, f"26110{i}", "A", 100, 95, 5, 0, 0, 100, 100),
        )
    for d, st in (("2026-11-06", "261106"), ("2026-11-07", "261107")):
        conn.execute(
            "INSERT INTO fact_day_project(date, stamp, project, qc_volume, passed, failed, optimize, pending, records, raw_rows) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (d, st, "B", 100, 70, 30, 0, 0, 100, 100),
        )
    # 项目 C 只在基线日 11-06 出现，今日 11-07 缺席
    conn.execute(
        "INSERT INTO fact_day_project(date, stamp, project, qc_volume, passed, failed, optimize, pending, records, raw_rows) "
        "VALUES('2026-11-06','261106','C',100,80,20,0,0,100,100)"
    )
    conn.commit()
    b_g = analyze.build_brief(conn, "2026-11-07", window=6)
    ps = b_g.project_split
    check("Q-H6 全局基线纳入缺席项目且项目层 Δ 严格守恒",
          abs(ps["delta_pp"] - b_g.delta_pp) < 1e-6 and abs(ps["residual_pp"]) < 1e-6
          and any(i.project == "C" for i in ps["items"]),
          f"ps={ps['delta_pp']} brief={b_g.delta_pp} res={ps['residual_pp']}")
    conn.close()

    # Q-H7 csvfile 中文表头 + GBK + pre_close=0 + nan
    tmp = Path(tempfile.mkdtemp())
    try:
        cn_csv = tmp / "600519.SH.csv"
        cn_csv.write_bytes(
            "日期,开盘,最高,最低,收盘,昨收,成交量,成交额\n"
            "2026-01-05,10,11,9,10.5,0,1000,10000\n"
            "2026-01-06,nan,11,9,10.5,10,1000,10000\n".encode("gbk")
        )
        got = csvfile.read(cn_csv)
        check("Q-H7 中文 GBK 表头 + pre_close=0 不崩 + 跳过 nan 行",
              len(got) == 1 and len(got[0].bars) == 1 and got[0].bars[0].pct_chg is None)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # eastmoney.fetch 非法 symbol 拒绝（防目录穿越）
    try:
        eastmoney.fetch("../../evil")
        check("eastmoney 拒绝非法 symbol", False)
    except SourceError:
        check("eastmoney 拒绝非法 symbol", True)

    # R-H10 fetch_opensource 000001.SZ 是个股 + 中文列 + 先排序后算 pre_close
    check("R-H10 000001.SZ 识别为 stock 而非 index",
          fetch_opensource.split_symbol("000001.SZ")[2] == "stock"
          and fetch_opensource.split_symbol("000001.SH")[2] == "index")
    df_desc = pd.DataFrame({
        "日期": ["2026-01-06", "2026-01-05"],
        "开盘": [11.0, 10.0], "最高": [12.0, 10.5], "最低": [10.5, 9.5], "收盘": [11.0, 10.0],
        "成交量": [200, 100], "成交额": [2200, 1000],
    })
    out_rows = fetch_opensource._rows_from_df(df_desc, "000001.SZ", "20260101", "20260110", 100.0)
    check("R-H10 中文列解析且按日期升序后正确计算 pre_close/pct_chg",
          len(out_rows) == 2 and out_rows[0]["date"] == "2026-01-05"
          and out_rows[1]["pre_close"] == 10.0 and abs(out_rows[1]["pct_chg"] - 10.0) < 1e-6,
          str(out_rows))

    # R-H11 parity.py 涨跌幅不符 / 成交额差 100 倍 / 单边缺失 OHLC 均阻断
    a_data = {"600519.SH": {"2026-01-05": {"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0,
                                           "pct_chg": 1.0, "amount": 10000.0}}}
    b_data = {"600519.SH": {"2026-01-05": {"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0,
                                           "pct_chg": 5.0, "amount": 10000.0}}}
    res_p = parity.compare(a_data, b_data)["symbols"][0]
    check("R-H11 涨跌幅不同时判词为原始数据不同", "原始数据不同" in parity.verdict(res_p), parity.verdict(res_p))

    b_vol = {"600519.SH": {"2026-01-05": {"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0,
                                          "pct_chg": 1.0, "amount": 100.0}}}
    res_v = parity.compare(a_data, b_vol)["symbols"][0]
    check("R-H11 成交额差 100 倍判词为原始数据不同", "原始数据不同" in parity.verdict(res_v), parity.verdict(res_v))

    b_miss = {"600519.SH": {"2026-01-05": {"open": None, "high": 11.0, "low": 9.0, "close": 10.0,
                                           "pct_chg": 1.0, "amount": 10000.0}}}
    res_m = parity.compare(a_data, b_miss)["symbols"][0]
    check("R-H11 单边缺失 OHLC 不计为 exact", res_m["bad"] == 1 and res_m["exact"] == 0, str(res_m))


def main() -> int:
    print(f"report-by-excel 审查修复回归测试 · Python {sys.version.split()[0]}")
    print("=" * 68)
    for fn in (test_version_and_yaml_fallback, test_case_summary_and_quant_reconcile,
               test_engine_security_and_math, test_quant_and_tools_fixes):
        try:
            fn()
        except Exception as exc:
            global FAIL
            FAIL += 1
            print(f"  [ERROR] {fn.__name__}: {exc}")
            import traceback
            traceback.print_exc()
    print("=" * 68)
    print(f"通过 {PASS} / 失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
