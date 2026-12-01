"""TikTok 文案写手（独立模块）。

为什么单独拆出来：文案质量靠四样东西拼起来，散在 app.py 里没法维护 ——
  1) 写作规范 docs/tiktok-caption-guide.md（人写的、可迭代的规范）
  2) 产品事实 kb/caption/product_facts.md（只讲能核实的事实，不编造）
  3) 视频画面（由 app.py 的视觉模型给出）
  4) 自己发过、你改过的好文案 data/caption_library.jsonl（越用越像你）

再加上「写 3 条 → 按评分表自评 → 排序」，避免直接拿第一版糊出去。

模块本身不 import app.py，模型调用通过 chat(system, user, temperature) 回调传进来，
这样 publisher.py / 脚本 / 网页都能复用。
"""
import json
import re
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STYLE_PATH = BASE_DIR / "docs" / "tiktok-caption-style.md"     # 精炼版 system prompt
GUIDE_PATH = BASE_DIR / "docs" / "tiktok-caption-guide.md"     # 完整规范（人读，含来源）
FACTS_PATH = BASE_DIR / "kb" / "caption" / "product_facts.md"
BANK_PATH = BASE_DIR / "kb" / "caption" / "language_bank.md"    # 语言库：怎么说话不像 AI
WEB_PATH = BASE_DIR / "kb" / "caption" / "web_notes.md"          # 网上查到的公开资料（参考用）
LIB_PATH = BASE_DIR / "data" / "caption_library.jsonl"

# 模板库：每条文案必须挂一个模板，保证不会写成「客观描述产品」这种没人看的句子。
# 结构：标签 -> (中文名, 句式骨架, 已填好的示范, 适用素材类型)
TEMPLATES = {
    "T1": ("指向部件", "Watch the {part}. {它没做什么}",
           "Watch the wheels. They never turn.", ("general",)),
    "T2": ("数字落差", "{数量} of them. None of them {预期动作}",
           "Four legs. None of them take a step.", ("general",)),
    "T3": ("先降预期", "I didn't expect much from a {品类}. Then {一个小动作}",
           "I didn't expect much from a desk robot. It blinked once and I flinched.", ("general",)),
    "T4": ("英式轻描淡写", "{平铺事实}. That's the whole {说法}",
           "It's a white plastic man that nods. That's the pitch.", ("general",)),
    "T5": ("反常识判定", "Most {品类} {大家都在做的}. This one {它实际做的}",
           "Most desk robots are just lights that blink. This one sits there doing nothing.", ("general",)),
    "T6": ("留一半原因", "There's a reason {某个看得见的细节}",
           "There's a reason the head floats above the shoulders.", ("general",)),
    "T7": ("第二人称", "You {你此刻在做什么}. It {它插进来做什么}",
           "You're on a call. It walks in and sits down.", ("general",)),
    "T8": ("可回答的问句", "Can it {一个能在画面里验证的动作}?",
           "Can it climb a laptop cable?", ("general",)),
    "T9": ("并置", "{A} vs {B}",
           "Robot dog vs my actual dog.", ("general",)),
    "T10": ("日更日志", "Day {n}. {今天进展到哪}",
            "Day 3. It's learnt the door threshold.", ("general",)),
    "T11": ("只陈列事实", "{两个可指认的东西}，{一句它的状态}",
            "Two legs, two wheels, and it has not moved once.", ("general",)),
    "T12": ("时间戳", "{几秒}秒内它只干了{一件事}",
            "Fifteen seconds. It blinks once.", ("general",)),
    "E1": ("背对镜头", "He keeps his back to the camera the whole clip. {一句细节}",
           "He keeps his back to the camera the whole clip. Not once does he turn.", ("exo",)),
    "E2": ("平白命名", "Two {看得见的件} and {一个件}. That's the exoskeleton.",
           "Two shoulder straps and a white box. That's the exoskeleton.", ("exo",)),
    "E3": ("什么都没发生", "Nothing lights up. Nothing moves. {一句它的状态}",
           "Nothing lights up. Nothing whirs. It's just on him.", ("exo",)),
    "E4": ("无聊细节", "{唯一不像套具的那块} is the only part that isn't a strap",
           "The white box is the only part that isn't a strap.", ("exo",)),
    "E5": ("第二人称", "You put it on like a {日常物}. Then {什么都没发生}",
           "You put it on like a rucksack. Then nothing happens.", ("exo",)),
    "E6": ("可回答的问句", "Would you wear this for {一个具体场景}?",
           "Would you wear this for a warehouse shift?", ("exo",)),
    "E7": ("反常识", "Every {品类} demo shows {大家都在拍的}. This one {画面里发生的}",
           "Every exo demo shows someone lifting. This one shows a man standing still.", ("exo",)),
    "E8": ("留一半原因", "There's a reason {某个部件} {位置/状态}",
           "There's a reason the box sits at the waist, not the shoulders.", ("exo",)),
    "E9": ("尺寸", "It looks {更小/更大} on a person than {和什么比}",
           "It looks smaller on a person than in the photos.", ("exo",)),
    "E10": ("日更日志", "Day {n} with the exoskeleton. {今天到哪一步}",
            "Day one with the exoskeleton. We got as far as putting it on.", ("exo",)),
    "M1": ("按顺序点两样", "{第一样} first, then the {第二样}. {一句收住}",
           "Quadruped first, then the humanoid. One clip, two things to argue about.", ("montage",)),
    "M2": ("承认是合集", "{数量} things in one clip, {一句提示别挑赢家}",
           "Three robots, fifteen seconds, no winner declared.", ("montage",)),
    "M3": ("不选赢家", "{点出画面上那行字或两个主体}. Pick one yourself.",
           "The screen asks which sparks your curiosity. Pick one yourself.", ("montage",)),
}

