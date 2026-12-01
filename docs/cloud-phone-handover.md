# 云手机交接单（2026-11-26）

12 台的配置全部由脚本完成，剩下的手动操作照这份单子走即可。

## 一、机器现状

| 编号 | 名称 | 机器 ID | 代理出口 | 系统 | 地区 | TikTok |
|---|---|---|---|---|---|---|
| 01 | TikTok UK 01 | `gFgZC` | 无（机房 IP `33.26.x`，每次开机变） | Android 15(Pro) | 英国 | 已装 · 已登录 |
| 02 | TikTok UK 02 | `ZqZc9` | 无（同上） | Android 15(Pro) | 英国 | 已装 · 已登录 |
| 03 | TikTok UK 03 | `uhcXB` | `82.109.6.212`（London） | Android 15(Pro) | 英国 | 已装 · 未登录 |
| 04 | TikTok UK 04 | `bNo0N` | `85.122.178.174`（London） | Android 15(Pro) | 英国 | 已装 · 未登录 |
| 05 | TikTok UK 05 | `28FI9` | `88.223.181.213` | Android 15(Pro) | 英国 | 已装 · 未登录 |
| 06 | TikTok UK 06 | `qVLTG` | `85.122.178.163` | Android 15(Pro) | 英国 | 已装 · 未登录 |
| 07 | TikTok UK 07 | `1Cn3f` | `88.223.178.42` | Android 15(Pro) | 英国 | 已装 · 未登录 |
| 08 | TikTok UK 08 | `NF2E8` | `85.122.178.113` | Android 15(Pro) | 英国 | 已装 · 未登录 |
| 09 | TikTok UK 09 | `KB5m3` | `51.241.158.157` | Android 15(Pro) | 英国 | 已装 · 未登录 |
| 10 | TikTok UK 10 | `aLqlG` | `51.241.158.169` | Android 15(Pro) | 英国 | 已装 · 未登录 |
| 11 | TikTok UK 11 | `EvIjM` | `51.241.158.47` | Android 15(Pro) | 英国 | 已装 · 未登录 |
| 12 | TikTok UK 12 | `TskFU` | `85.122.178.120` | Android 15(Pro) | 英国 | 已装 · 未登录 |

全部为「已关机」。05–12 到期 2026-12-25，01–02 到期 2026-12-20。

## 二、手动要做的（每台）

1. 开机（控制台或 `python duoplus.py on "TikTok UK 05" --wait`，约 4 分钟）
2. 点桌面 TikTok → 登录（手机号 / 邮箱 / Google 账号）
3. 登录后建议先刷 3–5 分钟 For You，再改头像昵称，不要一登录就发内容
4. 关机（`python duoplus.py off "TikTok UK 05"`）

## 三、常用命令

```bash
python duoplus.py list                     # 全部机器状态
python duoplus.py proxies                  # 代理清单
python duoplus.py apps                     # 应用市场
python duoplus.py on  "TikTok UK 05" --wait # 开机并等就绪
python duoplus.py off "TikTok UK 05"       # 关机
python duoplus.py shot "TikTok UK 05" -o a.webp  # 截图
python duoplus.py install "TikTok UK 05" TikTok --boot  # 装 App（自动开关机）
```

查看某台绑定的代理和真实出口 IP：

```bash
python -c "import duoplus; print(duoplus.DuoPlus().phone_info('28FI9'))"
```

## 四、注意

- 01、02 仍走机房 IP（`33.26.x`，每次开机变），矩阵隔离最弱，建议补两条英国代理后重绑。
- 一条代理只给一台机器用，不要两台共用，否则等于自报关联。
- 换 IP 后先停 1–2 天再发内容，避免触发验证。
- API Key 曾在聊天里出现过，建议在 DuoPlus 后台重置一次，然后更新 `.env` 的 `DUOPLUS_API_KEY`。

## 五、Web 控制台

`python app.py` 后访问 `/cloud`（云机看板 + 开关机 + 截图）和 `/publish`（发布）。
账号见 `.env` 的 `ADMIN_USER` / `ADMIN_PASS`。
