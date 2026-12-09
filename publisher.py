# -*- coding: utf-8 -*-
"""TikTok 半自动发布任务（一条一条来）。

流程：开机 → 推送云盘素材到 DCIM/Camera → 打开 TikTok → 点 + 进相册 →
选第一个视频 → Next → 编辑页 Next → 发布页 → 填文案 → 停住等人工确认。

人工确认后才点 Post —— 网页上的「确认发布」按钮代点，脚本自己绝不主动发。
任何一步失败都停下来，状态和证据截图留在任务里，不重试、不猜。

只依赖同目录的 duoplus.py（纯标准库）。
"""
import json
import hashlib
import os
import re
import threading
import time
import uuid
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SHOT_DIR = DATA_DIR / "publish_shots"
LOG_PATH = DATA_DIR / "publish_log.jsonl"

TIKTOK_PKG = "com.zhiliaoapp.musically"
_ID = TIKTOK_PKG + ":id/"

# 首次单元格中心（0..1000 相对坐标，实测 720x1280 相册第一格）
CELL1 = (167, 234)

STEPS = [
    ("phone", "选定云机"),
    ("power", "开机并等到运行中"),
    ("push", "推送素材到相机目录"),
    ("open", "打开 TikTok"),
    ("create", "点 ＋ 进相册"),
    ("pick", "选中最新视频"),
    ("edit", "进入编辑页"),
    ("scene", "看画面认内容"),
    ("publish", "进入发布页"),
    ("caption", "填写文案"),
    ("wait", "停住，等人确认"),
]

_tasks = {}
_lock = threading.RLock()

# 任务落盘：进程重启后「做到哪一步、卡在哪」要能从文件读回来。
# TikTok 发布最怕的是「已经跑到发布页等人确认，服务一重启任务就没了」——
# 内存里的东西不算记录（见 docs/AI三项能力 第一步第 4 条）。
TASK_STORE = DATA_DIR / "publish_tasks.json"
_KEEP = (
    "id", "user", "state", "image_id", "phone_name", "file_id", "file_name",
    "caption", "caption_auto", "caption_typed", "caption_actual", "caption_ok",
    "scene", "scene_tags", "suggestions", "scores", "pick_check",
    "error", "verdict", "created", "updated", "steps",
)
# 这些状态意味着「线程已经不在了」，重启后要降级成能人工处理的状态
_DEAD_STATES = {"running": "interrupted", "posting": "unverified"}


def _save_tasks():
    """把任务写进 JSON。调用点都在 _lock 里或状态刚变的时候，够用就好。"""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with _lock:
            rows = []
            for t in _tasks.values():
                row = {k: t.get(k) for k in _KEEP}
                row["stop"] = False
                rows.append(row)
        tmp = TASK_STORE.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(TASK_STORE)
    except OSError:
        pass


