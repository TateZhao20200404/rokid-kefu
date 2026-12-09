"""联网检索（给文案写手补充外部语料）。

现实约束（2026-11 实测，本机）：
  - 无 key 的公开搜索入口基本都不可用：DuckDuckGo lite 返回人机验证页、Bing 网页版
    对我们返回没有结果块的模板、Bing RSS 已经不给 item、SearXNG 公共实例全部 429/403、
    Sogou 直接弹反爬验证。
  - 唯一稳定可用的是 Wikipedia API（英文，适合查公司/产品背景）。

所以这个模块的设计是：
  1) 配了搜索 key（Tavily / Serper / Exa / Brave 任意一个）→ 走真实搜索，结果最全；
  2) 没配 key → 只用 Wikipedia，并且在返回结果里明确标注「仅维基」，
     上层（文案写手）据此决定是否把内容当参考。

key 从 .env 读：
  SEARCH_PROVIDER=tavily|serper|exa|brave   （不填则按有哪个 key 自动选）
  TAVILY_API_KEY= / SERPER_API_KEY= / EXA_API_KEY= / BRAVE_API_KEY=
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CACHE_PATH = BASE_DIR / "data" / "search_cache.json"
CACHE_TTL = 7 * 24 * 3600
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")


class SearchError(Exception):
    pass


def _env(name, default=""):
    v = os.environ.get(name)
    if v:
        return v.strip()
    try:
        for ln in (BASE_DIR / ".env").read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#") and "=" in ln:
                k, val = ln.split("=", 1)
                if k.strip() == name:
                    return val.strip()
    except Exception:
        pass
    return default


def provider():
    """返回 (名字, key)。没配 key 返回 ("wiki", "")。"""
    want = _env("SEARCH_PROVIDER").lower()
    table = [("tavily", _env("TAVILY_API_KEY")),
             ("serper", _env("SERPER_API_KEY")),
             ("exa", _env("EXA_API_KEY")),
             ("brave", _env("BRAVE_API_KEY"))]
    for name, key in table:
        if key and (not want or want == name):
            return name, key
    if want:
        for name, key in table:
            if key and name == want:
                return name, key
    return "wiki", ""


def _get(url, timeout=15, headers=None):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": UA,
                                                          "Accept-Language": "en-GB,en;q=0.8"})
    last = None
    for attempt in range(3):                     # 本机 TLS 偶发 EOF，重试两次基本就过
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError:
            raise
        except Exception as e:
            last = e
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
    raise SearchError(str(last)[:120])


def _post_json(url, payload, headers, timeout=25):
    body = json.dumps(payload).encode("utf-8")
    h = {"Content-Type": "application/json", "User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def _clean(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = (s.replace("&nbsp;", " ").replace("&amp;", "&").replace("&#39;", "'")
         .replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">"))
    return re.sub(r"\s+", " ", s).strip()


# ---------- 各家搜索 ----------

def _tavily(query, key, n):
    d = _post_json("https://api.tavily.com/search",
                   {"api_key": key, "query": query, "max_results": n,
                    "search_depth": "basic", "include_answer": False},
                   {})
    return [{"title": r.get("title", ""), "snippet": _clean(r.get("content", ""))[:300],
             "url": r.get("url", "")} for r in (d.get("results") or [])][:n]


def _serper(query, key, n):
    d = _post_json("https://google.serper.dev/search", {"q": query, "num": n},
                   {"X-API-KEY": key})
    out = []
    for r in (d.get("organic") or [])[:n]:
        out.append({"title": r.get("title", ""), "snippet": _clean(r.get("snippet", ""))[:300],
                    "url": r.get("link", "")})
    return out


def _exa(query, key, n):
    d = _post_json("https://api.exa.ai/search",
                   {"query": query, "numResults": n, "contents": {"text": {"maxCharacters": 400}}},
                   {"x-api-key": key})
    return [{"title": r.get("title", ""),
             "snippet": _clean(r.get("text", "") or "")[:300],
             "url": r.get("url", "")} for r in (d.get("results") or [])][:n]


def _brave(query, key, n):
    url = ("https://api.search.brave.com/res/v1/web/search?q=" + urllib.parse.quote_plus(query)
           + "&count=%d" % n)
    d = json.loads(_get(url, headers={"X-Subscription-Token": key,
                                      "Accept": "application/json", "User-Agent": UA}))
    return [{"title": r.get("title", ""), "snippet": _clean(r.get("description", ""))[:300],
             "url": r.get("url", "")} for r in ((d.get("web") or {}).get("results") or [])][:n]


def _wikipedia(query, n=2):
    base = "https://en.wikipedia.org/w/api.php"
    q = ("?action=query&format=json&list=search&utf8=1&srlimit=%d&srsearch=" % max(1, n)
         + urllib.parse.quote_plus(query))
    d = json.loads(_get(base + q))
    out = []
    for hit in ((d.get("query") or {}).get("search") or [])[:n]:
        title = hit.get("title", "")
        sumq = ("?action=query&format=json&prop=extracts&exintro=1&explaintext=1&titles="
                + urllib.parse.quote_plus(title))
        try:
            dd = json.loads(_get(base + sumq))
            pages = (dd.get("query") or {}).get("pages") or {}
            extract = next(iter(pages.values()), {}).get("extract", "")
        except Exception:
            extract = ""
        out.append({"title": title, "snippet": _clean(extract)[:300],
                    "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"))})
    return out


# ---------- 缓存 ----------

def _load_cache():
    try:
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(data):
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        if len(data) > 300:
            data = dict(list(data.items())[-300:])
        CACHE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def search(query, n=5, use_cache=True):
    """返回 [{"title","snippet","url","source"}]。失败抛 SearchError。"""
    query = (query or "").strip()
    if not query:
        return []
    cache = _load_cache() if use_cache else {}
    hit = cache.get(query)
    if hit and time.time() - hit.get("ts", 0) < CACHE_TTL:
        return hit.get("rows") or []

    name, key = provider()
    rows = []
    if name == "wiki":
        rows = _wikipedia(query, n=2)
        for r in rows:
            r["source"] = "wikipedia"
    else:
        fn = {"tavily": _tavily, "serper": _serper, "exa": _exa, "brave": _brave}[name]
        rows = fn(query, key, n)
        for r in rows:
            r["source"] = name

    if use_cache and rows:
        cache[query] = {"ts": time.time(), "rows": rows}
        _save_cache(cache)
    return rows


def available():
    """有没有配真正的搜索 key（Wikipedia 不算）。"""
    return provider()[0] != "wiki"


def notes(queries, max_chars=900, per_query=3):
    """把检索结果压成几行给提示词用。没有可用搜索时返回空串。"""
    if not available():
        return ""
    lines = []
    used = 0
    for q in queries or []:
        if not q:
            continue
        try:
            rows = search(q, n=per_query)
        except SearchError:
            continue
        for r in rows:
            ln = "- %s：%s" % (r.get("title", "")[:60], (r.get("snippet") or "")[:200])
            if used + len(ln) > max_chars:
                return "\n".join(lines)
            lines.append(ln)
            used += len(ln)
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    q = " ".join(sys.argv[1:]) or "UBTECH Walker S2"
    print("provider:", provider()[0], "| 可用:", available())
    for row in search(q, n=5):
        print("[%s] %s\n   %s\n   %s" % (row.get("source"), row.get("title"),
                                         (row.get("snippet") or "")[:120], row.get("url")))