_KIND_WORDS = {
    "exo": ("exoskeleton", "harness", "strap", "worn", "waist", "外骨骼", "背带", "穿戴"),
    "montage": ("montage", "lineup", "three products", "合集", "切换", "多款"),
}


def clip_kind(scene="", product="", file_name=""):
    """猜这条素材属于哪类（决定用哪套模板）。默认 general。"""
    blob = " ".join([scene or "", product or "", file_name or ""]).lower()
    for kind, words in _KIND_WORDS.items():
        if any(w in blob for w in words):
            return kind
    return "general"


def template_block(kind="general", limit=8):
    """只把这一类里最该先试的几个模板摆出来，带骨架和已填示范。"""
    rows = []
    for tag, (name, pattern, demo, kinds) in TEMPLATES.items():
        if kind not in kinds:
            continue
        rows.append("- %s %s | 骨架：%s | 示范：%s" % (tag, name, pattern, demo))
    rows = rows[:limit]
    return "\n".join(rows)

# 评分表：5 项，各 1-5 分。写清 1 分与 5 分长什么样，模型才评得稳。
RUBRIC = """按这 5 项各打 1-5 分，再算平均分：
1. 勾人程度：1 = 第一句是废话（"Check out this amazing robot"）；5 = 第一句有具体细节或反差，让人想停下滑动。
2. 具体性：1 = 全是形容词（amazing / cool / futuristic）；5 = 有画面里的实物、动作、数字、场景。
3. 口语自然度：1 = 广告腔或书面语；5 = 像英国朋友随手发的一条状态。英式拼写与用词。
4. 与画面贴合：1 = 换任何产品都能用；5 = 只能用来配这一条画面。
5. 合规：1 = 夸大承诺、诱导互动、硬广价格、堆标签；5 = 干净、无承诺、标签 2-4 个且相关。"""


def _read(path, limit=0):
    try:
        text = path.read_text(encoding="utf-8").strip()
    except Exception:
        return ""
    if limit and len(text) > limit:
        text = text[:limit].rstrip() + "\n…（规范较长，已截断）"
    return text


def style_block(limit=4200):
    """写作规范：优先用精炼版 style.md；没有就退回完整 guide.md。"""
    text = _read(STYLE_PATH, limit)
    if not text:
        text = _read(GUIDE_PATH, limit)
    return text


def facts_block(limit=2000):
    return _read(FACTS_PATH, limit)


def bank_block(limit=3200):
    """语言库：怎么说话才不像 AI。缺失时不影响主流程。"""
    return _read(BANK_PATH, limit)


