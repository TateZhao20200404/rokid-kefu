# 交接说明（HANDOVER）

给下一个接手的人 / 模型。读这一份 + `AGENTS.md` 就够开工，剩下的细节在代码 docstring 和三份主题文档里。

最后更新：2026-12-02

---

## 一句话

一个跑在本机的 Python 服务（零框架），干三件事：**Rokid 眼镜的法国达人客服答疑与话术**、**DuoPlus 云手机管理**、**TikTok 半自动发布（含自动写文案）**。

---

## 怎么跑起来

```powershell
cd D:\3-项目\保行天下\客服系统\rokid-kefu
copy .env.example .env      # 第一次；填 DEEPSEEK_API_KEY 和 DUOPLUS_API_KEY
python app.py
```

- 本机访问 <http://127.0.0.1:5000>，同事同 WiFi 访问 `http://<本机局域网IP>:5000`
- 登录：`ADMIN_USER` / `ADMIN_PASS`（当前 `tate` / `rokid2026`），同事账号在 `EXTRA_USERS`
- 依赖：Python 3.11+，**只用标准库**；唯一软依赖是 Pillow（发布封面裁剪用，`publisher.py` 里在函数内 import，没装就跳过裁图，功能降级不报错）
- 端口由 `.env` 的 `PORT` 决定；`HOST=0.0.0.0` 才能局域网访问（`.env` 里有两行 HOST，只有第一行生效，`load_env()` 用的是 `setdefault`）

---

## 系统地图

| 文件 | 干什么 |
|---|---|
| `app.py` | HTTP 服务（`BaseHTTPRequestHandler`）+ 全部路由 + 知识库检索 + AI 调用 + humanizer 钩子 |
| `duoplus.py` | DuoPlus 全量客户端：云机、代理、云号码、应用市场、云盘、root shell、自动化网关；带 CLI |
| `publisher.py` | TikTok 发布编排：11 步状态机（phone→power→push→open→create→pick→edit→scene→publish→caption→wait）、封面、发布前自检、台账 |
| `copywriter.py` | 文案生成：模板库 + 语言库 + 打分 + AI 味清洗 + `humanize()` |
| `websearch.py` | 联网检索（要 API key，没有就退回 Wikipedia）+ 本地缓存 |
| `static/*.html` | 五个页面：`index`（答疑）/`script`（话术）/`support`（客服）/`cloud`（云手机）/`publish`（发布） |

### 三条主链路

1. **答疑 / 话术**：`kb/*.md` → 检索（有 EMBEDDING key 走语义，否则 TF-IDF）→ DeepSeek 出答案 → 页面标注来源。改完 kb 点右上「🔄 重载知识库」，不用重启。
2. **云手机管理**：`/cloud` 页面 → `cloud_snapshot()`（8 秒缓存）→ 余额 / 12 台机状态 / 云机与代理到期倒计时 / 开关机 / 重启 / 截图。代理绑定另有 10 分钟缓存，点页面「刷新」会重查。
3. **TikTok 半自动发布**：`/publish` 页面 → 选云机 + 选云盘素材（带封面）→ 后台跑 `publisher._run()` 到「发布页已就绪」→ 人在网页上点「确认发布」→ `_do_post()` 代点 Post → 写台账。

---

## DuoPlus API 备忘（全是踩出来的，文档里没有）

