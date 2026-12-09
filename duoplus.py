# -*- coding: utf-8 -*-
"""
DuoPlus 云手机 API 客户端 · 纯 Python 标准库，零第三方依赖。

两层接口：
  1) 平台 API（管理面）：开机/关机/重启/列表/余额
     POST https://openapi.duoplus.net/api/v1/cloudPhone/...
     Header: DuoPlus-API-Key
  2) 自动化网关（控制面）：截图/读 UI/点击/输入/滑动/起 App
     POST https://agent-gateway.duoplus.net/agent-command
     Header: Authorization: Bearer <key> + CloudIP + Region

文档：
  https://help.duoplus.net/docs/Introduction
  https://help.duoplus.net/docs/cloud-phone-list
  https://help.duoplus.net/docs/AIControlled-Cloud-Phone-API

命令行：
  python duoplus.py list
  python duoplus.py balance
  python duoplus.py files                 # 团队云盘文件
  python duoplus.py push FILE_ID -t PHONE_ID   # 云盘文件下发到云机 DCIM/Camera
  python duoplus.py on  "TikTok UK 01"
  python duoplus.py off "TikTok UK 01"
  python duoplus.py shot "TikTok UK 01" -o shot.webp
  python duoplus.py ui  "TikTok UK 01"
  python duoplus.py tap "TikTok UK 01" "TikTok"
  python duoplus.py type "TikTok UK 01" "hello"
  python duoplus.py open "TikTok UK 01" com.zhiliaoapp.musically
"""
import os
import sys
import json
import math
import time
import uuid
import datetime
import argparse
import urllib.request
import urllib.error

DEFAULT_BASE = "https://openapi.duoplus.net"
DEFAULT_GATEWAY = "https://agent-gateway.duoplus.net"
GATEWAY_FALLBACK = "https://ws-agent-gateway.duoplus.net"

# 平台 API 限制：每个接口 QPS = 1
_QPS_GAP = 1.05
_last_call = {}
_qps_lock = None


def _lock():
    global _qps_lock
    if _qps_lock is None:
        import threading
        _qps_lock = threading.Lock()
    return _qps_lock


def _throttle(key):
    """同一个接口两次请求之间至少间隔 1.05 秒。"""
    with _lock():
        last = _last_call.get(key, 0.0)
        wait = _QPS_GAP - (time.time() - last)
        if wait > 0:
            time.sleep(wait)
        _last_call[key] = time.time()


class DuoPlusError(Exception):
    def __init__(self, message, code=None, path=""):
        super().__init__(message)
        self.code = code
        self.path = path


def load_env(path=None):
    """读取同目录 .env（不覆盖已有环境变量），方便命令行直接用。"""
    p = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except OSError:
        pass


load_env()