def web_block(limit=2600):
    """网上查到的公开资料：给写手理解「这是什么产品」，数字不许写进文案。"""
    return _read(WEB_PATH, limit)


def load_library():
    out = []
    try:
        for ln in LIB_PATH.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                out.append(json.loads(ln))
            except Exception:
                continue
    except Exception:
        pass
    return out


def remember(caption, **meta):
    """把一条文案沉淀进库。同一句话只留最新一次。"""
    caption = (caption or "").strip()
    if len(caption) < 8:
        return False
    LIB_PATH.parent.mkdir(parents=True, exist_ok=True)
    rows = [r for r in load_library() if (r.get("caption") or "").strip() != caption]
    rec = {"caption": caption, "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    rec.update({k: v for k, v in meta.items() if v not in (None, "")})
    rows.append(rec)
    try:
        LIB_PATH.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows[-300:]) + "\n",
            encoding="utf-8")
        return True
    except Exception:
        return False


def examples(n=6, prefer_edited=True):
    """取最近能用的样例：优先你自己改过/手写的，其次自动生成的。"""
    rows = load_library()
    if prefer_edited:
        edited = [r for r in rows if r.get("edited") or r.get("source") == "manual"]
        rest = [r for r in rows if r not in edited]
        rows = edited + rest
    rows = rows[-max(1, int(n)):]
    return [r["caption"] for r in rows if r.get("caption")]


def build_prompt(scene="", product="", note="", count=3, kind=None):
    style = style_block()
    facts = facts_block()
    bank = bank_block()
    ex = examples()
    kind = kind or clip_kind(scene, product)
    tpl = template_block(kind, limit=10)

    system = [
        "你是英国区 TikTok 的短视频文案写手。账号做机器人 / 数码好物，视频 15 秒、竖屏、UGC 口吻，"
        "画面里常带烧录的英文字幕。",
        "只输出文案本身：一行一条，不要编号、不要引号、不要解释。",
        "长度：默认 130-220 个字符；素材信息多时到 300 也可以。前 100-120 个字符必须自己站得住"
        "（feed 里只显示到这儿，后面的被折叠成 ...more），第 121 个字符之后再补 3-4 行细节："
        "第二个能指着看的细节、一个真实的限制或缺点、系列编号或一个真问题。",
        "结尾带 2-4 个相关 hashtag（小写）。",
        "只用英文和基本 ASCII 符号：不要 emoji、不要 £（写 GBP）、不要中文。",
    ]
    if style:
        system.append("\n【写作规范（必须遵守）】\n" + style)
    if bank:
        system.append("\n【语言库：这样说话才不像 AI 写的（重点看「删掉这些 AI 开头」与「六种句式」）】\n" + bank)
        system.append("\n【硬性要求】短句为主，一条最多一个长句；每句里至少有一个能指着看的实物"
                      "（轮子、肩带、屏幕、地板、后面的人）；不要连用三个形容词；"
                      "不要写「总结了…」式的收尾句。")
    if tpl:
        system.append("\n【这条素材可用的模板（每个标签一个套路）】\n" + tpl
                      + "\n\n模板不是选择题的选项，是硬要求：每条文案必须真正按某一个骨架写，"
                        "并且把标签写在行首。"
                        "骨架里的 { } 是空位，用画面里真实存在的东西填，不要保留花括号。")
        system.append("\n【什么算不合格】只把画面事实平铺出来、没有任何钩子的句子不合格"
                      "（反例：Four legs, four wheels. It stays where it is on the grey floor.）。"
                      "每条至少要有一个让人愿意停下来看的成分：指向某个部件、数字落差、"
                      "反差、留一半不说、一个能回答的问句。"
                      "另外，折叠点之后直接收尾也不算合格：...more 后面必须还有一条新事实，"
                      "不能是同一句的重复或一句总结。")
    if facts:
        system.append("\n【产品事实（只能讲这里的，不要编造参数或承诺）】\n" + facts)
    web = web_block()
    if web:
        system.append("\n【网上查到的公开资料（只用来理解这是什么东西；里面的数字一律不要写进文案）】\n" + web)
    if ex:
        system.append("\n【以前发布过、效果认可的文案（学语气和句长，不要抄内容）】\n"
                      + "\n".join("- " + e for e in ex))
    system_txt = "\n".join(system)

    user = ""
    if (scene or "").strip():
        user += ("这条视频的真实画面（贴着它写，别写成产品说明书）：%s\n" % scene.strip())
        user += ("**主体叫什么以画面描述为准**；产品事实只用来补价格、品类这类信息，"
                 "不要拿它替换画面里看到的东西。\n")
        user += ("可以点出画面里真实出现的东西（动作、场景、对比、细节），"
                 "但画面里没看到的一律不提：看不清的部件、配件、功能都别写"
                 "（例如别写 straps / buttons / wheels 除非画面描述里提到了）。\n")
    if (product or "").strip():
        user += "补充信息：%s\n" % product.strip()
    user += ("额外要求：%s\n" % ((note or "无").strip()))
    n = max(1, min(int(count or 3), 6))
    user += ("写 %d 条，每条换一个模板（别只改几个词）。\n" % n)
    user += ("输出格式固定：每行 `标签 | 文案`，标签必须是上面给出过的标签之一，"
             "同一批里不要重复用同一个标签。"
             "例：T3 | I didn't expect much from a desk robot. Then it blinked. #deskrobot #london #stellarisrobotics")
    return system_txt, user


