# -*- coding: utf-8 -*-
"""把 My_shared_link 里的 Rokid 原始资料批量解析成结构化 md，喂给现有检索（kb/*.md）。
文本类(pdf/docx/pptx/xlsx/html)解析，视频(mp4)/图片(jpg/png)跳过。
"""
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
SRC = BASE / "kb" / "My_shared_link"
OUT = BASE / "kb"

SKIP_EXT = {".mp4", ".jpg", ".png", ".jpeg", ".gif", ".webp"}


def safe_name(p: Path) -> str:
    # 保留扩展名，避免同名 pdf/pptx/html 互相覆盖
    rel = str(p.relative_to(SRC)).replace("/", "_").replace("\\", "_")
    return f"资料_{rel}.md"


def parse_pdf(p: Path) -> str:
    import pdfplumber
    parts = []
    with pdfplumber.open(p) as pdf:
        for i, page in enumerate(pdf.pages, 1):
            txt = page.extract_text() or ""
            if txt.strip():
                parts.append(f"## 第{i}页\n{txt.strip()}")
    return "\n\n".join(parts)


def parse_docx(p: Path) -> str:
    # docx 本质是 zip + xml，用纯标准库解析，避开 python-docx 在 py3.14 下的兼容问题
    import zipfile
    from xml.etree import ElementTree as ET
    W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(p) as z:
        xml = z.read("word/document.xml")
    root = ET.fromstring(xml)
    parts = []
    for para in root.iter(W + "p"):
        texts = [t.text or "" for t in para.iter(W + "t")]
        line = "".join(texts).strip()
        if line:
            parts.append(line)
    # 表格：遍历 w:tbl
    for tbl in root.iter(W + "tbl"):
        rows = []
        for tr in tbl.iter(W + "tr"):
            cells = []
            for tc in tr.iter(W + "tc"):
                cell_text = "".join((t.text or "") for t in tc.iter(W + "t")).strip()
                cells.append(cell_text)
            if cells:
                rows.append(" | ".join(cells))
        if rows:
            parts.append("\n".join(rows))
    return "\n\n".join(parts)


def parse_pptx(p: Path) -> str:
    from pptx import Presentation
    prs = Presentation(p)
    parts = []
    for i, slide in enumerate(prs.slides, 1):
        texts = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    t = "".join(run.text for run in para.runs).strip()
                    if t:
                        texts.append(t)
        if texts:
            parts.append(f"## 第{i}页\n" + "\n".join(texts))
    return "\n\n".join(parts)


def parse_xlsx(p: Path) -> str:
    # 用 openpyxl 直接读，避开 pandas 在 py3.14 下的循环导入 bug
    import openpyxl
    wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
    parts = []
    for ws in wb.worksheets:
        rows = [r for r in ws.iter_rows(values_only=True)
                if any(c is not None and str(c).strip() for c in r)]
        if not rows:
            continue
        header = [str(c) if c is not None else "" for c in rows[0]]
        lines = [f"## Sheet: {ws.title}", " | ".join(header), " | ".join("---" for _ in header)]
        for row in rows[1:]:
            cells = [str(c) if c is not None else "" for c in row]
            lines.append(" | ".join(cells))
        parts.append("\n".join(lines))
    wb.close()
    return "\n\n".join(parts)


def parse_html(p: Path) -> str:
    from bs4 import BeautifulSoup
    html = p.read_text(encoding="utf-8", errors="ignore")
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    return soup.get_text("\n", strip=True)


def main():
    stats = {"ok": [], "empty": [], "fail": [], "skip": []}
    for p in sorted(SRC.rglob("*")):
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        rel = str(p.relative_to(SRC))
        if ext in SKIP_EXT:
            stats["skip"].append(rel)
            continue
        try:
            if ext == ".pdf":
                txt = parse_pdf(p)
            elif ext == ".docx":
                txt = parse_docx(p)
            elif ext == ".pptx":
                txt = parse_pptx(p)
            elif ext == ".xlsx":
                txt = parse_xlsx(p)
            elif ext == ".html":
                txt = parse_html(p)
            else:
                stats["skip"].append(rel)
                continue
            if txt and txt.strip():
                out_file = OUT / safe_name(p)
                header = f"# 资料：{p.stem}\n（来源：{rel}）\n\n"
                out_file.write_text(header + txt.strip(), encoding="utf-8")
                stats["ok"].append(f"{rel} -> {out_file.name} ({len(txt)} 字符)")
            else:
                stats["empty"].append(rel)
        except Exception as e:  # noqa: BLE001
            stats["fail"].append(f"{rel}: {e}")

    print("=== 解析结果 ===")
    print(f"✅ 成功: {len(stats['ok'])}")
    for s in stats["ok"]:
        print("   ", s)
    print(f"⚠️  空内容(可能是扫描版PDF): {len(stats['empty'])}")
    for s in stats["empty"]:
        print("   ", s)
    print(f"❌ 失败: {len(stats['fail'])}")
    for s in stats["fail"]:
        print("   ", s)
    print(f"⏭️  跳过(视频/图片): {len(stats['skip'])}")
    for s in stats["skip"]:
        print("   ", s)


if __name__ == "__main__":
    main()
