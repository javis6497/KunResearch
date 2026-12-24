# KunResearch

一个运行在 Windows 本地的轻量级、零日志、隐私优先的 **科研论文 + AI 资讯 + GitHub 热点 + 额度重置预告** 一体化钉钉助手。

> **开源说明**：项目已彻底解耦个人配置与凭证。克隆仓库后，你可以接入**自己的钉钉企业内部机器人**、**自己的 OpenAI API Key**，并在本地 `profile.json` 中自由定制你关注的**研究课题、论文关键词、基线方法、资讯频道、GitHub 检索词与模型组合**。

---

## 核心特性

- **双轨推送体系**
  - **轨道 A（即时速报）**
    - **P0 额度重置预告**：监控 `codex-resets.com/mcp`（含 `/zh-CN` 回退）的 `scheduled_reset` / `active_watch` 以及 Google News RSS / HN 48h 线索，**仅提醒未来即将重置的预告**，已完成重置不打扰，绕过 P1 日上限与冷却。
    - **P1 高价值快报**：AI 重大动态（**严格校验 ≤ 24 小时内**）、GitHub 爆火/课题高契合仓库、S 级契合论文（标明发表时间，优先近 2 年尤其是新发表），采用「本地规则初筛 + 轻量模型打分」两级漏斗，支持合并发送、15 分钟冷却、每日上限与可选免打扰。
  - **轨道 B（常规周期汇总 + 漏跑补发）**
    - 每天 `09:30` AI 资讯日报（严格 24h 内 + 标注发布时间）、`10:00` 科研论文日报（标注发表时间 + 优先近 2 年新发表）、每 `3` 天 `10:30` GitHub 热点专项汇报；与即时速报共享指纹去重，开机晚于计划时间自动补发。
- **钉钉双向交互 & 群聊推送绑定**
  - Stream 长连接收消息 + `oToMessages/batchSend` / `groupMessages/send` 主动直连推送；单聊仅响应你本人的 `USER_ID`，群聊可按 `profile.json` 控制是否允许其他成员对话。
  - 管理员在群内发 `@机器人 绑定本群推送` 或 `@机器人 同时推送本群和私聊` 即可将定时汇报与 P0/P1 速报一键绑定到该群（保存于本地 `state.json`），发 `解绑群推送` 恢复仅私聊。
  - 支持**按需实时检索**（「去 GitHub 搜 xx」「帮我搜最近关于 xx 的论文」）、**通用联网搜索**（OpenAI 原生 `web_search` + DDG 回退）、**链接即分析**（粘贴 arXiv 链接/ID 纯内存读取 `/html/<id>` 或 `BytesIO` PDF 流；粘贴 GitHub 链接内存读取 `README`）以及**通用自由对话**。
- **三层模型路由（兼顾质量与预算）**
  - `fast`：打分、重置预告判定、自然语言意图路由
  - `standard`：常规日报、检索整理、普通自由对话、README 分析
  - `pro`：arXiv 全文审稿级深度精读、方法对比、公式推导（独立每日熔断保护）
- **严格隐私与轻量留存**
  - 凭证优先存 **Windows 凭据管理器**（`keyring`），若 `pythonw.exe` 读取受限则自动回退当前用户 DPAPI 加密文件 `.secrets.dpapi`（已在 `.gitignore`）。
  - **零 PDF 落盘、零日报全文落盘、零聊天记录落盘、零 `.log` 日志文件**；仅保留一个轻量 `state.json`（原子写 + TTL 自动清理）。

---

## 快速开始（Windows）

### 1. 环境准备
- Windows 10 / 11 + Python `3.10+`（推荐官方 Python 3.11）
- 一个你自己的 OpenAI API Key（支持任意 OpenAI 兼容端点）
- 可选：本地 HTTP/SOCKS5 代理（如 `127.0.0.1:7897`；海外网络直连可将 `use_proxy` 设为 `false`）
- 可选：只读 GitHub Fine-grained Token（`Public Repositories (read-only)`，可将 Search API 限流从 10/min 提升至 30/min）