| 接口 | 用途 | 坑 |
|---|---|---|
| `POST /api/v1/cloudPhone/list` | 云机列表 | 请求头是 `DuoPlus-API-Key`，**不是** Bearer |
| `POST /api/v1/cloudPhone/powerOn` / `powerOff` / `restart` | 开关机 | body `{"image_ids":[...]}`；开机约 1–4 分钟，异步 |
| `POST /api/v1/cloudPhone/info` | 单机详情 | 含绑定的代理、出口 IP、GPS、语言，**不用开机就能查** |
| `POST /api/v1/cloudPhone/update` | 改名 | `{"images":[{"image_id","name"}]}`，名字 2–20 字符 |
| `POST /api/v1/cloudPhone/initProxy` | **初始化新机**（选系统/地区/代理/SIM/语言） | 只对「未初始化」生效，已初始化的返回 405；`sim.type=5` 时字段名是 `phone_number` |
| `POST /api/v1/cloudPhone/command` | **root shell** | 单条命令上限 **1024 字符**；返回 `{id:{success,content,message}}`。已在 `duoplus.shell()` 封装 |
| `POST /api/v1/proxy/add` | 加代理 | body 外层是 `{"proxy_list":[{...}]}`；要 host/port/user/password/protocol/type/name/area |
| `POST /api/v1/proxy/check` | 验代理 | 返回出口 ip/country/region/city/timezone，加之前先验 |
| 代理到期 | `proxy/list` 的每条，或 `cloudPhone/info` 的 `proxy` | 这两处的文档都**没有**到期字段。看板只读返回里的 `expired_at`（及 `expire_at` / `expire_time` 等同义字段）；没有就显示「到期未知」，不编造。没有代理 ID / host 视为未绑定 |
| `POST /api/v1/cloudNumber/numberList` | 云号码列表 | 每个号码带最近一条 `verification_code` |
| `POST /api/v1/cloudNumber/smsList` | 号码短信 | 字段名是 `number_id` |
| `POST /api/v1/app/list` / `app/install` | 应用市场装 App | 云机**必须运行中**才能装，关机报「还未挂载」 |
| `POST /api/v1/cloudDisk/list` | 云盘文件 | |
| `POST /api/v1/cloudDisk/pushFiles` | 下发文件到云机 | `{"ids":[文件ID],"image_ids":[机器ID],"dest_dir":"/sdcard/DCIM/Camera"}`；**推到 `/data/misc/google` 会返回 success 但文件不落地** |
| `POST /api/v1/cloudDisk/signedUrl` | 上传文件到云盘 | 只支持上传（OSS PUT + `x-oss-callback` 头），没有下载接口 |
| `POST /agent-command`（网关） | UI 自动化 | 顶层 `action` 必须是 `execute`，真动作放 `payload.action_name`；`result_json` 是**字符串**要二次解析；同步动作最长 300 秒 |

其他常驻坑：

- 每接口 **QPS = 1**（`duoplus.py` 已有 1.05 秒节流）
- 网关偶发 TLS `EOF occurred in violation of protocol`，已有重试
- `OPEN_APP` 动作不支持，只能点桌面图标；杀进程类动作也不支持
- 截图是 **webp** base64，带 `data:` 前缀要去掉
- 云机状态码：0 未配置 / 1 运行中 / 2 已关机 / 3 已过期 / 4 续费逾期 / 10 开机中 / 11 配置中 / 12 配置失败

---

## 发布流程的硬约束（最贵的十一条经验）

改 `publisher.py` 之前先看这几条，每一条都是踩过坑换来的：

