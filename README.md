# 净印 ClearMark · 免签名苹果快捷指令 & Web App 自动去水印工具

完全无需苹果开发者证书、无需自签 `.ipa`、永不过期！同时支持：

1. **国内 5 大平台无水印链接解析**：抖音、小红书、快手、微博、B站（自动提取分享文案中的链接，支持无水印视频与整套高清图集，并自带安全代理下载彻底规避防盗链 403）。
2. **本地图片/视频自动去水印**：
   - **图片**：OpenCV Telea 智能擦除修复（无 OpenCV 时自动降级 Pillow 边缘插值）、柔和羽化模糊、无损边缘裁切，并预留开源 AI 模型 [IOPaint (LaMa)](https://github.com/Sanster/IOPaint) 接入。
   - **视频**：FFmpeg `delogo` 消除水印、局部羽化模糊、无损裁边导出（自动保留音频并输出 iPhone 原生兼容 MP4）。
3. **双端免签使用**：
   - **苹果「快捷指令」**：2 分钟搭建二合一自动指令，支持“轻点背面两下”和“分享菜单一键批量保存”（详见 [SHORTCUT_GUIDE.md](./SHORTCUT_GUIDE.md)）。
   - **iPhone 免签 Web App (PWA)**：Safari 打开服务首页点「添加到主屏幕」，支持手指直接在图片/视频上拖动红框精准去水印。

---

## 一、运行方式（任选其一）

### 方式 A：在当前 Windows 电脑上一键启动（家里同一 Wi-Fi 下 iPhone 直接连，0 成本）

1. 如果需要处理**本地视频去水印**，先在 PowerShell 安装一次 FFmpeg（只需装一次）：
   ```powershell
   winget install Gyan.FFmpeg
   ```
   *(若只用链接解析和图片去水印，可跳过此步)*
2. 在本项目目录双击或运行：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\start.ps1
   ```
3. 终端会直接打印出类似 `http://192.168.x.x:8000` 的局域网地址：
   - 用 iPhone Safari 打开该地址即可体验免签 Web App；
   - 按 [SHORTCUT_GUIDE.md](./SHORTCUT_GUIDE.md) 把该地址填入「快捷指令」即可全自动运行。

### 方式 B：免费部署到公网云平台（出门用 5G 随时随地去水印，内置 FFmpeg）

项目已内置 `Dockerfile` 和 `render.yaml`，支持一键部署到 Render / Zeabur / Railway / 自有云服务器：

1. 将本目录代码上传到你的 GitHub 仓库（公开或私有均可）。
2. 打开 [Render](https://render.com) → 点击 **New +** → **Blueprint** → 选择刚上传的仓库 → 自动识别 `render.yaml` 并免费构建（已自动包含 FFmpeg + OpenCV）。
3. 部署完成后会获得一个 `https://xxx.onrender.com` 网址，将其填入快捷指令或用 Safari 添加到主屏幕即可随时使用。

---

## 二、可选环境变量配置

| 变量名 | 说明 | 是否必填 |
| :--- | :--- | :--- |
| `CLEARMARK_API_TOKEN` | 自定义访问密码；设置后需在快捷指令请求头添加 `X-API-Token` | 否 |
| `UPSTREAM_PARSE_API` | 备用第三方解析接口 URL（如 `https://api.example.com/parse?url={url}`），当平台临时风控时自动兜底 | 否 |
| `IOPAINT_URL` | 自建开源 IOPaint (LaMa) AI 修复服务地址（如 `http://127.0.0.1:8080`），开启后支持 `mode=ai` 深度无痕擦除 | 否 |

---

## 三、核心 API 接口一览

- `GET /health`：检查服务状态、OpenCV/FFmpeg 能力
- `POST /api/parse`：传入 `{"text": "分享文案或链接"}`，返回统一 `download_urls` 代理下载列表
- `GET /api/proxy/{token}`：带平台 Referer 的安全短时媒体代理下载
- `POST /api/remove-media-watermark`：自动识别图片/视频的统一去水印接口（专为苹果快捷指令设计）
- `POST /api/remove-image-watermark`：图片去水印接口（`mode`: `inpaint` / `blur` / `crop` / `ai`）
- `POST /api/remove-video-watermark`：视频去水印接口（`mode`: `delogo` / `blur` / `crop`）
