# 本地客服 / 云手机 / TikTok 发布工作台

> 一个在本机跑的 Python 服务，干三件事：
> **Rokid 眼镜的法国达人客服答疑与话术**、**DuoPlus 云手机管理**、**TikTok 半自动发布（含自动写英文文案）**。
>
> 接手开发或运维，先读 **[docs/HANDOVER.md](docs/HANDOVER.md)**：系统地图 / API 备忘 / 发布任务状态机 / 11 条硬约束 / 自检命令 / 未决问题 / 最近变更。

## 怎么跑

```powershell
cd rokid-kefu
copy .env.example .env      # 第一次：填 DEEPSEEK_API_KEY、DUOPLUS_API_KEY
python app.py
```

打开 <http://127.0.0.1:5000>，账号见 `.env` 的 `ADMIN_USER` / `ADMIN_PASS`（当前 `tate` / `rokid2026`）。
同事同 WiFi 访问 `http://<本机局域网IP>:5000`（需要 `.env` 里 `HOST=0.0.0.0`）。

依赖：Python 3.11+，**只用标准库**。唯一软依赖是 Pillow，用于裁发布封面，没装则跳过裁图、功能降级。

## 五个页面

| 页面 | 干什么 |
|---|---|
| `/` 工作答疑 | 检索 `kb/*.md` 后由 DeepSeek 作答并标注来源 |
| `/script` 话术生成 | 四段式输出（推理 / 法文 / 中文对照 / 使用提醒），带达人工作台 |
| `/support` 客服 | 消费者问答 |
| `/cloud` 云手机 | 12 台云机状态、余额、到期、开关机重启、实时截图 |
| `/publish` 发布 | 选云机 + 选云盘素材（带封面）+ 写文案，自动准备到 TikTok 发布页 |

## 主要模块

- `app.py`：HTTP 服务、路由、知识库检索、AI 调用（DeepSeek 文本 + Qwen3-VL 看图）
- `duoplus.py`：DuoPlus 客户端（云机 / 代理 / 云号码 / 应用市场 / 云盘 / root shell / UI 自动化），带 CLI
- `publisher.py`：TikTok 发布编排（10 步状态机 + 封面 + 发布前自检 + 台账）
- `copywriter.py`：英文文案生成（模板库 + 语言库 + 打分 + AI 味清洗）
- `websearch.py`：联网检索（需 API key，没配就退回 Wikipedia）

## 文案规则（重要）

工作区根目录 `AGENTS.md` 有一条硬规矩：**文案类需求一律先过 humanizer**（去 AI 味）。项目内的实现是 `copywriter.humanize()`，写作规范在 `docs/tiktok-caption-guide.md`，产品口径在 `kb/caption/`。

## 数据

- `data/publish_log.jsonl`：发布台账
- `data/posters/`：素材封面
- `data/caption_library.jsonl`：发过的文案语料
- `data/influencers.json` / `data/customers.json`：达人 / 客户数据

## 边界

- 发布是「人在环」：脚本准备到发布页就停，最后一下由网页按钮确认，不做无人值守自动发
- `.env` 含 API key，别提交、别外传

