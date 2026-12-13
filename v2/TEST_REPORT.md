# v2.2 TEST_REPORT

日期：2026-12-13。基準 commit 62f9e8c（selftest OK、38 項 unittest 全過）。
全部測試使用 fixtures/mock/fake clock/臨時 SQLite，未打真實 TWSE、
Telegram 或 Oracle（唯一例外：OCI 重試程式同步後實跑一次，真實 API
回容量不足 exit 2，屬既有排程行為驗證）。

## 實際執行指令與結果

| 指令 | 結果 |
|---|---|
| `python3 v2/server.py --selftest` | selftest OK |
| `python3 -m unittest discover -s v2/tests` | Ran 70 tests，OK（通過 70、失敗 0、跳過 0） |
| `python3 -m unittest discover -s oracle-retry/tests` | 16 tests 全過（mock OCI） |
| `bash -n v2/scripts/*.sh` | 5 支全過 |
| watchdog.yml PyYAML 解析 + 邏輯模擬 7 情境 | 通過 |
| `systemd-analyze verify etf-monitor.service` | rc=0 |
| update.sh 暫存實測（SHA 更新/idempotent/非法 ref/回復） | 通過 |
| backup/restore/watchdog.sh 暫存實測 | 通過 |

原 38 項保留未刪；test_35 斷言由 `Restart=always` 更新為
`Restart=on-failure`（刻意設計：維護停機不自動重啟），非弱化。
新增 test_v22.py 32 項，涵蓋規格第十三章程式相關清單（邊界、顯示
四捨五入、g 正常 z 突破、低價精度、g 缺失、時間差/倒退、部分失敗、
空陣列、未成交不用昨收、同快照恢復、恢復中無效、首次緊急/震盪、
小幅擴大累積、反向、飢餓、outbox 過期補發、接收後崩潰、200
ok=false、401/429/5xx、限流合併、停用舊 outbox、影子隔離、磁碟滿、
鎖定、WAL、備份還原+integrity_check、慢速 HTTP、--once 互斥、摘要
時間/去重、時區、健康模式、XSS/CSV、live_fetch=false 零網路）。

## 效能（模擬，非真實網路）

`python3 v2/tests/perf_v22.py` 實際數據：

- 375 檔 × 30 輪：avg 54ms、P95 60ms、max 61ms；驗證覆蓋 64%
  （預算 240 檔/分鐘，輪替約 2–3 分鐘掃完，非每分鐘全驗證）
- 500 檔 × 300 輪：avg 76ms、P50 72ms、P95 108ms、P99 136ms、
  max 177ms；ticks 150,000；DB 48.9MB；WAL 0KB；歷史查詢 2.4ms；
  跳拍 0；RSS delta 10.3MB
- 200 檔同時突破：sender 4 次合併 pump、31ms 排空
- 並行備份無錯誤、integrity ok；慢速失敗 HTTP 在 deadline 內放棄

純計算模擬不代表真實網路效能；真實週期含 HTTP 往返，待授權與
真機後以五交易日影子監控驗收（見 ACCEPTANCE_CHECKLIST.md）。

## 未測試 / 未驗證

- 真實 TWSE 擷取與 `t` 欄位語意（未授權，禁止）
- 真實 Telegram 送達（Token 待撤銷重發，未授權發送）
- Oracle 真機建立/部署/重啟/Cost Analysis（A1 容量不足）
- Docker 實建、install-oracle.sh 實跑（需真機 root 環境）
- GitHub Actions watchdog 實際排程（未進 repo）
- 五交易日影子監控（前置條件未備）