1. **`Music Usage Confirmation` 那行文字不能点**：点它会跳进音乐授权说明页，发布页消失，Post 就永远点不到。正确做法是检测到「有 Music Usage Confirmation 但没有 Drafts」说明在说明页，`back()` 退出，靠 `Post video` 二次确认框过关。
2. **键盘挡住 Post 时元素仍在控件树里**：按元素坐标点会落到键盘的 `v` 键上（曾把 `v` 打进文案）。顺序必须是：先补一个空格收掉 hashtag 联想面板 → 再 `back()` 收键盘 → 验收 `Post` + `Drafts` + `Music Usage Confirmation` 三个词同时出现。
3. **相册第一格要等约 15 秒**才变成刚推的那条，早了就是上一条（曾以为发错素材，其实是列表没刷新）。`push` 后固定等 15 秒，`_check_pick()` 用身份小图做二次确认。
4. **封面只认剪辑页 t≈0 那一帧**：视频在播放，随机时刻抓帧不是同一个画面（UKB01-10 是合集片，15 秒内换三个产品，看起来像"封面串图"）。`_grab_frames` 连抓 3 帧是给视觉模型看内容的，封面要用 `_crop_edit_frame(frames[0])`。
5. **`INPUT_CONTENT` 只吃 ASCII**：`£`、`€`、中文、emoji 传过去会变成替换符。`_type_caption()` 先 `sanitize_caption()`（£→GBP 等），回读校验不一致就重打一次。
6. **Gboard 会偷偷纠错**：输入 `rig` 可能变成 `right`，所以回读校验必须做，不能假设输入等于写入。
7. **TikTok 会恢复上次停留的页面**，包括草稿页和创作流程。`_ensure_feed()` 用「点左上角返回箭头 `(83, 97)` → 遇 Discard 弹窗就点掉」的配方退回 For You，最多 8 次；停在 Profile 页时点 Home 即可。
8. **`_do_post` 的判定不能用占位符**：填了文案后 `Add description` 必然消失，用它判断会误报"已离开发布页"。现在的判定是 `left = ("Drafts" not in text) and ("Music Usage Confirmation" not in text)`。
9. **界面动作不算发布成功**：回到 For You、发布页关闭，都可能是上传失败或风控拦下。`_verify_posted()` 会进 Profile 点开最新一条，把界面上的文案和本任务的文案归一化后比对：对上记 `posted`，对不上记 `unverified` 并留 `verify-*.webp`。
10. **接口回执不等于文件落地**：`pushFiles` 对 `/data/misc/google` 返回 success 但文件根本不存在。`push` 步骤推完必须 `ls /sdcard/DCIM/Camera`（`_file_on_device()`）核实，没有就停。
11. **任务要落盘**：`_tasks` 只在内存里，服务一重启「等你确认」的任务就没了。现在每次状态变化写 `data/publish_tasks.json`，启动读回；`interrupted` 可在页面上「重跑这条」，`unverified` 只能人工核实（不自动重发，避免重复发布）。

---

## 状态文件（`data/`，不提交 git）

| 路径 | 内容 |
|---|---|
| `publish_log.jsonl` | 发布台账，一行一条。字段：`ts / task / user / image_id / phone_name / file_id / file_name / caption / template / state / verdict / verified / verify / error / pick_check` |
| `publish_tasks.json` | 任务快照（重启后读回：`running`→`interrupted` 可重跑、`posting`→`unverified` 要人工去 Profile 看） |
| `publish_shots/*.webp` | 每一步的截图和最终截图，排查靠它；`*-verify-profile.webp` / `*-verify-video.webp` 是发布后核对的证据 |
| `posters/<file_id>.webp` + `index.json` | 素材封面（t≈0 帧），页面素材列表的小图标 |
| `caption_library.jsonl` | 发布成功的文案语料，写新文案时当范例（改过的优先） |
| `search_cache.json` | 联网检索缓存，TTL 7 天 |
| `influencers.json` / `customers.json` | 达人 / 客户数据（历史数据，与云手机链路无关） |

---

## 账号与素材台账

**两个矩阵号**

| 编号 | 云机 | 账号 | 主页 | 代理 |
|---|---|---|---|---|
| 01 | `gFgZC` | `Bot.testone2` | @user5748440215928 | 无（DuoPlus 香港机房 IP，每次开机变） |
| 02 | `ZqZc9` | `Bot.test` | @bot.testname1 | 无（同上） |

03–12 号各自绑了独立英国 ISP 代理（出口 IP 见 `docs/cloud-phone-handover.md`），TikTok 47.6.3 已装**未登录**。

**素材**：云盘里现在的视频文件名带编号（`UKB01-xx-...mp4`），发之前先查 `publish_log.jsonl` 避免重复。台账里 `state=posted` 表示已发出。

---

## 已知问题 / 未决

