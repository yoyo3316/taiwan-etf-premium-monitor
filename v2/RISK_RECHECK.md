# v2.2 剩餘風險最終複查（八項）

複查日期：2026-12-13。範圍：本機 `~/workspace/etf-v2.2/`（v2.2 分支
內容）。全程只用 fixtures／mock／fake clock／暫存 SQLite 與暫存目錄
模擬；未推送 GitHub、未改 main、未啟用真實行情擷取
（`live_fetch_enabled`／`notify_enabled` 維持 false）、未打真實
TWSE／Telegram／Oracle 網路。先讀 `REVIEW_REPORT.md`，已正確實作的
不重寫，以程式碼位置＋既有測試名證明；缺測試者新增於
`v2/tests/test_risk_recheck.py`（21 項）。

結論分類：VERIFIED_OK（原已正確，附證據）／已修（本次發現真 Bug
並最小修正＋回歸測試）／剩餘風險（設計取捨或無法在本機消除）。

## 測試總覽（實際執行）

- 新增 `test_risk_recheck.py`：21 項，先紅 10 項（證實下列 Bug），
  修復後全過（6.7 秒）。
- 既有 v2 測試：`unittest discover -s v2/tests` 共 102 項全過
  （含新增 21 項；discover 會因 test_v22 import test_v21 而重複計入，
  既有不重複測試為 test_v21 38 項＋test_v22 32 項＝70 項）。
- Oracle mock 測試：`discover -s oracle-retry/tests` 16 項全過。
- `python3 v2/server.py --selftest` OK；`v2/scripts/*.sh` 五支
  `bash -n` 全過。

## 1. Outbox 過期後 delivery_recovery 是否重複發送 — 已修（2 個真 Bug）

原已正確的部分：

- `event_id` 唯一：一般事件 `型別:日期:代號:uuid12`
  （server.py:1266），`delivery_recovery:日期:代號:observation_id`
  （:1748），outbox 以 event_id 為主鍵、`_enqueue` 用
  `INSERT OR IGNORE`（:1239），同一 observation 重入列被去重。
- `_delivery_recovery_events()`（:1719）只在「有 expired/failed 且
  無 sent 且無 pending/sending」時補發，且以當前行情組文，不重送
  舊 payload；跨日市場事件在 sender 過期（:2265）。
- claim 為條件式 `UPDATE ... WHERE status='pending'`（:2318），
  兩個 pump 不會同時 claim 同一列。
- 既有測試 `test_expiry_then_delivery_recovery_current_data`、
  `test_sending_reclaim_uncertain`、`test_cross_day_market_event_expires_and_truncation`
  通過；新增 `test_delivery_recovery_pending_then_sent_blocks_regeneration`
  證明 pending／sent 都擋下重複生成。

本次發現並已修：

- **同輪重複通知**：原第一則過期後，若同一輪 `process_alert_state`
  恰好生成 expansion／urgent_upgrade／direction_reversal，該事件
  尚未入列 DB，`_delivery_recovery_events` 查 DB 看不到 pending，
  會再生成一則 delivery_recovery，兩則同輪入列、同輪送出。
  修法：run_cycle 把本輪已生成事件的代號以 `pending_codes` 傳入
  （:1673、:1726），同代號跳過補發。回歸測試
  `test_delivery_recovery_not_duplicated_by_same_cycle_expansion`
  （修前同輪出現 expansion＋delivery_recovery，修後只有 expansion）。
- **sending 回收以建立時間計齡**：原回收條件 `created_at < now-120s`，
  一則 pending 很久、剛被 claim 的事件會被並行／重啟後的 pump
  立即回收重送。修法：claim 時把 claim 時間寫入 `next_retry_at`
  （:2318，status='sending' 期間該欄即 claim 時間戳），回收改以
  `COALESCE(next_retry_at, created_at)` 計齡（:2249，舊列 fallback
  created_at）。回歸測試
  `test_sending_reclaim_waits_for_claim_age_not_created_age`。

剩餘風險：Telegram 非 exactly-once。「已送達但程序在記錄前崩潰」
或「永久失敗判定錯誤但其實已送達」時，回收／補發仍可能重複一則，
屬已知限制（KNOWN_LIMITATIONS.md），無法在本機消除。另外
delivery_recovery 的 sent 檢查是「當日任一市場事件已送達即不補發」，
所以 first_breach 已送達、之後 expansion 過期的情況不會補發
expansion（漏報而非重複，刻意保守，未改）。

## 2. 影子模式隔離 — 已修（in-memory 告警狀態污染）