### 2. 克隆仓库并安装依赖
```powershell
git clone https://github.com/<你的用户名>/<你的仓库名>.git KunResearch
cd KunResearch
python -m venv venv
.\venv\Scripts\python.exe -m pip install --upgrade pip
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 3. 创建你自己的钉钉机器人（Stream 模式）
1. 登录 [钉钉开放平台](https://open-dev.dingtalk.com/) → **应用开发** → **企业内部应用** → 创建应用。
2. 在 **应用能力 → 机器人** 中开启机器人配置，消息接收模式选择 **Stream 模式**。
3. 在 **权限管理** 中确认已开通机器人发消息相关权限，并**发布应用版本**。
4. 在 **凭证与基础信息** 中记录：
   - `Client ID`（`AppKey`）
   - `Client Secret`（`AppSecret`）
   - `RobotCode`（通常与 `Client ID` 相同）
5. 在钉钉管理后台/通讯录中查询你本人的 `UserId`（`staffId`）。

### 4. 自定义你的研究方向、资讯源与模型
复制模板文件（`profile.json` 已加入 `.gitignore`，不会提交到 GitHub）：

```powershell
Copy-Item profile.example.json profile.json
```

编辑 `profile.json`，按需修改以下字段：
- `use_proxy` / `proxy_url` / `proxy_fallback_url`：代理配置（海外直连设 `use_proxy: false`）
- `group_chat`：控制是否允许群里其他成员 `@机器人` 聊天（默认 `allow_guests: false`；设为 `true` 后访客可聊天/检索/分析链接，但无管理员开关权限、独立日额度 `guest_daily_limit`、且默认不触发 `pro` 旗舰模型；可用 `allowed_conversation_ids` 限定白名单群）
- `web_search`：通用联网搜索（默认 `enabled: true, provider: "openai"`，优先使用 OpenAI Responses API 原生 `web_search`，异常或第三方兼容端点自动回退免 Key 的 DuckDuckGo HTML 搜索；也可直接设 `provider: "duckduckgo"`）
- `models`：`fast` / `standard` / `pro` 三层模型名（运行下一步 `setup_secrets.py` 后会自动列出你账户 `/v1/models` 可用的模型）
- `news_section_2_title`：AI 资讯日报的第二板块标题
- `research.summary`：你的研究课题一句话描述
- `research.baselines`：精读论文时希望重点对比的基线方法列表
- `research.takeaway_points`：深度精读末尾“对本课题的借鉴价值”评估维度
- `research.pro_trigger_keywords`：聊天中自动升级调用 `pro` 模型的触发词
- `keywords`：`s_tier` / `a_tier` / `ai_brands` / `ai_burst` / `github_topic`
- `queries`：Google News RSS、arXiv、GitHub Search 短查询（**注意 GitHub 单条 query 需 ≤ 5 个 `AND`/`OR`/`NOT` 运算符、≤ 256 字符**）

> 更多时间、轮询频率、告警阈值与额度熔断参数位于 [config.py](config.py)。

### 5. 安全录入凭证（不回显、不落明文）
```powershell
.\venv\Scripts\python.exe setup_secrets.py
```
按提示隐藏录入 OpenAI API Key、钉钉 4 项凭证及可选 `GITHUB_TOKEN`。脚本会自动测试 `pythonw.exe` 静默读取兼容性，并查询账户下可用的 OpenAI 模型列表。

### 6. 前台调试与验证
双击 `debug_run.cmd` 启动控制台模式（不写 `.log`），在钉钉单聊或已拉入机器人的内部群发送：
- `状态`
- `查一下现在有没有 reset`
- `跑一下今天论文`
- `去 GitHub 帮我搜一下 xxx 项目`
- 直接粘贴一个 `https://arxiv.org/abs/...` 或 `https://github.com/owner/repo` 链接

### 7. 配置开机登录后静默后台常驻
先关闭调试窗口，然后执行：
```powershell
powershell -ExecutionPolicy Bypass -File .\setup_autostart.ps1
Start-ScheduledTask -TaskName "KunResearchAssistant"
```
停用并移除自启任务：
```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall_autostart.ps1
```

---

## 运行单元测试
```powershell
.\venv\Scripts\python.exe tests\test_smoke.py
```

---

## 目录结构
```text
.
├── config.py                # 读取 profile.json + 调度/阈值/熔断配置
├── profile.example.json     # 开源通用配置模板（复制为 profile.json 使用）
├── setup_secrets.py         # 交互式隐藏录入凭证 + pythonw 兼容检测 + 模型检测
├── secret_store.py          # Windows 凭据管理器读写（含 DPAPI 自动回退）
├── state_store.py           # 轻量 state.json（原子写、TTL 清理、跨重启记住开关）
├── proxy_net.py             # 海外代理 / 钉钉强制直连双 Session + 内存事件环
├── sources/
│   ├── resets.py            # codex-resets.com/mcp（/zh-CN 回退）+ 预告 RSS / HN 48h
│   ├── news.py              # Google News RSS + HF Daily Papers（含镜像回退）
│   ├── papers.py            # arXiv API 节流 + 纯内存 HTML / PDF 文本流读取
│   └── github_hot.py        # GitHub Search 短查询合规校验 + 流速快照 + README 内存读取
├── alert_engine.py          # P0 预告告警 / P1 合并、冷却、日上限与免打扰
├── llm_service.py           # 三层模型路由、熔断、意图识别与审稿级精读 Prompt
├── dingtalk_bot.py          # Stream 异步监听、单聊/群聊分段回复、主动推送
├── scheduler.py             # 常规汇报（含 3 天周期与漏跑补发）+ 四路轮询
├── main.py                  # Windows 单实例互斥锁 + 总入口
├── debug_run.cmd            # 前台控制台调试
├── setup_autostart.ps1      # 注册计划任务（登录延迟 45s，pythonw 静默常驻）
├── uninstall_autostart.ps1  # 停用并卸载任务与进程
└── tests/test_smoke.py      # 离线单元测试
```

---

## 常见命令速查
- **查询状态**：`状态` / `在线吗` / `代理通不通`
- **手动触发**：`总结一下最新的 AI 资讯` / `跑一下今天论文` / `看看最近 GitHub 热点` / `查一下现在有没有 reset`
- **按需检索**：`去 GitHub 搜 xx` / `帮我搜 xx 论文` / `查一下 xx 最新新闻`
- **深度精读**：`深度精读第 2 篇` / 直接发 arXiv 链接
- **开关控制（重启记住）**：`暂停/恢复即时速报`、`暂停/恢复 reset 监控`、`暂停/恢复定时推送`、`开启/关闭免打扰`、`清空对话`

## 开源协议
本项目基于 [MIT License](LICENSE) 开源。提交 PR 或公开仓库前，请确认 `profile.json`、`state.json` 和 `.secrets.dpapi` 未被跟踪提交。