1. **云号码收不到 TikTok 短信**（10 个 `+44 7781 62xxxx` 全部返回 `Maximum number of attempts reached`，`smsList` 十条全空；同机同 IP 用邮箱注册验证码几秒就到）→ 判断是号段被 TikTok 拒发，不是冷却。已问 DuoPlus 客服，未回。
2. **keybox 未生效**：我把 `keybox32.xml` 用 root shell 写进 `/data/misc/google/keybox.xml` 并校验 md5，重启后又变回 DuoPlus 默认值——守护进程每次开机按 `keybox_dp.xml` + `attest_ids`（里面写的是 Pixel 6a）重新生成。单换 xml 会破坏这套配对，需要他们官方的方式装（控制台上传）。设备已还原。
3. **25 个文案模板要不要收窄**到常用几类，用户还没定。
4. **联网检索没有 key**：`websearch.py` 的 tavily / serper / exa / brave 适配器都写好了，`.env` 填一个就生效；现在没有 key，只能退回 Wikipedia，所以文案用的是 `kb/caption/web_notes.md` 里人工查回的资料。
5. **01/02 还没绑代理**，走的是机房 IP，和其他矩阵号关联风险高；03–12 已独立。
6. `deepseek-v4-pro` 写文案质量更好但一组三条要 4 分钟，默认用 `deepseek-flash`；需要时设 `CAPTION_MODEL=deepseek-v4-pro`。

---

## 发布任务的状态机（接手第一件要知道的事）

任务存在 `data/publish_tasks.json`（进程重启读回），页面上只显示「当前该处理的那一条」。状态和对应动作：

| state | 含义 | 该做什么 |
|---|---|---|
| `running` | 后台线程在跑 11 步 | 等；超过 10 分钟不动就去看 `publish_shots/` 最新截图 |
| `ready` | 停在发布页，等人工确认 | 看实时画面，点「确认发布」→ `POST /api/publish/confirm` |
| `posting` | 已点 Post，正在核实 | 等；卡住超过 2 分钟说明网关断了，看截图 |
| `posted` | Profile 里核对到这条 | 完成。台账 `data/publish_log.jsonl` 有 `verified: true` |
| `unverified` | 点了 Post，但 Profile 没核对上 | **人工去账号 Profile 看一眼**；不自动重发（怕重复发） |
| `interrupted` | 进程重启时还在跑，线程没了 | 页面点「重跑这条」→ `POST /api/publish/resume`；云机可能还停在 TikTok 里，重跑会自己清理 |
| `canceled` | 人工取消，已退桌面 | 无 |
| `failed` | 某一步失败 | 读 `error` + 对应截图；修好再重新 prepare |

**页面对应接口**：`GET /api/publish/status`（不带 `task` 返回当前要处理的那条）、`?task=<id>` 查单条；`POST /api/publish/prepare | confirm | retype | cancel | resume`；`GET /api/publish/screen?task=<id>` 取实时截图。

**一条任务同时只允许一条在跑**（`busy()` 只算 running/ready/posting），`prepare` 撞上会返回 409 并告诉你哪条卡着。

---

## 接手第一步（自检，30 秒）

```powershell
cd D:\3-项目\保行天下\客服系统\rokid-kefu
python -c "import app, publisher, duoplus, copywriter; print('imports ok')"
python duoplus.py balance                  # 平台通不通、余额
python duoplus.py list                     # 12 台机状态（都该是「已关机」）
curl http://127.0.0.1:5000/api/health      # 服务在不在
```

服务没起来就 `python app.py`（后台跑，日志重定向到 `_srv.log`，该文件已在 `.gitignore`）。
改完 `publisher.py` 记得杀旧进程再起，Python 不会热加载。

---

## 交接注意

- **不要提交** `.env`、`data/`、`logs/`（`.gitignore` 已排除）
- 云机不用就关机（按时长计费）
- **一条代理只给一台云机**，共用等于自曝矩阵
- 换出口 IP 后建议停 1–2 天再发
- DuoPlus 的 API Key 曾在对话里明文出现过，建议重置
- 发布是**人在环**设计：脚本只负责准备到发布页，最后那一下由网页按钮确认。想做全自动排期，先在 `publisher` 外面套一层调度，不要动 `_do_post` 的判定

---

## 附录：常用 CLI