原已正確的部分：`process_alert_state` 影子時 save/clear 皆 no-op
（:1274、:1301），事件只寫 `shadow_events` 表、不入正式 outbox
（:1687），universe／ticks／daily_stats／cycle_stats／heartbeats
皆 `if not shadow` 才寫，快照寫 `shadow-latest.json` 不碰
`latest.json`／heartbeat（:1899），delivery_recovery 影子跳過，
`maybe_daily_summary` 與 sender 在 shadow 擋下（:2008、:2227）。
既有測試 `test_shadow_no_formal_state`、
`test_fixture_without_live_is_shadow_isolated`、
`test_notify_disabled_blocks_legacy_outbox_and_shadow` 通過；新增
`test_shadow_leaves_formal_tables_and_snapshot_untouched` 逐表比對
alert_state／outbox／ticks／etf_universe／cycle_stats／heartbeats
與 latest.json 全不變。

本次發現並已修（影子污染正式 in-memory 告警狀態）：

- `_system_recovery` 原先在影子時先清 `_system_alert_active` 才
  return，影子成功一輪就吞掉正式的系統恢復通知。修法：影子直接
  return（:1811）。
- 覆蓋率 critical 時原先先設 `_coverage_alert_active=True` 再呼叫
  （影子會 return 的）`_maybe_system_alert`，影子一輪就抑制正式
  覆蓋率告警。修法：影子不設旗標（:1597 附近）。
- 影子抓取失敗原會計入 `consecutive_failures`、影子成功會歸零並
  更新 `last_fetch_ok_at`／`_last_payload_hash`／`_seen_times`／
  rotation cursor／`_coverage_detail`，其中 payload hash 污染會讓
  隨後同 payload 的正式輪次被判 identical 而不寫 ticks。修法：
  上述狀態只在正式輪次更新（:1437、:1460、:1479、:1489、:1583）；
  `fixture_mode` 每輪依 fetchers 重設，不殘留（:1399）；
  sender 被擋下時不再假裝更新 `sender_last_pump_at`（:2227）。
- 回歸測試 `test_shadow_does_not_pollute_system_alert_flags`、
  `test_shadow_failures_and_coverage_do_not_suppress_formal_alerts`、
  `test_shadow_payload_and_seen_times_do_not_poison_formal_cycle`。

剩餘風險：影子事件是「以正式 alert_state 為唯讀基準」計算的
（正式已鎖定的代號，影子不會再算 first_breach；影子 recovery
計數每輪從正式計數重算、可能在 shadow_events 重複出現）。這不
污染正式狀態，但解讀影子結果時要知道它不是獨立狀態機。
`last_cycle_started/finished_at`、`process_heartbeat_at` 等健康
用 in-memory 時間仍會被影子更新（不寫檔、影響僅健康顯示）。

## 3. 成交時間語意未確認（t 欄位）— 剩餘風險（設計取捨，非 Bug）

結論先講：**目前不會**因 t 語意未確認而禁止行情告警，這是刻意
設計，不是漏擋。

- `fetch_quotes` 把 t 標 `trade_time_semantics="unverified"`
  （:746）；`apply_verification`（:828）只在語意為
  `verified_trade` 時才做成交-iNAV 時間差（>60 秒→unverified
  不告警）與成交年齡檢查（:878）。語意 unverified 時，t 過舊
  只加診斷 issue（:896），只要 z 為當日成交價、iNAV 新鮮且
  e/f/g 一致，仍 `verified=True` 並告警；t 為未來時間戳則
  anomaly 擋下（:871）。
- 真正禁止告警的是 status 路徑：無報價／g 缺失→`unverified`、
  無成交→`no_trade`、o 代替 z→`unverified`，這些
  `alert_direction` 皆為 None 且狀態機要求 status ok＋verified
  （:1306）。既有測試 `test_06_partial_quote_failure`、
  `test_verified_trade_inav_diff_and_future`、
  `test_extreme_and_o_price_rejected` 通過。
- 新增 `test_unverified_semantics_does_not_block_but_unverified_status_does`
  把上述行為釘住：unverified 語意＋09:01 的舊 t 仍告警、
  status unverified 不告警、verified_trade 時間差過大不告警。

剩餘風險：真實來源的 t 語意未經官方確認前，成交時間新鮮度與
成交-iNAV 同步無法驗證，低流動性 ETF 可能以數十分鐘前的成交價
對當前 iNAV 告警（test_32 亦為此設計）。若要求「語意未確認即
禁止告警」，等於真實來源永遠不告警，需使用者決策並新增開關，
本次不擅自改。告警文案「已確認當日成交」指的是 z 證據，非 t。

## 4. 資料來源長時間失效後恢復 — VERIFIED_OK