def _load_tasks():
    """启动时把上次的任务读回来。只有 ready 的能继续确认，其余降级。"""
    try:
        rows = json.loads(TASK_STORE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(rows, list):
        return
    for row in rows[-30:]:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        task = _new_task(row.get("image_id") or "", row.get("file_id") or "",
                         row.get("file_name") or "", row.get("caption") or "",
                         row.get("user") or "")
        for k in _KEEP:
            if k in row and k != "id":
                task[k] = row[k]
        task["id"] = row["id"]
        st = task.get("state")
        if st in _DEAD_STATES:
            task["state"] = _DEAD_STATES[st]
            task["error"] = task.get("error") or (
                "进程重启时这条还在 %s，线程已经没了；去 TikTok 看了一眼再决定" % st)
        task["_client"] = None
        task["_agent"] = None
        _tasks[task["id"]] = task


# ---------------- 任务对象 ----------------
def _new_task(image_id, file_id, file_name, caption, user):
    tid = "pb-" + time.strftime("%m%d%H%M") + "-" + uuid.uuid4().hex[:4]
    return {
        "id": tid,
        "user": user,
        "state": "running",          # running | ready | posting | posted | canceled | failed
        "image_id": image_id,
        "phone_name": "",
        "file_id": file_id,
        "file_name": file_name or file_id,
        "caption": caption or "",
        "caption_auto": False,
        "scene": "",
        "scene_tags": [],
        "suggestions": [],
        "scores": [],
        "caption_actual": "",
        "caption_ok": None,
        "error": "",
        "verdict": "",
        "steps": [{"key": k, "label": lb, "state": "pending", "detail": "", "ts": 0} for k, lb in STEPS],
        "screen": None,
        "screen_ts": 0,
        "current_app": "",
        "created": time.time(),
        "updated": time.time(),
        "stop": False,
        "_client": None,
        "_agent": None,
    }


_load_tasks()   # 必须在 _new_task 之后：读回任务要用它建对象


def _step(task, key, state, detail=None):
    with _lock:
        for s in task["steps"]:
            if s["key"] == key:
                s["state"] = state
                if detail is not None:
                    s["detail"] = detail
                s["ts"] = time.time()
        task["updated"] = time.time()
    _save_tasks()


def _public(task):
    with _lock:
        out = {k: task.get(k) for k in (
            "id", "state", "image_id", "phone_name", "file_id", "file_name",
            "caption", "caption_auto", "scene", "scene_tags", "suggestions", "scores",
            "caption_actual", "caption_typed", "caption_ok", "pick_check",
            "error", "verdict", "created", "updated")}
        out["steps"] = [dict(s) for s in task["steps"]]
        out["has_screen"] = bool(task.get("screen"))
        out["screen_ts"] = task.get("screen_ts") or 0
        out["current_app"] = task.get("current_app") or ""
    return out


def get(tid):
    with _lock:
        return _tasks.get(tid)


_BUSY = ("running", "ready", "posting")


def busy():
    """真正占着云机的任务（只允许一个）。"""
    with _lock:
        for t in _tasks.values():
            if t["state"] in _BUSY:
                return _public(t)
    return None


def active():
    """页面上该显示的那一条：先看占用中的，再看需要人工处理的中断/未核实。"""
    t = busy()
    if t:
        return t
    with _lock:
        for t in _tasks.values():
            if t["state"] in ("interrupted", "unverified"):
                return _public(t)
    return None


def public(tid):
    t = get(tid)
    return _public(t) if t else None


def screen(tid):
    t = get(tid)
    if not t:
        return None, ""
    with _lock:
        return t.get("screen"), t.get("current_app") or ""


# ---------------- 小工具 ----------------
def _snap(task, agent, save=False, tag=""):
    """抓一张实时截图放进任务里（可选落盘）。返回界面文本。"""
    try:
        st = agent.ui_state()
    except Exception:
        return ""
    shot = st.get("screenshot")
    if shot:
        with _lock:
            task["screen"] = shot
            task["screen_ts"] = time.time()
            task["current_app"] = st.get("current_app") or ""
        if save:
            try:
                SHOT_DIR.mkdir(parents=True, exist_ok=True)
                (SHOT_DIR / ("%s-%s.webp" % (task["id"], tag or "shot"))).write_bytes(shot)
            except OSError:
                pass
    return st.get("text") or ""


def _grab_frames(task, agent, n=3, gap=1.8, wait_after=0):
    """在视频正在播放的页面上连抓几张截图，当作「视频帧」。

    返回 webp bytes 列表（按时间顺序，已去重）。抽帧失败不致命：返回空列表，
    上层会退回「按产品卖点写文案」。
    """
    if wait_after:
        time.sleep(wait_after)
    frames, seen = [], set()
    for i in range(max(1, min(int(n or 3), 5))):
        try:
            st = agent.ui_state()
        except Exception:
            break
        shot = st.get("screenshot")
        if shot:
            key = hashlib.md5(shot).hexdigest()
            if key not in seen:
                seen.add(key)
                frames.append(shot)
                with _lock:
                    task["screen"] = shot
                    task["screen_ts"] = time.time()
                try:
                    SHOT_DIR.mkdir(parents=True, exist_ok=True)
                    (SHOT_DIR / ("%s-frame%d.webp" % (task["id"], i + 1))).write_bytes(shot)
                except OSError:
                    pass
        if i < n - 1:
            time.sleep(gap)
    return frames


def _click_any(agent, *cands, **kw):
    """按候选选择器依次尝试点击；全失败返回 (False, 错误摘要)。"""
    wait_after = kw.get("wait_after", 900)
    errs = []
    for c in cands:
        try:
            agent.click(wait_after=wait_after, **c)
            return True, ""
        except Exception as e:
            name = c.get("text") or c.get("content_desc") or c.get("resource_id") or "?"
            errs.append("%s → %s" % (name, str(e)[:80]))
    return False, "；".join(errs)


def _norm(s):
    return "".join((s or "").split()).lower()


FEED_SIGNS = ("For You",)
BACK_ARROW = (83, 97)          # TikTok 各页面左上角的「<」相对坐标（720x1280 → 0..1000）
HOME_TAB = (104, 953)          # 底部导航「Home」


def _ensure_feed(agent, task, text=None, tries=8):
    """把 TikTok 退回主界面（For You）。

    TikTok 会恢复上次停留的页面，也常常停在创作流程里：
    编辑页/发布页左上角是「<」，点它退出，草稿会弹「Discard」确认框。
    如果停在 Profile 这种有底部导航的页面，直接点 Home 切回首页即可。
    """
    asked_home = 0
    for _ in range(tries):
        if text is None:
            text = _snap(task, agent)
        if "For You" in text:
            return text
        if ("Home" in text and "Profile" in text
                and "Drafts" not in text and "Select multiple" not in text):
            # Profile 这类有底部导航的页面：点 Home 回首页。点完必须核实真的到了
            # For You —— 之前直接当成功返回，结果页面还停在 Profile，后面点 ＋
            # 全落空（task 失败在 create 步骤）。
            if asked_home >= 3:
                return text
            asked_home += 1
            try:
                agent.tap(*HOME_TAB, wait_after=3500)
            except Exception:
                pass
            text = None
            continue
        if "Discard" in text or "discard" in text:
            _click_any(agent, {"text": "Discard"}, {"text": "Discard draft"},
                       {"text": "丢弃"}, wait_after=2500)
            text = None
            continue
        # 弹窗：LIVE 的 PiP 提示、通知权限、引导页等。先点掉再继续，
        # 否则后面的 back 会被弹窗吃掉（曾整体卡在 LIVE 页上退不出来）。
        if ("Turn on picture-in-picture" in text or "Not now" in text
                or "Enable notifications" in text or "Skip" in text):
            _click_any(agent, {"text": "Not now"}, {"text": "Turn on"},
                       {"text": "Skip"}, {"text": "Cancel"}, wait_after=2500)
            text = None
            continue
        try:
            agent.tap(*BACK_ARROW, wait_after=2500)
        except Exception:
            try:
                agent.back()
            except Exception:
                pass
        time.sleep(1.5)
        text = None
    return _snap(task, agent)


# 网关的 INPUT_CONTENT 只吃 ASCII：£ / 中文 / emoji 传过去会变成替换字符。
# 所以填文案前统一转成 ASCII，并把替换结果告诉操作者。
_ASCII_MAP = {
    "£": "GBP", "€": "EUR", "¥": "JPY", "¢": "c", "©": "(c)", "®": "(R)", "™": "TM",
    "–": "-", "—": "-", "‐": "-", "‑": "-", "‒": "-",
    "‘": "'", "’": "'", "‚": "'", "“": '"', "”": '"', "„": '"',
    "…": "...", "·": ".", "•": "-", "×": "x", "÷": "/", "→": "->", "←": "<-",
    "℃": "C", "°": " deg ", "\u00a0": " ", "\u200b": "", "\u200d": "", "\ufeff": "",
    "★": "*", "☆": "*", "✓": "v", "✔": "v", "❤": "love", "♥": "love",
}


def sanitize_caption(s):
    """转成网关能安全传递的 ASCII。返回 (ascii 文案, 被替换/丢弃的字符列表)。"""
    import unicodedata
    notes = []
    out = []
    for ch in s or "":
        if ch.isascii():
            out.append(ch)
            continue
        if ch in _ASCII_MAP:
            rep = _ASCII_MAP[ch]
            notes.append("%s→%s" % (ch, rep.strip() or "空"))
            out.append(rep)
            continue
        low = unicodedata.normalize("NFKD", ch)
        low = "".join(c for c in low if c.isascii())
        if low:
            notes.append("%s→%s" % (ch, low))
            out.append(low)
        elif ch.strip():
            notes.append("%s→丢" % ch)
        # 空白类直接丢，不提示
    text = "".join(out)
    import re
    text = re.sub(r"GBP(?=\d)", "GBP ", text)      # 「£129」→「GBP 129」读起来顺一点
    text = re.sub(r"[ \t]{2,}", " ", text).strip()
    return text, notes


def _log(entry):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def recent_log(n=20):
    try:
        lines = LOG_PATH.read_text(encoding="utf-8").splitlines()[-n:]
    except OSError:
        return []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def _purge():
    with _lock:
        if len(_tasks) <= 30:
            return
        drop = sorted(_tasks.values(), key=lambda t: t["created"])[: len(_tasks) - 30]
        for t in drop:
            if t["state"] not in ("running", "ready", "posting"):
                _tasks.pop(t["id"], None)


# ---------------- 主流程 ----------------
def prepare(image_id, file_id, file_name, caption, user, api_key, base=None, caption_fn=None):
    """建任务并开线程跑。返回公开状态。已有进行中的任务时抛 RuntimeError。

    caption_fn(frames) -> ({"scene","tags","captions"}, err)：给了文案就不调用；
    没给文案时用它「看画面写文案」，frames 是编辑页的几张截图（webp bytes）。
    """
    cur = busy()
    if cur:
        raise RuntimeError("已有一个任务在进行（%s / %s），先把那条发完或取消"
                           % (cur["id"], cur.get("phone_name") or cur["image_id"]))
    with _lock:
        import duoplus
        client = duoplus.DuoPlus(api_key=api_key, base=base)
        task = _new_task(image_id, file_id, file_name, caption, user)
        task["_client"] = client
        task["_caption_fn"] = caption_fn
        _tasks[task["id"]] = task
        _purge()
    _save_tasks()
    threading.Thread(target=_run, args=(task,), daemon=True).start()
    return _public(task)


def _run(task):
    client = _ensure_client(task)
    try:
        # 1) 选定云机
        _step(task, "phone", "running")
        phone = client.find(task["image_id"])
        with _lock:
            task["image_id"] = phone["id"]
            task["phone_name"] = phone["name"]
        _step(task, "phone", "ok", "%s · %s" % (phone["name"], phone["status_text"]))

        # 2) 开机
        _step(task, "power", "running")
        if phone["status"] != 1:
            client.power_on([phone["id"]])
            ok, phone = client.wait_running([phone["id"]], timeout=280, interval=8, quiet=True)
            if not ok:
                raise RuntimeError("开机超时（status=%s）" % ((phone or {}).get("status")))
            _step(task, "power", "ok", "已开机 ip=%s" % phone.get("ip"))
        else:
            _step(task, "power", "ok", "本来就是运行中 ip=%s" % phone.get("ip"))
        if task["stop"]:
            return _finish(task, "canceled", "已取消")

        agent = client.agent(phone)
        with _lock:
            task["_agent"] = agent

        # 3) 推送素材
        _step(task, "push", "running")
        res = client.push_files([task["file_id"]], [phone["id"]])
        fail = res.get("fail") or []
        if fail:
            raise RuntimeError("素材下发失败：%s" % (fail[0].get("err") or fail[0]))
        if not (res.get("success") or []):
            raise RuntimeError("素材下发没有成功回执：%s" % json.dumps(res, ensure_ascii=False)[:200])
        # 回执不等于落地：同一个接口推别的目录时返回过 success 但文件根本不存在。
        # 这里必须去设备上看一眼，否则后面拍照/发布都会拿错素材。
        if not _file_on_device(client, phone["id"], task["file_name"]):
            raise RuntimeError("素材没落到 /sdcard/DCIM/Camera（接口说成功，目录里没有 %s）"
                               % task["file_name"])
        _step(task, "push", "ok", "已放入 /sdcard/DCIM/Camera 并核实")
        # 媒体库要时间扫到新文件；太早打开相册第一格还是上一段视频（会串图/发错）
        # 实测 15 秒够，8 秒偶尔还是会看到旧的
        time.sleep(15)
        if task["stop"]:
            return _finish(task, "canceled", "已取消")

        # 4) 打开 TikTok
        _step(task, "open", "running")
        try:
            agent.home()
        except Exception:
            pass
        time.sleep(1.5)
        ok, err = _click_any(agent, {"text": "TikTok"}, {"content_desc": "TikTok"}, wait_after=6000)
        text = _snap(task, agent)
        app = task.get("current_app") or ""
        if TIKTOK_PKG not in app and "For You" not in text:
            ok, err = _click_any(agent, {"text": "TikTok"}, wait_after=6000)
            time.sleep(3)
            text = _snap(task, agent)
            app = task.get("current_app") or ""
        if TIKTOK_PKG not in app and "For You" not in text:
            raise RuntimeError("没进到 TikTok（当前前台：%s）。检查桌面是否有图标、App 是否被踢登录" % (app or "未知"))
        # TikTok 会恢复上次停留的页面（常见于上一轮停在发布页/创作流程），先退回主界面
        text = _ensure_feed(agent, task, text)
        app = task.get("current_app") or app
        if "For You" not in text:
            raise RuntimeError("退不回 TikTok 主界面（可能卡在创作流程或停在个人页），需要人工看一眼")
        _step(task, "open", "ok", "前台 %s，已回到主界面" % (app or "TikTok"))
        if task["stop"]:
            return _finish(task, "canceled", "已取消")

        # 5) 点 ＋ 进相册
        _step(task, "create", "running")
        ok, err = _click_any(agent,
                             {"content_desc": "Create"},
                             {"resource_id": _ID + "onr"},
                             {"text": "Create"}, wait_after=2500)
        if not ok:
            raise RuntimeError("点不到发布按钮 ＋：%s" % err)
        time.sleep(2)
        ok, err = _click_any(agent,
                             {"resource_id": _ID + "upload_hot_area"},
                             {"content_desc": "Upload"},
                             {"text": "Upload"}, wait_after=3000)
        text = _snap(task, agent, save=True, tag="gallery")
        if not ok and "Select multiple" not in text and "Recents" not in text:
            # 相机页的相册入口偶尔点不中元素（控件被遮），兜底按坐标点左下角那块缩略图
            try:
                agent.tap(500, 820, wait_after=3000)
            except Exception:
                pass
            text = _snap(task, agent, save=True, tag="gallery2")
        if "Select multiple" not in text and "Recents" not in text:
            raise RuntimeError("没打开相册：%s" % err)
        _step(task, "create", "ok", "相册已打开")
        if task["stop"]:
            return _finish(task, "canceled", "已取消")

        # 6) 选最新视频（相册按时间倒序，第一格理应是刚推送的那条）
        _step(task, "pick", "running")
        # 先核对这一格到底是不是我们要发的那条：和已存封面比，不一致就退出去重进再试，
        # 宁可停下也不要发错视频。没有封面时顺手把这一格存成封面。
        _check_pick(task, agent, text)
        agent.tap(*CELL1, wait_after=2000)
        _snap(task, agent, save=True, tag="picked")
        _step(task, "pick", "ok", "已选第一格")

        # 7) 相册 → 编辑页
        _step(task, "edit", "running")
        ok, err = _click_any(agent,
                             {"resource_id": _ID + "y1w"},
                             {"text": "Next"}, wait_after=9000)
        if not ok:
            raise RuntimeError("相册页点不到 Next：%s" % err)
        text = _snap(task, agent)
        if "Post" in text and "Add description" in text:
            pass                                  # 有些账号直达发布页
        _step(task, "edit", "ok", "已过剪辑页")

        # 7.5) 看画面认内容（编辑页的视频是全屏播放的，这里抓的就是视频帧）
        _step(task, "scene", "running")
        frames = _grab_frames(task, agent, wait_after=0)
        # 剪辑页的帧才是这条视频的真实画面：没封面就用它补，有封面就顺手更新（相册缩略图会缓存旧图）
        if frames:
            try:
                _write_poster(task["file_id"], _crop_edit_frame(frames[0]))
            except Exception:
                pass
        fn = task.get("_caption_fn")
        if not task["caption"] and fn:
            try:
                info, ai_err = fn(frames)
            except Exception as e:
                info, ai_err = {}, "看图写文案失败：%s" % e
            if info:
                with _lock:
                    task["scene"] = info.get("scene") or ""
                    task["scene_tags"] = info.get("tags") or []
                    task["suggestions"] = info.get("captions") or []
                    task["scores"] = info.get("scores") or []
                    if task["suggestions"]:
                        task["caption"] = task["suggestions"][0]
                        task["caption_auto"] = True
            if ai_err:
                _step(task, "scene", "ok", "画面没认出来（%s），文案留空等你写" % ai_err[:60])
            else:
                _step(task, "scene", "ok",
                      "画面：%s" % (task["scene"] or "已识别")[:60])
        else:
            _step(task, "scene", "ok", "已抓取画面帧（文案已给，不需要识别）")
        if task["stop"]:
            return _finish(task, "canceled", "已取消")

        # 8) 编辑页 → 发布页
        _step(task, "publish", "running")
        if not ("Add description" in text or "Post" in text):
            ok, err = _click_any(agent,
                                 {"resource_id": _ID + "q16"},
                                 {"text": "Next"}, wait_after=9000)
            if not ok:
                raise RuntimeError("编辑页点不到 Next：%s" % err)
            text = _snap(task, agent)
        if "Add description" not in text and "Post" not in text:
            raise RuntimeError("没进到发布页（界面：%s）" % (text[:80].replace("\n", " ") or "空"))
        _step(task, "publish", "ok", "已在发布页")
        if task["stop"]:
            return _finish(task, "canceled", "已取消")

        # 9) 填文案
        _step(task, "caption", "running")
        if task["caption"]:
            _type_caption(task, agent)
        else:
            _step(task, "caption", "ok", "没给文案，留空")
        # 10) 待确认
        _snap(task, agent, save=True, tag="ready")
        _step(task, "wait", "running", "等你确认")
        _finish(task, "ready", "")

    except Exception as e:
        msg = str(e) or e.__class__.__name__
        for s in task["steps"]:
            if s["state"] == "running":
                _step(task, s["key"], "fail", msg)
        _finish(task, "failed", msg)


def _dismiss_input_panel(agent, task):
    """让底部的 Post 按钮真的能点。

    填完文案后有两样东西挡住 Post，顺序不能反：
    ① TikTok 的 hashtag 联想面板（文案里还留着没打完的 #tag 时弹出）——先补一个空格收掉它；
    ② 输入法键盘——再按一次返回收掉（刚打完字，键盘一定开着，按返回是安全的）。
    验收标准：Post / Drafts / Music Usage Confirmation 三个词同时在界面里，
    说明底部那一条真的露出来了（键盘挡着时 Post 元素还在树里，所以不能只看 Post）。
    """
    for _ in range(2):
        try:
            agent.input_text(" ", clear_first=False)
        except Exception:
            pass
        time.sleep(1)
        try:
            agent.back()
        except Exception:
            pass
        time.sleep(2.5)
        text = _snap(task, agent)
        if "Post" in text and "Drafts" in text and "Music Usage Confirmation" in text:
            return text
        if "Post" not in text:
            # 退过头了（回到剪辑页）→ 重新点 Next 回发布页
            _click_any(agent, {"resource_id": _ID + "q16"}, {"text": "Next"}, wait_after=6000)
            text = _snap(task, agent)
            if "Post" in text and "Drafts" in text and "Music Usage Confirmation" in text:
                return text
    return _snap(task, agent)


def _type_caption(task, agent):
    typed, notes = sanitize_caption(task["caption"])
    ok, err = _click_any(agent,
                         {"resource_id": _ID + "had"},
                         {"text": "Add description..."}, wait_after=1500)
    if not ok:
        raise RuntimeError("点不到文案输入框：%s" % err)
    agent.input_text(typed, clear_first=True)
    time.sleep(1.5)
    text = _snap(task, agent)
    actual = _read_caption(agent, text)
    good = bool(actual) and _norm(actual) == _norm(typed)
    # 输入法自动纠错会把生僻词改掉（实测 "rig" 被改成 "right"），重打一次通常就好
    if not good:
        try:
            agent.click(resource_id=_ID + "had", wait_after=1000)
            agent.input_text(typed, clear_first=True)
            time.sleep(1.5)
            text = _snap(task, agent)
            actual2 = _read_caption(agent, text)
            if actual2 and _norm(actual2) == _norm(typed):
                actual, good = actual2, True
            else:
                actual = actual2 or actual
        except Exception:
            pass
    with _lock:
        task["caption_typed"] = typed
        task["caption_actual"] = actual
        task["caption_ok"] = good
    note = ""
    if notes:
        uniq = []
        for n in notes:
            if n not in uniq:
                uniq.append(n)
        note = "；网关只吃 ASCII，已替换：" + "、".join(uniq[:8]) + ("…" if len(uniq) > 8 else "")
    if good:
        _step(task, "caption", "ok", "文案已填并回读一致" + note)
    else:
        _step(task, "caption", "ok",
              "文案填了但回读不一致（填「%s」/ 现在「%s」）%s"
              % (typed[:60], (actual or "空")[:60], note))
    text = _dismiss_input_panel(agent, task)
    if not ("Post" in text and "Drafts" in text):
        raise RuntimeError("收不掉输入法面板，Post 按钮没露出来")


def _read_caption(agent, text):
    """读 EditText 当前内容：优先单元素读（完整），退回界面文本（会截断）。"""
    try:
        res = agent.element_text(resource_id=_ID + "had")
        v = (res.get("result_text") or res.get("message") or "").strip()
        if v and "Add description" not in v:
            return v
    except Exception:
        pass
    import re
    for pat in (r'"([^"]*)"\s*\(EditText\)', r'\(EditText\)[^\n]*?"([^"]*)"'):
        m = re.search(pat, text or "")
        if m:
            v = m.group(1).strip().rstrip(".…").strip()
            if v and "Add description" not in v:
                return v
    return ""


def retype(tid, caption):
    """改完文案后重新填一次（任务必须停在发布页）。"""
    task = get(tid)
    if not task:
        raise RuntimeError("任务不存在")
    if task["state"] not in ("ready", "running"):
        raise RuntimeError("任务状态不对（%s）" % task["state"])
    agent = task.get("_agent")
    if not agent:
        raise RuntimeError("任务里没有活的连接，只能重来一次")
    with _lock:
        task["caption"] = caption
    _step(task, "caption", "running")
    _type_caption(task, agent)
    _snap(task, agent, save=True, tag="ready")
    _step(task, "wait", "running", "等你确认")
    return _public(task)


# ---------------- 确认 / 取消 ----------------
def _ensure_client(task):
    """重启后任务里没有 client 对象，按 .env 现开一个。"""
    client = task.get("_client")
    if client is None:
        import duoplus
        client = duoplus.DuoPlus()
        with _lock:
            task["_client"] = client
    return client


def _ensure_agent(task):
    """同上，agent 也是进程内的对象，重启后要重建。"""
    agent = task.get("_agent")
    if agent is None:
        client = _ensure_client(task)
        phone = client.find(task["image_id"])
        if phone.get("status") != 1 or not phone.get("ip"):
            raise RuntimeError("云机现在不在运行中（%s），没法代点发布"
                               % phone.get("status_text"))
        agent = client.agent(phone)
        with _lock:
            task["_agent"] = agent
            task["phone_name"] = phone.get("name") or task.get("phone_name") or ""
    return agent


def confirm(tid):
    task = get(tid)
    if not task:
        raise RuntimeError("任务不存在")
    if task["state"] != "ready":
        raise RuntimeError("还没准备好（当前状态 %s）" % task["state"])
    with _lock:
        task["state"] = "posting"
    _save_tasks()
    threading.Thread(target=_do_post, args=(task,), daemon=True).start()
    return _public(task)


def _file_on_device(client, pid, name, timeout=40):
    """去设备上确认文件真的在相机目录里。接口回执不算数。"""
    stem = (name or "").rsplit(".", 1)[0][:40]
    if not stem:
        return True
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            out = client.shell([pid], "ls /sdcard/DCIM/Camera 2>/dev/null")
            content = (out.get(pid) or {}).get("content") or ""
            if stem in content:
                return True
        except Exception:
            pass
        time.sleep(5)
    return False


def _norm_text(s):
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _verify_posted(task, agent, tries=3):
    """去 Profile 找最新一条，把界面上的文案和本任务的文案比。

    界面动作（回到 For You、发布页关闭）不能当成功判据：上传失败、账号掉线、
    被风控拦下时界面也会退回去。只有「账号里真的出现这条」才算发出去。
    返回 (ok, 说明)。
    """
    want = _norm_text(task.get("caption") or "")
    if len(want) < 12:
        return False, "文案太短，没法据此核对"
    head = want[:28]
    note = "没打开 Profile"
    for i in range(tries):
        try:
            # 可能被别的 App 抢了前台（点错、系统弹窗），先确保在 TikTok 里
            if TIKTOK_PKG not in (task.get("current_app") or ""):
                agent.home()
                time.sleep(1.5)
                _click_any(agent, {"text": "TikTok"}, {"content_desc": "TikTok"}, wait_after=6000)
            text = _ensure_feed(agent, task, tries=4)
            ok, _ = _click_any(agent, {"content_desc": "Profile"}, {"text": "Profile"},
                               wait_after=6000)
            if not ok:
                agent.tap(910, 955, wait_after=6000)
            text = _snap(task, agent, save=(i == 0), tag="verify-profile")
            if "Followers" not in text and "Likes" not in text:
                note = "进不去 Profile"
                time.sleep(4)
                continue
            # 网格第一格 = 最新一条
            agent.tap(167, 547, wait_after=6000)
            text = _snap(task, agent, save=(i == 0), tag="verify-video")
            got = _norm_text(text)
            if head in got:
                _ensure_feed(agent, task, tries=3)
                return True, "Profile 最新一条的文案对上了"
            note = "最新一条的文案对不上：界面里没找到「%s…」" % head[:20]
            _ensure_feed(agent, task, tries=3)
        except Exception as e:
            note = "核对时出错：%s" % (str(e)[:80] or e.__class__.__name__)
        time.sleep(4)
    return False, note


def resume(tid):
    """重跑一条被进程重启打断的任务（只对 interrupted 开放）。"""
    task = get(tid)
    if not task:
        raise RuntimeError("任务不存在")
    if task["state"] != "interrupted":
        raise RuntimeError("只有中断的任务能重跑（当前 %s）" % task["state"])
    busy = active()
    if busy and busy["id"] != tid:
        raise RuntimeError("已有一个任务在进行（%s）" % busy["id"])
    with _lock:
        task["state"] = "running"
        task["stop"] = False
        task["error"] = ""
        for s in task["steps"]:
            if s["state"] == "running":
                s["state"] = "pending"
    _save_tasks()
    threading.Thread(target=_run, args=(task,), daemon=True).start()
    return _public(task)


def _do_post(task):
    agent = task.get("_agent")
    try:
        if not agent:
            agent = _ensure_agent(task)
        text = _snap(task, agent)
        # 「Music Usage Confirmation」有两种界面：发布页底部的那一行（可以点出说明页），
        # 以及它自己的说明页（只有一个返回箭头）。踩过坑：点底部那行文字会跳进说明页，
        # 发布页消失，Post 就点不到了 —— 所以这里只负责从说明页退回来，不去勾它。
        # 不勾的代价是多一个「Post video」二次确认框，那个已经自动处理。
        for _ in range(2):
            if "Music Usage Confirmation" in text and "Drafts" not in text:
                try:
                    agent.back()
                except Exception:
                    pass
                time.sleep(2)
                text = _snap(task, agent)
            else:
                break
        if not ("Post" in text and "Drafts" in text):
            # 例如用户中途点过文案框，键盘/联想面板又起来了
            text = _dismiss_input_panel(agent, task)
        ok, err = _click_any(agent,
                             {"resource_id": _ID + "tk5"},
                             {"text": "Post"}, wait_after=3000)
        if not ok:
            raise RuntimeError("点不到 Post 按钮：%s" % err)
        # 没有勾音乐确认时会弹二次确认框
        time.sleep(2.5)
        text = _snap(task, agent)
        if "Accept Confirmation" in text or "Post video" in text:
            ok, err = _click_any(agent, {"text": "Post video"},
                                 {"content_desc": "Post video"}, wait_after=3000)
            if not ok:
                raise RuntimeError("二次确认框点不到 Post video：%s" % err)
        time.sleep(12)
        text = _snap(task, agent, save=True, tag="posted")
        low = (text or "").lower()
        left = ("Drafts" not in text) and ("Music Usage Confirmation" not in text)
        if "For You" in text and left:
            verdict = "已点 Post，发布页已关闭"
        elif left:
            verdict = "已点 Post，发布页已关闭（视频可能还在上传）"
        elif "your video" in low or "being posted" in low or "uploading" in low:
            verdict = "已提交，界面上还在上传中"
        else:
            verdict = "仍停在发布页，没点上或被弹窗拦住 —— 去 Profile 看一眼"

        # 界面动作不算成功判据。去 Profile 找最新一条，文案对得上才算发出去。
        verified, detail = _verify_posted(task, agent)
        if verified:
            verdict = verdict + "；Profile 已确认"
            final = "posted"
        else:
            verdict = verdict + "；Profile 没核对上（%s）" % detail
            final = "unverified"
        with _lock:
            task["verdict"] = verdict
        _step(task, "wait", "ok", verdict)
        _finish(task, final, "" if verified else detail)
        _log({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "task": task["id"], "user": task["user"],
            "image_id": task["image_id"], "phone_name": task["phone_name"],
            "file_id": task["file_id"], "file_name": task["file_name"],
            "caption": task["caption"], "caption_actual": task["caption_actual"],
            "caption_ok": task["caption_ok"], "verdict": verdict,
            "state": final, "verified": bool(verified), "verify": detail,
            "template": ((task["scores"] or [{}])[0] or {}).get("tag"),
            "shot": "%s-posted.webp" % task["id"],
        })
        # 发出去的文案沉淀进文案库：你改过的标 edited，下次写文案会拿它当样例
        try:
            import copywriter
            copywriter.remember(
                task["caption"],
                source="edited" if not task.get("caption_auto") else "auto",
                edited=not task.get("caption_auto"),
                file_id=task["file_id"], file_name=task["file_name"],
                scene=(task.get("scene") or "")[:120], task=task["id"])
        except Exception:
            pass
    except Exception as e:
        msg = str(e) or e.__class__.__name__
        _snap(task, agent, save=True, tag="post-failed") if agent else None
        _step(task, "wait", "fail", msg)
        _finish(task, "failed", msg)


def cancel(tid):
    task = get(tid)
    if not task:
        raise RuntimeError("任务不存在")
    with _lock:
        task["stop"] = True
    if task["state"] == "ready":
        agent = task.get("_agent")
        try:
            # 退回主界面并丢掉草稿，否则下次开 App 会恢复到这个发布页
            text = _ensure_feed(agent, task, tries=6)
            agent.home()
            ok = "For You" in text or ("Home" in text and "Profile" in text)
            note = "已取消，草稿已丢弃，已退回桌面" if ok else "已取消，但可能还停在创作页，下次发布前会自动清理"
        except Exception:
            note = "已取消，已退回桌面"
        _finish(task, "canceled", note)
    else:
        _step(task, "wait", "fail", "已请求取消")
    return _public(task)


def _finish(task, state, error):
    with _lock:
        task["state"] = state
        if error:
            task["error"] = error
        task["updated"] = time.time()
    # 一轮跑完先落盘，再补封面（补封面是后台线程，可能跑很久，不能让它影响记录）
    _save_tasks()
    if state in ("posted", "canceled"):
        try:
            autofill_posters(task.get("image_id"))
        except Exception:
            pass
    if state == "failed":
        _log({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "task": task["id"], "user": task["user"],
            "image_id": task["image_id"], "phone_name": task["phone_name"],
            "file_id": task["file_id"], "file_name": task["file_name"],
            "caption": task["caption"], "state": "failed", "error": error,
        })


# ---------------- 素材封面 ----------------
# 云盘的列表接口不给缩略图，也没有下载地址；只能用云机自己拍：
# 单独推送一个素材 → 进 TikTok 相册（刚推的那条一定在第一格）→ 截屏 → 裁第一格。
# 一次推送一条，保证「第一格 = 这个文件」，不会张冠李戴。
POSTER_DIR = DATA_DIR / "posters"
POSTER_INDEX = POSTER_DIR / "index.json"
POSTER_CROP = (8, 232, 238, 480)     # 相册第一格在 720x1280 截图里的位置
# 剪辑页是全屏播放的，裁掉顶部「Add sound」栏、右侧按钮列和底部条，剩下的才是画面
EDIT_CROP = (20, 150, 640, 1100)
THUMB_DIR = POSTER_DIR / "thumbs"    # 相册第一格的小图：只用来核对「选中的是不是这条」
_poster_lock = threading.Lock()
_index_lock = threading.Lock()


def auto_poster_enabled():
    """默认开着；想关就在 .env 里写 AUTO_POSTER=0。"""
    return str(os.environ.get("AUTO_POSTER", "1")).strip().lower() not in ("0", "false", "no", "off")


def autofill_posters(image_id=None, skip=()):
    """后台把「云盘里有、但还没封面」的素材逐条拍一遍。

    只在发布任务结束后触发；一旦有人开始新任务就立刻让路（别抢云机）。
    """
    if not auto_poster_enabled():
        return None

    def worker():
        try:
            import duoplus
            if _poster_lock.locked():
                return
            client = duoplus.DuoPlus()
            files = [f["id"] for f in client.cloud_files(pagesize=100)]
            have = posters()
            want = [f for f in files if f not in have and f not in set(skip or ())]
            if not want:
                return
            ident = image_id
            if not ident:
                phones = client.phones()
                ident = phones[0]["id"] if phones else None
            if not ident:
                return
            try:
                was_off = client.find(ident)["status"] != 1
            except Exception:
                was_off = True
            try:
                for fid in want:
                    if active() is not None:      # 有发布任务在跑，让路
                        return
                    try:
                        make_posters(ident, [fid], keep_on=True)
                    except Exception:
                        continue                  # 单条失败别整批停掉
            finally:
                if was_off:
                    try:
                        client.power_off([ident])
                    except Exception:
                        pass
        except Exception:
            return

    t = threading.Thread(target=worker, daemon=True, name="autofill-posters")
    t.start()
    return t


def _index_poster(fid):
    """把一条封面登记进索引（读-改-写放在锁里，避免两个线程互相覆盖）。"""
    try:
        with _index_lock:
            idx = {}
            try:
                idx = json.loads(POSTER_INDEX.read_text(encoding="utf-8")) or {}
            except Exception:
                idx = {}
            idx[fid] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S")}
            POSTER_DIR.mkdir(parents=True, exist_ok=True)
            tmp = POSTER_INDEX.with_suffix(".tmp")
            tmp.write_text(json.dumps(idx, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(POSTER_INDEX)
    except Exception:
        pass


def posters():
    """{file_id: {"ts": 生成时间}} —— 以磁盘上的封面文件为准，索引只补时间。"""
    idx = {}
    try:
        idx = json.loads(POSTER_INDEX.read_text(encoding="utf-8")) or {}
    except Exception:
        idx = {}
    try:
        for p in POSTER_DIR.glob("*.webp"):
            fid = p.stem
            if fid not in idx:
                idx[fid] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S",
                                               time.localtime(p.stat().st_mtime))}
        # 顺手清掉「索引里有、文件已经不在」的旧条目（素材被删或改名了）
        for fid in [k for k in idx if not (POSTER_DIR / ("%s.webp" % k)).exists()]:
            idx.pop(fid, None)
    except Exception:
        pass
    return idx


def poster_file(fid):
    p = POSTER_DIR / ("%s.webp" % fid)
    return p if p.exists() else None


def _crop_first_cell(shot):
    """把整屏截图裁成第一格的封面；没装 Pillow 就原样返回。"""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(shot))
        x1, y1, x2, y2 = POSTER_CROP
        im = im.crop((x1, y1, min(x2, im.width), min(y2, im.height))).convert("RGB")
        im.thumbnail((320, 320))
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=82)
        return buf.getvalue()
    except Exception:
        return shot