```powershell
python duoplus.py list                    # 12 台机状态
python duoplus.py balance                 # 余额
python duoplus.py proxies                 # 代理列表
python duoplus.py on "TikTok UK 05" --wait   # 开机并等到运行中
python duoplus.py off "TikTok UK 05"      # 关机
python duoplus.py restart "TikTok UK 05"
python duoplus.py shot "TikTok UK 05" -o s.webp
python duoplus.py ui "TikTok UK 05"       # 读当前界面元素
python duoplus.py tap "TikTok UK 05" "Create"   # 按文字点击
python duoplus.py type "TikTok UK 05" "hello"
python duoplus.py go "TikTok UK 05" home
python duoplus.py files                   # 云盘视频
python duoplus.py push KPRgw -t "TikTok UK 05"   # 下发素材（默认 DCIM/Camera）
python duoplus.py apps                    # 应用市场
python duoplus.py install "TikTok UK 05" TikTok --boot
python duoplus.py numbers                 # 云号码 + 最近验证码
python duoplus.py sms Tsl4t               # 某号码的短信
python websearch.py "Stellaris Robotics"  # 检索（要 key）
```

Python 里直接调（比 CLI 灵活）：

```python
import duoplus
c = duoplus.DuoPlus()                    # 读 .env 里的 DUOPLUS_API_KEY
p = c.find("TikTok UK 05")
c.power_on([p["id"]]); c.wait_running([p["id"]])
c.shell(p["id"], "getprop ro.product.model; id -u")   # root shell，自动切块
a = c.agent(p)                           # 自动化网关
a.ui_state(); a.click(text="TikTok"); a.tap(500, 700); a.back()
```

---

## 最近变更（2026-12-02 · 云机 / 代理到期倒计时）

`/cloud` 和 `GET /api/cloudphones` 现在对每台云机给出两段剩余时间，页面按到期时刻每秒刷新：

- **云机租约**：沿用列表里的 `expired_at`（unix 秒，也认日期字符串）。文案像「剩 23 天 4 小时」。7 天内标红并加「临期」，30 天内标黄。没有时间戳显示「到期未知」。
- **代理 / IP**：先拉 `proxy/list`。列表没带绑定关系时，再逐台查 `cloudPhone/info`（QPS=1，12 台要十几秒，结果缓存 10 分钟；点「刷新」带 `refresh=1` 会重查）。有真实到期字段才倒计时；绑了但没给时间显示「到期未知」；没有代理 ID / host 显示「未绑定代理」（机房 IP，每次开机可能变）。不把云机自己的 `expired_at` 当成代理到期，也不编造日期。

`python duoplus.py list` 的到期括号改成同一套剩余时间文案；`python duoplus.py proxies` 在接口没返回到期时间时打印「到期未返回」。

## 最近变更（2026-12-02）

这轮把「不盯着也能安全干活」的三处缺口补上了，改的都是 `publisher.py`：

1. **任务落盘**：`_tasks` 原来纯内存，服务一重启「等你确认」的任务就消失。现在每次状态变化写 `data/publish_tasks.json`，启动 `_load_tasks()` 读回；`running`→`interrupted`（可重跑）、`posting`→`unverified`（只能人工核实，不自动重发）。
2. **发布成功判据改成最终状态**：`_do_post()` 点完 Post 后调 `_verify_posted()` 进 Profile 点开最新一条，把界面文案和任务文案归一化比对；对上记 `posted`，对不上记 `unverified` 并留 `*-verify-profile.webp` / `*-verify-video.webp`。
3. **推送落地校验**：`push` 步骤推完用 `client.shell()` 跑 `ls /sdcard/DCIM/Camera`（`_file_on_device()`）确认文件真在，找不到就停——`pushFiles` 的 success 不可信（推 `/data/misc/google` 时返回过 success 但文件不存在）。

配套改动：`publisher.py` 补 `import re`；`_ensure_client()` / `_ensure_agent()` 让重启后的 `ready` 任务仍能确认（要求云机在运行中）；`duoplus.py` 的 `shell()` 自动按 900 字符切块；`POST /api/publish/resume` 新增；`publish.html` 加 `interrupted` / `unverified` 两种状态的横幅和「重跑这条」按钮。

已知边界：核对只认 Profile 最新一条，两条文案完全相同时会误判为已发布；`unverified` 不自动补发。