- 失效路徑（:1435）：`source_error`、事件空清單、舊快照保留但
  明標 `source_state=source_error`＋`snapshot_age_seconds`，舊
  快照列永不重新告警（告警只處理本輪 evaluated）；alert_state
  鎖保留、recovery 計數不被失效輪次推進。系統告警在連續失敗
  ≥2 或資料年齡 >180 秒觸發、30 分鐘去重（:1783）；pending
  市場事件在 sender 依 TTL／跨日過期，不補送舊警報。
- 恢復路徑（:1458）：成功即歸零失敗計數、更新 last_fetch、
  系統恢復通知（覆蓋率告警未解除時延後）；恢復資料仍須通過
  evaluate 新鮮度（日期／未來戳／120-180-600 分級）與即時報價
  驗證，來源回傳舊 iNAV 時 delayed/stale 不告警；與失效前相同
  payload 也不會繞過新鮮度。Circuit breaker 開啟期間
  fetch_quotes 逐批失敗→unverified 不告警（:716）。
- 既有測試 `test_12_source_failure_snapshot`、
  `test_33_disconnect_and_recovery`、`test_07_total_quote_failure`
  通過；新增 `test_long_failure_stale_recovery_no_alert_fresh_reverified`
  覆蓋連續 5 輪失效（system_error 只一則、原市場事件過期未送）、
  stale 資料恢復不告警、fresh 驗證後恰一則 delivery_recovery、
  鎖保留不重複 first_breach。

剩餘風險：system_error 事件 TTL 6 小時，若 Telegram 同時長時間
故障，系統告警會過期、但恢復時仍會送 system_recovery（可能
出現「沒收到異常卻收到恢復」）。跨日失效時舊 alert_state 自然
失效、舊 outbox 跨日過期，屬預期。

## 5. SQLite 磁碟滿／備份還原／schema 遷移失敗 — 已修 1 項，其餘 VERIFIED_OK＋剩餘風險

- 磁碟滿：health 以 `disk_low` 讓 ready=false（:2107），既有
  `test_disk_low_health_not_ready` 通過。cycle 交易寫入失敗
  （OperationalError）會向上拋、連線關閉回滾，該輪事件與狀態
  一併回滾，磁碟恢復後下一輪重新評估生成，不會半寫入；
  serve loop 捕捉例外不死（:2756）。新增
  `test_disk_full_rollback_keeps_prior_data_and_integrity` 以
  `PRAGMA max_page_count` 在暫存 DB 模擬滿碟：寫入拋
  `database or disk is full`、回滾後舊資料與 integrity_check
  皆完好。`atomic_write_text` 寫 tmp 再 replace，滿碟時原
  快照不被截斷（test_25）。
- 備份還原：backup.sh（Backup API＋tmp＋integrity＋sha256／meta
  sidecar＋標籤備份不被保留政策刪）與 restore.sh（先驗
  integrity／checksum／schema 相容、pre-restore 保留、還原後
  驗證、失敗移回）原已完整。新增
  `test_backup_restore_scripts_roundtrip_and_rejections` 在暫存
  目錄實跑兩支腳本（SKIP_SYSTEMCTL=1）：還原成功且
  pre-restore 檔保留、損壞備份被拒且現行 DB 不動、
  schema 999 備份被相容閘門拒絕。
- 本次已修：程式內 `backup_db()`（--backup 入口）原直接寫目的
  檔、無 integrity 驗證，滿碟／中斷會留半成品且可能被
  rotate_backups 當最新備份。修法：寫 tmp、integrity_check
  通過才 `os.replace`、失敗清 tmp 與 sidecar（:1091）。
  回歸測試 `test_backup_db_atomic_integrity_no_tmp_left`。
- 遷移失敗：`migrate()`（:1000）欄位新增在交易內、失敗 rollback
  並 raise，schema_version 不會被標記為已遷移；Monitor 初始化
  失敗即啟動失敗（fail-closed）。新增
  `test_migration_failure_raises_and_old_data_usable`（outbox 為
  view 觸發失敗：raise、舊資料可讀、版本未標記）與
  `test_migration_adds_columns_preserving_outbox_row`
  （舊 schema 補欄位、既有 outbox 列保留、版本推進）。

剩餘風險：

- `migrate` 開頭 `executescript` 的建表 DDL 不在同一交易內，
  中途失敗會留下部分新表（皆 IF NOT EXISTS、重跑冪等，舊程式
  可忽略多餘表），但嚴格說不是全有全無。
- DB schema 比程式新時，server 本身不拒絕開啟（實測 schema 999
  仍可 open_db）；降版防護只在 update.sh／restore.sh。直接以舊
  程式開新 DB 的路徑（手動複製）無防護。