def _clean_tagged(out, count):
    """解析 `TAG | 文案`；模型没带标签的行也收，标签记 None。同一标签只留第一条。"""
    rows, seen = [], set()
    for ln in (out or "").splitlines():
        s = ln.strip().lstrip("-*•0123456789.、) ").strip().strip('"').strip("“”")
        if not s or len(s) < 10:
            continue
        if s.lower().startswith(("这里", "注意", "说明", "格式")):
            continue
        tag = None
        m = re.match(r"^([TEMS]\d{1,2})\s*[|｜:：]\s*(.+)$", s)
        if m:
            tag, s = m.group(1).upper(), m.group(2).strip()
        if len(s) < 10:
            continue
        key = tag or s[:30]
        if key in seen:
            continue
        seen.add(key)
        rows.append({"tag": tag, "text": s})
        if len(rows) >= max(1, min(int(count or 3), 6)):
            break
    return rows


def _clean(out, count):
    return [r["text"] for r in _clean_tagged(out, count)]


# AI 味探测：命中就重写一轮（这些句式一眼就是模型写的）
SMELL = (
    "meet the", "introducing ", "say hello to", "the future of", "game changer",
    "game-changer", "look no further", "you won't believe", "revolutionary",
    "cutting-edge", "cutting edge", "next-level", "unleash", "in a world where",
    "this is not just", "elevate your", "redefine", "seamless", "state-of-the-art",
)


def smell_rows(lines):
    """返回命中 AI 味的行（小写匹配）。"""
    out = []
    for ln in lines or []:
        low = (ln or "").lower()
        if any(k in low for k in SMELL):
            out.append(ln)
    return out


# ───────────────────────── humanizer：去 AI 味 ─────────────────────────
# 规则来源：本机 humanizer skill（C:\Users\19532\.agents\skills\humanizer\SKILL.md）。
# 这里只做能机械判定的那部分：标点与格式、整行套话、清单里的高频词。
# 三连排比、「先铺垫再给结论」这类要靠提示词和评分，机械改写只会把句子改坏。
#
#   _BOILER_LINE  整行就是套话/聊天残留 → 直接删
#   _AI_FLAG      句中命中 → 交给 generate() 触发重写
_BOILER_LINE = (
    "i hope this helps", "hope this helps", "let me know if", "let me know",
    "great question", "of course!", "certainly!", "sure thing",
    "would you like me to", "want me to", "shall i", "read that again",
    "that's the real win", "that is the real win", "let that sink in",
    "hope that clarifies", "hope it helps", "here's what you need to know",
    "如有任何疑问", "欢迎随时联系", "希望对你有帮助", "希望对你有所帮助",
    "总的来说", "综上所述",
    # 法语套话（星耀库对外主语言之一）
    "je me permets de revenir vers vous", "je vous serais reconnaissant",
    "force est de constater", "n'hésitez pas à", "je reste à votre disposition",
    "nous restons à votre disposition", "bien cordialement", "cordialement",
)

