"""Streamlit dashboard — READ-ONLY historical snapshot mode.

2026-12-13 起停用即時擷取：TWSE/MIS 自動擷取未取得書面授權
（見 v2.2 分支 v2/DATA_SOURCE_POLICY.md）。本頁只讀取 repo 內
既有的 data/latest.json 歷史快照，不發出任何行情請求、不通知。
取得資料授權並完成正式切換程序前，不得恢復即時擷取版本
（原版保留於 Git 歷史，可由歷史還原）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import streamlit as st

ROOT = Path(__file__).resolve().parent
SNAPSHOT_PATH = ROOT / "data" / "latest.json"

st.set_page_config(
    page_title="台灣 ETF 折溢價監控（暫停）",
    page_icon="📊",
    layout="wide",
)


def load_snapshot() -> dict[str, Any] | None:
    try:
        return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None


snapshot = load_snapshot()
fetched_at = (snapshot or {}).get("fetched_at", "未知")

st.error(
    "## ⏸ 即時監控暫停，等待資料授權\n\n"
    "本頁已改為唯讀歷史快照模式，不再擷取即時行情、不發送通知。\n\n"
    f"**最後資料時間：{fetched_at}（Asia/Taipei）**\n\n"
    "以下為該時間點的歷史快照，僅供回顧，不是即時行情，"
    "不得作為交易依據。資料來源授權確認前，監控維持暫停。"
)

if snapshot is None:
    st.warning("找不到歷史快照 data/latest.json，無法顯示歷史資料。")
    st.stop()

summary = snapshot.get("summary") or {}
cols = st.columns(4)
cols[0].metric("快照 ETF 檔數", summary.get("total", "—"))
cols[1].metric("當時有效檔數", summary.get("valid", "—"))
cols[2].metric("當時異常檔數", summary.get("anomaly", "—"))
cols[3].metric("當時過期檔數", summary.get("stale", "—"))

etfs = snapshot.get("etfs") or []
rows = []
for e in etfs:
    if not isinstance(e, dict):
        continue
    rows.append(
        {
            "代號": e.get("code"),
            "名稱": e.get("name"),
            "市價": e.get("market_price"),
            "盤中預估淨值": e.get("estimated_nav"),
            "折溢價%": e.get("premium_pct"),
            "狀態": e.get("status"),
            "資料時間": e.get("data_time") or e.get("timestamp"),
        }
    )

st.subheader(f"歷史快照（{fetched_at}，共 {len(rows)} 檔）")
if rows:
    st.dataframe(rows, use_container_width=True, hide_index=True)
else:
    st.info("快照中無 ETF 明細。")

st.caption(
    "唯讀歷史快照模式：本頁不連線任何行情來源。"
    "既有快照資料的公開展示授權亦待確認，詳見 v2.2 分支 "
    "v2/DATA_SOURCE_POLICY.md 與 v2/DISABLED_LEGACY.md。"
)
