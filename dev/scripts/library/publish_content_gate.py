# -*- coding: utf-8 -*-
"""publish_content_gate.py — blog 发布内容门禁（2026-12-09）。

检查（任一命中即 BLOCK）：
  1. 字数当量低于语言阈值（thin）
  2. 骨架形状：H2 ≥ 12 且词当量 < 2000（skeleton-template）
  3. TDK：title 缺失/>60、seo.title 缺失/>60、seo.description 缺失/<70/>160
  4. 占位/泄漏：[待…]/TODO/{{/lorem/📋、EN 版本行出现在非 EN、中文版本行出现在非 zh
  5. anti-slop 禁用词
  6. 语言对齐：zh/zh-TW/ja/ko 的 title 需含 CJK/Hangul，ru 需含西里尔

紧急逃生口：环境变量 MFLOW_SKIP_PUBLISH_GATE=1 跳过（会打印警告）。
CLI：python3 publish_content_gate.py <doc_id>  —— 对线上文档做发布前体检。
"""
import json
import os
import re
import sys
from pathlib import Path

THIN = {"en": 950, "es": 950, "fr": 950, "de": 950, "pt": 950, "it": 950,
        "ru": 900, "ja": 950, "ko": 900, "zh": 700, "zh-TW": 700}

BANNED = re.compile(r"\b(unlock(?:ing|ed)?|revolutioniz\w*|game[- ]changer|seamless(?:ly)?|delve[ds]?|"
                    r"unprecedented|cutting[- ]edge|leverage[ds]?|empower\w*|tapestry|beacon|"
                    r"in today'?s fast[- ]paced|the future of)\b", re.I)
PLACEHOLDER = re.compile(r"\[待[^\]]*\]|\bTODO\b|\bTBD\b|lorem ipsum|\{\{|IMAGE PLACEHOLDER")
HAN = re.compile(r"[\u4e00-\u9fff]")
KANA = re.compile(r"[\u3040-\u30ff]")
HANGUL = re.compile(r"[\uac00-\ud7af]")
CYR = re.compile(r"[А-Яа-яЁё]")


def _weq(text):
    latin = len(re.findall(r"[A-Za-z0-9']+", text))
    cyr = len(re.findall(r"[А-Яа-яЁё]+", text))
    cjk = len(re.findall(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", text))
    return latin + cyr + int(cjk / 1.7)


def _blocks_text(doc):
    out = []
    for b in doc.get("body") or []:
        if not isinstance(b, dict):
            continue
        out.append("".join(str(c.get("text", "")) for c in (b.get("children") or []) if isinstance(c, dict)))
    return "\n".join(out)


def gate_blog_doc(doc):
    """返回 BLOCK 原因列表（空=放行）。doc 为待发布的 blog 文档（含 body/title/seo）。"""
    if os.environ.get("MFLOW_SKIP_PUBLISH_GATE") == "1":
        print("[publish-gate] ⚠ MFLOW_SKIP_PUBLISH_GATE=1 —— 门禁已跳过（紧急逃生口）")
        return []
    lang = (doc.get("language") or "en").strip()
    reasons = []
    title = (doc.get("title") or "").strip()
    seo = doc.get("seo") or {}
    seo_title = (seo.get("title") or "").strip() if isinstance(seo, dict) else ""
    seo_desc = (seo.get("description") or "").strip() if isinstance(seo, dict) else ""
    text = _blocks_text(doc)
    weq = _weq(text)
    h2 = sum(1 for b in (doc.get("body") or []) if isinstance(b, dict) and b.get("style") == "h2")
    # 1 thin
    thr = THIN.get(lang, 950)
    if weq < thr:
        reasons.append(f"thin(weq={weq}<{thr})")
    # 2 skeleton
    if h2 >= 12 and weq < 2000:
        reasons.append(f"skeleton(h2={h2},weq={weq})")
    # 3 TDK
    if not title:
        reasons.append("title-missing")
    elif len(title) > 60:
        reasons.append(f"title>60({len(title)})")
    if not seo_title:
        reasons.append("seo.title-missing")
    elif len(seo_title) > 60:
        reasons.append(f"seo.title>60({len(seo_title)})")
    if not seo_desc:
        reasons.append("seo.description-missing")
    elif len(seo_desc) < 70:
        reasons.append(f"seo.description<70({len(seo_desc)})")
    elif len(seo_desc) > 160:
        reasons.append(f"seo.description>160({len(seo_desc)})")
    # 4 占位/泄漏
    if PLACEHOLDER.search(text):
        reasons.append("placeholder")
    if "📋" in text:
        reasons.append("marker-📋")
    if lang != "en" and "Originally published in 2025. Updated" in text:
        reasons.append("en-version-line")
    if lang != "zh" and "本文最初发布于" in text:
        reasons.append("zh-version-line")
    # 5 anti-slop
    if BANNED.search(text):
        reasons.append("banned-words")
    # 6 语言对齐
    if lang in ("zh", "zh-TW") and title and not HAN.search(title):
        reasons.append("title-not-localized")
    if lang == "ja" and title and not (KANA.search(title) or HAN.search(title)):
        reasons.append("title-not-localized")
    if lang == "ko" and title and not HANGUL.search(title):
        reasons.append("title-not-localized")
    if lang == "ru" and title and not CYR.search(title):
        reasons.append("title-not-localized")
    return reasons


def gate_live_doc(doc_id, tok_getter):
    """对线上已存在文档做发布前体检（供 CLI/工作台调用）。"""
    d = tok_getter(doc_id)
    if not d:
        return ["doc-not-found"]
    return gate_blog_doc(d)


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    doc_id = argv[1]
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "publish_adapters"))
    try:
        import sanity_publisher as sp
        cfg = sp.sanity_cfg()
        # mflow 专用工具：env 未显式给出项目时兜底到已知生产数据集（sanity_publisher 的占位默认仅用于可移植性）
        cfg["project"] = os.environ.get("SANITY_PROJECT", "") or (cfg["project"] if cfg["project"] != "your-project-id" else "o11tm2qe")
        cfg["dataset"] = os.environ.get("SANITY_DATASET", "") or cfg["dataset"] or "production"
        import urllib.parse
        import urllib.request
        q = urllib.parse.quote('*[_id=="%s" || _id=="drafts.%s"]{_id,language,title,seo,body}[0]' % (doc_id, doc_id))
        url = "https://%s.api.sanity.io/v2024-01-01/data/query/%s?query=%s" % (cfg["project"], cfg["dataset"], q)
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + cfg["token"]})
        with urllib.request.urlopen(req, timeout=60) as r:
            doc = json.loads(r.read())["result"]
        if not doc:
            print("BLOCK: doc-not-found")
            return 1
        reasons = gate_blog_doc(doc)
        if reasons:
            print("BLOCK:", "; ".join(reasons))
            return 1
        print("PASS (lang=%s)" % doc.get("language"))
        return 0
    except Exception as e:
        print("ERROR:", e)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