def _ahash(blob, size=8):
    """平均哈希：用来看两张图是不是同一个画面（相册没刷新时第一格会是旧的）。"""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(blob)).convert("L").resize((size, size))
        px = list(im.getdata())
        avg = sum(px) / float(len(px) or 1)
        bits = 0
        for i, v in enumerate(px):
            if v >= avg:
                bits |= 1 << i
        return bits
    except Exception:
        return None


def _same_pic(a, b, tol=10):
    if a is None or b is None:
        return False
    return bin(a ^ b).count("1") <= tol


def _poster_hash(fid):
    p = POSTER_DIR / ("%s.webp" % fid)
    try:
        return _ahash(p.read_bytes())
    except Exception:
        return None


def _write_poster(fid, blob):
    try:
        POSTER_DIR.mkdir(parents=True, exist_ok=True)
        (POSTER_DIR / ("%s.webp" % fid)).write_bytes(blob)
        _index_poster(fid)
        return True
    except Exception:
        return False


def _looks_like_other(blob, fid):
    """新截的封面和别的素材撞图 → 说明相册还没刷新，这一格不是刚推的那条。"""
    h = _ahash(blob)
    if h is None:
        return False
    try:
        for p in POSTER_DIR.glob("*.webp"):
            if p.stem == fid:
                continue
            if _same_pic(h, _ahash(p.read_bytes())):
                return True
    except Exception:
        pass
    return False