class DuoPlus:
    """平台管理 API。"""

    def __init__(self, api_key=None, base=None):
        self.api_key = (api_key or os.environ.get("DUOPLUS_API_KEY", "")).strip()
        self.base = (base or os.environ.get("DUOPLUS_BASE", DEFAULT_BASE)).rstrip("/")
        if not self.api_key:
            raise DuoPlusError("缺少 DUOPLUS_API_KEY（写在 .env 或环境变量里）")

    # ---------- 底层 ----------
    def _post(self, path, payload, timeout=40, retries=1):
        url = self.base + path
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        headers = {
            "DuoPlus-API-Key": self.api_key,
            "Content-Type": "application/json",
            "Lang": "zh",
        }
        last_err = None
        for attempt in range(retries + 1):
            _throttle(path)
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                data = json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as e:
                last_err = DuoPlusError("HTTP %s：%s" % (e.code, e.reason), e.code, path)
                if e.code in (429, 502, 503, 504) and attempt < retries:
                    time.sleep(2)
                    continue
                raise last_err
            except Exception as e:
                last_err = DuoPlusError("请求失败：%s" % e, None, path)
                if attempt < retries:
                    time.sleep(2)
                    continue
                raise last_err

            code = data.get("code")
            if code == 200:
                return data.get("data") or {}
            if code in (160006, 160007):
                raise DuoPlusError("%s（%s）" % (data.get("message"), code), code, path)
            raise DuoPlusError("%s（code=%s）" % (data.get("message"), code), code, path)

    # ---------- 只读 ----------
    def phones(self, pagesize=100, **filters):
        """云手机列表。支持 link_status / group_id / name / image_id 等筛选。"""
        out, page, total_page = [], 1, 1
        while page <= total_page:
            payload = {"page": page, "pagesize": max(1, min(int(pagesize), 100))}
            payload.update({k: v for k, v in filters.items() if v is not None})
            data = self._post("/api/v1/cloudPhone/list", payload)
            out.extend(data.get("list") or [])
            total_page = int(data.get("total_page") or 1)
            page += 1
        return [_normalize_phone(p) for p in out]

    def balance(self):
        data = self._post("/api/v1/team/balance", {})
        b = data.get("balance") or {}
        return {
            "balance": b.get("balance", ""),
            "recharge": b.get("recharge_balance", ""),
            "gift": b.get("gift_balance", ""),
        }

    def find(self, ident):
        """按 ID 或名称找一台机器（名称可能重复，取第一台并返回全部匹配）。"""
        phones = self.phones(pagesize=100)
        ident = (ident or "").strip()
        hits = [p for p in phones if p["id"] == ident or p["name"] == ident]
        if not hits:
            raise DuoPlusError("没找到云手机：%s" % ident)
        return hits[0]

    # ---------- 云盘 / 文件下发 ----------
    def cloud_files(self, keyword="", page=1, pagesize=50):
        """团队云盘文件列表。"""
        data = self._post("/api/v1/cloudDisk/list",
                          {"keyword": keyword, "page": page, "pagesize": max(1, min(int(pagesize), 100))})
        return data.get("list") or []

    def push_files(self, file_ids, image_ids, dest_dir="/sdcard/DCIM/Camera"):
        """把云盘文件下发到云机。TikTok 要能扫到视频，必须放 DCIM/Camera。

        返回 {"success": [...], "fail": [{"image_id","id","err"}], "pending": [...]}。
        """
        data = self._post("/api/v1/cloudDisk/pushFiles", {
            "ids": _as_list(file_ids),
            "image_ids": _as_list(image_ids),
            "dest_dir": dest_dir,
        }, timeout=120)
        return data

    # ---------- 写操作 ----------
    def power_on(self, ids):
        return self._post("/api/v1/cloudPhone/powerOn", {"image_ids": _as_list(ids)})

    def power_off(self, ids):
        return self._post("/api/v1/cloudPhone/powerOff", {"image_ids": _as_list(ids)})

    def restart(self, ids):
        return self._post("/api/v1/cloudPhone/restart", {"image_ids": _as_list(ids)})

    def rename(self, pairs):
        """pairs: [(image_id, 新名字), ...]，名字 2–20 字符。"""
        images = [{"image_id": i, "name": n} for i, n in pairs]
        return self._post("/api/v1/cloudPhone/update", {"images": images})

    def proxies(self, pagesize=100):
        """团队代理列表（原始分页响应，只取第一页）。"""
        return self._post("/api/v1/proxy/list", {"page": 1, "pagesize": pagesize})

    def proxy_rows(self, pagesize=100):
        """全部代理。官方示例没有到期字段，原样保留返回里的额外字段。"""
        out, page, total_page = [], 1, 1
        while page <= total_page and page <= 50:
            data = self._post("/api/v1/proxy/list", {
                "page": page,
                "pagesize": max(1, min(int(pagesize), 100)),
            })
            if not isinstance(data, dict):
                break
            rows = data.get("list") or []
            out.extend(r for r in rows if isinstance(r, dict))
            total_page = int(data.get("total_page") or 1)
            if not rows:
                break
            page += 1
        return out

    def collect_proxy_expiry(self, phones):
        """给每台云机配一份代理到期视图。返回 (views, note)。

        绑定关系：列表里的 proxy / proxy_id，否则代理行上的 image_id，
        都没有再逐台查 cloudPhone/info（该接口 QPS=1，12 台大约十几秒）。
        到期时间只认代理记录上真实返回的 expired_at 等同义字段。
        没有代理 ID / host 不算已绑定（01/02 的机房出口 IP 不能当成代理）。
        读失败记 unknown，不写成「未绑定」，也不编造日期。
        """
        notes = []
        rows = []
        try:
            rows = self.proxy_rows()
        except Exception as e:
            notes.append("代理列表读取失败：%s" % e)
        by_id, linked = _index_proxies(rows)
        views = {}
        failed = []
        for phone in phones or []:
            pid = phone.get("id")
            info = None
            if not _phone_states_proxy(phone) and pid not in linked:
                try:
                    info = self.phone_info(pid)
                except Exception as e:
                    views[pid] = proxy_expiry_view(state="unknown", detail=str(e))
                    failed.append(phone.get("name") or pid)
                    continue
            row = linked.get(pid)
            if row is None:
                guess = _phone_proxy_id(phone, info)
                if guess:
                    row = by_id.get(guess)
            views[pid] = build_proxy_expiry(phone, info, row)
        if failed:
            notes.append("这些云机的代理信息没读到：%s" % "、".join(str(x) for x in failed))
        return views, "；".join(notes)

    def init_proxy(self, items):
        """初始化「未配置」的云机：定系统、绑代理、模拟 SIM/语言/时区。

        items: 每项 dict，至少含 image_id；其余可选
          name / os("15pro") / proxy({"id": "3krGC"} 或 {protocol,host,port,user,password})
          sim({"type":2,"country":"GB"}) / locale({"country","timezone","language"})
          ip_scan_channel("ip2location") / dpi_name / network_mode / brand / model
        """
        return self._post("/api/v1/cloudPhone/initProxy", {"images": items},
                          timeout=180)

    def apps(self):
        """团队应用市场里的 App（含版本号）。"""
        return self._post("/api/v1/app/list", {})

    def find_app(self, name_or_pkg, version=None):
        """按名字/包名找 App，返回 (app_id, version_id, 版本名)。"""
        key = (name_or_pkg or "").strip().lower()
        for it in (self.apps().get("list") or []):
            if key in ((it.get("pkg") or "").lower(), (it.get("name") or "").lower()):
                vers = it.get("version_list") or []
                if not vers:
                    raise DuoPlusError("这个 App 没有可装版本：%s" % name_or_pkg)
                pick = vers[0]
                if version:
                    for v in vers:
                        if v.get("name") == version:
                            pick = v
                            break
                    else:
                        raise DuoPlusError("没有这个版本：%s" % version)
                return it.get("id"), pick.get("id"), pick.get("name")
        raise DuoPlusError("应用市场里没有：%s" % name_or_pkg)

    def phone_info(self, ident):
        """单台云机的完整信息（含绑定的代理、检测到的出口 IP / GPS / 语言）。"""
        pid = ident.get("id") if isinstance(ident, dict) else ident
        return self._post("/api/v1/cloudPhone/info", {"image_id": pid})

    def shell(self, ids, command, chunk=900):
        """在云机里跑 root 命令（单条命令上限 1024 字符，超长自动切块 append）。

        ids 可以是一台或多台（名字或 ID）。返回 {id: {"success": bool, "content": str, "message": str}}。
        注意：超长命令切块时只在第一块用 ">", 其余用 ">>"，所以命令里别用引号嵌套太深。
        """
        if isinstance(ids, (str, bytes)):
            ids = [ids]
        pids = []
        for i in ids:
            p = self.find(i) if not isinstance(i, dict) else i
            pids.append(p.get("id"))
        cmd = command
        if len(cmd) <= 1024:
            return self._post("/api/v1/cloudPhone/command", {"image_ids": pids, "command": cmd})
        out = {}
        for n, pid in enumerate(pids):
            first = True
            for i in range(0, len(cmd), chunk):
                part = cmd[i:i + chunk]
                data = self._post("/api/v1/cloudPhone/command",
                                  {"image_ids": [pid],
                                   "command": part if first else "echo %s >> /data/local/tmp/_sh.sh" % part})
                first = False
                out[pid] = data.get(pid) or data.get("image_id") or data
        return out

    def install_app(self, ids, app_id, version_id=None):
        """把市场里的 App 装到云机（云机需处于运行中）。"""
        body = {"image_ids": _as_list(ids), "app_id": app_id}
        if version_id:
            body["version_id"] = version_id
        return self._post("/api/v1/app/install", body, timeout=180)

    # ---- 云号码（买的英国实体号，能收短信）----
    def numbers(self, pagesize=50):
        """团队已购买的云号码列表（含每个号最近一条验证码）。"""
        out = []
        page = 1
        while True:
            data = self._post("/api/v1/cloudNumber/numberList",
                              {"page": page, "pagesize": pagesize})
            items = data.get("list") or []
            out.extend(items)
            if len(out) >= (data.get("total") or 0) or not items:
                break
            page += 1
        return out

    def number_sms(self, number_id, pagesize=20):
        """某个云号码收到的短信（number_id 来自 numbers()）。"""
        return self._post("/api/v1/cloudNumber/smsList",
                          {"number_id": number_id, "page": 1, "pagesize": pagesize})

    def find_number(self, phone_number=None, number_id=None):
        """按号码或 id 找云号码。"""
        for n in self.numbers():
            if number_id and n.get("id") == number_id:
                return n
            if phone_number and n.get("phone_number") == phone_number:
                return n
        return None

    def wait_running(self, ids, timeout=240, interval=8, quiet=False):
        """开机是异步的：轮询到 status==1 且有 ip 为止。返回 (ok, phone)。"""
        ids = _as_list(ids)
        target = ids[0]
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                phones = self.phones(pagesize=100, image_id=ids)
            except DuoPlusError:
                phones = []
            for p in phones:
                if p["id"] == target:
                    last = p
            if last and last["status"] == 1 and last["ip"]:
                return True, last
            if not quiet:
                print("  等待开机… status=%s ip=%s"
                      % (last["status"] if last else "?", last["ip"] if last else ""),
                      file=sys.stderr)
            time.sleep(interval)
        return False, last

    def agent(self, phone):
        """拿到一台运行中机器的自动化网关客户端。"""
        if isinstance(phone, str):
            phone = self.find(phone)
        if phone["status"] != 1:
            raise DuoPlusError("云机没开机（status=%s），先 power_on" % phone["status"])
        if str(phone.get("http_status")) != "1":
            raise DuoPlusError("云机 HTTP 服务未开启（http_status=%s）" % phone.get("http_status"))
        if not phone.get("ip"):
            raise DuoPlusError("云机 ip 为空，稍等几秒再试")
        return Agent(phone["ip"], phone.get("region") or "", api_key=self.api_key)


