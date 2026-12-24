# KunResearch

一个运行在 Windows 本地的轻量级、零日志、隐私优先的 **科研论文 + AI 资讯 + GitHub 热点 + 学术雷达 + 私人提醒** 一体化 AI 助手（v4）。

> **开源说明**：项目已彻底解耦个人配置与凭证。克隆仓库后，你可以接入**自己的钉钉（或飞书 / 企微 / Telegram / Discord）**、**自己的 OpenAI API Key**，并在本地 `profile.json` 中自由定制你的**研究课题、论文关键词、基线方法、关注作者、关注仓库、关注顶会、资讯源与模型组合**。

---

## 核心特性（v4）

- **双轨推送体系**
  - **轨道 A（即时速报）**
    - **P0 额度重置预告**：监控 `codex-resets.com/mcp`（含 `/zh-CN` 回退）的 `scheduled_reset` / `active_watch` 以及 Google News RSS / HN 48h 线索，**仅提醒未来即将重置的预告**，已完成重置不打扰，绕过 P1 日上限与冷却。
    - **P1 高价值快报**：AI 重大动态（**严格校验 ≤ 24 小时内**）、GitHub 爆火/课题高契合仓库、S 级契合论文（标明发表时间，优先近 2 年尤其是新发表），采用「本地规则初筛 + 轻量模型打分」两级漏斗，支持合并发送、15 分钟冷却、每日上限与可选免打扰。
    - **学术 & 代码雷达**：
      - **引用雷达 & 大牛作者追踪**（OpenAlex 免费 API）：监控核心基线论文的新引用与关注作者的新作。
      - **仓库 Release Watch & 催代码雷达**：追踪关键开源库新版本发布；对 `Code coming soon` 论文自动巡检开源仓库上线。
      - **顶会 DDL 自动提醒**（`ccfddl`）：截稿前 `30 / 7 / 1` 天自动提醒，并支持 **OpenReview v2** 实时检索。
  - **轨道 B（常规周期汇总 + 漏跑补发 + 周报）**
    - 每天 `09:30` AI 资讯日报（严格 24h 内 + 标注发布时间）、`10:00` 科研论文日报（标注发表时间 + 优先近 2 年新发表）、每 `3` 天 `10:30` GitHub 热点专项汇报、**每周日 `20:00` 周度趋势综述**；共享指纹去重，开机晚于计划时间自动补发。
- **双向交互、科研写作快捷指令 & 个人提醒**
  - **链接即分析（纯内存，绝不落盘）**：arXiv 链接/ID（优先 `/html/<id>`，回退 `BytesIO` PDF 流）、GitHub 仓库（读取 `README`）、**YouTube 视频链接（提取字幕带时间戳总结）**、**任意技术博客/项目主页（抽取正文总结）**。
  - **科研快捷指令**：一键规范 **BibTeX**、**多篇论文横向对比表格**（2–3 篇 arXiv 链接或 `对比第 1 篇和第 3 篇`）、**模拟顶会审稿**（`审稿：` + 草稿）。
  - **正负反馈闭环**：回复 `赞第 2 篇` / `少推第 3 条` / `偏好关键词 xxx` / `屏蔽关键词 xxx`，动态调权越用越准。
  - **自然语言定时提醒**：`2小时后提醒我看训练`、`明天下午3点半提醒我组会`、`查看提醒`、`取消提醒 1`。
  - **通用联网搜索 & 群聊协作**：OpenAI Responses API 原生 `web_search`（DuckDuckGo HTML 回退）；支持一键 `@机器人 绑定本群推送` / `同时推送本群和私聊`，并支持群访客权限隔离、独立日额度与会话隔离。
- **多通知通道插件化 (`notifiers/`)**
  - 主交互为钉钉 Stream；主动推送支持插件式广播到 **钉钉 / 飞书 Webhook / 企业微信 Webhook / Telegram Bot / Discord Webhook**。
- **三层模型路由（兼顾质量与预算）**
  - `fast`：打分、重置预告判定、自然语言意图路由、时间解析
  - `standard`：常规日报、周报、检索整理、网页/视频总结、普通自由对话
  - `pro`：arXiv 全文审稿级深度精读、多篇横向对比、模拟审稿（独立每日熔断保护）
- **严格隐私与轻量留存**
  - 凭证优先存 **Windows 凭据管理器**（`keyring`），若 `pythonw.exe` 读取受限自动回退当前用户 DPAPI 加密文件 `.secrets.dpapi`。
  - **零 PDF 落盘、零日报全文落盘、零聊天记录落盘、零 `.log` 日志文件**；仅保留轻量 `state.json`（原子写 + TTL 自动清理）。

---

## 快速开始（Windows）

