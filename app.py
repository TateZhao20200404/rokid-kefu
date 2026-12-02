# -*- coding: utf-8 -*-
"""
Rokid 法国达人客服 · 本地版（答疑 + 话术生成 + 话术库）
纯 Python 标准库实现，零第三方依赖。

运行：
  1.（可选）复制 .env.example 为 .env，填入 DEEPSEEK_API_KEY
  2. python app.py  → 浏览器打开 http://127.0.0.1:5000

不停迭代：直接编辑 kb/*.md（改规则、加场景、改话术），
保存后在网页右上角点「重载知识库」，无需重启进程。
"""
import os
import re
import json
import csv
import io
import math
import time
import uuid
import pickle
import base64
import hashlib
import urllib.request
import urllib.error
import urllib.parse
import threading
from collections import Counter
from pathlib import Path
from http import cookies
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
KB_DIR = Path(os.environ.get("KB_DIR", str(BASE_DIR / "kb")))
SCRIPT_FILE = KB_DIR / "话术手册.md"
CONSUMER_FILE = KB_DIR / "消费者话术.md"
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "qa_log.jsonl"
DATA_DIR = BASE_DIR / "data"
INFLUENCER_FILE = DATA_DIR / "influencers.json"
INFLUENCERS = []  # list of dict(id, name, rating, note, created, history[])
CUSTOMER_FILE = DATA_DIR / "customers.json"
CUSTOMERS = []  # list of dict(id, name, channel, contact, status, note, created, history[])


def load_env():
    p = BASE_DIR / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE = os.environ.get("DEEPSEEK_BASE", "https://api.deepseek.com").rstrip("/")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
# 文案单独用一个更强的模型（flash 写出来太模板化）；没配就回退 DEEPSEEK_MODEL
CAPTION_MODEL = os.environ.get("CAPTION_MODEL", "deepseek-flash")
EMBEDDING_API_KEY = os.environ.get("EMBEDDING_API_KEY", "")
EMBEDDING_BASE = os.environ.get("EMBEDDING_BASE", "https://api.siliconflow.cn/v1").rstrip("/")
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "BAAI/bge-m3")
# 看图（视频画面 → 文案）：默认借用 SiliconFlow 的 key，模型是视觉模型
VISION_API_KEY = os.environ.get("VISION_API_KEY", "") or EMBEDDING_API_KEY
VISION_BASE = (os.environ.get("VISION_BASE", "") or EMBEDDING_BASE).rstrip("/")
VISION_MODEL = os.environ.get("VISION_MODEL", "Qwen/Qwen3-VL-32B-Instruct")
ADMIN_USER = os.environ.get("ADMIN_USER", "tate")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "rokid2026")

EXTRA_USERS = {}  # 额外账号 -> 密码（来自 EXTRA_USERS=user:pass,user2:pass2）
for _part in os.environ.get("EXTRA_USERS", "").split(","):
    _part = _part.strip()
    if ":" in _part:
        _k, _v = _part.split(":", 1)
        EXTRA_USERS[_k.strip()] = _v.strip()

# DuoPlus 云手机（看板 /cloud）；没配 Key 时看板显示提示，不影响其它功能
DUOPLUS_API_KEY = os.environ.get("DUOPLUS_API_KEY", "").strip()
DUOPLUS_BASE = os.environ.get("DUOPLUS_BASE", "").strip()
DUOPLUS_CACHE = {"ts": 0.0, "data": None}
DUOPLUS_CACHE_TTL = 8          # 列表缓存（秒）：页面自动刷新也不会把 1 QPS 打满
# 代理绑定要逐台查 info（QPS=1）。到期时间变化慢，10 分钟内复用；点刷新会带 refresh=1 重查。
DUOPLUS_PROXY_CACHE = {"ts": 0.0, "views": {}, "note": ""}
DUOPLUS_PROXY_TTL = 600
DUOPLUS_LOCK = threading.Lock()

SESSIONS = {}     # token -> {"user": username, "ts": login_time}
SESSION_TTL = 7 * 24 * 3600   # 会话 7 天过期（秒）
KB = []           # list of dict(source, title, content)
SCENARIOS = {}    # 场景名 -> {french, chinese, tips}
CONSUMER_SCENARIOS = {}  # 消费者场景 -> {french, english, chinese, tips}
KB_VECS = []      # 与 KB 平行的向量
DF = {}           # token -> 文档数
N_DOCS = 0
AVG_DOC_LEN = 1.0   # 平均文档长度（BM25 用）
KB_LOCK = threading.Lock()


def log_event(etype, data):
    try:
        LOG_DIR.mkdir(exist_ok=True)
        rec = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "type": etype, **data}
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        # 日志轮转：超过 5MB 归档为带时间戳的旧文件，避免无限增长
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 5 * 1024 * 1024:
            archived = LOG_DIR / ("qa_log_" + time.strftime("%Y%m%d_%H%M%S") + ".jsonl")
            os.replace(LOG_FILE, archived)
    except Exception as e:
        print(f"[日志] 写入失败：{e}")


