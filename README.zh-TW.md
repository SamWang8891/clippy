<div align="center">

<img src="logo/logo.png" alt="Logo" width="100">

# Clippy

<img src="https://img.shields.io/badge/Version-v2.2.2-green">

一個讓使用者能透過安全、加密的的方式，即時分享文字與檔案的網頁應用程式。

[Link for English version](README.md)

</div>

---

## 目錄 📖

- [特點 ✨](#特點-)
- [截圖 📸](#截圖-)
- [用法 🚀](#用法-)
    - [安裝 ⚙️](#安裝-)
- [本地開發 🛠](#本地開發-)
    - [本地執行 🚧](#本地執行-)
    - [使用 Docker 建構 🐳](#使用-docker-建構-)
- [備註 📝](#備註-)
    - [已知的bug 🐛](#已知的bug-)
- [問題 / Bugs? 🙋‍♀️](#問題--bugs-)

---

## 特點 ✨

厭倦了在不同電腦間傳輸文字或檔案嗎？試試這個剪貼工具！

- **基於連線階段 (Session) 的分享**：輸入 ID 後按下 Connect，由伺服器判斷要加入或建立：ID 已存在就加入，未被使用就以該 ID 建立，留空則以伺服器產生的 ID 建立。每個位址（IPv6 以 /64 計）每 15 秒最多建立 3 個連線（`CREATE_RATE_LIMIT`、`CREATE_RATE_WINDOW_SECONDS`），加入不受限制。若前面有自己的 proxy，image 預設相信所有內網位址送來的 `X-Forwarded-For`；proxy 使用公網位址時（例如 Cloudflare），或想縮小信任範圍時，請用 `REAL_IP_FROM` 指定 proxy 的位址。`TRUSTED_PROXIES` 則用於不搭配內建 nginx、直接執行後端的情況。伺服器自動產生的 ID 不會出現 `i`、`o`、`e`、`0`、`1`，避免唸出來或用眼睛抄寫時認錯；自行指定則 `a-z0-9` 皆可使用。ID 欄位為密碼輸入框，讓作業系統在聚焦時自動切離中文輸入法，但輸入內容仍然可見；貼上分享連結時只會留下其中的 ID。
- **公開 Clippy**：QR Code 旁的鎖頭決定連線是否列在首頁上，預設為私人（需要 ID 才能加入）。鎖頭右側的鉛筆決定誰能修改內容：預設只有主持人，也可以開放給所有成員。只有主持人能修改時，curl 上傳會被拒絕，主持人離線時席位也不會轉移給他人。首頁會顯示最新的 5 個公開連線，包含名稱、ID、建立時間與最後更新時間，並透過 WebSocket 即時顯示與隱藏。
- **加密傳輸**：每個連線階段使用一把由連線 ID 透過 SHA-256 衍生的 256 位元 AES-GCM 金鑰，所有文字與檔案在離開瀏覽器前皆會在用戶端加密；伺服器僅儲存密文（伺服器同時持有 ID，因此並非嚴格的端對端加密）。
- **即時協作**：當其他使用者建立區塊時，您能立即看到它們出現。
- **檔案上傳**：支援小檔案上傳。也可以直接把一個或多個檔案拖曳到連線頁面的任一處，不必先開啟新增區塊就會自動上傳。
- **圖片預覽**：上傳的圖片會在瀏覽器中解密並顯示縮圖。
- **Curl 上傳**：透過終端機上傳文字或檔案，主持人可針對每個連線啟用/停用此功能。只有開放所有人編輯時才能使用：鉛筆未開時開啟它，會先詢問是否開放編輯；關閉鉛筆時會先提醒，curl 也會一併關閉。
  ```bash
  curl -d 'hello' https://your-host/u/SESSION_ID
  curl -F f=@file.txt https://your-host/u/SESSION_ID
  ```
- **Raw 連結**：產生公開短連結，與任何人分享解密後的文字或檔案（例如 `https://your-host/r/SESSION_ID/CODE`）
- **使用者管理**：
    - 自訂或隨機使用者名稱，名稱會記錄在 local storage 中並於下次沿用；在連線中點擊左上角自己的名字即可改名
    - 主持人 (Host) 可轉移權限給其他使用者
    - 主持人可控制是否允許新使用者加入
- **連線持久性**：連線將保持啟用，直到主持人銷毀或閒置 1 小時後自動結束。連線過期或被銷毀時，頁面會直接返回首頁，不再停在警告視窗上。
- **區塊系統**：新增、編輯與刪除文字或檔案區塊，操作方式類似 Jupyter notebooks；拖曳區塊最右側的把手即可調整順序（聚焦把手時也能用方向鍵移動）。刪除、移動或編輯後 10 秒內可按 Cmd/Ctrl+Z（觸控裝置則用底部的 Undo 列）復原；每復原一步會再保留 5 秒，可以連續往回復原多步。

---

## 截圖 📸

<img src="readme-image/1.png" width="600" alt="Screenshot 1">
<img src="readme-image/2.png" width="600" alt="Screenshot 2">
<img src="readme-image/3.png" width="600" alt="Screenshot 3">

---

## 用法 🚀

### 安裝 ⚙️

需要 Docker 和 Docker Compose。

```bash
mkdir clippy && cd clippy
curl -fsSL https://raw.githubusercontent.com/SamWang8891/clippy/main/docker-compose.prod.yaml -o docker-compose.prod.yaml
curl -fsSL https://raw.githubusercontent.com/SamWang8891/clippy/main/setup.sh -o setup.sh
bash setup.sh
```

腳本會引導你設定 URL、連接埠、上傳大小限制和連線 ID 長度，然後啟動服務。

除了 `http://localhost` 以外，Clippy 都必須透過 HTTPS 提供服務（例如在前面架設反向代理），因為瀏覽器只在安全環境下開放它所需的加密功能。

若要從原始碼建構，請參考 [本地開發](#本地開發-)。

---

## 本地開發 🛠

### 事前準備 ✅

- Node >= 22.20.0
- Python >= 3.12

### 檔案結構 🗄

- **前端:** Vite + React，位於 `frontend/`。
- **後端:** Python FastAPI，位於 `backend/`。

### 本地執行 🚧

在兩個終端機分別執行前端和後端，支援即時重載：

```bash
# 終端機 1：後端
cd backend
cp .env.example .env
pip install -r requirements.txt  # 或：uv sync
python app.py

# 終端機 2：前端
cd frontend
npm install
npm run dev
```

Vite 開發伺服器會自動將 `/api`、`/ws`、`/r/` 和 `/u/` 代理到後端 `localhost:8123`。

FastAPI 說明文件位於 `http://localhost:8123/api/v2/docs`。

注意：開發時您可能需要在 `backend/.env` 中設定 `ALLOWED_ORIGINS=*`。

### 使用 Docker 建構 🐳

在本地建構並執行完整的 Docker 映像：

```bash
docker build -t clippy .
docker run -p 8080:80 --env-file backend/.env clippy
```

---

## 備註 📝

### 已知的bug 🐛

- 目前沒有。

---

## 問題 / Bugs? 🙋‍♀️

遇到問題或 Bug 嗎？歡迎在 Issues 回報並提交 Pull Requests，但在開始寫 PR 之前，請先開啟一個 Issue 進行討論。如要 PR，請設定目標為 dev 分支。