class Agent:
    """云机自动化网关：读屏 + 操作。"""

    def __init__(self, cloud_ip, region, api_key=None, gateway=None, timeout=310):
        self.api_key = (api_key or os.environ.get("DUOPLUS_API_KEY", "")).strip()
        self.cloud_ip = cloud_ip
        self.region = region or ""
        self.gateway = (gateway or os.environ.get("DUOPLUS_GATEWAY", DEFAULT_GATEWAY)).rstrip("/")
        self.timeout = timeout
        if not self.api_key:
            raise DuoPlusError("缺少 DUOPLUS_API_KEY")
        if not self.cloud_ip:
            raise DuoPlusError("缺少 CloudIP（云机 ip）")

    # ---------- 底层 ----------
    def _post(self, payload, timeout=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": "Bearer " + self.api_key,
            "Content-Type": "application/json",
            "CloudIP": self.cloud_ip,
            "Region": self.region,
        }
        urls = [self.gateway + "/agent-command"]
        if "agent-gateway" in self.gateway:
            urls.append(GATEWAY_FALLBACK + "/agent-command")
        last = None
        # 网关偶尔会掐 TLS 连接（EOF occurred in violation of protocol），
        # 这类网络错误重试两轮基本都能过；HTTP 4xx/5xx 不走这个重试。
        for attempt in range(3):
            transient = False
            for url in urls:
                req = urllib.request.Request(url, data=body, headers=headers, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                        raw = resp.read().decode("utf-8", "replace")
                    return json.loads(raw) if raw.strip() else {}
                except urllib.error.HTTPError as e:
                    detail = ""
                    try:
                        detail = e.read().decode("utf-8", "replace")[:200]
                    except Exception:
                        pass
                    last = DuoPlusError("网关 HTTP %s：%s %s" % (e.code, e.reason, detail), e.code)
                    if e.code in (502, 504) and url == urls[0]:
                        transient = True
                        continue
                    if e.code == 401:
                        raise DuoPlusError(
                            "网关 401：API Key 不对，或云机端没配同一个 Key（控制台里重新保存一次 Key）", 401)
                    raise last
                except Exception as e:
                    last = DuoPlusError("网关请求失败：%s" % e)
                    transient = True
                    continue
            if transient and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            break
        raise last or DuoPlusError("网关请求失败")

    def _submit(self, action, params=None, timeout=None, verb=None):
        # 网关的顶层 action 是"命令动词"：读屏用 get_ui_state，其它 UI 动作一律用 execute，
        # 真正的动作名放在 payload.action_name 里。
        verb = verb or ("get_ui_state" if action == "get_ui_state" else "execute")
        stamp = int(time.time() * 1000)
        token = "%s-%d-%s" % (verb.replace("_", "-"), stamp, uuid.uuid4().hex[:6])
        payload = {
            "operation": "submit",
            "command_id": token,
            "task_id": token + "-task",
            "action": verb,
            "payload": {
                "task_type": "ai",
                "task_id": token + "-task",
                "action": verb,
                "action_name": action.upper(),
                "params": params or {},
            },
        }
        outer = self._post(payload, timeout=timeout)
        if outer.get("state") != "SUCCEEDED":
            raise DuoPlusError("动作 %s 没成功：state=%s %s"
                               % (action, outer.get("state"), outer.get("message") or ""),
                               None, action)
        inner = {}
        rj = outer.get("result_json")
        if rj:
            try:
                inner = json.loads(rj) if isinstance(rj, str) else rj
            except Exception:
                inner = {"raw": rj}
        if inner and inner.get("success") is False:
            raise DuoPlusError("动作 %s 失败：%s" % (action, inner.get("message") or inner.get("error") or ""),
                               None, action)
        inner.setdefault("_outer", outer)
        return inner

    # ---------- 健康 ----------
    def health(self):
        return self._post({"operation": "health"}, timeout=30)

    def ready(self):
        return self._post({"operation": "ready"}, timeout=30)

    # ---------- 读屏 ----------
    def ui_state(self, with_image=True, lang="zh"):
        """返回 {success, text, screenshot(bytes|None), current_app, captured_at}"""
        res = self._submit("get_ui_state", {"lang": lang})
        shot = None
        raw = res.get("screenshot")
        if with_image and raw:
            shot = decode_screenshot(raw)
        return {
            "success": bool(res.get("success", True)),
            "text": res.get("result_text") or res.get("message") or "",
            "screenshot": shot,
            "current_app": res.get("current_app") or "",
            "captured_at": res.get("captured_at"),
            "raw": res,
        }

    # ---------- 点击 ----------
    def click(self, text=None, resource_id=None, content_desc=None,
              class_name=None, element_order=None, wait_after=800):
        params = {"wait_after": wait_after}
        for k, v in (("text", text), ("resource_id", resource_id),
                     ("content_desc", content_desc), ("class_name", class_name)):
            if v is not None:
                params[k] = v
        if element_order is not None:
            params["element_order"] = element_order
        return self._submit("CLICK_ELEMENT", params)

    def long_press(self, duration=1200, **selector):
        params = dict(selector)
        params["duration"] = duration
        return self._submit("LONG_ELEMENT", params)

    def tap(self, x, y, wait_after=500):
        """坐标用 0..1000 的相对值。"""
        return self._submit("CLICK_COORDINATE", {"x": int(x), "y": int(y), "wait_after": wait_after})

    def double_tap(self, x, y):
        return self._submit("DOUBLE_TAP_COORDINATE", {"x": int(x), "y": int(y)})

    # ---------- 输入 ----------
    def input_text(self, content, clear_first=True):
        return self._submit("INPUT_CONTENT", {"content": content, "clear_first": bool(clear_first)})

    def key(self, name="enter"):
        """enter / delete / tab / escape / space"""
        return self._submit("KEYBOARD_OPERATION", {"key": name})

    # ---------- 滑动 ----------
    def swipe(self, direction="up", wait_after=600, **path):
        params = {"direction": direction, "wait_after": wait_after}
        params.update(path)
        return self._submit("SLIDE_PAGE", params)

    # ---------- 导航 ----------
    def open_app(self, package_name, wait_after=1500):
        return self._submit("OPEN_APP", {"package_name": package_name, "wait_after": wait_after})

    def home(self):
        return self._submit("GO_TO_HOME", {})

    def back(self):
        return self._submit("PAGE_BACK", {})

    # ---------- 等待 / 读单个元素 ----------
    def wait(self, ms=1500):
        return self._submit("WAIT_TIME", {"wait_time": int(ms)})

    def wait_for(self, timeout=10, **selector):
        params = dict(selector)
        params["timeout"] = int(timeout)
        return self._submit("WAIT_FOR_SELECTOR", params, timeout=timeout + 30)

    def element_text(self, **selector):
        return self._submit("GET_SINGLE_ELEMENT_TEXT", dict(selector))

    # ---------- 查询 / 中止 ----------
    def query(self, command_id):
        return self._post({"operation": "query", "command_id": command_id}, timeout=30)

    def stop(self, task_id, reason="operation timeout"):
        stamp = int(time.time() * 1000)
        return self._post({
            "operation": "stop",
            "command_id": "stop-%d" % stamp,
            "task_id": task_id,
            "reason": reason,
        }, timeout=60)


# ---------- 工具 ----------
def _as_list(v):
    if isinstance(v, str):
        return [v]
    return list(v or [])


# 7 天内标红（临期），30 天内标黄。cloud.html 的 remainView 用同一组阈值。
NEAR_SECONDS = 7 * 86400
SOON_SECONDS = 30 * 86400
# 早于 2000 或晚于 2100 的数字不当成到期时间（0 / 1970 这类哨兵值）
_EPOCH_MIN = 946684800
_EPOCH_MAX = 4102444800
# DuoPlus 云机 / 云号码用 expired_at。代理文档没写这个字段，同义名只是兜底，解析失败就当没有。
_EXPIRY_KEYS = (
    "expired_at", "expire_at", "expires_at", "expiry_at",
    "expire_time", "expired_time", "expiry_time",
    "end_time", "end_at", "valid_until", "valid_to",
    "expire", "expiry",
)
_PROXY_LINK_KEYS = ("image_id", "phone_id", "cloud_phone_id", "bind_image_id")
_PROXY_LINK_LIST_KEYS = ("image_ids", "phone_ids")


def parse_epoch(v):
    """把接口里的到期时间收成 unix 秒。认不出就返回 None，不猜一个日期。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return _epoch_from_number(v)
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            as_num = _epoch_from_number(float(s))
        except ValueError:
            as_num = None
        if as_num is not None:
            return as_num
        return _epoch_from_text(s)
    return None


def _epoch_from_number(v):
    try:
        t = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(t) or math.isinf(t):
        return None
    for _ in range(2):          # 毫秒、微秒
        if abs(t) >= 1e12:
            t /= 1000.0
        else:
            break
    if t < _EPOCH_MIN or t > _EPOCH_MAX:
        return None
    return int(t)


def _epoch_from_text(s):
    text = s.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = None
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.datetime.strptime(text, fmt)
                break
            except ValueError:
                dt = None
    if dt is None:
        return None
    if dt.tzinfo is None:
        try:
            stamp = time.mktime(dt.timetuple())
        except (OverflowError, ValueError, OSError):
            return None
    else:
        stamp = dt.timestamp()
    return _epoch_from_number(stamp)


def _fmt_ts(v):
    epoch = parse_epoch(v)
    if epoch is None:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch))


def remain_info(epoch, now=None):
    """剩余时间文案。epoch 为空返回 None。level: near / soon / ""。"""
    if epoch is None:
        return None
    if now is None:
        now = time.time()
    delta = float(epoch) - float(now)
    if delta <= 0:
        return {
            "seconds_left": int(math.floor(delta)),
            "days_left": int(math.floor(delta / 86400.0)),
            "text": "已到期",
            "level": "near",
        }
    sec = int(math.floor(delta))
    days = sec // 86400
    hours = (sec % 86400) // 3600
    mins = (sec % 3600) // 60
    if days >= 1 and hours == 0:
        text = "剩 %d 天" % days
    elif days >= 1:
        text = "剩 %d 天 %d 小时" % (days, hours)
    elif hours >= 1 and mins == 0:
        text = "剩 %d 小时" % hours
    elif hours >= 1:
        text = "剩 %d 小时 %d 分" % (hours, mins)
    elif mins >= 1:
        text = "剩 %d 分" % mins
    else:
        text = "即将到期"
    if sec <= NEAR_SECONDS:
        level = "near"
        if text != "即将到期":
            text = "临期 · " + text
    elif sec <= SOON_SECONDS:
        level = "soon"
    else:
        level = ""
    return {
        "seconds_left": sec,
        "days_left": days,
        "text": text,
        "level": level,
    }


def extract_expiry(obj, depth=1):
    """从一个字典里取出第一个能解析的到期时间。没有就 None。"""
    if not isinstance(obj, dict):
        return None
    for key in _EXPIRY_KEYS:
        if key not in obj:
            continue
        epoch = parse_epoch(obj.get(key))
        if epoch is not None:
            return epoch
    if depth <= 0:
        return None
    for nest in ("expire", "expiry", "valid"):
        child = obj.get(nest)
        if isinstance(child, dict):
            epoch = extract_expiry(child, depth=0)
            if epoch is not None:
                return epoch
    return None


def _clean(v):
    if v is None or isinstance(v, bool):
        return ""
    s = str(v).strip()
    if s.lower() in ("none", "null", "nil"):
        return ""
    return s


def _clean_id(v):
    s = _clean(v)
    return "" if s == "0" else s


def _looks_ip(s):
    parts = str(s).split(".")
    if len(parts) != 4:
        return False
    for p in parts:
        if not p.isdigit():
            return False
        n = int(p)
        if n > 255:
            return False
    return True


def proxy_expiry_view(state, detail="", pid="", host="", ip="", area="", name="", epoch=None):
    """看板用的代理到期结构。state: bound / unbound / unknown。"""
    if ip and not _looks_ip(ip):
        host = host or ip
        ip = ""
    view = {
        "state": state,
        "id": _clean_id(pid),
        "name": _clean(name),
        "host": _clean(host),
        "ip": _clean(ip),
        "area": _clean(area),
        "expired_epoch": None,
        "expired_text": "",
        "remain_text": "",
        "remain_level": "",
        "seconds_left": None,
        "days_left": None,
        "detail": _clean(detail)[:160],
    }
    if state == "bound" and epoch is not None:
        view["expired_epoch"] = int(epoch)
        view["expired_text"] = _fmt_ts(int(epoch))
        info = remain_info(int(epoch))
        if info:
            view["remain_text"] = info["text"]
            view["remain_level"] = info["level"]
            view["seconds_left"] = info["seconds_left"]
            view["days_left"] = info["days_left"]
    return view


def _proxy_parts(*objs):
    pid = host = ip = area = name = ""
    for obj in objs:
        if isinstance(obj, str):
            pid = pid or _clean_id(obj)
            continue
        if not isinstance(obj, dict):
            continue
        pid = pid or _clean_id(obj.get("id") if obj.get("id") not in (None, "") else obj.get("proxy_id"))
        host = host or _clean(obj.get("host"))
        ip = ip or _clean(obj.get("ip") or obj.get("out_ip") or obj.get("exit_ip"))
        area = area or _clean(obj.get("area") or obj.get("country"))
        name = name or _clean(obj.get("name"))
    return pid, host, ip, area, name


def _proxy_is_bound(proxy):
    """有代理 ID 或 host 才算绑定。只有出口 IP / 国家不算（机房 IP 也会带这些）。"""
    if isinstance(proxy, str):
        return bool(_clean_id(proxy))
    if not isinstance(proxy, dict):
        return False
    if _clean_id(proxy.get("id") or proxy.get("proxy_id")) or _clean(proxy.get("host")):
        return True
    return False


def _phone_states_proxy(phone):
    return isinstance(phone, dict) and ("proxy" in phone or "proxy_id" in phone)


def _phone_proxy_id(phone, info=None):
    if isinstance(info, dict):
        proxy = info.get("proxy")
        if isinstance(proxy, dict):
            found = _clean_id(proxy.get("id") or proxy.get("proxy_id"))
            if found:
                return found
        elif isinstance(proxy, str) and _clean_id(proxy):
            return _clean_id(proxy)
        found = _clean_id(info.get("proxy_id"))
        if found:
            return found
    if not isinstance(phone, dict):
        return ""
    found = _clean_id(phone.get("proxy_id"))
    if found:
        return found
    proxy = phone.get("proxy")
    if isinstance(proxy, dict):
        return _clean_id(proxy.get("id") or proxy.get("proxy_id"))
    if isinstance(proxy, str):
        return _clean_id(proxy)
    return ""


def _linked_phone_ids(row):
    found = []
    if not isinstance(row, dict):
        return found
    for key in _PROXY_LINK_KEYS:
        if key in row and not isinstance(row.get(key), (list, tuple)):
            val = _clean_id(row.get(key))
            if val:
                found.append(val)
    for key in _PROXY_LINK_LIST_KEYS:
        val = row.get(key)
        if isinstance(val, (list, tuple)):
            found.extend(_clean_id(x) for x in val if _clean_id(x))
        else:
            one = _clean_id(val)
            if one:
                found.append(one)
    return found


def _index_proxies(rows):
    by_id, linked = {}, {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        rid = _clean_id(row.get("id"))
        if rid and rid not in by_id:
            by_id[rid] = row
        for phone_id in _linked_phone_ids(row):
            linked.setdefault(phone_id, row)
    return by_id, linked


def build_proxy_expiry(phone, info, row):
    """合成一台云机的代理到期视图。info 为 None 表示没查 cloudPhone/info。"""
    info_known = isinstance(info, dict)
    if info_known and "proxy" in info:
        bound = _proxy_is_bound(info.get("proxy"))
        source = info.get("proxy")
    elif _phone_states_proxy(phone):
        raw = phone.get("proxy")
        bound = _proxy_is_bound(raw) or bool(_clean_id(phone.get("proxy_id")))
        source = raw if raw not in (None, "") else phone.get("proxy_id")
    elif row is not None:
        bound = True
        source = None
    else:
        return proxy_expiry_view("unknown", detail="未读取")
    if not bound:
        return proxy_expiry_view("unbound")
    pid, host, ip, area, name = _proxy_parts(source, row, {"id": phone.get("proxy_id")} if isinstance(phone, dict) else None)
    epoch = extract_expiry(row) if isinstance(row, dict) else None
    if epoch is None and isinstance(source, dict):
        epoch = extract_expiry(source)
    return proxy_expiry_view(
        "bound", pid=pid, host=host, ip=ip, area=area, name=name, epoch=epoch,
    )


STATUS_TEXT = {
    0: "未配置", 1: "运行中", 2: "已关机", 3: "已过期", 4: "续费逾期",
    10: "开机中", 11: "配置中", 12: "配置失败",
}


def _normalize_phone(p):
    p = dict(p)
    p["status_text"] = STATUS_TEXT.get(p.get("status"), "未知(%s)" % p.get("status"))
    p["created_text"] = _fmt_ts(p.get("created_at"))
    epoch = parse_epoch(p.get("expired_at"))
    info = remain_info(epoch) if epoch is not None else None
    p["expired_epoch"] = epoch
    p["expired_text"] = _fmt_ts(epoch) if epoch is not None else ""
    p["days_left"] = info["days_left"] if info else None
    p["seconds_left"] = info["seconds_left"] if info else None
    p["remain_text"] = info["text"] if info else ""
    p["remain_level"] = info["level"] if info else ""
    p["http_on"] = str(p.get("http_status")) == "1"
    return p


def decode_screenshot(raw):
    """网关返回的是 webp 的 base64（可能带 data: 前缀）。"""
    import base64
    s = raw.strip()
    if s.startswith("data:"):
        s = s.split(",", 1)[1]
    try:
        return base64.b64decode(s)
    except Exception:
        return None


# ---------- 命令行 ----------
def _client(args):
    return DuoPlus(base=getattr(args, "base", None))


def _resolve(client, ident):
    phone = client.find(ident)
    return phone


def main(argv=None):
    ap = argparse.ArgumentParser(description="DuoPlus 云手机命令行")
    ap.add_argument("--base", help="平台 API 域名，默认 openapi.duoplus.net")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出全部云手机")
    sub.add_parser("balance", help="查余额")
    sub.add_parser("proxies", help="列出团队代理")
    sub.add_parser("apps", help="列出应用市场里的 App")
    sub.add_parser("numbers", help="列出已购买的云号码（含最近验证码）")

    p = sub.add_parser("sms", help="看某个云号码收到的短信")
    p.add_argument("number_id", help="云号码 ID（用 numbers 命令查）")

    p = sub.add_parser("files", help="列出团队云盘文件")
    p.add_argument("-k", "--keyword", default="")

    p = sub.add_parser("push", help="把云盘文件下发到云机（默认 DCIM/Camera）")
    p.add_argument("file_ids", nargs="+", help="云盘文件 ID（用 files 命令查）")
    p.add_argument("-t", "--to", required=True, help="云机 ID 或名称")
    p.add_argument("-d", "--dir", default="/sdcard/DCIM/Camera", help="云机上的目标目录")

    for name, tip in (("on", "开机"), ("off", "关机"), ("restart", "重启")):
        p = sub.add_parser(name, help=tip)
        p.add_argument("ids", nargs="+", help="云机 ID 或名称")
        p.add_argument("--wait", action="store_true", help="等到运行中")

    p = sub.add_parser("init", help="初始化未配置云机（定系统 + 绑代理 + 模拟地区）")
    p.add_argument("ids", nargs="+", help="云机 ID 或名称")
    p.add_argument("--proxy", required=True, help="代理 ID（用 proxies 命令查）")
    p.add_argument("--os", default="15pro", help="系统版本，默认 15pro（Android 15(Pro)）")
    p.add_argument("--name", nargs="*", default=None,
                   help="新名字，按 ids 顺序；不传则沿用原名")
    p.add_argument("--country", default="GB", help="SIM/语言地区，默认 GB")
    p.add_argument("--timezone", default="Europe/London", help="时区，默认 Europe/London")
    p.add_argument("--language", default="en-GB", help="语言，默认 en-GB")

    p = sub.add_parser("install", help="装应用市场里的 App（云机需先开机）")
    p.add_argument("ids", nargs="+", help="云机 ID 或名称")
    p.add_argument("app", help="App 名字或包名，如 TikTok / com.zhiliaoapp.musically")
    p.add_argument("--version", help="指定版本号，默认最新")
    p.add_argument("--boot", action="store_true", help="先自动开机，装完再关机")

    p = sub.add_parser("shot", help="截图")
    p.add_argument("id")
    p.add_argument("-o", "--out", default="shot.webp")

    p = sub.add_parser("ui", help="读当前界面元素")
    p.add_argument("id")

    p = sub.add_parser("tap", help="按文字点击")
    p.add_argument("id")
    p.add_argument("text")
    p.add_argument("--order", type=int, default=None)

    p = sub.add_parser("type", help="输入文字")
    p.add_argument("id")
    p.add_argument("text")
    p.add_argument("--no-clear", action="store_true")

    p = sub.add_parser("open", help="启动 App")
    p.add_argument("id")
    p.add_argument("package")

    p = sub.add_parser("go", help="家/返回：home|back")
    p.add_argument("id")
    p.add_argument("where", choices=["home", "back"])

    args = ap.parse_args(argv)
    client = _client(args)

    try:
        if args.cmd == "list":
            phones = client.phones()
            if not phones:
                print("（没有云手机）")
            for p in phones:
                print("%-8s %-16s %-6s %-14s %-10s 到期 %s（%s）  HTTP:%s"
                      % (p["id"], p["name"], p["status_text"], p["os"], p["area"],
                         p["expired_text"] or "未知", p["remain_text"] or "未知",
                         "on" if p["http_on"] else "off"))
            return 0

        if args.cmd == "balance":
            print(json.dumps(client.balance(), ensure_ascii=False))
            return 0

        if args.cmd == "proxies":
            rows = client.proxy_rows()
            if not rows:
                print("（没有代理）")
            for it in rows:
                epoch = extract_expiry(it)
                if epoch is None:
                    exp = "到期未返回"
                else:
                    info = remain_info(epoch)
                    exp = "到期 %s（%s）" % (_fmt_ts(epoch), info["text"] if info else "未知")
                print("%-8s %-16s %-6s %-10s %-16s %s"
                      % (it.get("id"), it.get("host"), it.get("port"),
                         it.get("area") or it.get("country") or "-",
                         it.get("name") or "", exp))
            return 0
        if args.cmd == "apps":
            for it in (client.apps().get("list") or []):
                vers = [v.get("name") for v in (it.get("version_list") or [])][:3]
                print("%-28s %-32s %s" % (it.get("name"), it.get("pkg"), ", ".join(vers)))
            return 0

        if args.cmd == "numbers":
            rows = client.numbers()
            if not rows:
                print("（没有云号码）")
            for n in rows:
                vc = n.get("verification_code") or {}
                print("%-8s %-16s %-8s %-6s 到期 %s  验证码：%s"
                      % (n.get("id"), n.get("phone_number"), n.get("region_name"),
                         n.get("status_name"), n.get("expired_at"),
                         vc.get("code") or "-"))
            return 0

        if args.cmd == "sms":
            data = client.number_sms(args.number_id)
            rows = data.get("list") or []
            if not rows:
                print("（这个号还没收到短信）")
            for m in rows:
                print("%s  %s  %s" % (m.get("received_at") or m.get("created_at"),
                                      m.get("from") or m.get("sender") or "",
                                      m.get("content") or m.get("message") or ""))
            return 0

        if args.cmd == "install":
            ids = [client.find(x)["id"] for x in args.ids]
            app_id, ver_id, ver_name = client.find_app(args.app, args.version)
            started = []
            if args.boot:
                for pid in ids:
                    if client.find(pid).get("status") != 1:
                        client.power_on([pid])
                        started.append(pid)
                for pid in started:
                    client.wait_running([pid], timeout=420, quiet=True)
            print(json.dumps(client.install_app(ids, app_id, ver_id), ensure_ascii=False),
                  "%s %s" % (args.app, ver_name))
            if started:
                print("装完等 40 秒后关机…")
                time.sleep(40)
                client.power_off(started)
            return 0

        if args.cmd == "init":
            ids = [client.find(x)["id"] for x in args.ids]
            names = args.name or []
            items = []
            for i, pid in enumerate(ids):
                it = {"image_id": pid, "os": args.os, "ip_scan_channel": "ip2location",
                      "proxy": {"id": args.proxy},
                      "sim": {"type": 2, "country": args.country},
                      "locale": {"country": args.country, "timezone": args.timezone,
                                 "language": args.language}}
                if i < len(names):
                    it["name"] = names[i]
                items.append(it)
            print(json.dumps(client.init_proxy(items), ensure_ascii=False))
            return 0

        if args.cmd == "files":
            files = client.cloud_files(keyword=args.keyword)
            if not files:
                print("（云盘里没有文件）")
            for f in files:
                print("%-8s %s" % (f.get("id"), f.get("name")))
            return 0

        if args.cmd == "push":
            phone = client.find(args.to)
            res = client.push_files(args.file_ids, [phone["id"]], dest_dir=args.dir)
            print(json.dumps(res, ensure_ascii=False))
            return 0

        if args.cmd in ("on", "off", "restart"):
            ids = [client.find(x)["id"] for x in args.ids]
            fn = {"on": client.power_on, "off": client.power_off, "restart": client.restart}[args.cmd]
            res = fn(ids)
            print(json.dumps(res, ensure_ascii=False))
            if args.cmd == "on" and args.wait:
                ok, phone = client.wait_running(ids)
                print("开机%s：%s ip=%s" % ("完成" if ok else "超时", phone and phone["name"], phone and phone["ip"]))
            return 0

        phone = _resolve(client, args.id)
        agent = client.agent(phone)

        if args.cmd == "shot":
            st = agent.ui_state()
            if st["screenshot"]:
                with open(args.out, "wb") as f:
                    f.write(st["screenshot"])
                print("已保存 %s（%d 字节）" % (args.out, len(st["screenshot"])))
            else:
                print("没拿到截图")
            print(st["text"])
            return 0

        if args.cmd == "ui":
            st = agent.ui_state(with_image=False)
            print(st["text"])
            return 0

        if args.cmd == "tap":
            agent.click(text=args.text, element_order=args.order)
            print("已点击：%s" % args.text)
            return 0

        if args.cmd == "type":
            agent.input_text(args.text, clear_first=not args.no_clear)
            print("已输入：%s" % args.text)
            return 0

        if args.cmd == "open":
            agent.open_app(args.package)
            print("已启动：%s" % args.package)
            return 0

        if args.cmd == "go":
            (agent.home if args.where == "home" else agent.back)()
            print("已%s" % ("回桌面" if args.where == "home" else "返回"))
            return 0

    except DuoPlusError as e:
        print("错误：%s" % e, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