_AI_FLAG = (
    "game changer", "game-changer", "cutting-edge", "cutting edge",
    "state-of-the-art", "revolutionary", "next-level", "unleash",
    "seamless", "redefine", "elevate your", "unlock the",
    "in a world where", "look no further", "you won't believe",
    "at its core", "the real question is", "the heart of the matter",
    "what really matters", "it's not just", "isn't just", "not merely",
    "more than just", "a testament to", "isn't just a", "not just a",
    "值得注意的是", "赋能", "闭环", "抓手", "助力",
    # 法语
    "dans le cadre de", "nous serions ravis de", "à la pointe de la technologie",
    "ce n'est pas", "il est important de noter",
)

_DASH = re.compile(r"\s+[—–]+\s+|[—–]")
_CURLY = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'", "…": "..."})
_MARKUP = re.compile(r"\*\*|__|`|→|^#{1,6}\s*", re.M)


def _boiler(ln):
    low = re.sub(r"[^\\w\u4e00-\u9fff ]", "", (ln or "").lower()).strip()
    return any(low.startswith(b) for b in _BOILER_LINE)


def _strip_boiler_inline(ln, notes):
    """整行开头就是套话就整行删（"I hope this helps…"），否则只摘掉句中那几个词。"""
    low = re.sub(r"[^\\w\u4e00-\u9fff ]", "", ln.lower()).strip()
    if any(low.startswith(b) for b in _BOILER_LINE):
        notes.append("删：%s" % ln[:40])
        return ""
    out = ln
    for b in _BOILER_LINE:
        if b in out.lower():
            out = re.sub(re.escape(b), "", out, flags=re.I).strip(" ,;，、")
            notes.append("删：%s" % b)
    return out


def _drop_fragments(ln):
    """删套话会留下半句（"au sujet de votre commande."），小写开头的残段整段丢掉。"""
    parts = re.split(r"(?<=[.!?。])\s+", ln)
    kept = []
    for p in parts:
        if not p.strip():
            continue
        c = p.lstrip()[0]
        if c.isalpha() and c.isascii() and c.islower():
            continue
        kept.append(p.strip())
    return " ".join(kept)


def _tidy(ln):
    ln = re.sub(r"\.\s*\.", ".", ln)
    ln = re.sub(r"([.!?。])\s*([，,;；])", r"\1", ln)
    # 删套话后残留的孤立冒号（"Merci pour ton retour. : la monture…"）
    ln = re.sub(r"([.!?。])\s*[:：]\s*", r"\1 ", ln)
    ln = re.sub(r"[:：]\s*([.!?。])", r"\1", ln)
    ln = re.sub(r"[ \t]{2,}", " ", ln)
    ln = ln.strip(" ,;，、")
    # 只剩标点的残行（删套话删剩的 "!" "."）直接丢掉
    if ln and not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", ln):
        return ""
    return ln.rstrip(" ,;，、")


def humanize(text):
    """确定性去 AI 味：改标点格式、删整行套话、报告句中残留。

    返回 (文本, notes)。notes 里 "删：…" 是删掉的套话，"残留：…" 是需要在提示词层面
    重写的词。改不动的（三连排比、假对比）不在这里瞎改。
    """
    notes = []
    out = []
    for raw in (text or "").splitlines():
        ln = (raw or "").strip()
        if not ln:
            continue
        ln = ln.translate(_CURLY)
        ln = _MARKUP.sub("", ln)
        # 破折号：两侧带空格的当断句（中文用句号），连在一起的当逗号
        ln = re.sub(r"(?<=[\u4e00-\u9fff])\s+[—–]+\s+", "。", ln)
        ln = re.sub(r"\s+[—–]+\s+", ". ", ln)
        ln = _DASH.sub(", ", ln)
        # 断句后小写首字母抬起来（"… desk. a game changer" → "… desk. A game changer"）
        ln = re.sub(r"(?<=[.!?]\s)([a-z])", lambda m: m.group(1).upper(), ln)
        removed = len(notes)
        ln = _boiler(ln) and "" or _strip_boiler_inline(ln, notes)
        if ln and len(notes) > removed:
            ln = _drop_fragments(ln)
        ln = _tidy(ln or "")
        # 删片段/收冒号后可能又出现小写开头，再抬一次
        ln = re.sub(r"(?<=[.!?]\s)([a-z])", lambda m: m.group(1).upper(), ln)
        ln = re.sub(r"^\s*([a-z])", lambda m: m.group(1).upper(), ln)
        ln = re.sub(r"\.{4,}", "...", ln)
        if not ln:
            continue
        low = ln.lower()
        hit = [w for w in _AI_FLAG if w in low]
        if hit:
            notes.append("残留：%s（%s）" % (", ".join(hit[:3]), ln[:40]))
        out.append(ln)
    return "\n".join(out), notes