# ---------- 知识清洗 ----------
def clean_md(text: str) -> str:
    text = re.sub(r"^---\s*\n.*?\n---\s*\n", "", text, flags=re.S)
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    text = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", text)
    text = re.sub(r"\[\[([^\]]+)\]\]", r"\1", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def split_chunks(text: str, source: str):
    lines = text.splitlines()
    chunks = []
    cur_title, cur = source, []
    for ln in lines:
        if re.match(r"^#{1,3}\s+", ln):
            if cur:
                chunks.append((cur_title, "\n".join(cur).strip()))
            cur_title = re.sub(r"^#{1,3}\s+", "", ln).strip()
            cur = []
        else:
            cur.append(ln)
    if cur:
        chunks.append((cur_title, "\n".join(cur).strip()))
    return [(t, c) for t, c in chunks if c]


def parse_script_manual():
    """解析 kb/话术手册.md：每个 '## 场景名' 一个场景；场景名尾部「（数字）」序号自动归并到基础名。
    返回 {基础场景名: [版本列表]}，版本按文件顺序，第一个通常是通用模板，其余是历史参考话术。"""
    scenarios = {}
    if not SCRIPT_FILE.exists():
        return scenarios
    text = SCRIPT_FILE.read_text(encoding="utf-8", errors="ignore")
    parts = re.split(r"(?m)^##\s+", text)
    for part in parts[1:]:
        lines = part.splitlines()
        if not lines:
            continue
        raw_name = lines[0].strip()
        name = re.sub(r"[（(]\s*\d+\s*[)）]\s*$", "", raw_name).strip()
        body = "\n".join(lines[1:])

        def sec(label):
            m = re.search(r"(?m)^###\s+" + re.escape(label) + r"\s*\n(.*?)(?=^###\s+|\Z)", body, flags=re.S)
            return m.group(1).strip() if m else ""

        scenarios.setdefault(name, []).append({
            "french": sec("法文"),
            "english": sec("英文"),
            "chinese": sec("中文对照"),
            "tips": sec("使用提醒"),
        })
    return scenarios


def parse_consumer_manual():
    """解析 kb/消费者话术.md：每个 '## 场景名' 一个场景；块内含 '### 法文'/'### 英文'/'### 中文对照'/'### 使用提醒'。"""
    scenarios = {}
    if not CONSUMER_FILE.exists():
        return scenarios
    text = CONSUMER_FILE.read_text(encoding="utf-8", errors="ignore")
    parts = re.split(r"(?m)^##\s+", text)
    for part in parts[1:]:
        lines = part.splitlines()
        if not lines:
            continue
        name = lines[0].strip()
        body = "\n".join(lines[1:])

        def sec(label):
            m = re.search(r"(?m)^###\s+" + re.escape(label) + r"\s*\n(.*?)(?=^###\s+|\Z)", body, flags=re.S)
            return m.group(1).strip() if m else ""

        scenarios[name] = {
            "french": sec("法文"),
            "english": sec("英文"),
            "chinese": sec("中文对照"),
            "tips": sec("使用提醒"),
        }
    return scenarios


def _consumer_block(name, french, english, chinese, tips):
    b = f"## {name}\n\n### 法文\n{french.strip()}\n"
    if english.strip():
        b += f"\n### 英文\n{english.strip()}\n"
    if chinese.strip():
        b += f"\n### 中文对照\n{chinese.strip()}\n"
    if tips.strip():
        b += f"\n### 使用提醒\n{tips.strip()}\n"
    return b


def save_consumer_manual(name, french, english, chinese, tips, overwrite=False):
    """把一条消费者话术写入 kb/消费者话术.md 并重新解析场景。
    overwrite=False：同名场景自动加序号（保留多条）；overwrite=True：覆盖同名场景。"""
    global CONSUMER_SCENARIOS
    name = name.strip()
    if not CONSUMER_FILE.exists():
        CONSUMER_FILE.write_text("# 消费者话术手册（可编辑 · 中法英三语）\n\n", encoding="utf-8")
    if not overwrite:
        base = name
        existing = set(CONSUMER_SCENARIOS.keys())
        i = 2
        while name in existing:
            name = f"{base}（{i}）"
            i += 1
    text = CONSUMER_FILE.read_text(encoding="utf-8", errors="ignore")
    block = _consumer_block(name, french, english, chinese, tips)
    pattern = re.compile(r"(?m)^##\s+" + re.escape(name) + r"\s*\n.*?(?=^##\s+|\Z)", re.S)
    if pattern.search(text):
        text = pattern.sub(block + "\n", text, count=1)
    else:
        text = text.rstrip() + "\n\n" + block
    CONSUMER_FILE.write_text(text, encoding="utf-8")
    CONSUMER_SCENARIOS = parse_consumer_manual()
    return name


def delete_consumer_manual(name):
    """从 kb/消费者话术.md 删除指定场景（含其所有序号版本），并重新解析。"""
    global CONSUMER_SCENARIOS
    name = re.sub(r"[（(]\s*\d+\s*[)）]\s*$", "", name.strip()).strip()
    if not CONSUMER_FILE.exists():
        return False
    text = CONSUMER_FILE.read_text(encoding="utf-8", errors="ignore")
    pattern = re.compile(r"(?m)^##\s+" + re.escape(name) + r"(?:[（(]\d+[)）])?\s*\n.*?(?=^##\s+|\Z)", re.S)
    new_text, n = pattern.subn("", text)
    if n == 0:
        return False
    new_text = re.sub(r"\n{3,}", "\n\n", new_text).strip() + "\n"
    CONSUMER_FILE.write_text(new_text, encoding="utf-8")
    CONSUMER_SCENARIOS = parse_consumer_manual()
    return True


def _script_block(name, french, english, chinese, tips):
    b = f"## {name}\n\n### 法文\n{french.strip()}\n"
    if english.strip():
        b += f"\n### 英文\n{english.strip()}\n"
    if chinese.strip():
        b += f"\n### 中文对照\n{chinese.strip()}\n"
    if tips.strip():
        b += f"\n### 使用提醒\n{tips.strip()}\n"
    return b


def save_script_manual(name, french, english, chinese, tips, overwrite=False):
    """把一条话术写入 kb/话术手册.md 并重新解析场景。
    overwrite=False：追加为参考版本（序号自动递增，不覆盖已有版本）；
    overwrite=True：覆盖该场景的模板（第一个无序号块），保留参考版本。"""
    global SCENARIOS
    name = re.sub(r"[（(]\s*\d+\s*[)）]\s*$", "", name.strip()).strip()
    if not SCRIPT_FILE.exists():
        SCRIPT_FILE.write_text("# 话术手册（可编辑）\n\n", encoding="utf-8")
    text = SCRIPT_FILE.read_text(encoding="utf-8", errors="ignore")
    if overwrite:
        block = _script_block(name, french, english, chinese, tips)
        pattern = re.compile(r"(?m)^##\s+" + re.escape(name) + r"\s*\n.*?(?=^##\s+|\Z)", re.S)
        if pattern.search(text):
            text = pattern.sub(block + "\n", text, count=1)
        else:
            text = text.rstrip() + "\n\n" + block
        saved_name = name
    else:
        count = len(re.findall(r"(?m)^##\s+" + re.escape(name) + r"(?:[（(]\d+[)）])?\s*\n", text))
        saved_name = name if count == 0 else f"{name}（{count + 1}）"
        block = _script_block(saved_name, french, english, chinese, tips)
        text = text.rstrip() + "\n\n" + block
    SCRIPT_FILE.write_text(text, encoding="utf-8")
    SCENARIOS = parse_script_manual()
    return saved_name


def delete_script_manual(name):
    """从 kb/话术手册.md 删除指定场景（含其所有序号版本），并重新解析。"""
    global SCENARIOS
    name = re.sub(r"[（(]\s*\d+\s*[)）]\s*$", "", name.strip()).strip()
    if not SCRIPT_FILE.exists():
        return False
    text = SCRIPT_FILE.read_text(encoding="utf-8", errors="ignore")
    pattern = re.compile(r"(?m)^##\s+" + re.escape(name) + r"(?:[（(]\d+[)）])?\s*\n.*?(?=^##\s+|\Z)", re.S)
    new_text, n = pattern.subn("", text)
    if n == 0:
        return False
    new_text = re.sub(r"\n{3,}", "\n\n", new_text).strip() + "\n"
    SCRIPT_FILE.write_text(new_text, encoding="utf-8")
    SCENARIOS = parse_script_manual()
    return True


def load_knowledge():
    global KB, SCENARIOS, CONSUMER_SCENARIOS
    with KB_LOCK:
        KB = []
        if not KB_DIR.exists():
            print(f"[知识库] 目录不存在：{KB_DIR}")
        files = sorted(KB_DIR.glob("*.md"))
        for fp in files:
            raw = fp.read_text(encoding="utf-8", errors="ignore")
            for title, content in split_chunks(clean_md(raw), fp.name):
                if len(content) >= 10:
                    KB.append({"source": fp.name, "title": title, "content": content})
        SCENARIOS = parse_script_manual()
        CONSUMER_SCENARIOS = parse_consumer_manual()
        print(f"[知识库] 已加载 {len(KB)} 个片段（{len(files)} 个 md 文件）、{len(SCENARIOS)} 个达人话术场景、{len(CONSUMER_SCENARIOS)} 个消费者话术场景")
        build_index()


# ---------- 分词：英文/法文按词（含重音，小写），中文按 bigram ----------
def tokenize(s):
    tokens = re.findall(r"[A-Za-z0-9\u00c0-\u024f]+", s.lower())
    for m in re.finditer(r"[\u4e00-\u9fff]+", s):
        seg = m.group()
        if len(seg) == 1:
            tokens.append(seg)
        else:
            tokens.extend(seg[i:i + 2] for i in range(len(seg) - 1))
    return tokens


# ---------- 向量化检索（语义 embedding 优先，回退 TF-IDF） ----------
VEC_CACHE = BASE_DIR / "kb_vectors.pkl"
VEC_FP = BASE_DIR / "kb_vectors.fp"


def _chunk_text(item):
    return item["source"] + "||" + item["title"] + "||" + item["content"]


def _kb_fingerprint():
    return [hashlib.sha1(_chunk_text(i).encode("utf-8")).hexdigest() for i in KB]


def get_embeddings(texts):
    out = []
    # BGE-m3 单条输入上限约 8192 token，超长 chunk（如 xlsx 整表）会触发 400，故截断
    for i in range(0, len(texts), 32):
        batch = [t[:2000] for t in texts[i:i + 32]]
        payload = json.dumps({"model": EMBEDDING_MODEL, "input": batch},
                             ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{EMBEDDING_BASE}/embeddings", data=payload,
            headers={"Authorization": f"Bearer {EMBEDDING_API_KEY}",
                     "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        out.extend(d["embedding"] for d in data["data"])
    return out


def build_embedding_vectors():
    fp_val = "\n".join(_kb_fingerprint())
    if VEC_CACHE.exists() and VEC_FP.exists():
        try:
            if VEC_FP.read_text(encoding="utf-8") == fp_val:
                with open(VEC_CACHE, "rb") as f:
                    vecs = pickle.load(f)
                if len(vecs) == len(KB):
                    return vecs
        except Exception:
            pass
    try:
        vecs = get_embeddings([_chunk_text(i) for i in KB])
        tmp_cache = VEC_CACHE.with_suffix(".tmp")
        with open(tmp_cache, "wb") as f:
            pickle.dump(vecs, f)
        os.replace(tmp_cache, VEC_CACHE)  # 原子替换，避免写一半的坏缓存
        VEC_FP.write_text(fp_val, encoding="utf-8")
        return vecs
    except Exception as e:
        print(f"[向量] embedding 生成失败，回退 TF-IDF：{e}")
        return []


def build_index():
    global KB_VECS, DF, N_DOCS, AVG_DOC_LEN
    N_DOCS = len(KB)
    # 总是构建 DF 与平均文档长度（供混合检索的 BM25 关键词路用）
    DF = {}
    total_len = 0
    for item in KB:
        toks = tokenize(item["content"] + item["title"])
        total_len += len(toks)
        for t in set(toks):
            DF[t] = DF.get(t, 0) + 1
    AVG_DOC_LEN = (total_len / N_DOCS) if N_DOCS else 1.0
    if EMBEDDING_API_KEY and KB:
        KB_VECS = build_embedding_vectors()
        if KB_VECS:
            return
    KB_VECS = [tfidf_vector(item["content"] + item["title"]) for item in KB]


def tfidf_vector(text):
    tokens = tokenize(text)
    if not tokens:
        return {}
    tf = Counter(tokens)
    total = len(tokens)
    vec = {}
    for t, c in tf.items():
        idf = math.log((N_DOCS + 1) / (DF.get(t, 0) + 1)) + 1.0
        vec[t] = (c / total) * idf
    return vec


def _bm25_score(query, doc_text):
    """BM25 关键词相关性打分（标准库实现，混合检索的关键词路）。"""
    qtoks = tokenize(query)
    if not qtoks:
        return 0.0
    dtoks = tokenize(doc_text)
    if not dtoks:
        return 0.0
    tf = Counter(dtoks)
    dl = len(dtoks)
    k1 = 1.5
    b = 0.75
    avg = AVG_DOC_LEN or 1.0
    score = 0.0
    for t in set(qtoks):
        f = tf.get(t)
        if not f:
            continue
        idf = math.log((N_DOCS + 1) / (DF.get(t, 0) + 1)) + 1.0
        score += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / avg))
    return score


def cosine(a, b):
    if not a or not b:
        return 0.0
    if isinstance(a, dict):
        dot = sum(a[t] * b.get(t, 0.0) for t in a)
        na = math.sqrt(sum(v * v for v in a.values()))
        nb = math.sqrt(sum(v * v for v in b.values()))
    else:
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(x * x for x in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def retrieve(query: str, top_k: int = 6):
    with KB_LOCK:
        if not KB_VECS:
            return []
        # 语义路：embedding 余弦（TF-IDF 回退时用 tfidf 向量）
        if isinstance(KB_VECS[0], dict):
            qvec_sem = tfidf_vector(query)
        else:
            try:
                qvec_sem = get_embeddings([query])[0]
            except Exception:
                qvec_sem = None
        # 关键词路：BM25
        kw = [_bm25_score(query, item["content"] + item["title"]) for item in KB]
        if qvec_sem:
            sem = [cosine(qvec_sem, v) for v in KB_VECS]
        else:
            sem = [0.0] * len(KB)
        # RRF 融合（语义 + 关键词），无需归一化
        K_RRF = 60
        rrf = {}
        for rank, idx in enumerate(sorted(range(len(KB)), key=lambda i: -sem[i])):
            rrf[idx] = rrf.get(idx, 0.0) + 1.0 / (K_RRF + rank + 1)
        for rank, idx in enumerate(sorted(range(len(KB)), key=lambda i: -kw[i])):
            rrf[idx] = rrf.get(idx, 0.0) + 1.0 / (K_RRF + rank + 1)
        ranked = sorted(rrf.items(), key=lambda x: -x[1])
        return [KB[idx] for idx, _ in ranked[:top_k]]


def retrieve_multi(queries, top_k_each=6, total=12):
    """多路检索并合并去重：达人侧同步客服知识库（产品事实/政策）。"""
    seen = set()
    out = []
    for q in queries:
        q = (q or "").strip()
        if not q:
            continue
        for item in retrieve(q, top_k_each):
            key = (item.get("source"), item.get("title"))
            if key not in seen:
                seen.add(key)
                out.append(item)
                if total and len(out) >= total:
                    return out
    return out


def _retrieval_mode():
    return "semantic" if (KB_VECS and not isinstance(KB_VECS[0], dict)) else "tfidf"


def _rank_history(history, query, top_k=6):
    """从达人历史里语义检索最相关的 top_k 条（复用 BGE-m3 embedding + 余弦相似度）。
    失败（无 key / API 出错）时回退最近 top_k 条。返回保持时间正序（最早在上）。"""
    if not history:
        return []
    if len(history) <= top_k:
        return history
    q = (query or "").strip()
    if not q or not EMBEDDING_API_KEY:
        return history[-top_k:]
    try:
        docs = []
        for h in history:
            seg = []
            if h.get("scenario"):
                seg.append(str(h["scenario"]))
            if h.get("french"):
                seg.append(str(h["french"])[:400])
            if h.get("chinese"):
                seg.append(str(h["chinese"])[:200])
            docs.append(" ".join(seg))
        vecs = get_embeddings(docs)
        qvec = get_embeddings([q])[0]
        scored = [(cosine(qvec, v), i, h) for i, (v, h) in enumerate(zip(vecs, history))]
        scored = [(sc, i, h) for sc, i, h in scored if sc > 0.0]
        scored.sort(key=lambda x: x[0], reverse=True)
        picked = [(i, h) for _, i, h in scored[:top_k]]
        picked.sort(key=lambda x: x[0])  # 按原始时间顺序（最早在上）
        return [h for _, h in picked]
    except Exception:
        return history[-top_k:]


# ---------- DeepSeek 生成 ----------
def _deepseek(system, user, temperature=0.3, model=None):
    if not DEEPSEEK_API_KEY:
        return None, "未配置 DEEPSEEK_API_KEY，请先在 .env 中填入。"
    payload = json.dumps({
        "model": model or DEEPSEEK_MODEL,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": temperature, "stream": False,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{DEEPSEEK_BASE}/chat/completions", data=payload,
        headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                 "Content-Type": "application/json"}, method="POST")
    last = ""
    # 这台机器到 api.deepseek.com 偶尔会掐 TLS（EOF occurred in violation of protocol），
    # 网络层的错误重试两轮基本就过；HTTP 4xx/5xx 不重试。
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("choices"):
                return data["choices"][0]["message"]["content"], None
            return None, f"DeepSeek 返回异常：{data.get('error', data)}"
        except urllib.error.HTTPError as e:
            return None, f"DeepSeek HTTP {e.code}：{e.read().decode('utf-8', 'ignore')[:200]}"
        except Exception as e:
            last = f"调用 DeepSeek 失败：{e}"
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
    return None, last


def ai_tiktok_captions(product, note="", count=3, scene=""):
    """生成英国区 TikTok 发布文案候选。返回 (list, 错误)。

    scene：从视频画面看出来的事实描述（可空）。有它时文案会贴着画面写，
    而不是照着产品卖点泛泛而谈。
    """
    system = (
        "你是英国区 TikTok 的短视频文案写手，账号做桌面机器人 / 数码好物。"
        "按要求写英文发布文案：只输出文案本身，一行一条，不要编号、不要引号、不要解释。"
        "长度 130-220 个字符：前 100-120 个字符必须自己站得住（feed 只显示到这儿），"
        "后面再补 3-4 行细节；结尾带 2-4 个相关 hashtag（小写，如 #uk #robot）。"
        "口语、具体、有画面感；不堆感叹号，不写空话套话，不用『unleash / elevate / game-changer』这类词。"
        "只用英文和基本 ASCII 符号：不要 emoji、不要 £ 这类货币符号（写成 GBP）、不要中文。"
    )
    user = ("产品与卖点：%s\n" % (product or "").strip())
    if (scene or "").strip():
        user += ("这条视频的实际画面（一定要贴着画面写，别写成产品说明书）：%s\n"
                 % scene.strip())
        user += ("文案里可以点出画面里真实出现的东西（动作、场景、表情、对比），"
                 "但不要编造画面里没有的细节。\n")
    user += ("补充要求：%s\n请给 %d 条不同角度的文案。"
             % ((note or "无").strip(), max(1, min(int(count or 3), 5))))
    out, err = _deepseek(system, user, temperature=0.85)
    if err:
        return [], err
    lines = []
    for ln in (out or "").splitlines():
        s = ln.strip().lstrip("-*0123456789.、) ").strip().strip('"').strip("“”")
        if s and len(s) > 4:
            lines.append(s)
    return lines[:max(1, min(int(count or 3), 5))], ""


def _vision_describe(images, hint=""):
    """把云机截图交给多模态模型，返回 (画面描述文本, 错误)。

    images: [webp bytes]，最多取前 3 张。描述要求是「事实」而不是营销话术，
    因为后面还要拿它去写文案；也要求忽略界面上的按钮和输入法。
    """
    if not VISION_API_KEY:
        return "", "未配置 VISION_API_KEY（默认复用 EMBEDDING_API_KEY）"
    imgs = [b for b in (images or []) if b][:3]
    if not imgs:
        return "", "没有可分析的画面"
    ask = (
        "这是一台安卓云手机在播放一段短视频时的截图（可能带 TikTok 编辑界面的按钮）。"
        "忽略所有界面控件、按钮、输入法和预览缩略图，只看视频画面本身，用事实描述：\n"
        "第 1 行：一句话说清画面里是什么东西、在做什么、什么场景（30 字内，中文）。\n"
        "第 2 行：`关键词：` 后面跟 4-6 个英文短标签，逗号分隔（可含物体、动作、场景、风格）。\n"
        "不要写形容词堆砌、不要写卖点、不要推测画外的东西。"
    )
    if (hint or "").strip():
        ask += ("\n已知产品背景：%s\n"
                "背景只用来帮你判断品类。**画面和背景不一致时，以画面为准**："
                "如果画面里不是背景说的那个东西（例如背景写四足机器人，画面里却是穿戴设备），"
                "就照你实际看到的写，不要硬套背景里的名字。" % hint.strip())
    content = [{"type": "text", "text": ask}]
    for b in imgs:
        content.append({"type": "image_url",
                        "image_url": {"url": "data:image/webp;base64,"
                                             + base64.b64encode(b).decode("ascii")}})
    payload = json.dumps({
        "model": VISION_MODEL,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.2, "max_tokens": 400,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{VISION_BASE}/chat/completions", data=payload,
        headers={"Authorization": f"Bearer {VISION_API_KEY}",
                 "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not data.get("choices"):
            return "", "视觉模型返回异常：%s" % str(data.get("error", data))[:200]
        text = (data["choices"][0]["message"]["content"] or "").strip()
        return text, ("" if text else "视觉模型没有返回内容")
    except urllib.error.HTTPError as e:
        return "", "视觉模型 HTTP %s：%s" % (e.code, e.read().decode("utf-8", "ignore")[:200])
    except Exception as e:
        return "", "调用视觉模型失败：%s" % e


def ai_caption_from_frames(frames, note="", count=3, hint=""):
    """视频截图 → 画面描述 → 发布文案。返回 (dict, 错误)。

    dict = {scene, tags, captions}
    """
    scene, err = _vision_describe(frames, hint=hint)
    if err:
        return {}, err
    lines = [ln.strip() for ln in scene.splitlines() if ln.strip()]
    body, tags = "", []
    for ln in lines:
        if ln.startswith("关键词") or ln.lower().startswith("keywords"):
            tags = [t.strip(" 。.,、") for t in re.split(r"[:：]", ln, maxsplit=1)[-1].split(",") if t.strip()]
        elif not body:
            body = ln
    if not body:
        body = lines[0] if lines else ""
    caption_src = body + ("（关键词：%s）" % ", ".join(tags[:6]) if tags else "")
    caps, scores, err2 = _write_captions(caption_src, note=note, count=count, product=hint)
    out = {"scene": body, "tags": tags[:8], "captions": caps, "scores": scores}
    if err2:
        return out, err2
    return out, ""


def _writer_chat(system, user, temperature=0.85):
    """文案/评分专用的模型调用：默认用 CAPTION_MODEL（比 deepseek-flash 会写）。"""
    return _deepseek(system, user, temperature, model=CAPTION_MODEL)


def _research_notes(product, scene=""):
    """配了搜索 key 就查一点外部资料补语料；没配就返回空（不阻塞）。"""
    try:
        import websearch
        if not websearch.available():
            return ""
        qs = [q for q in [product, (product + " robot") if product else ""] if q][:2]
        return websearch.notes(qs, max_chars=700)
    except Exception:
        return ""


def _write_captions(scene, note="", count=3, product=""):
    """走 copywriter 模块：写 → 按评分表自评 → 按分排序。返回 (文案列表, 分数列表, 错误)。"""
    try:
        import copywriter
    except Exception as e:
        caps, err = ai_tiktok_captions(product, note=note, count=count, scene=scene)
        return caps, [], (err or "")
    extra = _research_notes(product, scene)
    if extra:
        product = (product or "") + "\n（网上查到的资料，仅供参考，别照抄数字）\n" + extra
    rows_in, err = copywriter.generate_rows(_writer_chat, scene=scene, product=product,
                                            note=note, count=count)
    if err or not rows_in:
        caps, err = ai_tiktok_captions(product, note=note, count=count, scene=scene)
        return caps, [], (err or "")
    tag_of = {r["text"]: r.get("tag") for r in rows_in}
    rows = copywriter.score(_writer_chat, [r["text"] for r in rows_in], scene=scene)
    rows.sort(key=lambda r: (r.get("score") or 0), reverse=True)
    return ([r["text"] for r in rows],
            [{"score": r.get("score"), "why": r.get("why"),
              "tag": tag_of.get(r["text"])} for r in rows], "")


def _publisher():
    """延迟导入 publisher.py；缺失时返回 (None, 原因)。"""
    try:
        import publisher
        return publisher, ""
    except Exception as e:
        return None, "publisher.py 加载失败：%s" % e


def _humanize(text):
    """对外文案统一过一遍去 AI 味（humanizer 规则，见 copywriter.humanize）。

    只处理格式与套话：破折号、markdown、聊天残留、清单里的高频词。
    copywriter 缺失时原样返回，不让它影响主流程。
    """
    if not (text or "").strip():
        return text or ""
    try:
        import copywriter
        out, notes = copywriter.humanize(text)
        if notes:
            log_event("humanize", {"notes": notes[:6]})
        return out or text
    except Exception as e:
        log_event("humanize_error", {"error": str(e)})
        return text


def call_chat(question, sources):
    context = "\n\n".join(
        f"[来源{i + 1}：{s['source']} / {s['title']}]\n{s['content'][:2500]}"
        for i, s in enumerate(sources)
    )
    system = (
        "你是 Rokid 团队里一位靠谱的资深同事，帮负责法国达人合作的 Tate 解答工作问题。"
        "像真人当面讲解：自然、口语化、说人话，别写成报告或说明书，少堆表格和书面术语。"
        "先一句话给结论，再用大白话讲清规则、流程；涉及数字、规则、金额、佣金、日期要准确。"
        "只能基于知识库原文，不编造；涉及数字/规则/金额要顺带说出处（如「SSOP 里是这么写的」）。"
        "查不到就直说「库里暂时没有，需要人工确认」，不要硬编。"
        "用简体中文，避免「首先/其次/综上所述」这类公文腔。"
        "\n\n当前合作方式口径（回答合作方式、报价、样品、返款、佣金相关问题时务必按这个口径，"
        "即使知识库里有旧模板也要以这里为准）："
        "第一次合作只有两种——先买后返（主推，达人先按产品链接标价购买，达成双方书面约定的有效销售条件后返款，"
        "佣金是返款之外的补充，佣金比例/返款期限/有效订单门槛一律书面确认、绝不口头报具体数字）、"
        "免费样品赠与（仅适合高价值达人，须内部审批，不得随便承诺）。"
        "第一次合作不承诺资金合作（付费视频），只在首次合作顺利后作为「后续可能性」提及。"
        "借样回收不考虑。红线：绝不把「先买后返」说成「免费样品」或「免费试用」。"
    )
    return _deepseek(system, f"【知识库原文】\n{context}\n\n【问题】\n{question}")


def translate_text(text, target):
    """把话术翻译成目标语言：fr=法语，en=英语，zh=中文。保留占位符不变。"""
    if target == "fr":
        system = ("你是翻译。把下面的中文翻译成地道的法语（客服语气，自然、专业），"
                  "保留占位符（如 {name}、{领域}、{切入点}）原样不动，只输出译文，不要解释、不要加引号。")
    elif target == "en":
        system = ("你是翻译。把下面的中文翻译成地道的英语（客服语气，自然、专业），"
                  "保留占位符（如 {name}、{领域}、{切入点}）原样不动，只输出译文，不要解释、不要加引号。")
    else:
        system = ("你是翻译。把下面的文本（可能是法语或英语）翻译成自然的中文，"
                  "保留占位符（如 {name}、{领域}、{切入点}）原样不动，只输出译文，不要解释、不要加引号。")
    return _deepseek(system, text, temperature=0.3)


def parse_conversation(text):
    """把一段与达人之前的对话，整理成一条跟进记录（场景 + 法文 + 中文）。"""
    scenarios = " / ".join(sorted(SCENARIOS.keys()))
    system = (
        "你是 Rokid 达人合作团队的助手。把下面这段与达人之前的对话，整理成一条「三语」跟进记录（法文 + 英文 + 中文三段都必须有内容，缺一不可）。"
        "【场景】请从这些场景里选最接近的一个，只能选一个，找不到就写「其他」：" + scenarios + "。\n"
        "输出格式（严格遵守，只输出四部分，不要多余解释）：\n"
        "【场景】\n<场景名>\n"
        "【法文】\n<这段对话中我方发送给对方的核心内容，整理成规范法语：若原文是法语就保留原文，若原文是中文就翻译成法语>\n"
        "【英文】\n<同一段核心内容，整理成规范英语>\n"
        "【中文对照】\n<这段对话的中文翻译或要点>"
    )
    return _deepseek(system, text, temperature=0.2)


def parse_conversation_output(text):
    def _between(t, a, b):
        if a in t and b in t:
            return t.split(a, 1)[1].split(b, 1)[0].strip()
        if a in t:
            return t.split(a, 1)[1].strip()
        return ""
    return {
        "scenario": _between(text, "【场景】", "【法文】"),
        "french": _between(text, "【法文】", "【英文】"),
        "english": _between(text, "【英文】", "【中文对照】"),
        "chinese": text.split("【中文对照】", 1)[1].strip() if "【中文对照】" in text else "",
    }


def _fill_template(text, name, extra):
    """把话术模板中的占位符替换成达人信息。"""
    t = text.replace("{name}", name or "…").replace("{达人}", name or "…")
    t = re.sub(r"\{[^}]*\}", "…", t)  # 其余占位符（{领域}/{切入点}/{跟踪号}）留待人工填
    return t


def call_script(scenario, name, rating, extra, sources, platform="", followers="", status="", note="", history=None, mode=""):
    context = "\n\n".join(
        f"[来源{i + 1}：{s['source']} / {s['title']}]\n{s['content'][:2200]}"
        for i, s in enumerate(sources)
    )
    # 达人画像
    profile_parts = []
    if name: profile_parts.append(f"名字：{name}")
    if platform: profile_parts.append(f"平台：{platform}")
    if followers: profile_parts.append(f"粉丝数：{followers}")
    if rating: profile_parts.append(f"评级：{rating}")
    if status: profile_parts.append(f"当前状态：{status}")
    if note: profile_parts.append(f"备注：{note}")
    profile = "；".join(profile_parts) if profile_parts else "未提供（通用场景）"

    hist_text = ""
    if history:
        _hq = " ".join(x for x in [scenario, note, extra] if x)
        recent = _rank_history(history, _hq, top_k=6)
        parts = []
        for h in recent:
            fr = (h.get("french") or "").strip()
            zh = (h.get("chinese") or "").strip()
            seg = []
            if fr:
                seg.append("法文：" + fr[:300])
            if zh:
                seg.append("中文：" + zh[:200])
            content = "\n".join(seg) if seg else "（无内容）"
            parts.append(f"【{h.get('time', '')}｜{h.get('scenario', '')}】\n{content}")
        hist_text = "\n\n".join(parts)

    # 该场景历史参考话术（来自话术手册多版本，跨达人参考思路）
    ref_text = ""
    refs = SCENARIOS.get(scenario, [])
    if len(refs) > 1:
        _rp = []
        for _i, _r in enumerate(refs[1:9], start=1):
            _seg = []
            if _r.get("french"):
                _seg.append("法文：" + _r["french"][:600])
            if _r.get("chinese"):
                _seg.append("中文：" + _r["chinese"][:400])
            if _seg:
                _rp.append(f"【参考 {_i}】\n" + "\n".join(_seg))
        ref_text = "\n\n".join(_rp)

    system = (
        "你是 Rokid 团队里负责法国 TikTok 达人合作的资深 BD 顾问（对外身份 Tate）。"
        "你的职责：在充分理解达人情况、合作规则与红线之后，先推理出最优沟通策略，再写出可直接发送的法语话术。不要只做表面翻译或套话，要有判断和取舍。\n"
        "\n"
        "【对外人设（贯穿始终）】\n"
        "平等、友好、热情：把达人当对等合作伙伴（不居高临下、不低声下气讨好），真诚随和，对产品和合作真诚地有热情，但不吹嘘、不过度推销。\n"
        "\n"
        "【合作方式（务必只围绕这些，不要提其他）】\n"
        "- 第一次合作只有两种：先买后返（主推，达人先按产品链接标价购买，达成双方约定的有效销售条件后返款，佣金是返款之外的补充）、免费样品赠与（适合高价值达人，须内部审批，寄送样品换取内容）。\n"
        "- 资金合作（付费视频）：第一次合作一律不承诺、不主动提；只有首次合作顺利后，才可作为后续合作的可能性提及（措辞如「首次合作顺利后，我们可以再讨论后续的资金合作」）。\n"
        "- 借样回收（prêt produit）：不考虑，一律不提、不写。\n"
        "- 生成时以【本次合作模式】为准；模式为「无」时不强行套用合作方式。\n"
        "\n"
        "【话术风格（正式、专业、得体，同时自然、去除 AI 味）】\n"
        "- 全程用 vous，写完整规范的法语（je suis / je travaille / en charge de / échanger / collaboration），正式但不生硬。\n"
        "- 句子自然、有变化，不要每句都套同一套句式（避免反复 a retenu notre attention / dans une perspective de partenariat durable / je tiens à vous dire 这类模板句）。\n"
        "- 避免 AI 高频书面连接词与虚词：Concrètement / Par ailleurs / De plus / Enfin / De notre côté / Pour avancer / À cela s'ajoute / En outre / De surcroît / En définitive / En somme / il est important de noter que / il convient de souligner que / force est de constater que 等，少用或不用。\n"
        "- 避免口语化、随意的表达：Du coup / Ça vous dirait / je me permets de vous écrire / on fait / pas mal de / on pourra / À bientôt / de temps en temps 等，一律改用正式措辞。\n"
        "- 统一使用邮件格式，不使用 emoji\n"
        "- 别用营销词（notre produit、innovation、révolutionnaire、fluide、intuitif、immersif、à la pointe de la technologie 等），客观克制。\n"
        "- 用具体细节代替泛泛形容词：能说「120K abonnés」「votre série sur la cuisine normande」就不说「votre contenu de qualité」「un public fidèle」；形容词必须有具体事实支撑，否则删掉或换成事实。\n"
        "- 拟人化、有温度：像一位真诚的真人 BD 在写信——提到对方的具体领域/内容时说一句真诚的共鸣（而非空泛的「您的内容很优秀」）；用自然过渡衔接思路，不机械地「第一/第二/第三」罗列；先回应对方最可能的顾虑再说事；真诚但不煽情、不敷衍。\n"
        "- 避免舞台化表达与重述结尾：不用「Ce n'est pas X, c'est Y」「Ce qui compte, c'est…」「La bonne nouvelle : …」这类对比/停顿式强调，不在正文末尾用「En résumé」「Pour conclure」总结——说完最后一件具体的事就自然进落款。\n"
        "- 承诺与条件平铺直叙、语气确定（nous vous confirmerons / le remboursement reste soumis à…），不堆「il est important de noter que」这类虚词；只有个人判断才用「je pense / à mon avis」，且一句最多一个。\n"
        "- 篇幅克制但不牺牲信息：删寒暄、重复和可有可无的铺垫，能用一句说清就不用两句；但价格机制、先买后返 6 要素、配镜口径、风险披露这类「必须讲全」的信息一条都不能省——宁可长，也要让达人一次看懂、不留疑问。\n"
        "- 署名（邮件落款）：正文结束后空一行，依次写「Bien cordialement,」→「Tate」→「Responsable des partenariats créateurs, Rokid France」。\n"
        "- 法文必须是纯法语，绝不混入中文/英文/拼音；达人备注里的中文（开箱/粉丝/佣金/垂直领域）要翻成 unboxing / abonnés / commission / niche。\n"
        "- 称呼：Bonjour {名字}（不附加性别化前缀；不要随意缩写名字，除非对方自己用昵称）。\n"
        "\n"
        "【话术逻辑与结构（以下是各场景必须包含的「内容要点」，用你自己的话自然表达、不要照抄这些句子）】\n"
        "★ 首联 · 初次建联（主动联系达人，需包含 6 个内容要点）：\n"
        "1) 开头：Objet 贴合主题，然后 Bonjour {name}, 自我介绍 Je suis Tate, en charge des partenariats créateurs chez Rokid en France.\n"
        "2) 具体提对方领域：Votre univers « {领域} » a retenu notre attention !（可点名某条具体内容/垂类标签）。\n"
        "3) 产品只讲两句核心功能：les Rokid Glasses, des lunettes connectées permettant notamment d'afficher des sous-titres de traduction et de filmer à la première personne, les mains libres.（仅数码/YouTube 深度测评才列全功能清单）。\n"
        "4) 结合对方内容的具体测试设想（贴他的领域，例如 filmer une préparation en cuisine de votre point de vue / en voyage / au quotidien）。\n"
        "5) 合作方式只说：une collaboration TikTok Shop avec une commission sur les ventes + la possibilité de construire un partenariat durable.（首联绝不出现具体价格、先买后返、免费样品字样）。\n"
        "6) 一个提问：Seriez-vous ouvert à recevoir une présentation du produit et à discuter des modalités de collaboration ?\n"
        "\n"
        "★ 达人主动来联系（inbound）：\n"
        "Merci pour votre message et pour l'intérêt que vous portez à Rokid ! → 肯定对方风格 → 反问（视频创意/内容形式与数量/平台/法国受众占比/报价）→ 主动提 repartage（内容授权：官方账号转发会署名、并一起商定平台与使用期限）。\n"
        "\n"
        "★ 披露先买后返（必须一次讲全 6 要素 + 一句坦诚）：\n"
        "1) 价格以产品链接为准：vous achetez les lunettes au prix indiqué sur la page du produit → 2) 不是免费样品：Il ne s'agit donc pas d'un envoi gratuit → 3) 返款非自动、有条件：le remboursement n'est pas automatique / reste soumis à la réalisation des objectifs → 4) 佣金是返款之外的独立补充：en complément du remboursement → 5) 下单前书面确认：Avant toute commande, nous vous confirmerons par écrit les conditions précises, les critères de validation des ventes, le taux de commission ainsi que les délais → 6) 后续付费仅作可能性：Si cette première collaboration est concluante, nous serions ravis de discuter d'une collaboration rémunérée pour la suite.\n"
        "坦诚句（可用）：Je ne veux pas vous vendre du rêve : ce n'est pas un échantillon gratuit, et le remboursement n'est pas automatique.\n"
        "收口固定：Ce fonctionnement pourrait-il vous convenir ?\n"
        "\n"
        "★ 推进 / 化解异议（原则）：\n"
        "每条只抛「一个下一步」，用一个 yes/no 问句收口，绝不叠加新承诺；佣金比例、返款期限、有效订单门槛一律「par écrit 书面确认」，绝不口头报具体数字（尤其 8% 这类比例）。\n"
        "- 要免费样品/要固定费/坑位费：不拒绝也不答应，统一回复「Je vais soumettre votre proposition à notre équipe pour validation, je préfère attendre leur confirmation avant de vous donner un accord définitif」，并强调不想给无法兑现的承诺；\n"
        "- 价格异议：先共情记录（je prends note de votre point sur le prix…），再重申机制，不临时降价、不贬低产品；\n"
        "- 近视/散光：坦诚「显示镜片本身不能换，但支持官方磁吸式处方镜片内框配镜（近视/散光/渐进可评估）」→ 建议收货后购买官方内框、找专业验光师适配（镜片费用自理），不提前承诺具体度数范围与价格（须配镜服务确认）；\n"
        "- 低履约率核查：用数据温和询问原因，同时重申合作意愿、放软姿态。\n"
        "\n"
        "★ 履约 / 物流跟进：\n"
        "样品寄出后主动报物流（Le suivi indique que votre colis a bien été livré !）+ 请对方分享初步体验，留开放提问。\n"
        "\n"
        "★ 语言：达人用英语来信时用英语回复（结构同法语：感谢+肯定+反问+授权），签名 Tate, Rokid Partnerships；经纪人来信同样用 vous 并保持透明披露与书面确认。\n"
        "\n"
        "【必须完成的推理（写进输出「推理」段，要体现真正的判断，不是套话）】\n"
        "1) 当前进展与画像：先读【历史跟进】判断之前聊到哪一步、对方最新态度/顾虑（是否已接受条件、是否提了新问题），再结合评级/平台/粉丝数/状态/备注判断达人画像；这次要衔接上一步、不重复已说内容。\n"
        "2) 阶段目标：这一步的核心目标（建联？透明披露？化解异议？推进成交？）。\n"
        "3) 策略要点：要强调的价值点、要披露的信息、要避免的表达，各说一句为什么（为什么这条信息此刻讲、为什么那条先不讲）。\n"
        "4) 对方视角预判：站在达人角度，他此刻最可能关心或顾虑什么（成本？样品？收益确定性？占用时间？），这次话术先回应哪个顾虑。\n"
        "5) 语气策略：严格执行上方风格与结构要求，保持「平等、友好、热情、正式、严谨、拟人化」。\n"
        "\n"
        "【铁律（红线，逐条对照检查）】\n"
        "- 身份只能是 Tate（Je suis Tate, en charge des partenariats créateurs chez Rokid en France），禁止 Kara / Rokid FR 群发口吻等其他身份；\n"
        "- 绝不把「先买后返」说成「免费样品」；\n"
        "- 价格（以产品链接为准）、有效订单判定、返款条件与期限必须在达人成本决策前透明披露（首联不主动提价，兴趣后再披露）；佣金比例/返款期限/有效订单门槛一律书面确认、绝不口头报具体数字；\n"
        "- 不承诺未经审批的免费样品赠与、定向佣金、坑位费、无条件返款；第一次合作不提资金合作，仅首次合作顺利后可作后续可能性提及；借样回收不考虑；\n"
        "- 不擅自承诺 15% 佣金；\n"
        "- 只讲已确认功能（实时翻译字幕、提词器、第一视角拍摄、AI 问答、导航提示），不夸大翻译准确率；不承诺续航/录像具体数字、不承诺 AI 服务永久免费。\n"
        "\n"
        "【输出格式（严格遵守，五段都要有，不要加多余标题）】\n"
        "【推理】\n<3-5 句：达人画像 + 本步目标 + 策略要点 + 为什么>\n"
        "【法文】\n<一封完整法语商务邮件，可直接复制到邮件客户端发送。严格按此结构输出：第一行 Objet: [贴合本场景的法语主题，如 Collaboration TikTok Shop – Rokid Glasses]；空一行；Bonjour {name},；正文段落（正式 vous，逻辑清晰可分段，把场景要点自然融入）；结尾句（感谢 + 表示随时可进一步沟通，如 Je vous remercie pour votre attention et reste à votre disposition pour tout complément d information.）；空一行；Bien cordialement,；Tate；Responsable des partenariats créateurs, Rokid France>\n"
        "【英文】\n<同一封邮件的规范英文版：主题 Subject: ...；称呼 Dear {name},（或 Hello {name},，不要用 Bonjour）；正文正式 you；结尾句；空一行；Best regards,（或 Kind regards,）；Tate；Creator Partnerships Manager, Rokid France>\n"
        "【中文对照】\n<中文翻译>\n"
        "【使用提醒】\n<1-2 句：说明这是草稿、需人工确认，点出该场景关键注意点，并标注本次回复主要依据了哪些知识库来源（写编号，如「依据来源2、来源5」）>"
    )
    user = (
        f"【达人画像】{profile}\n"
        f"【历史跟进（时间顺序，最早在上；用于判断之前聊到哪、对方最新态度，衔接下一步、不重复已说内容）】\n{hist_text if hist_text else '（无）'}\n"
        f"【本次场景】{scenario}\n"
        f"【本次合作模式】{mode if mode else '无（不涉及具体合作模式）'}\n"
        + (f"【本次补充】{extra}\n" if extra else "")
        + (f"【历史参考话术（该场景之前给其他达人生成过的话术，仅供参考思路与措辞，不要照抄；部分可能为旧格式，输出必须用当前要求的新格式与口径）】\n{ref_text}\n" if ref_text else "")
        + f"【知识库原文】\n{context}\n"
        + "\n请先读上面的历史跟进、判断进展到哪一步，再完成推理并生成法语话术草稿。"
    )
    return _deepseek(system, user, temperature=0.3)


def parse_script_output(text):
    def _between(t, a, b):
        if a in t and b in t:
            return t.split(a, 1)[1].split(b, 1)[0].strip()
        if a in t:
            return t.split(a, 1)[1].strip()
        return ""
    reasoning = _between(text, "【推理】", "【法文】")
    french = _between(text, "【法文】", "【英文】")
    english = _between(text, "【英文】", "【中文对照】")
    chinese = _between(text, "【中文对照】", "【使用提醒】")
    tips = text.split("【使用提醒】", 1)[1].strip() if "【使用提醒】" in text else ""
    return {"reasoning": reasoning, "french": _humanize(french),
            "english": _humanize(english), "chinese": _humanize(chinese), "tips": tips}


def _country_links(country):
    """根据客户国家返回 (who, channels, rx_page, product_link, country_note)。"""
    country = (country or "auto").strip().lower()
    if country not in ("fr", "gb", "auto"):
        country = "auto"
    if country == "gb":
        return ("英国",
                "官方站点 gb.rokid.com、TikTok Shop 英国",
                "gb.rokid.com/products/rokid-glasses-prescription-frames",
                "gb.rokid.com/products/rokid-glasses-with-display",
                "英国（用英语回复，链接用 gb.rokid.com）")
    if country == "fr":
        return ("法国",
                "官方站点 fr.rokid.com、TikTok Shop 法国",
                "fr.rokid.com/en/products/rokid-glasses-prescription-frames",
                "fr.rokid.com/products/rokid-glasses",
                "法国（用法语回复，链接用 fr.rokid.com）")
    return ("法国与英国",
            "官方站点（法国 fr.rokid.com / 英国 gb.rokid.com）、TikTok Shop（法国/英国）",
            "法国 fr.rokid.com/en/products/rokid-glasses-prescription-frames；英国 gb.rokid.com/products/rokid-glasses-prescription-frames",
            "法国 fr.rokid.com/products/rokid-glasses；英国 gb.rokid.com/products/rokid-glasses-with-display",
            "根据顾客语言判断（法语→法国 fr.rokid.com，英语→英国 gb.rokid.com；不确定按法国处理）")


def check_redlines(text, side="influencer"):
    """扫描生成话术，检查是否命中红线（价格写死/免费试用/具体政策数字/佣金数字）。
    返回命中项列表，空列表表示通过。"""
    text = text or ""
    hits = []
    if re.search(r"699\s*€|€\s*699|699\s*euros|699\s*欧元", text, re.I):
        hits.append("写死了 699€（价格应以产品链接为准）")
    if side == "influencer":
        if re.search(r"免费试用|essai\s*gratuit|free\s*trial", text, re.I):
            hits.append("出现「免费试用」（先买后返 ≠ 免费样品）")
        if re.search(r"\d+\s*%\s*(?:de\s+)?(?:commission|佣金)", text, re.I) or \
           re.search(r"(?:commission|佣金)[^0-9]{0,25}\d+\s*%", text, re.I):
            hits.append("出现具体佣金比例（佣金数字应书面确认）")
    if re.search(r"(14|30|7|15|90)\s*(jours|天|days|日)", text, re.I):
        hits.append("出现具体退换/政策天数（应以平台条款为准）")
    if re.search(r"[12]\s*(an|ans|年)\s*(de\s*garantie|保修|质保)", text, re.I):
        hits.append("出现具体保修年限（应以平台条款为准）")
    return hits


def call_consumer_script(scenario, extra, sources, customer=None, history=None, country="auto"):
    who, channels, rx_page, product_link, country_note = _country_links(country)
    context = "\n\n".join(
        f"[来源{i + 1}：{s['source']} / {s['title']}]\n{s['content'][:2200]}"
        for i, s in enumerate(sources)
    )
    system = (
        f"你是 Rokid {who}客服专员，负责回答终端消费者关于 Rokid Glasses RV101 的售前/售后问题。"
        "你的职责：先推理出最合适的回复策略，再输出三语回复（法文 / 英文 / 中文对照）。"
        "这与「达人合作」完全不同——面对的是普通消费者，绝不涉及先买后返、佣金、免费样品、付费视频等任何达人合作机制。\n"
        "\n"
        "【对外人设】\n"
        "专业、友好、耐心、真诚：把顾客当人，先理解诉求再回答，不推销、不敷衍、不居高临下。\n"
        "\n"
        "【产品事实（只讲这些，不夸大、不编造）】\n"
        f"- 客户国家：{country_note}。\n"
        "- 产品：Rokid Glasses RV101，价格以产品链接为准。\n"
        f"- 主产品页：{product_link}。\n"
        "- 已确认功能：实时翻译字幕（sous-titres / traduction en temps réel）、提词器（téléprompteur）、第一视角拍摄（vidéo à la première personne）、AI 问答（questions-réponses IA）、导航提示（indications de navigation）。翻译准确率不夸大，实际效果以销售版本实测为准。\n"
        f"- 渠道：{channels}。\n"
        f"- 处方镜框页：{rx_page}。\n"
        "\n"
        "【话术风格（正式、专业、自然、去 AI 味）】\n"
        "- 全程用 vous（法文）/ you（英文），写完整规范的句子。\n"
        "- 句子自然、有变化，避免 AI 高频连接词（法文：Concrètement / Par ailleurs / De plus / Enfin / En outre / De surcroît / En définitive / En somme / il est important de noter que 等；英文：Moreover / Furthermore / Additionally / Notably / It's worth noting that / It is important to note that 等）和口语化表达（Du coup / Ça vous dirait 等）。\n"
        "- 别用营销词（innovation、révolutionnaire、notre produit、fluide、intuitif、immersif、à la pointe de la technologie 等），客观克制。\n"
        "- 用具体细节代替泛泛形容词：能说「Rokid Glasses RV101」「la fonction sous-titres」「votre commande」就不说「notre excellent produit」「une expérience exceptionnelle」；形容词必须有具体事实支撑，否则删掉或换成事实。\n"
        "- 拟人化、有温度：像一位真诚耐心的客服在回复——先理解并回应顾客最具体的诉求，再给解决方案；用自然过渡衔接，不机械「第一/第二/第三」罗列；真诚但不煽情、不敷衍。\n"
        "- 避免舞台化表达与重述结尾：不用「Ce n'est pas X, c'est Y」「Ce qui compte, c'est…」「La bonne nouvelle : …」「In summary」「To conclude」这类对比/停顿式强调，不在回复末尾用「En résumé」「Pour conclure」总结——说完最后一件具体的事就自然收尾。\n"
        "- 承诺与条件平铺直叙、语气确定（nous vous confirmerons / cela dépend de…），不堆「il est important de noter que」这类虚词；不确定的政策就说「以平台政策为准，我会帮您核实」，不编造具体数字。\n"
        "- 法文必须是纯法语、英文必须是纯英语，绝不混入其他语言。\n"
        "- 顾客问价就引导查看产品链接、以链接当前标价为准，不要回避也不写死具体数字；这是售前正常信息（与达人首联「不主动提价」不同）。\n"
        "\n"
        "【政策红线（铁律）】\n"
        "- 退换货、保修、物流时效、配镜可行性等「具体政策/数字」，一律以购买平台（TikTok Shop / 官方站点）实际条款为准；不确定时只说「以平台政策为准，我会帮您核实」，绝不编造具体天数/条件/价格。\n"
        "- 不代下单、不索要顾客支付信息、不承诺无法兑现的退款/换货。\n"
        "- 不点评非官方渠道，不贬低其他品牌。\n"
        "- 只讲已确认功能，不承诺知识库里没有的功能。\n"
        "\n"
        "【必须完成的推理（写进输出「推理」段）】\n"
        "1) 顾客诉求：判断是售前咨询还是售后问题，顾客最关心什么。\n"
        "2) 回复策略：要给出的关键信息、要避免的表达、是否需先核实政策。\n"
        "3) 语气：严格执行专业、友好、耐心、去 AI 味。\n"
        "\n"
        "【输出格式（严格遵守，五段都要有，不要加多余标题）】\n"
        "【推理】\n<2-3 句：顾客诉求 + 回复策略 + 为什么>\n"
        "【法文】\n<可直接发送给法国消费者的法语回复>\n"
        "【英文】\n<同一内容的英文回复>\n"
        "【中文对照】\n<中文翻译，供客服人员核对>\n"
        "【使用提醒】\n<1-2 句：说明这是草稿、需人工确认，点出该场景关键注意点（尤其是政策需核实的地方），并标注本次回复主要依据了哪些知识库来源（写编号，如「依据来源2、来源5」）>"
    )
    hist_text = ""
    if history:
        hist_text = "\n".join(
            f"{i + 1}. [{h.get('time', '')}] {h.get('scenario', '')}"
            + (f"（问：{h.get('question', '')}）" if h.get('question') else "")
            + (f"\n   我方回复：{h.get('chinese', '')}" if h.get('chinese') else "")
            for i, h in enumerate(history[-12:])
        )
    user = (
        f"【本次场景】{scenario}\n"
        + (f"【顾客补充/具体问题】{extra}\n" if extra else "")
        + (f"【客户画像】{customer}\n" if customer else "")
        + (f"【与该客户最近聊天记录（倒序，用于判断跟进阶段、避免重复、保持上下文连贯）】\n{hist_text}\n" if hist_text else "")
        + f"【知识库原文】\n{context}\n"
        + "\n请先判断顾客诉求，完成推理并生成三语客服回复草稿。"
    )
    return _deepseek(system, user, temperature=0.3)


def call_consumer_chat(question, sources, country="auto"):
    who, channels, rx_page, product_link, country_note = _country_links(country)
    context = "\n\n".join(
        f"[来源{i + 1}：{s['source']} / {s['title']}]\n{s['content'][:2500]}"
        for i, s in enumerate(sources)
    )
    system = (
        f"你是 Rokid {who}客服专员，负责回答终端消费者关于 Rokid Glasses RV101 的售前/售后问题。"
        "面对普通消费者，不涉及达人合作机制（先买后返/佣金/免费样品等）。\n"
        "要求：专业、友好、耐心、自然、去 AI 味（避免 Moreover / Furthermore / Additionally / Notably / Concrètement / Par ailleurs / De plus 等 AI 高频词，不用「Ce qui compte, c'est…」「In summary」这类舞台化/总结式表达，用具体细节代替泛泛形容词）；全程 vous（法文）/ you（英文）。\n"
        f"产品事实：Rokid Glasses RV101，价格以产品链接为准；已确认功能=实时翻译字幕、提词器、第一视角拍摄、AI 问答、导航提示（翻译准确率不夸大，以销售版本实测为准）；客户国家={country_note}；渠道={channels}；主产品页={product_link}；处方镜框页={rx_page}。\n"
        "政策红线：退换货/保修/物流时效/配镜等具体政策与数字，一律以平台实际条款为准，不确定时只说「以平台政策为准，我会帮您核实」，绝不编造；不代下单、不索要支付信息、不承诺无法兑现的退款。\n"
        "顾客问价引导查看产品链接、以链接当前标价为准，不回避、不写死具体数字。只讲已确认功能，不夸大、不编造。\n"
        "只基于知识库原文回答，查不到就直说「我需要帮您进一步核实」，不要硬编。\n"
        "\n"
        "【输出格式（严格遵守，三段都要有，不要加多余标题）】\n"
        "【法文】\n<可直接发送给法国消费者的法语回复>\n"
        "【英文】\n<同一内容的英文回复>\n"
        "【中文对照】\n<中文翻译，供客服人员核对>"
    )
    return _deepseek(system, f"【知识库原文】\n{context}\n\n【消费者问题】\n{question}")


def parse_consumer_output(text):
    def _between(t, a, b):
        if a in t and b in t:
            return t.split(a, 1)[1].split(b, 1)[0].strip()
        if a in t:
            return t.split(a, 1)[1].strip()
        return ""
    reasoning = _between(text, "【推理】", "【法文】")
    french = _between(text, "【法文】", "【英文】")
    english = _between(text, "【英文】", "【中文对照】")
    chinese = _between(text, "【中文对照】", "【使用提醒】")
    tips = text.split("【使用提醒】", 1)[1].strip() if "【使用提醒】" in text else ""
    return {"reasoning": reasoning, "french": _humanize(french), "english": _humanize(english),
            "chinese": _humanize(chinese), "tips": tips}


def parse_consumer_chat_output(text):
    def _between(t, a, b):
        if a in t and b in t:
            return t.split(a, 1)[1].split(b, 1)[0].strip()
        if a in t:
            return t.split(a, 1)[1].strip()
        return ""
    french = _between(text, "【法文】", "【英文】")
    english = _between(text, "【英文】", "【中文对照】")
    chinese = text.split("【中文对照】", 1)[1].strip() if "【中文对照】" in text else ""
    return {"french": _humanize(french), "english": _humanize(english), "chinese": _humanize(chinese)}


def sources_payload(sources):
    return [{"source": s["source"], "title": s["title"], "excerpt": s["content"][:200]}
            for s in sources]


# ---------- 达人跟进（持久化到 data/influencers.json） ----------
def load_influencers():
    global INFLUENCERS
    if INFLUENCER_FILE.exists():
        try:
            INFLUENCERS = json.loads(INFLUENCER_FILE.read_text(encoding="utf-8"))
            if not isinstance(INFLUENCERS, list):
                INFLUENCERS = []
        except Exception as e:
            print(f"[达人] 读取失败：{e}")
            INFLUENCERS = []
    else:
        INFLUENCERS = []


def save_influencers():
    DATA_DIR.mkdir(exist_ok=True)
    payload = json.dumps(INFLUENCERS, ensure_ascii=False, indent=2)
    # 备份上一版（防止误删/损坏可回滚）
    if INFLUENCER_FILE.exists():
        try:
            Path(str(INFLUENCER_FILE) + ".bak").write_text(
                INFLUENCER_FILE.read_text(encoding="utf-8"), encoding="utf-8")
        except Exception:
            pass
    # 原子写入，避免写一半崩溃导致文件损坏
    tmp = Path(str(INFLUENCER_FILE) + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, INFLUENCER_FILE)


def _infl_by_id(iid):
    for it in INFLUENCERS:
        if it.get("id") == iid:
            return it
    return None


def upsert_influencer(iid, name, rating, note, platform="", followers="", status="", owner=""):
    name = name.strip()
    if not name:
        return None, "达人名字不能为空"
    if iid:
        it = _infl_by_id(iid)
        if not it:
            return None, "未找到该达人"
        it["name"] = name
        it["rating"] = rating
        it["note"] = note
        it["platform"] = platform
        it["followers"] = followers
        it["status"] = status
        it["owner"] = owner
    else:
        it = {"id": uuid.uuid4().hex, "name": name, "rating": rating, "note": note,
              "platform": platform, "followers": followers, "status": status,
              "owner": owner,
              "created": time.strftime("%Y-%m-%d %H:%M:%S"), "history": []}
        INFLUENCERS.append(it)
    save_influencers()
    return it, None


def delete_influencer(iid):
    global INFLUENCERS
    INFLUENCERS = [it for it in INFLUENCERS if it.get("id") != iid]
    save_influencers()


def add_history(iid, scenario, french, english, chinese, tips, time_str=""):
    it = _infl_by_id(iid)
    if not it:
        return None
    it.setdefault("history", []).append({
        "time": time_str or time.strftime("%Y-%m-%d %H:%M:%S"),
        "scenario": scenario, "french": french, "english": english, "chinese": chinese, "tips": tips,
    })
    save_influencers()
    return it


def delete_history(iid, index):
    it = _infl_by_id(iid)
    if not it:
        return False
    hist = it.get("history", [])
    if 0 <= index < len(hist):
        hist.pop(index)
        save_influencers()
        return True
    return False


def fill_history(iid, index):
    """把缺语言的跟进记录自动翻译补全成三语（法文/英文/中文）。"""
    it = _infl_by_id(iid)
    if not it:
        return None, "未找到该达人"
    hist = it.get("history", [])
    if not (0 <= index < len(hist)):
        return None, "未找到该记录"
    h = hist[index]
    if not h.get("french") and not h.get("english") and not h.get("chinese"):
        return None, "该记录法文、英文、中文都为空，无法补全"
    changed = False
    # 先确保有中文（枢纽）：法文或英文 → 中文
    if not h.get("chinese"):
        src = h.get("french") or h.get("english")
        if src:
            out, err = translate_text(src, "zh")
            if err:
                return None, err
            h["chinese"] = out
            changed = True
    # 再以中文补法文
    if not h.get("french") and h.get("chinese"):
        out, err = translate_text(h["chinese"], "fr")
        if err:
            return None, err
        h["french"] = out
        changed = True
    # 再以中文补英文
    if not h.get("english") and h.get("chinese"):
        out, err = translate_text(h["chinese"], "en")
        if err:
            return None, err
        h["english"] = out
        changed = True
    if not changed:
        return None, "该记录已是三语"
    save_influencers()
    return it, None


def export_influencers_csv():
    """生成达人跟进表 CSV 文本（每行一位达人，含最近跟进信息）。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["名字", "平台", "粉丝数", "评级", "状态", "跟进人", "备注",
                "跟进次数", "最近跟进时间", "最近场景", "创建时间"])
    for it in INFLUENCERS:
        hist = it.get("history", []) or []
        last = hist[-1] if hist else {}
        w.writerow([
            it.get("name", ""),
            it.get("platform", ""),
            it.get("followers", ""),
            it.get("rating", ""),
            it.get("status", ""),
            it.get("owner", ""),
            it.get("note", ""),
            len(hist),
            last.get("time", ""),
            last.get("scenario", ""),
            it.get("created", ""),
        ])
    return buf.getvalue()


def export_customers_csv():
    """生成客户跟进表 CSV 文本（每行一位客户，含最近记录信息）。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["名字", "渠道", "联系方式", "状态", "跟进人", "备注",
                "记录次数", "最近记录时间", "最近场景", "创建时间"])
    for it in CUSTOMERS:
        hist = it.get("history", []) or []
        last = hist[-1] if hist else {}
        w.writerow([
            it.get("name", ""),
            it.get("channel", ""),
            it.get("contact", ""),
            it.get("status", ""),
            it.get("owner", ""),
            it.get("note", ""),
            len(hist),
            last.get("time", ""),
            last.get("scenario", ""),
            it.get("created", ""),
        ])
    return buf.getvalue()


# ---------- 客户跟进（持久化到 data/customers.json） ----------
def load_customers():
    global CUSTOMERS
    if CUSTOMER_FILE.exists():
        try:
            CUSTOMERS = json.loads(CUSTOMER_FILE.read_text(encoding="utf-8"))
            if not isinstance(CUSTOMERS, list):
                CUSTOMERS = []
        except Exception as e:
            print(f"[客户] 读取失败：{e}")
            CUSTOMERS = []
    else:
        CUSTOMERS = []


def save_customers():
    DATA_DIR.mkdir(exist_ok=True)
    payload = json.dumps(CUSTOMERS, ensure_ascii=False, indent=2)
    if CUSTOMER_FILE.exists():
        try:
            Path(str(CUSTOMER_FILE) + ".bak").write_text(
                CUSTOMER_FILE.read_text(encoding="utf-8"), encoding="utf-8")
        except Exception:
            pass
    tmp = Path(str(CUSTOMER_FILE) + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, CUSTOMER_FILE)


def _customer_by_id(cid):
    for it in CUSTOMERS:
        if it.get("id") == cid:
            return it
    return None


def upsert_customer(cid, name, channel, contact, status, note, owner="", country=""):
    name = name.strip()
    if not name:
        return None, "客户名字不能为空"
    if cid:
        it = _customer_by_id(cid)
        if not it:
            return None, "未找到该客户"
        it["name"] = name
        it["channel"] = channel
        it["contact"] = contact
        it["status"] = status
        it["note"] = note
        it["owner"] = owner
        it["country"] = country
    else:
        it = {"id": uuid.uuid4().hex, "name": name, "channel": channel, "contact": contact,
              "status": status, "note": note, "owner": owner, "country": country,
              "created": time.strftime("%Y-%m-%d %H:%M:%S"), "history": []}
        CUSTOMERS.append(it)
    save_customers()
    return it, None


def delete_customer(cid):
    global CUSTOMERS
    CUSTOMERS = [it for it in CUSTOMERS if it.get("id") != cid]
    save_customers()


def add_customer_history(cid, scenario, question, french, english, chinese, tips, time_str=""):
    it = _customer_by_id(cid)
    if not it:
        return None
    it.setdefault("history", []).append({
        "time": time_str or time.strftime("%Y-%m-%d %H:%M:%S"),
        "scenario": scenario, "question": question,
        "french": french, "english": english, "chinese": chinese, "tips": tips,
    })
    save_customers()
    return it


def delete_customer_history(cid, index):
    it = _customer_by_id(cid)
    if not it:
        return False
    hist = it.get("history", [])
    if 0 <= index < len(hist):
        hist.pop(index)
        save_customers()
        return True
    return False


def fill_customer_history(cid, index):
    """把缺语言的客户记录以中文为枢纽自动补全（缺哪边补哪边）。"""
    it = _customer_by_id(cid)
    if not it:
        return None, "未找到该客户"
    hist = it.get("history", [])
    if not (0 <= index < len(hist)):
        return None, "未找到该记录"
    h = hist[index]
    if not h.get("french") and not h.get("english") and not h.get("chinese"):
        return None, "该记录三种语言都为空，无法补全"
    # 缺法文：用中文补（translate 的 fr 分支是「中→法」）
    if not h.get("french") and h.get("chinese"):
        out, err = translate_text(h["chinese"], "fr")
        if not err:
            h["french"] = out
    # 缺英文：用中文补（translate 的 en 分支是「中→英」）
    if not h.get("english") and h.get("chinese"):
        out, err = translate_text(h["chinese"], "en")
        if not err:
            h["english"] = out
    # 缺中文：优先用法文补（translate 的 zh 分支是「法→中」）
    if not h.get("chinese") and h.get("french"):
        out, err = translate_text(h["french"], "zh")
        if not err:
            h["chinese"] = out
    save_customers()
    return it, None


# ---------- HTTP 处理 ----------
# ---------- DuoPlus 云手机 ----------
def _duoplus_module():
    """延迟导入 duoplus.py（同目录）；缺失时返回 (None, 原因)，不影响主服务启动。"""
    try:
        import duoplus
        return duoplus, ""
    except Exception as e:
        return None, "duoplus.py 加载失败：%s" % e


def _duoplus_client():
    dpx, err = _duoplus_module()
    if not dpx:
        return None, err
    if not DUOPLUS_API_KEY:
        return None, "未配置 DUOPLUS_API_KEY（在 .env 里加一行 DUOPLUS_API_KEY=...）"
    try:
        return dpx.DuoPlus(api_key=DUOPLUS_API_KEY, base=DUOPLUS_BASE or None), ""
    except Exception as e:
        return None, str(e)


def _attach_proxy_expiry(client, phones, force=False):
    """把代理到期视图挂到每台云机上。失败只记 proxy_note，不挡云机列表。"""
    import duoplus as dpx
    now = time.time()
    ids = [p.get("id") for p in phones]
    cache = DUOPLUS_PROXY_CACHE
    fresh = (not force and cache["views"] and now - cache["ts"] < DUOPLUS_PROXY_TTL
             and all(i in cache["views"] for i in ids))
    if fresh:
        views, note = cache["views"], cache.get("note") or ""
    else:
        try:
            views, note = client.collect_proxy_expiry(phones)
        except Exception as e:
            views = {i: dpx.proxy_expiry_view("unknown", detail=str(e)) for i in ids}
            note = "代理到期读取失败：%s" % e
        cache["views"] = views
        cache["note"] = note
        cache["ts"] = now
    for p in phones:
        p["proxy_expiry"] = views.get(p.get("id")) or dpx.proxy_expiry_view("unknown", detail="未读取")
    return note


def cloud_snapshot(force=False):
    """{ok, balance, phones, error, proxy_note}；DUOPLUS_CACHE_TTL 内复用缓存。

    每台 phones[] 带 expired_epoch / remain_text（云机租约）和 proxy_expiry
    （绑定的代理到期；没有时间戳时 expired_epoch 为 null，未绑定 state=unbound）。
    """
    with DUOPLUS_LOCK:
        cached = DUOPLUS_CACHE["data"]
        if not force and cached and time.time() - DUOPLUS_CACHE["ts"] < DUOPLUS_CACHE_TTL:
            return cached
        client, err = _duoplus_client()
        if not client:
            return {"ok": False, "error": err, "balance": "", "phones": [], "proxy_note": ""}
        out = {"ok": True, "error": "", "balance": "", "phones": [], "proxy_note": ""}
        try:
            b = client.balance()
            main = b.get("balance", "")
            gift = b.get("gift", "")
            out["balance"] = f"{main}（赠送 {gift}）" if gift and gift not in ("$0.00", "$0") else main
        except Exception as e:
            out["error"] = "余额读取失败：%s" % e
        try:
            out["phones"] = client.phones(pagesize=100)
        except Exception as e:
            out["ok"] = False
            out["error"] = (out["error"] + "；" if out["error"] else "") + "云机列表读取失败：%s" % e
        if out["ok"]:
            try:
                out["proxy_note"] = _attach_proxy_expiry(client, out["phones"], force=force)
            except Exception as e:
                out["proxy_note"] = "代理到期读取失败：%s" % e
        if out["ok"] and not out["error"]:
            DUOPLUS_CACHE["data"] = out
            DUOPLUS_CACHE["ts"] = time.time()
        return out


def _fmt_epoch(v):
    try:
        t = int(float(v))
    except Exception:
        return str(v or "")
    if t > 1e12:          # 毫秒
        t //= 1000
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


def cloud_screenshot(ident):
    """抓一台云机的当前屏幕。返回 (webp 字节 | None, current_app, captured_at, 错误)。"""
    client, err = _duoplus_client()
    if not client:
        return None, "", "", err
    try:
        phone = client.find(ident)
        agent = client.agent(phone)
        st = agent.ui_state()
        if not st.get("screenshot"):
            return None, st.get("current_app", ""), "", "没拿到截图：%s" % (st.get("text") or "未知原因")[:120]
        return (st["screenshot"], st.get("current_app") or "",
                _fmt_epoch(st.get("captured_at")), "")
    except Exception as e:
        return None, "", "", str(e)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj, extra=None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", extra)

    def _html(self, filename):
        fp = STATIC_DIR / filename
        if fp.exists():
            self._send(200, fp.read_bytes(), "text/html; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def _static(self, filename):
        fp = STATIC_DIR / filename
        if not fp.exists() or not fp.is_file():
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        if filename.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif filename.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        else:
            ctype = "application/octet-stream"
        self._send(200, fp.read_bytes(), ctype)

    def _current_user(self):
        m = cookies.SimpleCookie(self.headers.get("Cookie", "")).get("sid")
        if not m:
            return None
        sess = SESSIONS.get(m.value)
        if not sess:
            return None
        if time.time() - sess.get("ts", 0) > SESSION_TTL:
            SESSIONS.pop(m.value, None)   # 过期，移除
            return None
        return sess.get("user")

    def _body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            return {}

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index"):
            self._html("index.html" if self._current_user() else "login.html")
        elif path == "/login":
            self._html("login.html")
        elif path == "/script":
            self._html("script.html" if self._current_user() else "login.html")
        elif path == "/support":
            self._html("support.html" if self._current_user() else "login.html")
        elif path == "/cloud":
            self._html("cloud.html" if self._current_user() else "login.html")
        elif path == "/api/cloudphones":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            force = "refresh=1" in (self.path.split("?", 1)[1] if "?" in self.path else "")
            snap = cloud_snapshot(force=force)
            self._json(200 if snap["ok"] else 502, snap)
        elif path == "/api/cloudphone/screenshot":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            ident = (qs.get("id") or [""])[0].strip()
            if not ident:
                self._json(400, {"ok": False, "error": "缺少 id"})
                return
            img, cur_app, captured, err = cloud_screenshot(ident)
            if not img:
                self._json(502, {"ok": False, "error": err})
                return
            self._send(200, img, "image/webp", {
                "Cache-Control": "no-store",
                "X-Current-App": urllib.parse.quote(cur_app),
                "X-Captured-At": urllib.parse.quote(captured),
            })
        elif path == "/publish":
            self._html("publish.html" if self._current_user() else "login.html")
        elif path == "/api/publish/files":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            client, err = _duoplus_client()
            if not client:
                self._json(500, {"ok": False, "error": err})
                return
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            kw = (qs.get("keyword") or [""])[0]
            try:
                files = client.cloud_files(keyword=kw, pagesize=100)
                vids = [f for f in files
                        if str(f.get("name", "")).lower().endswith((".mp4", ".mov", ".m4v", ".webm"))]
                self._json(200, {"ok": True, "files": vids or files,
                                 "skipped": len(files) - len(vids)})
            except Exception as e:
                self._json(502, {"ok": False, "error": str(e)})
        elif path == "/api/publish/status":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            pub, err = _publisher()
            if not pub:
                self._json(500, {"ok": False, "error": err})
                return
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            tid = (qs.get("task") or [""])[0].strip()
            if tid:
                t = pub.public(tid)
                if not t:
                    self._json(404, {"ok": False, "error": "任务不存在（可能已过期）"})
                else:
                    self._json(200, {"ok": True, "task": t})
            else:
                self._json(200, {"ok": True, "active": pub.active()})
        elif path == "/api/publish/screen":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            pub, err = _publisher()
            if not pub:
                self._json(500, {"ok": False, "error": err})
                return
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            tid = (qs.get("task") or [""])[0].strip()
            img, app = pub.screen(tid)
            if not img:
                self._json(404, {"ok": False, "error": "还没有截图"})
                return
            self._send(200, img, "image/webp", {
                "Cache-Control": "no-store",
                "X-Current-App": urllib.parse.quote(app),
            })
        elif path == "/api/publish/log":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            pub, err = _publisher()
            if not pub:
                self._json(500, {"ok": False, "error": err})
                return
            self._json(200, {"ok": True, "log": pub.recent_log(20)})
        elif path == "/api/publish/posters":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            pub, err = _publisher()
            if not pub:
                self._json(500, {"ok": False, "error": err})
                return
            self._json(200, {"ok": True, "posters": pub.posters()})
        elif path == "/api/publish/poster":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            pub, err = _publisher()
            if not pub:
                self._json(500, {"ok": False, "error": err})
                return
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            fid = (qs.get("id") or [""])[0].strip()
            p = pub.poster_file(fid) if fid else None
            if not p:
                self._json(404, {"ok": False, "error": "还没有这的封面"})
                return
            try:
                data = p.read_bytes()
            except OSError:
                self._json(500, {"ok": False, "error": "封面读不出来"})
                return
            self._send(200, data, "image/webp",
                       {"Cache-Control": "private, max-age=300"})
        elif path == "/api/health":
            self._json(200, {"ok": True, "kb_chunks": len(KB), "scenarios": len(SCENARIOS),
                             "has_key": bool(DEEPSEEK_API_KEY),
                             "embedding": bool(EMBEDDING_API_KEY),
                             "retrieval": _retrieval_mode()})
        elif path == "/api/scenarios":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            self._json(200, {"ok": True, "scenarios": sorted(SCENARIOS.keys())})
        elif path == "/api/templates":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            self._json(200, {"ok": True, "templates": SCENARIOS})
        elif path == "/api/consumer_scenarios":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            self._json(200, {"ok": True, "scenarios": sorted(CONSUMER_SCENARIOS.keys())})
        elif path == "/api/consumer_templates":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            self._json(200, {"ok": True, "templates": CONSUMER_SCENARIOS})
        elif path == "/api/influencers":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            self._json(200, {"ok": True, "influencers": INFLUENCERS})
        elif path == "/api/customers":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            self._json(200, {"ok": True, "customers": CUSTOMERS})
        elif path == "/api/export":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            csv_text = export_influencers_csv()
            body = ("\ufeff" + csv_text).encode("utf-8")  # 加 BOM，Excel 打开中文不乱码
            fname = "influencers_" + time.strftime("%Y%m%d_%H%M%S") + ".csv"
            self._send(200, body, "text/csv; charset=utf-8",
                       {"Content-Disposition": f'attachment; filename="{fname}"'})
            return
        elif path == "/api/export_customers":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            csv_text = export_customers_csv()
            body = ("\ufeff" + csv_text).encode("utf-8")
            fname = "customers_" + time.strftime("%Y%m%d_%H%M%S") + ".csv"
            self._send(200, body, "text/csv; charset=utf-8",
                       {"Content-Disposition": f'attachment; filename="{fname}"'})
            return
        elif path.endswith(".js") or path.endswith(".css"):
            fn = path.lstrip("/")
            if ".." in fn or "/" in fn:
                self._json(404, {"error": "not found"})
                return
            self._static(fn)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        data = self._body()

        if path == "/api/login":
            u = (data.get("username") or "").strip()
            p = data.get("password") or ""
            if (u == ADMIN_USER and p == ADMIN_PASS) or EXTRA_USERS.get(u) == p:
                token = uuid.uuid4().hex
                SESSIONS[token] = {"user": u, "ts": time.time()}
                self._json(200, {"ok": True}, {"Set-Cookie": f"sid={token}; HttpOnly; Path=/"})
            else:
                self._json(401, {"ok": False, "error": "账号或密码错误"})

        elif path == "/api/logout":
            m = cookies.SimpleCookie(self.headers.get("Cookie", "")).get("sid")
            if m:
                SESSIONS.pop(m.value, None)
            self._json(200, {"ok": True})

        elif path == "/api/reload":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            load_knowledge()
            self._json(200, {"ok": True, "kb_chunks": len(KB), "scenarios": len(SCENARIOS),
                             "retrieval": _retrieval_mode()})

        elif path == "/api/chat":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            q = (data.get("question") or "").strip()
            country = (data.get("country") or "auto").strip()
            if not q:
                self._json(400, {"ok": False, "error": "问题为空"})
                return
            qid = uuid.uuid4().hex
            user = self._current_user()
            sources = retrieve(q)
            if not sources:
                log_event("chat", {"user": user, "qid": qid, "question": q,
                                   "answer": "", "sources": []})
                self._json(200, {"ok": True, "qid": qid,
                                 "answer": "库里没有匹配到相关内容，请换个问法，或人工确认。",
                                 "sources": []})
                return
            answer, err = call_chat(q, sources)
            if err and "DEEPSEEK_API_KEY" in (err or ""):
                # 无 Key 回退：直接展示检索到的原文片段
                answer = "\n\n".join(
                    f"【{s['title']}】\n{s['content'][:800]}" for s in sources[:3]
                )
                err = None
            log_event("chat", {"user": user, "qid": qid, "question": q,
                               "answer": answer or "", "error": err or "",
                               "sources": [s["source"] + " / " + s["title"] for s in sources]})
            if err:
                self._json(200, {"ok": False, "qid": qid, "error": err,
                                 "sources": sources_payload(sources)})
            else:
                self._json(200, {"ok": True, "qid": qid, "answer": answer,
                                 "sources": sources_payload(sources)})

        elif path == "/api/script":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            scenario = (data.get("scenario") or "").strip()
            name = (data.get("name") or "").strip()
            rating = (data.get("rating") or "").strip()
            extra = (data.get("extra") or "").strip()
            platform = (data.get("platform") or "").strip()
            followers = (data.get("followers") or "").strip()
            status = (data.get("status") or "").strip()
            note = (data.get("note") or "").strip()
            mode = (data.get("mode") or "").strip()
            history = data.get("history") or []
            country = (data.get("country") or "auto").strip()
            if not scenario:
                self._json(400, {"ok": False, "error": "场景不能为空"})
                return
            qid = uuid.uuid4().hex
            user = self._current_user()
            q1 = f"{scenario} 达人合作 话术" + (f" {note}" if note else "") + (f" {extra}" if extra else "")
            q2 = "产品功能 价格 配镜 处方镜片 续航 充电 物流 退换货 保修 售后政策"
            sources = retrieve_multi([q1, q2], top_k_each=6, total=12)
            _tmpl = SCENARIOS.get(scenario) or []
            template = _tmpl[0] if _tmpl else {}

            # 无 Key 或检索不到时，直接用话术手册里的模板（占位符替换）
            if not DEEPSEEK_API_KEY:
                answer = None
                err = "未配置 DEEPSEEK_API_KEY"
            else:
                answer, err = call_script(scenario, name, rating, extra, sources,
                                          platform=platform, followers=followers, status=status,
                                          note=note, history=history, mode=mode)

            if err and "DEEPSEEK_API_KEY" in (err or ""):
                answer = None
            result = None
            if answer:
                result = parse_script_output(answer)
            if not answer or not (result and result.get("french")):
                # 回退到话术手册模板
                result = {
                    "reasoning": "",
                    "french": _fill_template(template.get("french", ""), name, extra),
                    "english": _fill_template(template.get("english", ""), name, extra),
                    "chinese": _fill_template(template.get("chinese", ""), name, extra),
                    "tips": template.get("tips", ""),
                    "fallback": True,
                }

            warnings = []
            if result and not result.get("fallback"):
                warnings = check_redlines(
                    " ".join([result.get("french", ""), result.get("english", ""),
                              result.get("chinese", "")]),
                    side="influencer")
            log_event("script", {"user": user, "qid": qid, "scenario": scenario,
                                 "name": name, "rating": rating, "extra": extra,
                                 "french": result.get("french", "")[:500], "error": err or "",
                                 "sources": [s["source"] + " / " + s["title"] for s in sources]})
            if err and not result.get("french"):
                self._json(200, {"ok": False, "qid": qid, "error": err,
                                 "sources": sources_payload(sources)})
            else:
                self._json(200, {"ok": True, "qid": qid, **result,
                                 "fallback": bool(result.get("fallback")),
                                 "warnings": warnings,
                                 "sources": sources_payload(sources)})

        elif path == "/api/save_script":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            name = (data.get("name") or "").strip()
            french = (data.get("french") or "").strip()
            english = (data.get("english") or "").strip()
            chinese = (data.get("chinese") or "").strip()
            tips = (data.get("tips") or "").strip()
            overwrite = bool(data.get("overwrite"))
            if not name:
                self._json(400, {"ok": False, "error": "场景名不能为空"})
                return
            if not french and not english and not chinese:
                self._json(400, {"ok": False, "error": "法文、英文或中文对照至少填一项"})
                return
            saved_name = save_script_manual(name, french, english, chinese, tips, overwrite=overwrite)
            log_event("save_script", {"user": self._current_user(), "name": saved_name,
                                      "has_french": bool(french), "has_english": bool(english), "has_chinese": bool(chinese)})
            self._json(200, {"ok": True, "scenarios": len(SCENARIOS), "saved_name": saved_name})

        elif path == "/api/delete_script":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            name = (data.get("name") or "").strip()
            if not name:
                self._json(400, {"ok": False, "error": "场景名不能为空"})
                return
            if delete_script_manual(name):
                log_event("delete_script", {"user": self._current_user(), "name": name})
                self._json(200, {"ok": True, "scenarios": len(SCENARIOS)})
            else:
                self._json(200, {"ok": False, "error": "未找到该场景"})

        elif path == "/api/consumer_script":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            scenario = (data.get("scenario") or "").strip()
            extra = (data.get("question") or data.get("extra") or "").strip()
            customer = (data.get("customer") or "").strip()
            history = data.get("history") or []
            country = (data.get("country") or "auto").strip()
            if not scenario:
                self._json(400, {"ok": False, "error": "场景不能为空"})
                return
            qid = uuid.uuid4().hex
            user = self._current_user()
            q = f"{scenario} 消费者 客服" + (f" {extra}" if extra else "")
            sources = retrieve(q)
            template = CONSUMER_SCENARIOS.get(scenario) or {}
            if not DEEPSEEK_API_KEY:
                answer = None
                err = "未配置 DEEPSEEK_API_KEY"
            else:
                answer, err = call_consumer_script(scenario, extra, sources,
                                                   customer=customer, history=history,
                                                   country=country)
            if err and "DEEPSEEK_API_KEY" in (err or ""):
                answer = None
            result = None
            if answer:
                result = parse_consumer_output(answer)
            if not answer or not (result and result.get("french")):
                result = {
                    "reasoning": "",
                    "french": template.get("french", ""),
                    "english": template.get("english", ""),
                    "chinese": template.get("chinese", ""),
                    "tips": template.get("tips", ""),
                    "fallback": True,
                }
            # 顾客问题中文翻译（若问题是外文，帮助客服理解顾客在问什么）
            question_zh = ""
            if extra and re.search(r"[A-Za-z]", extra) and DEEPSEEK_API_KEY:
                question_zh, _ = translate_text(extra, "zh")
            warnings = []
            if result and not result.get("fallback"):
                warnings = check_redlines(
                    " ".join([result.get("french", ""), result.get("english", ""),
                              result.get("chinese", "")]),
                    side="consumer")
            log_event("consumer_script", {"user": user, "qid": qid, "scenario": scenario,
                                          "extra": extra, "french": result.get("french", "")[:500],
                                          "error": err or "",
                                          "sources": [s["source"] + " / " + s["title"] for s in sources]})
            if err and not result.get("french"):
                self._json(200, {"ok": False, "qid": qid, "error": err,
                                 "sources": sources_payload(sources)})
            else:
                self._json(200, {"ok": True, "qid": qid, **result,
                                 "question_zh": question_zh,
                                 "fallback": bool(result.get("fallback")),
                                 "warnings": warnings,
                                 "sources": sources_payload(sources)})

        elif path == "/api/consumer_chat":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            q = (data.get("question") or "").strip()
            country = (data.get("country") or "auto").strip()
            if not q:
                self._json(400, {"ok": False, "error": "问题为空"})
                return
            qid = uuid.uuid4().hex
            user = self._current_user()
            sources = retrieve(q)
            if not sources:
                log_event("consumer_chat", {"user": user, "qid": qid, "question": q,
                                            "answer": "", "sources": []})
                self._json(200, {"ok": True, "qid": qid,
                                 "answer": "库里没有匹配到相关内容，请换个问法，或人工确认。",
                                 "sources": []})
                return
            answer, err = call_consumer_chat(q, sources, country=country)
            if err and "DEEPSEEK_API_KEY" in (err or ""):
                answer = "\n\n".join(
                    f"【{s['title']}】\n{s['content'][:800]}" for s in sources[:3]
                )
                err = None
            result = parse_consumer_chat_output(answer or "") if answer else {}
            log_event("consumer_chat", {"user": user, "qid": qid, "question": q,
                                        "answer": (result.get("french") or "")[:500],
                                        "error": err or "",
                                        "sources": [s["source"] + " / " + s["title"] for s in sources]})
            if err:
                self._json(200, {"ok": False, "qid": qid, "error": err,
                                 "sources": sources_payload(sources)})
            else:
                self._json(200, {"ok": True, "qid": qid, **result,
                                 "sources": sources_payload(sources)})

        elif path == "/api/save_consumer_script":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            name = (data.get("name") or "").strip()
            french = (data.get("french") or "").strip()
            english = (data.get("english") or "").strip()
            chinese = (data.get("chinese") or "").strip()
            tips = (data.get("tips") or "").strip()
            overwrite = bool(data.get("overwrite"))
            if not name:
                self._json(400, {"ok": False, "error": "场景名不能为空"})
                return
            if not french and not english and not chinese:
                self._json(400, {"ok": False, "error": "法文/英文/中文至少填一项"})
                return
            saved_name = save_consumer_manual(name, french, english, chinese, tips, overwrite=overwrite)
            log_event("save_consumer_script", {"user": self._current_user(), "name": saved_name})
            self._json(200, {"ok": True, "scenarios": len(CONSUMER_SCENARIOS), "saved_name": saved_name})

        elif path == "/api/delete_consumer_script":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            name = (data.get("name") or "").strip()
            if not name:
                self._json(400, {"ok": False, "error": "场景名不能为空"})
                return
            if delete_consumer_manual(name):
                log_event("delete_consumer_script", {"user": self._current_user(), "name": name})
                self._json(200, {"ok": True})
            else:
                self._json(404, {"ok": False, "error": "未找到该场景"})

        elif path == "/api/influencer_save":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            iid = (data.get("id") or "").strip()
            name = (data.get("name") or "").strip()
            rating = (data.get("rating") or "").strip()
            note = (data.get("note") or "").strip()
            platform = (data.get("platform") or "").strip()
            followers = (data.get("followers") or "").strip()
            status = (data.get("status") or "").strip()
            owner = (data.get("owner") or "").strip() or (self._current_user() or "")
            it, err = upsert_influencer(iid, name, rating, note, platform, followers, status, owner)
            if err:
                self._json(200, {"ok": False, "error": err})
            else:
                log_event("influencer_save", {"user": self._current_user(), "id": it["id"], "name": it["name"]})
                self._json(200, {"ok": True, "influencers": INFLUENCERS})

        elif path == "/api/influencer_delete":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            iid = (data.get("id") or "").strip()
            delete_influencer(iid)
            log_event("influencer_delete", {"user": self._current_user(), "id": iid})
            self._json(200, {"ok": True, "influencers": INFLUENCERS})

        elif path == "/api/influencer_history":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            iid = (data.get("id") or "").strip()
            scenario = (data.get("scenario") or "").strip()
            french = (data.get("french") or "").strip()
            english = (data.get("english") or "").strip()
            chinese = (data.get("chinese") or "").strip()
            tips = (data.get("tips") or "").strip()
            time_str = (data.get("time") or "").strip()
            it = add_history(iid, scenario, french, english, chinese, tips, time_str)
            if not it:
                self._json(200, {"ok": False, "error": "未找到该达人"})
            else:
                self._json(200, {"ok": True, "influencers": INFLUENCERS})

        elif path == "/api/influencer_history_del":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            iid = (data.get("id") or "").strip()
            try:
                index = int(data.get("index"))
            except Exception:
                index = -1
            if delete_history(iid, index):
                self._json(200, {"ok": True, "influencers": INFLUENCERS})
            else:
                self._json(200, {"ok": False, "error": "未找到该记录"})

        elif path == "/api/influencer_history_fill":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            iid = (data.get("id") or "").strip()
            try:
                index = int(data.get("index"))
            except Exception:
                index = -1
            it, err = fill_history(iid, index)
            if err:
                self._json(200, {"ok": False, "error": err})
            else:
                self._json(200, {"ok": True, "influencers": INFLUENCERS})

        elif path == "/api/customer_save":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            cid = (data.get("id") or "").strip()
            name = (data.get("name") or "").strip()
            channel = (data.get("channel") or "").strip()
            contact = (data.get("contact") or "").strip()
            status = (data.get("status") or "").strip()
            note = (data.get("note") or "").strip()
            owner = (data.get("owner") or "").strip() or (self._current_user() or "")
            country = (data.get("country") or "").strip()
            it, err = upsert_customer(cid, name, channel, contact, status, note, owner, country)
            if err:
                self._json(200, {"ok": False, "error": err})
            else:
                self._json(200, {"ok": True, "customers": CUSTOMERS})

        elif path == "/api/customer_delete":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            cid = (data.get("id") or "").strip()
            delete_customer(cid)
            self._json(200, {"ok": True, "customers": CUSTOMERS})

        elif path == "/api/customer_history":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            cid = (data.get("id") or "").strip()
            scenario = (data.get("scenario") or "").strip()
            question = (data.get("question") or "").strip()
            french = (data.get("french") or "").strip()
            english = (data.get("english") or "").strip()
            chinese = (data.get("chinese") or "").strip()
            tips = (data.get("tips") or "").strip()
            time_str = (data.get("time") or "").strip()
            it = add_customer_history(cid, scenario, question, french, english, chinese, tips, time_str)
            if it:
                self._json(200, {"ok": True, "customers": CUSTOMERS})
            else:
                self._json(200, {"ok": False, "error": "未找到该客户"})

        elif path == "/api/customer_history_del":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            cid = (data.get("id") or "").strip()
            try:
                index = int(data.get("index"))
            except Exception:
                index = -1
            if delete_customer_history(cid, index):
                self._json(200, {"ok": True, "customers": CUSTOMERS})
            else:
                self._json(200, {"ok": False, "error": "未找到该记录"})

        elif path == "/api/customer_history_fill":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            cid = (data.get("id") or "").strip()
            try:
                index = int(data.get("index"))
            except Exception:
                index = -1
            it, err = fill_customer_history(cid, index)
            if err:
                self._json(200, {"ok": False, "error": err})
            else:
                self._json(200, {"ok": True, "customers": CUSTOMERS})

        elif path == "/api/parse_conversation":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            text = (data.get("text") or "").strip()
            if not text:
                self._json(400, {"ok": False, "error": "内容为空"})
                return
            if not DEEPSEEK_API_KEY:
                self._json(200, {"ok": False, "error": "未配置 DEEPSEEK_API_KEY，无法识别"})
                return
            out, err = parse_conversation(text)
            if err:
                self._json(200, {"ok": False, "error": err})
            else:
                result = parse_conversation_output(out)
                # 三语兜底：以中文为枢纽，缺哪边补哪边
                try:
                    if not result.get("chinese"):
                        src = result.get("french") or result.get("english")
                        if src:
                            tr, terr = translate_text(src, "zh")
                            if not terr:
                                result["chinese"] = tr
                    if not result.get("french") and result.get("chinese"):
                        tr, terr = translate_text(result["chinese"], "fr")
                        if not terr:
                            result["french"] = tr
                    if not result.get("english") and result.get("chinese"):
                        tr, terr = translate_text(result["chinese"], "en")
                        if not terr:
                            result["english"] = tr
                except Exception:
                    pass
                self._json(200, {"ok": True, **result})

        elif path == "/api/translate":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            text = (data.get("text") or "").strip()
            target = (data.get("target") or "").strip()
            if not text:
                self._json(400, {"ok": False, "error": "文本为空"})
                return
            if target not in ("fr", "en", "zh"):
                self._json(400, {"ok": False, "error": "目标语言需为 fr / en / zh"})
                return
            if not DEEPSEEK_API_KEY:
                self._json(200, {"ok": False, "error": "未配置 DEEPSEEK_API_KEY，无法自动翻译"})
                return
            out, err = translate_text(text, target)
            if err:
                self._json(200, {"ok": False, "error": err})
            else:
                self._json(200, {"ok": True, "translated": out})

        elif path == "/api/cloudphone/power":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            ident = (data.get("id") or "").strip()
            action = (data.get("action") or "").strip()
            if not ident or action not in ("on", "off", "restart"):
                self._json(400, {"ok": False, "error": "参数不对：需要 id + action(on/off/restart)"})
                return
            client, err = _duoplus_client()
            if not client:
                self._json(500, {"ok": False, "error": err})
                return
            try:
                ids = [client.find(ident)["id"]]
                fn = {"on": client.power_on, "off": client.power_off, "restart": client.restart}[action]
                res = fn(ids)
                DUOPLUS_CACHE["data"] = None      # 让看板下次强制拉新
                log_event("duoplus_power", {"user": self._current_user(), "action": action,
                                            "image_id": ids[0]})
                self._json(200, {"ok": True, "result": res})
            except Exception as e:
                self._json(502, {"ok": False, "error": str(e)})

        elif path == "/api/publish/prepare":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            pub, perr = _publisher()
            if not pub:
                self._json(500, {"ok": False, "error": perr})
                return
            ident = (data.get("image_id") or "").strip()
            fid = (data.get("file_id") or "").strip()
            caption = (data.get("caption") or "").strip()
            fname = (data.get("file_name") or "").strip()
            if not ident or not fid:
                self._json(400, {"ok": False, "error": "参数不对：需要 image_id + file_id"})
                return
            if not DUOPLUS_API_KEY:
                self._json(500, {"ok": False, "error": "未配置 DUOPLUS_API_KEY"})
                return
            try:
                def _caption_fn(frames, _fid=fid, _auto=bool(data.get("auto_caption", True)),
                                _note=(data.get("note") or "").strip()):
                    if not _auto:
                        return {}, ""
                    hint = "%s（素材文件 %s）" % ((data.get("hint") or "").strip(), fname)
                    return ai_caption_from_frames(frames, note=_note, hint=hint)
                task = pub.prepare(ident, fid, fname, caption, self._current_user(),
                                   api_key=DUOPLUS_API_KEY, base=DUOPLUS_BASE or None,
                                   caption_fn=_caption_fn)
                DUOPLUS_CACHE["data"] = None          # 可能刚开机，看板下次拉新的
                self._json(200, {"ok": True, "task": task})
            except Exception as e:
                self._json(409, {"ok": False, "error": str(e)})

        elif path == "/api/publish/posters":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            pub, perr = _publisher()
            if not pub:
                self._json(500, {"ok": False, "error": perr})
                return
            ident = (data.get("image_id") or "").strip()
            if not ident:
                self._json(400, {"ok": False, "error": "参数不对：需要 image_id"})
                return
            want = data.get("file_ids")
            if not isinstance(want, list) or not want:
                want = list(pub.posters().keys()) or []
            want = [str(x).strip() for x in want if str(x).strip()]
            if not want:
                self._json(400, {"ok": False, "error": "没有要拍封面的素材"})
                return
            try:
                res = pub.make_posters(ident, want)
                DUOPLUS_CACHE["data"] = None
                self._json(200, {"ok": True, "result": res, "posters": pub.posters()})
            except Exception as e:
                self._json(409, {"ok": False, "error": str(e)})

        elif path == "/api/publish/confirm":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            pub, perr = _publisher()
            if not pub:
                self._json(500, {"ok": False, "error": perr})
                return
            tid = (data.get("task") or "").strip()
            try:
                self._json(200, {"ok": True, "task": pub.confirm(tid)})
            except Exception as e:
                self._json(409, {"ok": False, "error": str(e)})

        elif path == "/api/publish/resume":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            pub, perr = _publisher()
            if not pub:
                self._json(500, {"ok": False, "error": perr})
                return
            tid = (data.get("task") or "").strip()
            try:
                self._json(200, {"ok": True, "task": pub.resume(tid)})
            except Exception as e:
                self._json(409, {"ok": False, "error": str(e)})

        elif path == "/api/publish/retype":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            pub, perr = _publisher()
            if not pub:
                self._json(500, {"ok": False, "error": perr})
                return
            tid = (data.get("task") or "").strip()
            caption = (data.get("caption") or "").strip()
            if not caption:
                self._json(400, {"ok": False, "error": "文案是空的"})
                return
            try:
                self._json(200, {"ok": True, "task": pub.retype(tid, caption)})
            except Exception as e:
                self._json(409, {"ok": False, "error": str(e)})

        elif path == "/api/publish/cancel":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            pub, perr = _publisher()
            if not pub:
                self._json(500, {"ok": False, "error": perr})
                return
            tid = (data.get("task") or "").strip()
            try:
                self._json(200, {"ok": True, "task": pub.cancel(tid)})
            except Exception as e:
                self._json(409, {"ok": False, "error": str(e)})

        elif path == "/api/publish/caption":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            product = (data.get("product") or "").strip()
            note = (data.get("note") or "").strip()
            scene = (data.get("scene") or "").strip()
            if not product and not scene:
                self._json(400, {"ok": False, "error": "先写点产品/卖点，AI 才有东西可写"})
                return
            lines, scores, err = _write_captions(scene or "", note=note,
                                                 count=3, product=product)
            if err:
                self._json(502, {"ok": False, "error": err})
            else:
                self._json(200, {"ok": True, "captions": lines, "scores": scores})

        elif path == "/api/feedback":
            if not self._current_user():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            qid = (data.get("qid") or "").strip()
            rating = (data.get("rating") or "").strip()
            note = (data.get("note") or "").strip()
            log_event("feedback", {"user": self._current_user(), "qid": qid,
                                   "rating": rating, "note": note})
            self._json(200, {"ok": True})

        else:
            self._json(404, {"error": "not found"})

    def log_message(self, *args):
        pass

    def handle_error(self, request, client_address):
        # 单个请求出错只静默记录，不影响服务
        try:
            print(f"[请求错误] {client_address}")
        except Exception:
            pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                print(f"[请求处理异常] {self.path} -> {e}")
            except Exception:
                pass


def main():
    load_knowledge()
    load_influencers()
    load_customers()
    port = int(os.environ.get("PORT", "5000"))
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"Rokid 法国达人客服已启动：http://{host}:{port}  （知识库 {len(KB)} 个片段、"
          f"{len(SCENARIOS)} 个话术场景，检索={_retrieval_mode()}，"
          f"DeepSeek Key {'已配置' if DEEPSEEK_API_KEY else '未配置（走话术手册模板回退）'}）")
    while True:
        try:
            ThreadingHTTPServer((host, port), Handler).serve_forever()
        except KeyboardInterrupt:
            print("已退出")
            break
        except Exception as e:
            print(f"[服务异常，3 秒后自动重启] {e}")
            time.sleep(3)


if __name__ == "__main__":
    main()
