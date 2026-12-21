<!-- lang: zh-TW -->
# Model Delivery Control Plane

**讓模型通過交付證據門檻，再取得流量。**

MDCP 是可在 Windows 本機執行的模型交付參考實作：使用 PostgreSQL 保存
部署狀態與請求證據，由 HTTP router 將請求送到兩個真正執行 CPU ONNX 推論的
predictor。它示範 shadow、10% deterministic canary、明確升版、故障回滾與重啟恢復。

模型是兩個小型合成測試 fixture。這個專案展示交付可靠性與證據管理，
不把合成測試結果當成模型品質提升或正式環境部署成果。

## 先看兩種故障如何處理

| [2026-11-03 本機演練](../docs/delivery/local-results.md) | 本次實測紀錄 | 系統決定 |
|---|---|---|
| 注入候選服務逾時 | 客戶端收到 4 筆 HTTP 504，資料庫記錄 4 次逾時 | 自動回滾 |
| 後端收到請求後，路由程序中斷 | 1 筆請求缺少最終結果，無法判定成敗 | 標記 `UNKNOWN`，暫停升版 |

控制層收到本輪候選服務的[一筆逾時回報](../tests/delivery/test_control.py#L395-L418)就會回滾，即使其他請求還在處理中。若觀察期結束時仍有結果缺漏，且沒有已確認的失敗，系統會[暫停升版](../src/mdcp/delivery/store.py#L183-L217)。

[交付演練](../docs/delivery/local-lab.md)涵蓋八個端到端案例。故障案例通過，表示系統按預期處理了故障。

根目錄的 [README](../README.md) 保留較早的離線里程碑。下方 `reviewer-demo.py` 只核對三個離線案例，不會啟動交付服務。

## 實作與操作指南

- [實際驗證結果與失敗紀錄摘要](../docs/delivery/local-results.md)
- [本機啟動、demo、停止與恢復操作](../docs/delivery/local-lab.md)
- [交付模組原始碼](../src/mdcp/delivery)與[對應測試](../tests/delivery)

## 已實作的交付流程

```mermaid
flowchart LR
    Operator[版本與冪等命令] --> Control[Control service]
    Control --> DB[(PostgreSQL 狀態與證據)]
    Client[請求] --> Router[HTTP router]
    Router -->|先持久化 admission| Control
    Router --> Stable[Stable CPU ONNX]
    Router --> Candidate[Candidate CPU ONNX]
    Router -->|回報 terminal outcome| Control
```

| 階段／情境 | 系統行為 |
|---|---|
| Shadow | 回傳 stable 結果，複製請求到 candidate；限制背景工作的並行數 |
| Canary | 依 request ID 的 SHA256 分桶，100 個桶中選 10 個送到 candidate |
| 升版 | 完整觀察窗口與足夠成功樣本皆通過，才允許明確的 promote 命令 |
| Candidate 失敗 | 保留錯誤／逾時的真實結果並自動回滾，不用 stable 重試掩蓋失敗 |
| 證據不足、遺失或 shadow 丟棄 | 標記 UNKNOWN 並暫停，不當成成功升版 |
| 程序重啟 | 恢復已提交的 production 狀態；進行中的觀察保守暫停 |

核心工程取捨包括：交易式狀態與 audit、樂觀 revision 檢查、冪等命令、
發送前的持久化授權、不可覆寫的 terminal outcome，以及從取得路由開始計時的短 lease。

## 可核對的結果

以下是 **2026-11-03 的已完成驗證**，不是未來環境的保證：

| 驗證範圍 | 結果與來源 |
|---|---|
| 本機完整測試，含真正 PostgreSQL 控制層 | 1,722 passed／15 skipped；[本機結果](../docs/delivery/local-results.md) |
| 獨立端到端測試 | 8 passed：升版、實際程序終止、HTTP 錯誤／逾時、shadow 飽和、遺失回報及重啟恢復 |
| GitHub Windows Portfolio CI | 1,704 passed／33 skipped；[已完成 run](https://github.com/kuotunyu/model-delivery-control-plane/actions/runs/41516945740) |
| GitHub Linux publication smoke | 96 passed；同一 run，範圍限文件／證據驗證，不代表交付系統已跨平台驗收 |

GitHub CI 不會啟動交付實驗的 PostgreSQL 或 E2E，因此不能拿遠端綠燈替代
本機整合測試。Windows CI 有一則 ONNX Runtime 對 Server 2025 名稱的支援提示，
該次測試仍通過。本機原始 run logs、資料庫匯出與憑證不公開；結果摘要是作者的
本機驗證紀錄，不是可下載的完整原始證據包。

## 在本機查看

根目錄只保留歷史環境供核對。若看到 uv 版本限制 <0，請在新的 PowerShell 視窗使用下方指定的 environments/reviewer，不要調降 uv 或移除限制。舊 predictor 映像也已限制建置。這些限制用於防止誤操作，無法攔截自行複製鎖檔或略過設定的指令。

在 Windows 準備 Python 3.12、uv 和 Git，使用保留完整歷史的 `git clone`。
離線驗證會[核對歷史提交和證據檔](../scripts/verify-public-release.py#L338-L377)，
下載 ZIP 或缺少這些提交的淺層複製無法通過。請在專案根目錄開啟 PowerShell。

```powershell
$env:PYTHONPATH = (Resolve-Path ./src).Path
uv sync --project environments/reviewer --locked --group ml --python 3.12

# 舊版離線證據的快速檢查，不啟動服務
uv run --no-sync --project environments/reviewer python scripts/reviewer-demo.py --repository-root .
```

看到 `MDCP_REVIEWER_DEMO_PASS cases=3 repository_mutations=0` 即完成離線檢查。
若要另跑八個交付案例，請啟動 Docker Desktop 的 Linux engine，確認沒有執行中的實驗，
再沿用同一個 PowerShell 視窗執行下列指令。

```powershell
uv run --no-sync --project environments/reviewer python scripts/delivery-lab.py demo
uv run --no-sync --project environments/reviewer python scripts/delivery-lab.py stop
```

demo 包含刻意注入的故障，會建立專用容器與本機資料；停止時保留 volume 與紀錄。
第一次安裝依賴或取得映像需要網路。詳細操作與故障保留方式見
[操作指南](../docs/delivery/local-lab.md)。

## 驗證邊界與已知限制

- 驗收使用完整 **30 秒觀察窗口、至少 10 個 candidate 成功樣本**；canary burst
  為 4 個並行 client。1 秒請求／控制期限與 2 秒 lease 未放寬。
- 沒有證明預設 10 秒窗口在相同負載下通過；較高負載曾出現安全拒絕與暫停。
  另有一次孤立控制回報逾時，根因仍未確認，失敗結果保留於本機紀錄。
- 支援可信任本機、單一 control／router；public router 僅綁 loopback。
  不宣稱網際網路服務安全、HA、正式容量 SLO、連續 24 小時穩定或 production readiness。
- request ID 由 client 提供，分桶不代表對惡意輸入無偏的隨機分流。
- 這次沒有訓練新模型、執行 H2、發布模型映像或部署外部服務。

## 歷史成果與可展示能力

較早的工作包括 workload contract、內容定址的 serving identity、離線 artifact／bundle
驗證、時序資料隔離與專用 formal worker。歷史 source identity、benchmark 與封存證據保留。

[根目錄 README](../README.md)及其[舊架構文件](../docs/architecture.md)是原先已封存
offline milestone 的展示面；其中的 Designed only 與當時的 publication 狀態屬於
歷史紀錄。**目前的交付實作與驗證範圍以本頁及 delivery 文件為準。**

這個專案適合展示 ML／AI 工程中的模型服務交付、可靠性、測試設計與失敗分析。
具體 workload 是合成 bike-demand regression fixture；沒有宣稱已完成 CV 或 LLM workload。

程式碼採 [MIT License](../LICENSE)。第三方套件與其他材料保留各自授權。

[回滾時間核對](../docs/delivery/rollback-timing.md) 說明第一筆失敗觸發回滾後，為何仍會看到其他逾時結果。