def humanize_lines(lines, want=None):
    """逐条过 humanize，返回 (行, notes)。want 给定时截到这么多条。"""
    text, notes = humanize("\n".join(lines or []))
    rows = [ln for ln in text.splitlines() if ln.strip()]
    if want:
        rows = rows[:max(1, int(want))]
    return rows, notes


def generate_rows(chat, scene="", product="", note="", count=3, temperature=0.85, kind=None):
    """写候选，返回 [{"tag","text"}]。tag 是用的模板标签（模型没给就 None）。"""
    system, user = build_prompt(scene, product, note, count, kind=kind)
    out, err = chat(system, user, temperature)
    if err:
        return [], err
    rows = _clean_tagged(out, count)
    if not rows:
        return [], "模型没给出可用文案"

    flat = [r["text"] for r in rows]
    bad = smell_rows(flat)
    if bad:
        fix_user = (user + "\n\n上一版里有这些句子带着 AI 腔，请整条重写（不要只改几个词）：\n"
                    + "\n".join("- " + b for b in bad[:4])
                    + "\n重写要求：先写画面里的实物或动作，不解释卖点，不用大词，短句，仍按模板来。")
        out2, err2 = chat(system, fix_user, temperature)
        if not err2:
            rows2 = _clean_tagged(out2, count)
            if rows2:
                rows = rows2
    for r in rows:
        r["text"] = humanize(r["text"])[0]
    return rows, ""


def generate(chat, scene="", product="", note="", count=3, temperature=0.85, kind=None):
    """写候选，只要文案。chat(system, user, temperature) -> (text, err)。"""
    rows, err = generate_rows(chat, scene=scene, product=product, note=note,
                              count=count, temperature=temperature, kind=kind)
    return [r["text"] for r in rows if r["text"]], err


def score(chat, captions, scene=""):
    """按评分表自评，返回 [{"text","score","why"}]（保留原顺序，score 可能为空）。"""
    rows = [(c or "").strip() for c in (captions or []) if (c or "").strip()]
    if not rows:
        return []
    listing = "\n".join("%d. %s" % (i + 1, c) for i, c in enumerate(rows))
    system = ("你是严格的 TikTok 文案审稿人，只做评分，不改写。"
              "输出格式固定，每条一行：序号|平均分(一位小数)|一句话理由（中文，20 字内）。")
    user = ("视频画面：%s\n\n候选文案：\n%s\n\n%s\n"
            "给每条打分并输出，不要有别的文字。"
            % ((scene or "（未提供）").strip(), listing, RUBRIC))
    out, err = chat(system, user, 0.1)
    if err or not out:
        return [{"text": c, "score": None, "why": ""} for c in rows]
    got = {}
    for ln in out.splitlines():
        parts = [p.strip() for p in ln.replace("｜", "|").split("|")]
        if len(parts) < 2:
            continue
        try:
            idx = int(re.sub(r"[^0-9]", "", parts[0]) or 0)
        except Exception:
            continue
        try:
            val = float(re.sub(r"[^0-9.]", "", parts[1]) or 0)
        except Exception:
            continue
        if 1 <= idx <= len(rows) and 0 < val <= 5:
            got[idx - 1] = (round(val, 1), parts[2] if len(parts) > 2 else "")
    out_rows = []
    for i, c in enumerate(rows):
        sc, why = got.get(i, (None, ""))
        out_rows.append({"text": c, "score": sc, "why": why})
    return out_rows