- 滿碟期間無法入列任何告警（含系統告警），只能靠 health
  ready=false 與外部 watchdog 發現；sender 若在 Telegram 已
  送達後因滿碟寫不回 sent，回收重送可能重複（同第 1 項）。
- 備份與 DB 同機同碟時，整碟故障同時失去兩者（部署層議題，
  見 KNOWN_LIMITATIONS 單機無高可用）。

## 6. update.sh 更新失敗回復 — 已修（config／unit／維護旗標／notify 閘門）

原已正確的部分：ref 白名單與解析成完整 commit、目標 config
安全閘門、DB schema 比目標新拒降版、停機前備份（pre-update
標籤）＋暫存目錄 py_compile／selftest、停機後失敗
`compatible_rollback`（DB 已遷移先還原備份再啟舊版、無備份
寧可不啟動）、健康＋VERSION＋deployed-commit 三重驗證、
idempotent 重跑、flock 防並行。REVIEW_REPORT P0-3 已述。

本次在暫存目錄模擬（temp git repo 舊→新 commit、temp
APP/DATA/BACKUP、SKIP_SYSTEMCTL=1、loopback 假 health、fake
sleep 縮短等待）發現並已修：

- **回復不完整：現場 config 被舊 commit 預設值覆蓋**。更新前
  config 有備份，但 rollback 同步的是舊 commit 的 config，
  現場調整（如 cooldown 45）遺失。修法：rollback 以
  CONFIG_BACKUP 精確回復（update.sh:372）。
- **systemd unit 換新後 rollback 不回復**。修法：安裝新 unit
  前備份舊 unit（:421），rollback 還原並 daemon-reload（:377；
  此路徑需 systemctl，暫存模擬 SKIP_SYSTEMCTL 未實跑，僅
  bash -n 與邏輯檢查）。
- **維護旗標太早移除**：原在啟動後、健康驗證前就移除，
  watchdog 可能在驗證／回復期間擅自重啟。修法：旗標保留到
  健康＋版本驗證通過後（:497），rollback 內亦移除。
- **目標 config 閘門漏 notify_enabled**：目標 config 若
  notify=true 可直接部署、補發遺留 outbox。修法：閘門新增
  notify 檢查，`ETF_ALLOW_NOTIFY=1` 才放行（:186）；
  install-oracle.sh 來源與既有 config 檢查同步補上。
- 回歸測試 `test_update_health_failure_rolls_back_program_config_and_db`
  （health 回舊版號→更新失敗：程式／現場 config／deployed-commit／
  repo HEAD／DB marker 全回復、pre-update 備份存在）與
  `test_update_success_and_notify_gate`（成功更新完整切換；
  notify=true 目標被拒且現場未動）。

剩餘風險：正式主機 systemctl 路徑（停／啟、unit 安裝、watchdog
互動）無真機未實測；成功更新仍以目標 config 同步覆蓋現場
config（設計如此，更新前備份保留於 BACKUP_DIR，需人工比對
回復現場調整）；首次部署無 DB 時若新版已建新 schema DB 後
健康失敗且 schema 比舊版新，rollback 因無備份會拒絕啟動並
要求人工處理（安全優先、非自動完整回復）；env 檔內的
`LIVE_FETCH_ENABLED=1` 等覆寫不在 update 閘門檢查範圍
（env 只記 checksum 不修改，屬部署者責任）。

## 7. Oracle 重複建立主機及孤兒磁碟 — 已修（並行競態），其餘 VERIFIED_OK＋剩餘風險

只讀不改運行版 `~/workspace/etf-v2.1/oracle-retry/`、未執行它；
修復只進 v2.2 版 `oracle-retry/launch_retry.py`，**同步到運行版
前不生效**（兩檔目前 diff 不同）。

原已正確的部分：免費 Shape 白名單在任何 API 前斷言
（launch_retry.py:106）；state.json 存在即短路；同名檢查在
launch 前與回應遺失後各一次（:250、:337 流程內）；opc-retry-token
持久化、未知結果重用、容量拒絕輪替、24 小時 TTL（:181）；
429／5xx 有界退避、容量立即 exit 2；孤兒 Boot Volume 只警告
不自動刪（:256）；日誌遮蔽 OCID／不記 token 與金鑰。既有 mock
16 項全過（含 lost-response 同輪／次輪同名找回、token 穩定、
白名單、孤兒警告）。

本次發現並已修：