def _shoot_log(msg):
    """拍封面的流水，方便事后查哪张可疑。"""
    try:
        POSTER_DIR.mkdir(parents=True, exist_ok=True)
        line = "%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        with (POSTER_DIR / "shoot.log").open("a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def _crop_edit_frame(shot):
    """从剪辑页（视频全屏播放）截一张干净的封面：裁掉顶部操作栏、右侧按钮和底部条。"""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(shot)).convert("RGB")
        x1, y1, x2, y2 = EDIT_CROP
        im = im.crop((x1, y1, min(x2, im.width), min(y2, im.height)))
        im.thumbnail((320, 480))
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=82)
        return buf.getvalue()
    except Exception:
        return shot


def _thumb_path(fid):
    return THUMB_DIR / ("%s.webp" % fid)


def _thumb_hash(fid):
    try:
        return _ahash(_thumb_path(fid).read_bytes())
    except Exception:
        return None


def _write_thumb(fid, blob):
    try:
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        _thumb_path(fid).write_bytes(blob)
        return True
    except Exception:
        return False


def _reopen_picker(agent, task=None):
    """相册左上角 X（实测相对坐标 78,55）回相机页，再点一次相册入口，逼它重新扫一遍。"""
    try:
        agent.tap(78, 55)
    except Exception:
        pass
    time.sleep(2)
    _click_any(agent, {"resource_id": _ID + "upload_hot_area"},
               {"content_desc": "Upload"}, {"text": "Upload"}, wait_after=3000)
    time.sleep(2)


