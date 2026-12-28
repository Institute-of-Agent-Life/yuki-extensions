# Linux 環境與終端

`source.lock.json` 逐檔記錄 Yuki 主線的 Manager、Unix socket 用戶端、Supervisor、工作區和原始測試。舊版 `deploy/env/manager-source.zip` 僅供舊準備案例追溯。新版驗證以鎖檔列出的程式和隔離資料目錄為準。

在 win Docker 共用建置槽內，使用 `python ci/check.py EXT-020 --out <新目錄>`。測試經由真實 Unix socket 重試原操作，並用 Linux PTY 檢查輸入、工作目錄、逾時、檔案和退出狀態。測試中的 Manager 使用獨立 SQLite 和受控排程，實際 execd、Host 工作收尾及 Connector 聯驗另列在回條。

個人命令密鑰僅適用於本人授權的 Yuki 本機命令。測試只產生合成值，透過單次標準輸入傳給 Supervisor。輸出遮蔽只涵蓋原值和 PTY 換行，無法遮蔽程式另寫進檔案、重新編碼或送往其他位置的資料。