- **並行競態可重複建立**：原無任何鎖，兩個排程重疊執行時可
  同時通過同名檢查（都看到不存在）、各自產生不同 retry token
  並各 launch 一台。修法：`run()` 全程持有
  `state.json.lock` 的 flock（:317），第二個並行執行不打任何
  API 直接 exit 2 等下一排程；程序崩潰自動釋放。回歸測試
  `test_concurrent_runner_blocked_by_lock_no_duplicate_launch`。
- **多台同名已存在時無警告**：原只取第一台寫 state。修法：
  >1 台時 log WARNING 要求人工清理、仍不新建（:363）。
  回歸測試 `test_multiple_existing_warns_and_never_launches`。

剩餘風險：state.json 存在即永遠短路——主機被外部終止後不會
自動重建，需人工刪 state；同名檢查只查 tenancy 根 compartment
與單一 AD 的孤兒磁碟，其他 compartment／AD 的同名主機或孤兒
磁碟看不到；孤兒檢查只在成功／已存在路徑執行，容量失敗輪次
產生的孤兒要等成功後才警告，且只認 AVAILABLE 狀態；token
TTL 24 小時後若結果仍未知且同名查不到（最終一致性異常），
新 token 理論上可再建一台。真實 API 行為未驗證（容量未開成）。

## 8. 真實行情擷取與正式通知開關安全預設 — 已修（env kill switch＋部署閘門）

原已正確的部分：

- `v2/config.json`：live_fetch_enabled=false（:29）、
  notify_enabled=false（:47）、shadow／test_notify／delayed
  皆 false；程式預設 live=False、notify=None 繼承 live
  （DEFAULT_CONFIG，effective_notify :212），無 config 檔時
  兩者皆關。非 bool 值在 validate_config 強制 False（:330）。
- 守衛涵蓋：`_require_live` 擋 fetch_all_etf／fetch_quotes
  （:651、:657、:701），`HttpClient.get_json` 本身再擋（:596），
  fetch_holidays 未授權只用 fallback（:374），run_cycle 未授權
  且無 fixture 直接回 live_fetch_disabled（:1421），fixture
  未授權強制 shadow 隔離，sender／daily summary／test-notify
  皆查 effective_notify＋shadow（:2227、:2008、:2651）。
  既有 `test_live_fetch_false_no_network_any_entry` 以 mock
  urlopen 零呼叫證明；新增
  `test_all_network_entries_blocked_when_disabled` 擴及
  get_json 直呼與 sender，並以
  `test_shipped_and_program_defaults_are_safe` 釘住出貨預設。

本次發現並已修：

- **env kill switch 不對稱**：`LIVE_FETCH_ENABLED=0/false/no`
  原不生效（config 為 true 時關不掉），且值大小寫敏感
  （`FALSE`／`No` 被忽略）。修法：兩開關皆 strip＋lower 後
  雙向解析，明確 0/false/no 覆寫 config 為關（:334、:343）。
  回歸測試 `test_env_kill_switch_disables_live_and_notify`。
- **部署閘門漏 notify**：update.sh／install-oracle.sh 原只查
  live_fetch 與 host，notify=true 的 config 可被部署。已補
  （見第 6 項）。

剩餘風險：

- `telegram_send_once` 本身不查開關（:2155），靠呼叫端
  （sender、test-notify）守衛；未來新增呼叫端若忘記守衛可
  直接送出。建議日後把守衛下沉或加 cfg 參數，本次未改介面。
- 測試注入路徑可繞過：HttpClient 注入 opener、run_cycle 注入
  fetchers 時不查 live（fixture 未授權強制 shadow 是其防線；
  live=true＋fetchers 則會寫正式狀態，僅供測試，正式入口
  main/serve 不注入）。
- notify=None 繼承 live 的程式預設：若 config 檔遺失
  notify_enabled 鍵且以 env 開 live，通知會一併開啟；出貨
  config 明確 false 不受影響，但刪鍵即失去獨立開關。
- main 分支舊排程（monitor.yml 等）仍可能自動擷取，屬
  REVIEW_REPORT P0-1／P0-4 程序面剩餘風險，未經同意未停用，
  本次未觸碰。

## 本次新增／修改檔案

- 新增：`v2/tests/test_risk_recheck.py`（21 項）、本文件
  `v2/RISK_RECHECK.md`。
- 修改：`v2/server.py`（第 1、2、5、8 項修復）、
  `v2/scripts/update.sh`（第 6、8 項）、
  `v2/scripts/install-oracle.sh`（第 8 項）、
  `oracle-retry/launch_retry.py`（第 7 項；運行版未同步）。
- 未改：`v2/config.json`（開關維持 false）、main、GitHub、
  運行版 oracle-retry。