def _check_pick(task, agent, text=None):
    """发布前核对相册第一格是不是我们这条素材。

    比的是「相册第一格小图」的历史记录（THUMB_DIR），不是展示用的封面：
    TikTok 相册的缩略图会缓存旧图，只有同源比对才说明「选中的还是同一条」。
    """
    fid = task.get("file_id")
    for attempt in range(3):
        blob = _crop_first_cell(task.get("screen") or b"")
        if not blob:
            return
        have = _thumb_hash(fid)
        if have is None:
            _write_thumb(fid, blob)
            with _lock:
                task["pick_check"] = "saved"
            return
        if _same_pic(_ahash(blob), have):
            with _lock:
                task["pick_check"] = "ok"
            return
        # 和封面不一致：相册可能还没刷新，退出去等一会儿重进
        time.sleep(6)
        _reopen_picker(agent)
        _snap(task, agent, save=True, tag="pickretry%d" % (attempt + 1))
    with _lock:
        task["pick_check"] = "mismatch"
    raise RuntimeError("相册第一格和这条素材的历史记录对不上（相册可能还没刷新），"
                       "为了不发错视频已经停下，等一下重试就行")


def make_posters(image_id, file_ids, progress=None, keep_on=False):
    """给一批云盘视频拍封面。返回 {"done": [...], "failed": {fid: 原因}}。

    keep_on=True：这批是我们自己开机的，拍完先别关（调用方连续拍多批时用，
    免得每批都开关机浪费两分钟）。"""
    import duoplus
    if not _poster_lock.acquire(blocking=False):
        raise RuntimeError("已经在拍封面了，等这一批跑完")
    client = None
    started = False
    done, failed = [], {}
    try:
        client = duoplus.DuoPlus()
        phone = client.find(image_id)
        if phone["status"] != 1:
            client.power_on([image_id])
            client.wait_running([image_id], timeout=300, interval=8)
            phone = client.find(image_id)
            started = True
        ag = client.agent(phone)
        scratch = {"id": "poster", "screen": None, "screen_ts": 0, "current_app": ""}
        try:
            ag.home()
            time.sleep(2)
            _click_any(ag, {"text": "TikTok"}, {"content_desc": "TikTok"}, wait_after=7000)
            _ensure_feed(ag, scratch)
        except Exception as e:
            raise RuntimeError("进不去 TikTok：%s" % str(e)[:120])

        for i, fid in enumerate(file_ids):
            if progress:
                try:
                    progress(i, len(file_ids), fid)
                except Exception:
                    pass
            try:
                r = client.push_files([fid], [image_id], dest_dir="/sdcard/DCIM/Camera")
                if r.get("fail"):
                    raise RuntimeError("推送失败：%s" % str(r["fail"])[:120])
                time.sleep(15)         # 等媒体库扫到，太早相册第一格还是上一段视频
                ok, err = _click_any(ag, {"content_desc": "Create"},
                                     {"resource_id": _ID + "onr"}, wait_after=3500)
                if not ok:
                    raise RuntimeError("点不到 ＋：%s" % err)
                ok, err = _click_any(ag, {"resource_id": _ID + "upload_hot_area"},
                                     {"content_desc": "Upload"}, wait_after=5000)
                if not ok:
                    raise RuntimeError("没进相册：%s" % err)
                # 这一格必须是刚推的那条：连抓两次，抓到同一格才算稳定
                # （推送后媒体库没扫完时，第一格还是上一段视频，重进一次才会刷成新的）
                blob, prev = b"", None
                for attempt in range(3):
                    st = ag.ui_state()
                    shot = st.get("screenshot") or b""
                    if not shot:
                        raise RuntimeError("没截到图")
                    blob = _crop_first_cell(shot)
                    h = _ahash(blob)
                    if prev is not None and _same_pic(h, prev):
                        break
                    prev = h
                    time.sleep(6)
                    _reopen_picker(ag)
                # 这张只是「身份小图」，用来以后核对选中的是不是同一条
                _write_thumb(fid, blob)
                # 真正给人看的封面：选中它 → 进剪辑页，抓 t≈0 那一帧
                # （视频是播放的，越晚抓越随机；固定抓开头，多条封面才对得上各自的片子）
                ag.tap(*CELL1)
                time.sleep(2)
                ok, err = _click_any(ag, {"resource_id": _ID + "y1w"},
                                     {"text": "Next"}, wait_after=1200)
                if not ok:
                    raise RuntimeError("点不到下一步：%s" % err)
                st = ag.ui_state()
                shot2 = st.get("screenshot") or b""
                if not shot2:
                    raise RuntimeError("剪辑页没截到画面")
                frame = _crop_edit_frame(shot2)
                _write_poster(fid, frame)
                _shoot_log("ok %s" % fid)
                done.append(fid)
            except Exception as e:
                failed[fid] = str(e)[:160]
            finally:
                # 拍完退回桌面，再重新开 TikTok —— 比在创作流程里连按返回可靠
                # （相册/相机页的返回键常被吞，导致下一条点不到 ＋）
                try:
                    ag.home()
                    time.sleep(2)
                    _click_any(ag, {"text": "TikTok"}, {"content_desc": "TikTok"},
                               wait_after=6000)
                    txt = _ensure_feed(ag, scratch, tries=8)
                    if "For You" not in txt:
                        ag.home()
                        time.sleep(1.5)
                        _click_any(ag, {"text": "TikTok"}, wait_after=6000)
                        _ensure_feed(ag, scratch, tries=6)
                except Exception:
                    pass

        idx = posters()
        for fid in done:
            idx[fid] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S")}
        try:
            POSTER_DIR.mkdir(parents=True, exist_ok=True)
            POSTER_INDEX.write_text(json.dumps(idx, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
        except OSError:
            pass
    finally:
        if started and client is not None and not keep_on:
            try:
                client.power_off([image_id])
            except Exception:
                pass
        _poster_lock.release()
    return {"done": done, "failed": failed}