### 1. 环境准备
- Windows 10 / 11 + Python `3.10+`（推荐官方 Python 3.11）
- 一个你自己的 OpenAI API Key（支持任意 OpenAI 兼容端点）
- 可选：本地 HTTP/SOCKS5 代理（海外直连可将 `use_proxy` 设为 `false`）
- 可选：只读 GitHub Token、OpenAlex API Key、飞书/企微/Telegram/Discord 推送凭据

### 2. 克隆仓库并安装依赖
```powershell
git clone https://github.com/javis6497/KunResearch.git
cd KunResearch
python -m venv venv
.\venv\Scripts\python.exe -m pip install --upgrade pip
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 3. 创建你自己的钉钉机器人（Stream 模式）
1. 登录 [钉钉开放平台](https://open-dev.dingtalk.com/) → **应用开发** → **企业内部应用** → 创建应用。
2. 在 **应用能力 → 机器人** 中开启机器人配置，消息接收模式选择 **Stream 模式**。
3. 在 **权限管理** 中确认已开通机器人单聊/群聊发消息权限，并**发布应用版本**。
4. 记录 `Client ID`、`Client Secret`、`RobotCode` 及你的 `UserId`（`staffId`）。

### 4. 自定义你的配置档案 (`profile.json`)
```powershell
Copy-Item profile.example.json profile.json
```
编辑 `profile.json`（已 `.gitignore`，绝不上传 GitHub）：
- `use_proxy` / `proxy_url`：代理配置（海外直连设 `use_proxy: false`）
- `group_chat`：控制是否允许群内其他成员对话（默认 `allow_guests: false`）、访客日额度与是否允许访客用 `pro`
- `web_search`：通用联网搜索开关与通道（`openai` / `duckduckgo`）
- `notifiers.enabled`：启用的主动推送通道列表，例如 `["dingtalk"]` 或 `["dingtalk", "feishu", "telegram"]`
- `models`：`fast` / `standard` / `pro` 三层模型名
- `watches`：`papers`（引用雷达基线论文）、`authors`（关注作者）、`repos`（Release Watch 仓库）、`conferences`（顶会 DDL 列表）
- `weekly_report`：每周趋势综述开关、星期几（`0`=周一 … `6`=周日）与时间
- `research` / `keywords` / `queries`：你的研究方向、基线、精读维度、S/A 级关键词及 RSS/arXiv/GitHub 短查询（GitHub 单条 query 需 `≤ 5` 个 `AND/OR/NOT` 运算符、`≤ 256` 字符）

### 5. 安全录入凭证（不回显、不落明文）
```powershell
.\venv\Scripts\python.exe setup_secrets.py
```
隐藏录入 OpenAI Key、钉钉 4 项凭证及可选 GitHub / OpenAlex / 其他通知通道凭据，自动验证 `pythonw.exe` 读取兼容性并列出账户可用模型。

### 6. 前台调试 & 开机静默常驻
- 前台控制台调试（不写 `.log`）：双击 `debug_run.cmd`
- 注册登录后静默自启（延迟 45s，`pythonw.exe`）：
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\setup_autostart.ps1
  Start-ScheduledTask -TaskName "KunResearchAssistant"
  ```
- 一键停用并卸载：
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\uninstall_autostart.ps1
  ```

---

## 常见指令速查
- **基础与状态**：`状态` / `现在几点` / `清空对话`
- **手动触发**：`总结一下最新的 AI 资讯` / `跑一下今天论文` / `看看最近 GitHub 热点` / `生成本周周报` / `查一下现在有没有 reset`
- **按需检索**：`去 GitHub 搜 xx` / `帮我搜 xx 论文` / `查 OpenReview xx` / 任意联网提问（自动触发 `web_search`）
- **科研工具**：`深度精读第 2 篇` / `对比第 1 篇和第 3 篇`（或一次贴 2–3 个 arXiv 链接） / `给第 2 篇 BibTeX` / `审稿：<草稿内容>`
- **链接总结**：直接发 arXiv / GitHub / YouTube / 技术博客链接
- **雷达与关注**：`查引用雷达` / `关注论文 xxx` / `关注作者 xxx` / `关注仓库 owner/repo` / `盯一下第 2 篇的代码` / `近期截稿` / `查看关注列表`
- **偏好反馈**：`赞第 2 篇` / `少推第 3 条` / `偏好关键词 xxx` / `屏蔽关键词 xxx` / `查看偏好` / `重置偏好`
- **定时提醒**：`2小时后提醒我看实验` / `明天15:00提醒我组会` / `查看提醒` / `取消提醒 1`
- **群聊与开关**：`绑定本群推送` / `同时推送本群和私聊` / `解绑群推送` / `暂停/恢复即时速报` / `暂停/恢复 reset 监控` / `暂停/恢复定时推送` / `开启/关闭免打扰`

## 运行单元测试
```powershell
.\venv\Scripts\python.exe tests\test_smoke.py
```

## 开源协议
本项目基于 [MIT License](LICENSE) 开源。
