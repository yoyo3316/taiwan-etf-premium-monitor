#!/usr/bin/env python3
"""DISABLED 2026-12-13：即時監控暫停，等待資料授權。

本入口原本會自動擷取未授權行情（TWSE/MIS 或第三方網站）並可能
發送 Telegram 通知。授權未取得前禁止執行擷取，因此改為停用 stub：
不連線、不擷取、不通知，直接結束。

原版程式保留於 Git 歷史。恢復方法：取得資料來源書面授權後，
git revert 本次停用 commit（或從歷史還原原檔），並確認只有一個
active monitor、完成正式切換程序後再啟用。
詳見 v2.2 分支 v2/DATA_SOURCE_POLICY.md 與 v2/DISABLED_LEGACY.md。
"""

import sys


def main() -> int:
    print("即時監控暫停，等待資料授權。本程式已停用，不擷取行情。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
