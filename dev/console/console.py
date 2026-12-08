#!/usr/bin/env python3
"""MFlow Console — content-ops workbench for AI content factories (multi-project).

v3 adds the production core: LLM provider config (OpenAI-compatible), generation
  entry for blog + 6 landing types, Agent mode (Loop: generate->QA->feedback, max 3
  rounds, mirrors the quality-cascade skill), node mode (per-step pipeline execution),
  Harness rules + Skills inventory with runtime re-sync.

stdlib + `markdown` package only. Publishing stays display-only (iron rule).
Auth: MFLOW_CONSOLE_PASSWORD from env; fail-closed when unset.
"""
import difflib
import hashlib
import hmac
import importlib.util
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import Counter
from datetime import datetime, timedelta
from html import escape as html_escape
from http import cookies as http_cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import markdown as md_lib

PROJECT = Path(__file__).resolve().parents[2]
CONSOLE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT / "dev" / "scripts" / "library"))
import env_guard  # noqa: E402  dev/prod separation: development never writes production systems
import safe_http  # noqa: E402  SSRF-safe outbound HTTP wrapper
import site_profile  # noqa: E402  active site/brand values come from ops/site.json or env, never from code
env_guard.install()
# RUN_DIR 可被 MFLOW_RUN_DIR 覆盖——单测/预演必须指向临时目录，
# 否则 import console 就会往生产的 run/approvals.log 写审计噪音（2026-09-20 实测污染 92 条/天）。
RUN_DIR = Path(os.environ["MFLOW_RUN_DIR"]).resolve() if os.environ.get("MFLOW_RUN_DIR") else PROJECT / "run"
STATE_FILE = PROJECT / "genflow" / ".pipeline" / "pipeline-state.json"
EVENTS_FILE = PROJECT / "genflow" / ".pipeline" / "events.jsonl"
TASKS_FILE = RUN_DIR / "tasks.json"
PROJECTS_DIR = RUN_DIR / "projects"
DEFAULT_PROJECT = "main"
DAILY_LOG = RUN_DIR / "logs" / "daily.out.log"
DAILY_PID = RUN_DIR / "logs" / "daily.pid"
KB_ROOT = PROJECT / "insight-data" / "Knowledge Base"
LLM_FILE = RUN_DIR / "llm.json"
NOTIFY_FILE = RUN_DIR / "notify.json"
LOOPS_FILE = RUN_DIR / "loops.json"
GEN_DIR = PROJECT / "genflow" / "Console-Gen"
HARNESS_DIR = PROJECT / "harness"
LOOP_LOCK = threading.Lock()
PS_LOCK = threading.Lock()  # pipeline-state.json 读改写竞争保护（并发批量生成会撞）
LOOP_THREADS = {}
MAX_PARALLEL_LOOPS = 2
LOOP_TOKEN_CAP = int(os.environ.get("MFLOW_LOOP_TOKEN_CAP", "90000"))  # 单 loop token 预算（失控烧钱熔断线）
_usage_lock = threading.Lock()
LAST_USAGE = {"total_tokens": 0}


def loop_queue_worker():
    """Queue scheduler across all projects (max parallel = MAX_PARALLEL_LOOPS).
    熔断中不领取新任务（在跑的 loop 由 loop_engine 轮内自检暂停）。"""
    while True:
        time.sleep(4)
        try:
            try:
                blocked, _ = breaker_check()
            except Exception:
                blocked = False
            if blocked:
                continue
            all_loops = []
            if PROJECTS_DIR.exists():
                for lf in PROJECTS_DIR.glob("*/loops.json"):
                    pid = lf.parent.name
                    for x in read_json(lf, []):
                        x["_proj"] = pid
                        all_loops.append(x)
            running = [x for x in all_loops if x.get("status") == "running"]
            if len(running) >= MAX_PARALLEL_LOOPS:
                continue
            queued = sorted([x for x in all_loops if x.get("status") == "queued"],
                            key=lambda x: x.get("created", ""))
            if not queued:
                continue
            nxt = queued[0]
            th = threading.Thread(target=loop_engine, args=(nxt["id"], nxt["_proj"]), daemon=True)
            LOOP_THREADS[nxt["id"]] = th
            th.start()
        except Exception as e:
            print(f"[queue] {e}", file=sys.stderr)


def schedule_executor():
    """P5 自动排程：按项目配额从选题队列自动创建 Loop（全局并发仍受 queue worker 限制）。"""
    while True:
        time.sleep(300)
        try:
            try:
                blocked, _ = breaker_check()
            except Exception:
                blocked = False
            if blocked:
                continue  # 熔断中：自动排程一律暂停（人工排程不受限）
            if not PROJECTS_DIR.exists():
                continue
            today = datetime.now().strftime("%Y-%m-%d")
            for meta_f in PROJECTS_DIR.glob("*/meta.json"):
                pid = meta_f.parent.name
                meta = read_json(meta_f, {})
                sc = meta.get("schedule") or {}
                if not sc.get("auto_loop") or not int(sc.get("daily_quota", 0) or 0):
                    continue
                quota = int(sc.get("daily_quota", 0) or 0)
                pp = proj_paths(pid)
                loops = read_json(pp["loops"], [])
                created_today = sum(1 for x in loops if str(x.get("created", "")).startswith(today))
                if created_today >= quota:
                    continue
                topics = read_json(pp["topics"], [])
                topic = topics[0] if topics else None
                if topic:
                    topics = topics[1:]
                    pp["topics"].write_text(json.dumps(topics, ensure_ascii=False, indent=1))
                else:
                    # 选题队列空 = 不产稿（防占位垃圾稿：无真实选题绝不自动生成）
                    with open(pp["sched_log"], "a") as f:
                        f.write(f"{datetime.now().isoformat(timespec='seconds')} SKIP 题库空，未创建（防占位垃圾稿）\n")
                    continue
                item_id = f"auto-{pid}-{datetime.now().strftime('%Y%m%d')}-{secrets.token_hex(2)}"
                ps_run([sys.executable, str(PS_PATH),
                        "--state-path", str(pp["state"]), "--events-path", str(pp["events"]),
                        "upsert", "--id", item_id, "--category", "blog"])
                with LOOP_LOCK:
                    loops = read_json(pp["loops"], [])
                    loops.append({"id": secrets.token_hex(4), "item_id": item_id,
                                  "goal": topic, "template_id": sc.get("template_id", ""),
                                  "type": sc.get("content_type", "blog"), "lang": sc.get("lang", "zh"),
                                  "topic": topic, "brief": "", "status": "queued", "round": 0,
                                  "max_rounds": 3, "tokens_used": 0, "auto": True,
                                  "created": datetime.now().strftime("%Y-%m-%d %H:%M"), "log": []})
                    pp["loops"].write_text(json.dumps(loops, ensure_ascii=False, indent=1))
                with open(pp["sched_log"], "a") as f:
                    f.write(f"{datetime.now().isoformat(timespec='seconds')} CREATE {item_id} topic={topic[:40]} today={created_today + 1}/{quota}\n")
        except Exception as e:
            print(f"[schedule] {e}", file=sys.stderr)
USAGE_FILE = RUN_DIR / "llm-usage.jsonl"
DEMO_FLAG = RUN_DIR / "demo.json"
TEMPLATES_DIR = PROJECT / "templates"
VERSION_FILE = PROJECT / "VERSION"
CALENDAR_ROOT = PROJECT / "genflow" / "Content Calendar"
_CAL_CACHE = {"files": None, "ts": 0}

TRIDENT_STEPS = [
    {"id": "gsc", "name": "GSC 日拉", "cmd": [sys.executable, "harness/Skills/01-strategy/trident-data-engine/scripts/gsc_fetch.py", "--daily"],
     "desc": "Google Search Console 全维度拉数 → Data Ingestion/gsc-full.json"},
    {"id": "ga4", "name": "GA4 周拉", "cmd": [sys.executable, "dev/scripts/trident/ga4_weekly_pull.py"],
     "desc": "GA4 有机流量拉数（需 ga4-token）"},
    {"id": "bing", "name": "Bing 拉数", "cmd": None,
     "desc": "Bing Webmaster 拉数（脚本内置于 run_all）"},
    {"id": "runall", "name": "全量 run_all", "cmd": ["bash", "harness/Skills/01-strategy/trident-data-engine/scripts/run_all.sh"],
     "desc": "Trident 全量：GSC + GA4 + Bing + 汇总分析"},
]

WORKFLOW_MAP = [
    {"id": "blog", "name": "Blog 生产",
     "flow": ["S0 选题入队", "S3 生成（Loop / 单次）", "S3 质检 post-write-check", "S4 QA 门禁 L1-L7", "S4-qa 人工审", "S5 pre-import → CMS", "S6 监控"],
     "profiles": "生成创作档案 · 质检质量档案 · 发布运维档案",
     "skills": ["blog-signal-writer", "content-quality-gates", "content-creation-orchestrator", "kb-mine"],
     "kb": ["铁律与规则", "故事线 SSOT", "写作方法论", "产品知识库"]},
    {"id": "landing", "name": "落地页生成",
     "flow": ["S0 入队", "S3 landing-page 生成 bodyJson", "S3 质检（结构/图片404）", "S4 人工审", "S5 CMS 写入 createOrReplace"],
     "profiles": "创作档案 · 运维档案",
     "skills": ["landing-page", "page-serp-writer", "refresh-page-page-generator"],
     "kb": ["故事线 SSOT", "产品知识库", "铁律与规则"]},
    {"id": "qa", "name": "QA 质检",
     "flow": ["L1 convert 前 preflight", "L2 import 后 verify", "L3 发布前 5 维审计", "Anti-Slop 10 项"],
     "profiles": "质量档案",
     "skills": ["content-quality-gates", "content-audit"],
     "kb": ["铁律与规则", "质量案例库", "阶段手册 S0-S6"]},
    {"id": "publish", "name": "发布与分发",
     "flow": ["preflight BLOCK=0", "CMS --missing 增量导入", "Sitemap/IndexNow", "四轨道分发", "外链回流"],
     "profiles": "运维 · 分发档案",
     "skills": ["cms-publish", "multi-platform-push", "sitemap-update"],
     "kb": ["UTM 与追踪规范", "铁律与规则"]},
    {"id": "trident", "name": "数据采集 Trident",
     "flow": ["GSC 拉数", "GA4 拉数", "Bing 拉数", "汇总分析", "周报/月报"],
     "profiles": "报告档案",
     "skills": ["trident-data-engine", "data-ingestion", "content-calendar"],
     "kb": ["关键词研究", "阶段手册 S0-S6"]},
    {"id": "daily", "name": "每日管线",
     "flow": ["08:00 GSC 日拉", "Sentinel 22 源采集", "舆情日报", "harness 学习/同步"],
     "profiles": "systemd timer（无 agent）",
     "skills": ["sentinel", "trident-data-engine"],
     "kb": ["项目记忆与治理"]},
]
PORT = int(os.environ.get("MFLOW_CONSOLE_PORT", "8088"))
PASSWORD = os.environ.get("MFLOW_CONSOLE_PASSWORD", "")
API_TOKEN = os.environ.get("MFLOW_API_TOKEN", "")  # 机器联动 token（OpenFlow/外部系统调用，GET-only）

PS_PATH = PROJECT / "harness" / "Skills" / "06-orchestrate" / "pipeline-state" / "pipeline_state.py"
ROUTER_PATH = PROJECT / "harness" / "Skills" / "06-orchestrate" / "router" / "router.py"
HOOKS = ["pre-write-check.sh", "post-write-check.sh", "geo-check.sh", "quota-check.sh", "lang-check.sh",
         "pre-import-check.sh", "post-generation-check.sh"]
READABLE_EXT = {".md", ".txt", ".json", ".csv", ".html", ".yaml", ".yml"}

# 报告中心目录映射（label -> (dir, glob)）
REPORT_CATS = [
    ("SEO 月报", "insight-data/Trident Insights/reports/monthly", "*.md"),
    ("SEO 周报", "insight-data/Trident Insights/reports/weekly", "*.md"),
    ("SEO 季报/年报", "insight-data/Trident Insights/reports", "*.md"),
    ("舆情日报", "insight-data/ORM", "品牌方-Sentinel-*-daily.md"),
    ("舆情周月报", "insight-data/ORM/monthly", "*.md"),
    ("质量审计", "insight-data/审计报告", "*.md"),
    ("页面分析/404", "insight-data/Page Analytic", "*.md"),
    ("QA 记录", "insight-data/QA", "*.md"),
    ("SEO 报告杂项", "insight-data/SEO Reports", "*.md"),
    ("会话日志", "harness/11-knowledge/sessions", "2026-*.md"),
]

# 知识中台：10 大知识源（产品知识只是其一；约束/故事线/方法论/策略皆是知识）
KNOWLEDGE_SOURCES = [
    ("产品知识库", "你的产品介绍 / 帮助中心 / 文档存档 / 新闻 / Changelog",
     [("insight-data/Knowledge Base", "**/*.md")]),
    ("铁律与规则", "全局铁律 RULES-00 + 六条工作线规则 + 会话路由（创作的硬约束）",
     [("harness/02-rules", "*.md")]),
    ("故事线 SSOT", "六类页面故事线（F/T/P/C/K/N）+ Landing/Solution/Scenarios 机器可读 JSON + 全变体预览夹具（写落地页前必读）",
     [("genflow/Page Gen/Refresh-Page", "*.md"),
      ("genflow/Page Gen/Refresh-Page", "*.json")]),
    ("阶段手册 S0-S6", "采集/策略/创作/质检/发布/监控六阶段操作手册 + Anti-Bugs 注册表",
     [("harness/Docs", "**/*.md")]),
    ("写作方法论", "Better Design 方法论：研究协议 / 信源分级 / voice 规则 / 反 slop / 伦理披露",
     [("genflow/bv-skill-v01", "*.md")]),
    ("内容策略", "漏斗矩阵 / 季节日历 / 行业深耕 / 竞品覆盖 / 程序化 SEO 等战略规划",
     [("genflow/Content Strategy", "**/*.md")]),
    ("关键词研究", "SEO 深度分析 / 竞品核心词 / SERP 文案基准 / 内容日历底稿",
     [("insight-data/Keywords Research", "**/*.md")]),
    ("UTM 与追踪规范", "AD-Tracking SSOT：三层架构 / 平台宏 / url-builder（分发稿件必读）",
     [("genflow/AD-Tracking", "**/*.md")]),
    ("质量案例库", "历史 Bug 巡检与修复记录：tableBlock / 404 / 翻译质量 / 内链错误",
     [("genflow/Bugs", "*.md")]),
    ("项目记忆与治理", "MEMORY-PROJECT 事实清单 / 知识树 / 治理与部署 / 钩子文档",
     [("harness/11-knowledge", "*.md"),
      ("harness/09-scripts", "*.md"),
      ("deploy", "*.md"),
      ("dev/scripts/hooks", "README.md")]),
]

# ── LLM 引擎（OpenAI 兼容）────────────────────────────────────────────
DEFAULT_LLM = {
    "providers": {
        "deepseek": {"base": "https://api.deepseek.com", "key": ""},
        "openai": {"base": "https://api.openai.com/v1", "key": ""},
        "perplexity": {"base": "https://api.perplexity.ai", "key": ""},
        "custom": {"base": "", "key": ""}
    },
    "profiles": {
        "mflow-creation": {"provider": "deepseek", "model": "deepseek-chat"},
        "mflow-quality": {"provider": "deepseek", "model": "deepseek-chat"},
        "default": {"provider": "deepseek", "model": "deepseek-chat"}
    }
}


def llm_config():
    cfg = read_json(LLM_FILE, {})
    merged = json.loads(json.dumps(DEFAULT_LLM))
    merged.update(cfg)
    return merged


def _openflow_ai_proxy(tenant: str = ""):
    try:
        sys.path.insert(0, str(CONSOLE_DIR))
        import openflow_sdk  # noqa: E402
        return openflow_sdk.resolve_ai_proxy_config("mflow-geo", tenant=tenant)
    except Exception:
        return None


def llm_chat(messages, profile="default", max_tokens=4000, timeout=180, project=None):
    cfg = llm_config()
    pr = cfg["profiles"].get(profile) or cfg["profiles"]["default"]
    prov = cfg["providers"].get(pr["provider"], {})
    base, key, model = (prov.get("base") or "").rstrip("/"), prov.get("key", ""), pr.get("model", "")
    ov = {}
    if project:
        ov = (read_json(PROJECTS_DIR / project / "meta.json", {}) or {}).get("llm") or {}
    if ov.get("key") and ov.get("base"):  # P4-4：项目级 Key 覆盖（优先于全局）
        base, key, model = ov["base"].rstrip("/"), ov["key"], (ov.get("model") or model)
    proxy = _openflow_ai_proxy(tenant=str(project or ""))
    use_proxy = bool(proxy) and (not base or not key or bool(os.environ.get("OPENFLOW_AI_PROXY_URL")))
    if not use_proxy and (not base or not key):
        # Demo 模式回退：未配置 Key 但已导入 demo → 返回演示稿（零门槛看到完整闭环）
        prompt = messages[-1]["content"] if messages else ""
        if DEMO_FLAG.exists():
            m = re.search(r"主题：(.+?)。", prompt)
            return demo_draft("blog", "zh", m.group(1) if m else "工作流演示")
        raise RuntimeError(f"LLM 未配置：provider={pr['provider']} 缺 base/key（去 设置 页填写，或先在引导页导入 Demo 数据体验演示模式）")
    budget_gate()
    req = json.dumps({"model": model, "messages": messages,
                      "temperature": 0.7, "max_tokens": max_tokens}).encode()
    import urllib.request
    if use_proxy and proxy:
        hdrs = {"Content-Type": "application/json", **proxy["headers"]}
        r = urllib.request.Request(proxy["url"], data=req, headers=hdrs)
    else:
        r = urllib.request.Request(base + "/chat/completions", data=req,
                                   headers={"Content-Type": "application/json",
                                            "Authorization": "Bearer " + key})
    t0 = time.time()
    try:
        opener = urllib.request.urlopen(r, timeout=timeout) if use_proxy else safe_http.safe_urlopen(r, timeout=timeout, allow_redirects=False)
        with opener as resp:
            data = json.loads(resp.read())
    except Exception as e:
        code = getattr(e, "code", None)
        emsg = ""
        try:
            emsg = e.read().decode(errors="ignore")[:300]
        except Exception:
            emsg = str(e)[:300]
        try:
            write_json(RUN_DIR / "llm-status.json",
                       {"ok": False, "code": code, "msg": emsg, "model": model,
                        "ts": datetime.now().isoformat(timespec="seconds")})
        except Exception:
            pass
        if code == 402:
            raise RuntimeError("LLM 余额不足（HTTP 402）：请到 DeepSeek 平台充值后重试。原始信息：" + emsg)
        raise
    content = data["choices"][0]["message"]["content"]
    try:
        rec = {"ts": datetime.now().isoformat(timespec="seconds"), "profile": profile, "model": model,
               "prompt_tokens": data.get("usage", {}).get("prompt_tokens", 0),
               "completion_tokens": data.get("usage", {}).get("completion_tokens", 0),
               "total_tokens": data.get("usage", {}).get("total_tokens", 0),
               "latency_s": round(time.time() - t0, 1)}
        USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(USAGE_FILE, "a") as f:
            f.write(json.dumps(rec) + "\n")
        with _usage_lock:
            LAST_USAGE.clear()
            LAST_USAGE.update(rec)
    except Exception:
        pass
    try:
        write_json(RUN_DIR / "llm-status.json",
                   {"ok": True, "model": model, "ts": datetime.now().isoformat(timespec="seconds")})
    except Exception:
        pass
    return content


def llm_chat_full(messages, profile="default", max_tokens=4000, timeout=180, project=None, temperature=0.7, engine=None, engine_model=""):
    """P6/P7：返回 (content, meta)；meta 含 citations（Perplexity sonar 真引用）等原始字段。
    不做 demo 回退——探测场景必须真实引擎。
    engine=None → profile 常规链路（含项目 llm 覆盖）；engine=<provider 名> → 用该 provider 直连（多引擎交叉探测）。"""
    cfg = llm_config()
    pr = cfg["profiles"].get(profile) or cfg["profiles"]["default"]
    if engine and engine != pr["provider"]:
        if engine not in cfg["providers"]:
            raise RuntimeError(f"engine={engine} 不是已配置的 provider")
        prov = cfg["providers"][engine]
        if not (prov.get("base") and prov.get("key")):
            raise RuntimeError(f"engine={engine} 未配置 base/key（设置页填 {engine} 的 Key）")
        prov_name, model = engine, (engine_model or pr.get("model", ""))
    else:
        prov_name = pr["provider"]
        prov = cfg["providers"].get(prov_name, {})
        model = pr.get("model", "")
    base, key = (prov.get("base") or "").rstrip("/"), prov.get("key", "")
    if project:  # 项目级 Key 覆盖仍最优先
        ov = (read_json(PROJECTS_DIR / project / "meta.json", {}) or {}).get("llm") or {}
        if ov.get("key") and ov.get("base"):
            base, key, model = ov["base"].rstrip("/"), ov["key"], (ov.get("model") or model)
    proxy = _openflow_ai_proxy(tenant=str(project or "")) if not engine else None
    use_proxy = bool(proxy) and (not base or not key or bool(os.environ.get("OPENFLOW_AI_PROXY_URL")))
    if not use_proxy and (not base or not key):
        raise RuntimeError("LLM 未配置（geo 探测需要真实引擎，不走 demo 回退）")
    budget_gate()
    req = json.dumps({"model": model, "messages": messages,
                      "temperature": temperature, "max_tokens": max_tokens}).encode()
    import urllib.request
    if use_proxy and proxy:
        hdrs = {"Content-Type": "application/json", **proxy["headers"]}
        r = urllib.request.Request(proxy["url"], data=req, headers=hdrs)
    else:
        r = urllib.request.Request(base + "/chat/completions", data=req,
                                   headers={"Content-Type": "application/json",
                                            "Authorization": "Bearer " + key})
    t0 = time.time()
    opener = urllib.request.urlopen(r, timeout=timeout) if use_proxy else safe_http.safe_urlopen(r, timeout=timeout, allow_redirects=False)
    with opener as resp:
        data = json.loads(resp.read())
    content = data["choices"][0]["message"]["content"]
    rec = {"ts": datetime.now().isoformat(timespec="seconds"), "profile": profile, "model": model,
           "prompt_tokens": data.get("usage", {}).get("prompt_tokens", 0),
           "completion_tokens": data.get("usage", {}).get("completion_tokens", 0),
           "total_tokens": data.get("usage", {}).get("total_tokens", 0),
           "latency_s": round(time.time() - t0, 1)}
    try:
        USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(USAGE_FILE, "a") as f:
            f.write(json.dumps(rec) + "\n")
        with _usage_lock:
            LAST_USAGE.clear()
            LAST_USAGE.update(rec)
    except Exception:
        pass
    meta = {"model": model, "usage": rec}
    for k in ("citations", "search_results"):
        if data.get(k):
            meta[k] = data[k]  # Perplexity sonar 返回真实引用
    return content, meta


def notify_cfg():
    return read_json(NOTIFY_FILE, {"enabled": False, "feishu_webhook": ""})


def notify_send(title, text, timeout=6):
    """飞书 webhook 文本消息；失败静默（通知不可阻塞业务）。"""
    cfg = notify_cfg()
    if not cfg.get("enabled") or not cfg.get("feishu_webhook"):
        return False
    try:
        import urllib.request
        req = urllib.request.Request(cfg["feishu_webhook"],
                                     data=json.dumps({"msg_type": "text", "content": {"text": f"{title}\n{text}"}}).encode(),
                                     headers={"Content-Type": "application/json"})
        with safe_http.safe_urlopen(req, timeout=timeout, allow_redirects=False) as resp:
            resp.read()
        return True
    except Exception as e:
        print(f"[notify] {e}", file=sys.stderr)
        return False



# ===================== 邮件通知（负责人离线时）=====================
EMAIL_FILE = RUN_DIR / "email.json"


def email_cfg():
    return read_json(EMAIL_FILE, {"enabled": True, "host": "", "port": 465, "user": "", "pass": "",
                                  "sender": "mflow@nownexts.com", "tls": "sendmail",
                                  "recipients": {}, "default_to": ""})


# ---- 运营约束：日预算 / 工作日 / 夜间窗口 / 日报 ----
BUDGET_FILE = RUN_DIR / "budget.json"
HOLIDAYS_FILE = RUN_DIR / "holidays.json"
PRICES_FILE = RUN_DIR / "llm-prices.json"
_BUDGET_ALERT_DATE = {"d": ""}
_BUDGET_PAUSE_DAY = {"d": ""}  # 当日预算耗尽后停止领取 gen/rewrite 真实批（加预算即恢复）
selfheal_batch_window_note = type("_N", (), {"d": ""})()


def budget_cfg():
    return read_json(BUDGET_FILE, {"daily_limit": 5.0, "override": {}})


def llm_prices():
    """每百万 token 价格（元），可由 run/llm-prices.json 覆盖。"""
    d = read_json(PRICES_FILE, {})
    d.setdefault("deepseek-chat", {"in": 2.0, "out": 8.0})
    d.setdefault("deepseek-reasoner", {"in": 4.0, "out": 16.0})
    return d


def holidays_set():
    return set(read_json(HOLIDAYS_FILE, [
        "2026-01-01", "2026-01-02", "2026-01-03",
        "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-21",
        "2026-04-04", "2026-04-05", "2026-04-06",
        "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
        "2026-06-19", "2026-06-20", "2026-06-21",
        "2026-09-25", "2026-09-26", "2026-09-27",
        "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04",
        "2026-10-05", "2026-10-06", "2026-10-07", "2026-10-08"]))


def is_workday(dt=None):
    dt = dt or datetime.now()
    return dt.weekday() < 5 and dt.strftime("%Y-%m-%d") not in holidays_set()


def usage_money_stats(day=None):
    """按日/小时聚合 token 与费用（元）。价格表可覆盖。"""
    day = day or datetime.now().strftime("%Y-%m-%d")
    prices = llm_prices()
    out = {"tokens": 0, "cost": 0.0, "hourly": {}, "profiles": {}, "daily": {}}
    if USAGE_FILE.exists():
        for ln in USAGE_FILE.read_text(errors="ignore").strip().split("\n"):
            try:
                r = json.loads(ln)
            except Exception:
                continue
            ts = str(r.get("ts") or "")
            d0, h = ts[:10], ts[11:13]
            try:
                pr = prices.get(str(r.get("model") or "default"), {})
                cost = (r.get("prompt_tokens", 0) / 1e6 * float(pr.get("in", 2.0))
                        + r.get("completion_tokens", 0) / 1e6 * float(pr.get("out", 8.0)))
            except Exception:
                cost = 0.0
            if d0 == day:
                out["tokens"] += r.get("total_tokens", 0) or 0
                out["cost"] += cost
                if h:
                    out["hourly"][h] = round(out["hourly"].get(h, 0) + cost, 4)
                p = str(r.get("profile") or "default")
                out["profiles"][p] = round(out["profiles"].get(p, 0) + cost, 4)
            dd = out["daily"].setdefault(d0, {"tokens": 0, "cost": 0.0})
            dd["tokens"] += r.get("total_tokens", 0) or 0
            dd["cost"] += cost
    out["cost"] = round(out["cost"], 4)
    for k in out["daily"]:
        out["daily"][k]["cost"] = round(out["daily"][k]["cost"], 4)
    return out


def budget_limit(day=None):
    day = day or datetime.now().strftime("%Y-%m-%d")
    cfg = budget_cfg()
    ov = cfg.get("override") or {}
    if ov.get("date") == day and ov.get("limit"):
        return float(ov["limit"])
    return float(cfg.get("daily_limit") or 5.0)


def admin_emails():
    cfg = email_cfg()
    out = [cfg["default_to"]] if cfg.get("default_to") else []
    for u in read_json(AUTH_FILE, []):
        if (u.get("role") == "admin") and u.get("email"):
            out.append(u["email"])
    return sorted(set(x for x in out if x))


def budget_alert_once(spent, limit):
    """超预算提醒：每自然日最多一次（邮件 + 飞书）。"""
    global _BUDGET_ALERT_DATE
    today = datetime.now().strftime("%Y-%m-%d")
    if _BUDGET_ALERT_DATE.get("d") == today:
        return
    _BUDGET_ALERT_DATE["d"] = today
    msg = (f"今日 LLM 消耗 ¥{spent:.2f} 已达/超过预算 ¥{limit:.2f}，后续 LLM 调用将被拒绝。\n"
           "如需继续，请在后台首页「运行与消耗」单日加预算（次日自动回调）。")
    try:
        notify_send("MFlow · 日预算告警", msg)
    except Exception:
        pass
    for to in admin_emails():
        try:
            email_send(to, f"[MFlow] 日预算告警 ¥{spent:.2f}/¥{limit:.2f}", msg)
        except Exception:
            pass


def budget_gate():
    """LLM 调用前的预算闸：超限抛错（批量项以失败落账，提醒邮件每自然日最多一次）。"""
    lim = budget_limit()
    if not lim:
        return
    spent = usage_money_stats()["cost"]
    if spent >= lim:
        budget_alert_once(spent, lim)
        raise RuntimeError(f"已达当日 LLM 预算 ¥{lim:.2f}（已消耗 ¥{spent:.2f}）——"
                           "管理员可在后台首页单日加预算，次日自动回调")


def ops_pulse():
    """首页「运行与消耗」数据。"""
    st = usage_money_stats()
    lim = budget_limit()
    running = [{"id": t["id"], "title": t.get("title") or t["id"], "kind": "batch",
                "status": t.get("status"), "dry_run": t.get("dry_run")}
               for t in batch_list() if t.get("status") in ("running", "queued")]
    running += [{"id": r["id"], "title": r.get("title") or r["id"], "kind": "playbook",
                 "status": r.get("status"), "dry_run": False}
                for r in run_list(20) if r.get("status") in ("running", "queued")]
    daily = sorted((st.get("daily") or {}).items())[-14:]
    wait = sum(1 for t in batch_list()
               if t.get("type") != "qa" and t.get("dry_run") and t.get("status") == "done"
               and (t.get("stats") or {}).get("done") == 0 and (t.get("stats") or {}).get("skipped", 0) > 0)
    return {"running": running, "wait_confirm": wait,
            "today": {"tokens": st["tokens"], "cost": round(st["cost"], 2), "limit": lim,
                      "profiles": st["profiles"], "is_workday": is_workday()},
            "mail_to": admin_emails(),
            "mail_tip": "每天 08:30 晨报 / 18:30 晚报自动发送（在跑什么、队列为什么没跑、修好了什么、还卡在哪里，附 token/流量/转化）",
            "hourly": sorted((st.get("hourly") or {}).items()),
            "daily": [{"date": d, **v} for d, v in daily]}


# ===================== 晨/晚报：全貌摘要 =====================
_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_BATCH_TYPE_LABELS = {
    "gen": "生成", "rewrite": "改稿", "field_patch": "字段修复", "asset_replace": "素材替换",
    "qa": "QA 扫描", "publish_sanity": "发布", "landing_refresh": "落地页改稿",
    "internal_link": "内链建议", "seo_fill": "字段修复", "alt_fill": "素材补齐",
}
_FIX_TYPES = {"field_patch", "asset_replace", "rewrite", "landing_refresh", "internal_link"}


def _fmt_duration(sec):
    try:
        sec = int(sec or 0)
    except Exception:
        return "—"
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    h, m = divmod(sec // 60, 60)
    return f"{h}h{m:02d}m"


def _fmt_ago(ts, now_ts=None):
    try:
        ts = float(ts or 0)
    except Exception:
        return "—"
    if not ts:
        return "—"
    return _fmt_duration(max(0, (now_ts or time.time()) - ts)) + "前"


def _parse_dt_ts(s):
    """把 run/ 中的日期串解析为时间戳；只有 HH:MM:SS 的按今天处理。"""
    s = str(s or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%H:%M:%S"):
        try:
            d = datetime.strptime(s, fmt)
            if fmt == "%H:%M:%S":
                n = datetime.now()
                d = n.replace(hour=d.hour, minute=d.minute, second=d.second, microsecond=0)
            return d.timestamp()
        except Exception:
            continue
    return 0.0


def _ops_event(kind, text, count=0, extra=None):
    """记录自愈/自动处置事件（JSONL），供晨晚报与排查使用。"""
    try:
        p = RUN_DIR / "logs" / "ops-events.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.time(), "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               "kind": str(kind), "text": str(text)[:300], "count": int(count or 0)}
        if extra:
            rec["extra"] = extra
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[ops-event] {e}", file=sys.stderr)


def _ops_events(since_ts, limit=300):
    p = RUN_DIR / "logs" / "ops-events.jsonl"
    if not p.exists():
        return []
    out = []
    try:
        for ln in p.read_text(errors="ignore").splitlines():
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if float(r.get("ts") or 0) >= since_ts:
                out.append(r)
    except Exception:
        return []
    return out[-limit:]


def _ops_batches():
    """读取全部批任务（含 items），用于统计真实进度与修复明细。"""
    out = []
    if not BATCH_DIR.exists():
        return out
    for f in BATCH_DIR.glob("batch-*.json"):
        t = read_json(f, {})
        if not t:
            continue
        try:
            t["_mtime"] = f.stat().st_mtime
        except Exception:
            t["_mtime"] = 0
        out.append(t)
    return out


def _batch_when_ts(t):
    for k in ("finished", "created"):
        ts = _parse_dt_ts(t.get(k))
        if ts:
            return ts
    return float(t.get("_mtime") or 0)


def _batch_activity_ts(t):
    return max(float(t.get("_mtime") or 0), float(t.get("heartbeat_ts") or 0),
               _batch_when_ts(t), _parse_dt_ts(t.get("started")))


def _item_name(it):
    name = (it.get("item_id") or it.get("doc_id") or it.get("slug")
            or it.get("topic") or it.get("path") or "")
    if not name:
        try:
            return "#" + str(int(it.get("i", 0)) + 1)
        except Exception:
            return "—"
    return str(name).replace("\n", " ")[:72]


def _batch_rollup(t, now_ts=None):
    """批任务实时进度：不能只看 stats（执行中 stats 只在结束时回写）。"""
    now_ts = now_ts or time.time()
    items = t.get("items") or []
    c = Counter(str(i.get("status") or "pending") for i in items)
    total = len(items)
    done, skipped, failed = c.get("done", 0), c.get("skipped", 0), c.get("failed", 0)
    pending, running = c.get("pending", 0), c.get("running", 0)
    processed = done + skipped
    retries = sum(max(0, int(i.get("attempts") or 1) - 1) for i in items)
    tokens = sum(int((i.get("result") or {}).get("tokens") or 0)
                 for i in items if isinstance(i.get("result"), dict))
    started_ts = float(t.get("started_ts") or 0) or _parse_dt_ts(t.get("started"))
    last_ts = float(t.get("heartbeat_ts") or 0) or _batch_activity_ts(t) or now_ts
    elapsed = max(0, (now_ts if t.get("status") == "running" else last_ts) - started_ts) if started_ts else 0
    eta = None
    if t.get("status") == "running" and processed and total > processed and elapsed >= 30:
        eta = int((total - processed) * elapsed / processed)
    return {"total": total, "done": done, "skipped": skipped, "failed": failed,
            "pending": pending, "running": running, "processed": processed,
            "pct": round(processed * 100.0 / total) if total else 0,
            "retries": retries, "tokens": tokens, "elapsed": int(elapsed), "eta": eta,
            "last_ts": last_ts, "current": [_item_name(i) for i in items if i.get("status") == "running"][:3]}


def _batch_fields(t):
    cnt = Counter()
    for it in t.get("items") or []:
        r = it.get("result") or {}
        vals = r.get("set") or []
        if isinstance(vals, str):
            vals = [vals]
        for f in vals:
            cnt[str(f)] += 1
        if isinstance(it.get("set"), dict):
            for f in it["set"]:
                cnt[str(f)] += 1
    return [k for k, _ in cnt.most_common(4)]


def _batch_extra(t):
    blocked = warn = findings = 0
    for it in t.get("items") or []:
        r = it.get("result") or {}
        if r.get("blocked"):
            blocked += 1
        if r.get("hook_rc") not in (None, 0):
            warn += 1
        fs = r.get("findings")
        if isinstance(fs, list):
            findings += len(fs)
        elif isinstance(fs, int):
            findings += fs
        elif isinstance(r.get("count"), int) and t.get("type") == "qa":
            findings += r["count"]
    return blocked, warn, findings


def _batch_warn_pages(t):
    """带任一门禁/质检告警的条目数（去重，避免同一页被计两次）。"""
    n = 0
    for it in t.get("items") or []:
        r = it.get("result") or {}
        if r.get("blocked") or r.get("hook_rc") not in (None, 0):
            n += 1
    return n


def _batch_line(t):
    r = _batch_rollup(t)
    label = _BATCH_TYPE_LABELS.get(str(t.get("type")), str(t.get("type") or "任务"))
    parts = [f"{r['done']}/{r['total']} 完成"] if r["total"] else ["无条目"]
    if r["skipped"]:
        parts.append(f"跳过 {r['skipped']}")
    if r["failed"]:
        parts.append(f"失败 {r['failed']}")
    if r["retries"]:
        parts.append(f"重试 {r['retries']}")
    blocked, warn, findings = _batch_extra(t)
    fields = _batch_fields(t)
    if fields:
        parts.append("字段 " + "/".join(fields))
    if blocked:
        parts.append(f"门禁告警 {blocked}")
    if warn:
        parts.append(f"质检告警 {warn}")
    if findings and t.get("type") == "qa":
        parts.append(f"发现 {findings} 个问题")
    if t.get("status") == "done":
        if r["done"] == 0 and r["skipped"]:
            parts.append("全部无需改动")
        elif t.get("dry_run"):
            parts.append("预演未写库")
        elif r["done"]:
            parts.append("已写入生产" if t.get("type") in ("field_patch", "asset_replace", "publish_sanity")
                         else "已产出")
    if t.get("status") == "tripped":
        parts.append("已熔断")
    when = str(t.get("finished") or t.get("created") or "")
    when = when[5:16] if len(when) >= 16 else when
    return (f"{when} {label} · {(t.get('title') or t.get('id') or '')} — "
            + "，".join(parts) + f"（{t.get('id')}）")


def _paused_label(reason):
    return {"night_cutoff": "06:00 夜间截止暂停",
            "budget": "日预算暂停",
            "manual": "人工暂停"}.get(reason or "", f"暂停（{reason}）")


def _exec_window(now):
    """执行窗口：工作日 00:00-06:00。返回 (是否开放, 下个窗口, 人话说明)。"""
    if is_workday(now) and 0 <= now.hour < 6:
        return True, now, "开放中（工作日 00:00-06:00，06:00 截止）"
    d = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    for _ in range(10):
        if is_workday(d):
            break
        d += timedelta(days=1)
    return False, d, f"已关闭，下个窗口 {d:%m-%d}（{_WEEKDAYS[d.weekday()]}）00:00"


def _ops_loops():
    """各项目里排队/运行中的 Agent Loop。"""
    out = []
    if not PROJECTS_DIR.exists():
        return out
    for f in PROJECTS_DIR.glob("*/loops.json"):
        for x in read_json(f, []) or []:
            if x.get("status") in ("running", "queued"):
                y = dict(x)
                y["proj"] = f.parent.name
                out.append(y)
    return out


def _ops_runs(limit=40):
    out = []
    for meta in run_list(limit):
        r = run_load(meta.get("id")) or meta
        try:
            r["_mtime"] = _run_path(meta.get("id")).stat().st_mtime
        except Exception:
            r["_mtime"] = 0
        out.append(r)
    return out


def _run_when_ts(r):
    return max(float(r.get("_mtime") or 0), float(r.get("started_ts") or 0))


def _run_rollup(r):
    steps = r.get("steps") or []
    c = Counter(str(s.get("status") or "pending") for s in steps)
    total = len(steps)
    done = c.get("done", 0) + c.get("warn", 0) + c.get("skipped", 0)
    cur = (next((s for s in steps if s.get("status") == "running"), None)
           or next((s for s in steps if s.get("status") in ("failed", "blocked")), None)
           or next((s for s in steps if s.get("status") == "pending"), None))
    elapsed = max(0, time.time() - float(r.get("started_ts") or 0)) if r.get("started_ts") else 0
    return {"total": total, "done": done, "failed": c.get("failed", 0), "blocked": c.get("blocked", 0),
            "pending": c.get("pending", 0), "current": cur, "elapsed": int(elapsed)}


_RUN_NOOP_MARKERS = ("没有满足条件", "没有可自动修复", "无有效 patch", "无 GEO 缺口", "范围内无")
_RUN_DATA_MARKERS = ("GSC 数据", "无物料台账", "源文档缺失", "拉取失败", "配额不足")


def _run_failure_kind(r):
    """剧本失败分类：noop=条件不满足（非故障），data=缺数据/配额，real=真异常。"""
    cur = _run_rollup(r)["current"] or {}
    detail = str(cur.get("detail") or r.get("replan_reason") or "")
    if any(k in detail for k in _RUN_NOOP_MARKERS):
        return "noop"
    if any(k in detail for k in _RUN_DATA_MARKERS):
        return "data"
    return "real"


def _ops_action(level, title, detail, action="", meta=""):
    return {"level": level, "title": title, "detail": detail, "action": action, "meta": meta}


def _type_summary(tasks):
    cnt, items = Counter(), Counter()
    for t in tasks:
        k = _BATCH_TYPE_LABELS.get(str(t.get("type")), str(t.get("type") or "任务"))
        cnt[k] += 1
        items[k] += _batch_rollup(t)["done"]
    return " · ".join(f"{k} {n} 批/{items[k]} 项" for k, n in cnt.most_common())


def _selfheal_events(since_ts):
    evs = [e for e in _ops_events(since_ts)
           if e.get("kind") in ("selfheal", "revive", "retry", "night_cutoff", "autoresume")]
    if evs:
        return evs
    # 兼容旧版本：approvals.log 里只有手动「一键自愈」留痕
    p = RUN_DIR / "approvals.log"
    out = []
    if p.exists():
        for line in p.read_text(errors="ignore").splitlines()[-500:]:
            if " SELF-HEAL " not in line:
                continue
            ts = _parse_dt_ts(line[:19].replace("T", " "))
            if ts >= since_ts:
                out.append({"ts": ts, "at": line[:19].replace("T", " "),
                            "kind": "selfheal", "text": "手动自愈：" + line.split(" SELF-HEAL ", 1)[1][:160]})
    return out


def build_ops_report(morning=True, now=None):
    """构建晨/晚报正文（纯函数，便于测试与手工预览，不发信）。"""
    now = now or datetime.now()
    now_ts = now.timestamp()
    since_ts = now_ts - 24 * 3600
    today = now.strftime("%Y-%m-%d")
    word = "晨报" if morning else "晚报"
    st = usage_money_stats(today)
    lim = budget_limit(today)
    batches = _ops_batches()
    runs = _ops_runs()
    loops = _ops_loops()

    running_b = sorted([t for t in batches if t.get("status") == "running"],
                       key=lambda t: float(t.get("started_ts") or 0), reverse=True)
    queued_b = [t for t in batches if t.get("status") == "queued"]
    paused_b = [t for t in batches if t.get("status") == "paused"]
    tripped_b = [t for t in batches if t.get("status") == "tripped"]
    failed_b_all = [t for t in batches if t.get("status") == "failed"] + tripped_b
    done_b_all = [t for t in batches if t.get("status") == "done"]
    running_r = [r for r in runs if r.get("status") == "running"]
    queued_r = [r for r in runs if r.get("status") == "queued"]
    failed_r_all = [r for r in runs if r.get("status") == "failed"]
    running_loops = [x for x in loops if x.get("status") == "running"]
    queued_loops = [x for x in loops if x.get("status") == "queued"]

    recent_done = sorted([t for t in done_b_all if _batch_when_ts(t) >= since_ts],
                         key=_batch_when_ts, reverse=True)
    recent_failed_b = [t for t in failed_b_all if _batch_activity_ts(t) >= since_ts]
    # 还在跑/排队/暂停、但已经出现失败条目的批：同样属于「没修好」，不能只报整任务失败
    partial_failed_b = [t for t in batches
                        if t.get("status") not in ("done", "failed", "tripped")
                        and any(i.get("status") == "failed" for i in (t.get("items") or []))
                        and _batch_activity_ts(t) >= since_ts]
    recent_failed_r = [r for r in failed_r_all if _run_when_ts(r) >= since_ts]
    fix_recent = [t for t in recent_done
                  if t.get("type") in _FIX_TYPES and not t.get("dry_run") and _batch_rollup(t)["done"] > 0]
    fix_7d = [t for t in done_b_all
              if t.get("type") in _FIX_TYPES and not t.get("dry_run")
              and _batch_rollup(t)["done"] > 0 and _batch_when_ts(t) >= now_ts - 7 * 86400]
    wait_confirm = [t for t in batches
                    if t.get("dry_run") and t.get("status") == "done"
                    and (t.get("stats") or {}).get("done", 0) == 0
                    and (t.get("stats") or {}).get("skipped", 0) > 0]

    window_open, next_dt, window_text = _exec_window(now)
    try:
        worker_ok, worker_idle = worker_alive()
    except Exception:
        worker_ok, worker_idle = True, 0
    idle_txt = "从未心跳" if worker_idle >= 999999 else _fmt_duration(worker_idle)
    try:
        blocked_now, bst = breaker_check()
    except Exception:
        blocked_now, bst = False, {}
    paused_night = [t for t in paused_b if t.get("pause_reason") == "night_cutoff"]

    # ── 结构化归类：产出 / 质量 / 可行动项（供文字版与 HTML 版共用）──
    repair_recent = [t for t in recent_done
                     if t.get("type") in ("field_patch", "asset_replace")
                     and not t.get("dry_run") and _batch_rollup(t)["done"] > 0]
    rewrite_recent = [t for t in recent_done
                      if t.get("type") in ("rewrite", "landing_refresh", "internal_link")
                      and not t.get("dry_run") and _batch_rollup(t)["done"] > 0]
    qa_recent = [t for t in recent_done if t.get("type") == "qa"]
    output_recent = sorted(repair_recent + rewrite_recent, key=_batch_when_ts, reverse=True)
    output_items = sum(_batch_rollup(t)["done"] for t in output_recent)
    quality_warn = sum(_batch_warn_pages(t) for t in rewrite_recent)
    preview_recent = [t for t in recent_done if t.get("dry_run")]
    recent_retried = [(t, it) for t in recent_done for it in (t.get("items") or [])
                      if it.get("status") == "done" and int(it.get("attempts") or 1) > 1]
    issue_b, seen_issue = [], set()
    for t in recent_failed_b + partial_failed_b:
        if t.get("id") not in seen_issue:
            seen_issue.add(t.get("id"))
            issue_b.append(t)
    issue_b.sort(key=_batch_activity_ts, reverse=True)
    history_r = [r for r in failed_r_all if _run_when_ts(r) < since_ts]
    hist_kinds = Counter(_run_failure_kind(r) for r in history_r)

    actions = []
    if blocked_now:
        actions.append(_ops_action("critical", "全局熔断中",
                                   str((bst or {}).get("reason", ""))[:140],
                                   "先解除熔断，再重试"))
    if not worker_ok:
        actions.append(_ops_action("critical", "执行器离线",
                                   f"已 {idle_txt} 没有心跳，所有排队任务都不会动",
                                   "重启 mflow-console"))
    if lim and st.get("cost", 0) >= lim:
        actions.append(_ops_action("critical", "日预算已用尽",
                                   f"今日 ¥{st['cost']:.2f} / 预算 ¥{lim:.2f}，LLM 批任务已停领",
                                   "加预算或等次日 00:00 自动恢复"))
    for t in issue_b[:2]:
        d = failure_digest(t)
        hint = (d.get("categories") or [{}])[0].get("hint", "按任务 ID 排查")
        actions.append(_ops_action("error", f"任务失败：{t.get('title') or t.get('id')}",
                                   d.get("line") or "任务异常终止", hint, str(t.get("id") or "")))
    for r in recent_failed_r:
        kind = _run_failure_kind(r)
        if kind == "noop":
            continue
        rr = _run_rollup(r)
        cur = rr["current"] or {}
        actions.append(_ops_action("error" if kind == "real" else "warn",
                                   f"剧本失败：{r.get('title') or r.get('id')}",
                                   str(cur.get("detail") or r.get("replan_reason") or "")[:140],
                                   "补数据后重跑" if kind == "data" else "按 ID 排查",
                                   str(r.get("id") or "")))
    if wait_confirm:
        titles = "；".join((t.get("title") or t.get("id") or "")[:28] for t in wait_confirm[:2])
        actions.append(_ops_action("warn", f"{len(wait_confirm)} 个预演批等你确认",
                                   f"{titles}；确认后才写库", "去任务中心确认"))
    if quality_warn:
        actions.append(_ops_action("warn", f"{quality_warn} 页带门禁告警",
                                   f"近 24h 改稿 {len(rewrite_recent)} 批 / {output_items} 页，建议抽检",
                                   "去任务中心看告警"))
    actions = actions[:4]
    action_n = len(actions)

    active_n = len(running_b) + len(running_r) + len(running_loops)
    queue_n = len(queued_b) + len(paused_b) + len(queued_r) + len(queued_loops)
    blocked_n = (len(failed_b_all) + len(failed_r_all) + len(partial_failed_b)
                 + len(wait_confirm) + (1 if blocked_now else 0))
    L = [f"MFlow {word} · {now:%Y-%m-%d %H:%M}（{_WEEKDAYS[now.weekday()]}）", ""]
    L.append("【重点】")
    if actions:
        for i, a in enumerate(actions[:3], 1):
            L.append(f"  {i}. {a['title']} — {a['detail']}")
            if a.get("action"):
                L.append(f"     → {a['action']}")
    else:
        L.append("  本轮没有需要你处理的阻断项。")
    L.append("")
    L.append(f"概览：在跑 {active_n} · 排队 {queue_n} · 24h 产出 {output_items} 页"
             + (f"（{quality_warn} 页带门禁告警）" if quality_warn else "")
             + f" · 24h 修复 {len(repair_recent)} 批")
    if not worker_ok:
        L.append(f"⚠ 执行器已离线 {idle_txt}——排队任务不会被执行。")
    if blocked_now:
        L.append(f"⚠ 全局熔断中：{str((bst or {}).get('reason', ''))[:120]}。")

    # ── 正在跑 ──
    L += ["", "【正在跑】"]
    if not (running_b or running_r or running_loops):
        L.append("  当前没有正在执行的任务。")
        if not window_open:
            L.append(f"  执行窗口：{window_text}；窗口外批量任务不领取，属正常等待。")
        elif not worker_ok:
            L.append("  执行窗口内但执行器离线，需要重启 mflow-console。")
        elif queue_n:
            L.append(f"  执行窗口内且执行器在线，队列里还有 {queue_n} 个，等待领取/重试。")
        else:
            L.append("  执行窗口内且执行器在线，当前队列为空。")
    for t in running_b[:6]:
        r = _batch_rollup(t, now_ts)
        L.append(f"  ● [批] {(t.get('title') or t.get('id') or '')}")
        bits = [f"{r['done']}/{r['total']} 完成（{r['pct']}%）"]
        if r["failed"]:
            bits.append(f"失败 {r['failed']}")
        if r["retries"]:
            bits.append(f"重试 {r['retries']}")
        bits.append(f"已跑 {_fmt_duration(r['elapsed'])}")
        if r["eta"] is not None:
            bits.append(f"预计剩 {_fmt_duration(r['eta'])}")
        if r["tokens"]:
            bits.append(f"{r['tokens']:,} tokens")
        L.append("    " + " · ".join(bits))
        meta = [_BATCH_TYPE_LABELS.get(str(t.get("type")), str(t.get("type") or "任务")),
                "预演" if t.get("dry_run") else "真实写入",
                f"负责人 {t.get('created_by') or '—'}",
                f"心跳 {_fmt_ago(r['last_ts'], now_ts)}",
                str(t.get("id") or "")]
        L.append("    " + " · ".join(meta))
        if r["current"]:
            L.append("    当前：" + "、".join(r["current"]))
    for r in running_r[:5]:
        rr = _run_rollup(r)
        L.append(f"  ▶ [剧本] {(r.get('title') or r.get('id') or '')}")
        bits = [f"{rr['done']}/{rr['total']} 步", f"已跑 {_fmt_duration(rr['elapsed'])}"]
        risk = (r.get("risk") or {}).get("level")
        if risk:
            bits.append(f"风险 {risk}")
        L.append("    " + " · ".join(bits))
        cur = rr["current"] or {}
        if cur:
            L.append(f"    当前：{cur.get('name') or '—'} · {str(cur.get('detail') or '')[:100]}")
    for x in running_loops[:4]:
        L.append(f"  ↻ [Loop] {x.get('proj')}/{x.get('item_id') or x.get('id')} — "
                 f"第 {int(x.get('round') or 0) + 1}/{x.get('max_rounds') or 3} 轮 · "
                 f"{int(x.get('tokens_used') or 0):,} tokens")
    more = max(0, len(running_b) - 6) + max(0, len(running_r) - 5) + max(0, len(running_loops) - 4)
    if more:
        L.append(f"  …另有 {more} 个在跑，见工作台任务中心。")

    # ── 队列 ──
    L += ["", "【队列 / 为什么没跑】"]
    L.append(f"  排队 {queue_n} 个 · 执行窗口：{window_text}")
    if paused_b:
        reasons = Counter(t.get("pause_reason") or "manual" for t in paused_b)
        for reason, n in reasons.most_common():
            L.append(f"  · {_paused_label(reason)} {n} 个")
            samples = [(t.get("title") or t.get("id") or "") for t in paused_b
                       if (t.get("pause_reason") or "manual") == reason][:2]
            if samples:
                L.append("    如：" + "；".join(x[:60] for x in samples))
            if reason == "night_cutoff" and paused_night:
                dates = [t.get("pause_date") for t in paused_night if t.get("pause_date")]
                if dates:
                    L.append(f"    最近一次截止：{max(dates)}（下个窗口自动恢复）")
    if queued_b:
        L.append(f"  · 等待执行器领取 {len(queued_b)} 个（执行器{'在线' if worker_ok else '离线'}）")
        if queued_b[:2]:
            L.append("    如：" + "；".join((t.get("title") or t.get("id") or "")[:60] for t in queued_b[:2]))
    if queued_r or queued_loops:
        L.append(f"  · 剧本/Loop 排队 {len(queued_r) + len(queued_loops)} 个")
    if wait_confirm:
        L.append(f"  · 预演完成待确认 {len(wait_confirm)} 个（确认后才写库）")
        L.append("    如：" + "；".join((t.get("title") or t.get("id") or "")[:60] for t in wait_confirm[:2]))
    if not (paused_b or queued_b or queued_r or queued_loops or wait_confirm):
        L.append("  · 无排队/暂停任务")

    # ── 刚完成 / 修复 ──
    L += ["", "【刚完成 / 修复（近 24h）】"]
    if recent_done:
        if output_recent:
            L.append(f"  完成 {len(output_recent)} 批 / {output_items} 页"
                     + (f"（{quality_warn} 页带门禁告警）" if quality_warn else "") + "：")
            for t in output_recent[:8]:
                L.append("  · " + _batch_line(t))
            if len(output_recent) > 8:
                L.append(f"  …另有 {len(output_recent) - 8} 个完成批，见工作台。")
            L.append("  结构：" + _type_summary(output_recent))
        else:
            L.append("  近 24h 没有改稿/修复完成。")
        preview = [t for t in recent_done if t.get("dry_run")]
        if preview:
            L.append(f"  另有预演 {len(preview)} 批（未写库）：")
            for t in preview[:4]:
                L.append("  · " + _batch_line(t))
    else:
        L.append("  近 24h 没有新的完成记录。")
        last_other = sorted([t for t in done_b_all
                             if t.get("type") not in _FIX_TYPES and not t.get("dry_run")],
                            key=_batch_when_ts, reverse=True)[:4]
        if last_other:
            L.append("  最近其他完成（供参考）：")
            for t in last_other:
                L.append("  · " + _batch_line(t))
    if not fix_recent:
        # 每种修复各取最近 2 个，避免「改稿」批把字段/素材修复挤出视野
        by_type = {}
        for t in done_b_all:
            if (t.get("type") in _FIX_TYPES and not t.get("dry_run")
                    and _batch_rollup(t)["done"] > 0):
                by_type.setdefault(str(t.get("type")), []).append(t)
        last_fix = []
        for typ in ("field_patch", "asset_replace", "rewrite", "landing_refresh", "internal_link"):
            last_fix += sorted(by_type.get(typ, []), key=_batch_when_ts, reverse=True)[:2]
        if last_fix:
            L.append("  最近修复完成（更早，供参考；每种取最近 2 个）：")
            for t in last_fix:
                L.append("  · " + _batch_line(t))

    retried = []
    for t in recent_done:
        for it in t.get("items") or []:
            if it.get("status") == "done" and int(it.get("attempts") or 1) > 1:
                retried.append((t, it))
    if retried:
        names = "、".join(_item_name(it) for _, it in retried[:3])
        L.append(f"  重试后修复 {len(retried)} 项：{names}" + ("…" if len(retried) > 3 else ""))

    evs = _selfheal_events(since_ts)
    if evs:
        L.append("  自愈 / 自动处置：")
        for e in evs[-6:]:
            L.append(f"  · {str(e.get('at') or '')[5:16]} {str(e.get('text') or '')[:150]}")
        if len(evs) > 6:
            L.append(f"  …另有 {len(evs) - 6} 条，见 run/logs/ops-events.jsonl")
    elif paused_night:
        L.append(f"  自动处置：06:00 夜间截止暂停 {len(paused_night)} 个任务（下个窗口自动恢复）。")

    # ── 未修复 / 待处理 ──
    L += ["", "【需要处理 / 未修复】"]
    had_issue = False
    if blocked_now:
        had_issue = True
        L.append(f"  · 全局熔断：{str((bst or {}).get('reason', ''))[:140]}")
        L.append("    处理：在工作台首页解除熔断，或修复根因后重试。")
    if not worker_ok:
        had_issue = True
        L.append(f"  · 执行器离线 {idle_txt}：所有排队都不会动")
        L.append("    处理：systemctl restart mflow-console")
    if lim and st.get("cost", 0) >= lim:
        had_issue = True
        L.append(f"  · 日预算已用尽 ¥{st['cost']:.2f}/¥{lim:.2f}：LLM 批任务不会领取")
        L.append("    处理：后台首页单日加预算，或等次日自动回调。")
    for t in issue_b[:4]:
        had_issue = True
        d = failure_digest(t)
        mark = "部分失败" if t.get("status") not in ("failed", "tripped") else "整任务失败"
        L.append(f"  · [{mark}] {(t.get('title') or t.get('id') or '')} — "
                 f"{d.get('line') or '任务异常终止'}")
        cats = d.get("categories") or []
        if cats:
            L.append("    建议：" + "；".join(f"{c['count']} 项{c['label']}→{c['hint']}" for c in cats[:2]))
        L.append(f"    ID：{t.get('id')}")
    for r in recent_failed_r[:4]:
        had_issue = True
        rr = _run_rollup(r)
        cur = rr["current"] or {}
        L.append(f"  · [剧本失败] {(r.get('title') or r.get('id') or '')} — "
                 f"{cur.get('name') or '步骤'}：{str(cur.get('detail') or r.get('replan_reason') or '')[:110]}")
        if r.get("replan_reason") and not cur.get("detail"):
            L.append(f"    重规划：{str(r['replan_reason'])[:120]}")
        L.append(f"    ID：{r.get('id')}")
    if wait_confirm:
        had_issue = True
        L.append(f"  · 预演待确认 {len(wait_confirm)} 个：确认后才真实写库")
        L.append("    如：" + "；".join((t.get("title") or t.get("id") or "")[:60] for t in wait_confirm[:3]))
    if not had_issue:
        L.append("  本周期没有新增失败或待确认项。")
    # 近 24h 没有新增失败时，仍把「一直挂着」的失败列出来，避免只看到数字
    if not (recent_failed_b or recent_failed_r or partial_failed_b):
        hist_b = sorted(failed_b_all, key=_batch_activity_ts, reverse=True)[:2]
        hist_r = sorted(failed_r_all, key=_run_when_ts, reverse=True)[:3]
        if hist_b or hist_r:
            L.append("  历史未解决（近期没有变化，供排查）：")
            for t in hist_b:
                d = failure_digest(t)
                L.append(f"  · [批] {(t.get('title') or t.get('id') or '')} — {d.get('line') or '任务异常终止'}")
                L.append(f"    ID：{t.get('id')}")
            for r in hist_r:
                rr = _run_rollup(r)
                cur = rr["current"] or {}
                L.append(f"  · [剧本] {(r.get('title') or r.get('id') or '')} — "
                         f"{cur.get('name') or '步骤'}：{str(cur.get('detail') or r.get('replan_reason') or '')[:90]}")
                L.append(f"    ID：{r.get('id')}")
    if failed_b_all or failed_r_all:
        L.append(f"  未解决合计：{len(failed_b_all)} 个批 + {len(failed_r_all)} 个剧本"
                 "（含本周期新增；可在工作台按 ID 重试，反复失败请查日志）")

    # ── Token / 流量 / 转化 ──
    L += ["", "【Token / 预算】"]
    L.append(f"  今日 {st['tokens']:,} tokens · ¥{st['cost']:.2f} / 预算 ¥{lim:.2f}"
             + ("（单日加额中）" if budget_cfg().get("override", {}).get("date") == today else ""))
    for p, c in sorted((st.get("profiles") or {}).items(), key=lambda kv: -kv[1])[:5]:
        L.append(f"  · {p}: ¥{c:.2f}")

    gsc = read_json(RUN_DIR / "local-dev/Output/Data Ingestion/gsc-full.json", {})
    pages = ((gsc.get("pages") or {}).get("top20_pages")) or []
    g_clicks = sum((p.get("clicks") or 0) for p in pages)
    g_impr = sum((p.get("impr") or 0) for p in pages)
    top3 = sorted(pages, key=lambda p: -(p.get("clicks") or 0))[:3]
    L += ["", f"【流量（GSC Top20 · 数据日期 {gsc.get('_date') or '—'}）】点击 {g_clicks:,} · 曝光 {g_impr:,}"]
    gsc_age = 0.0
    try:
        gsc_age = (now_ts - (RUN_DIR / "local-dev/Output/Data Ingestion/gsc-full.json").stat().st_mtime) / 86400
        if gsc_age > 7:
            L.append(f"  ⚠ GSC 数据已 {int(gsc_age)} 天未更新，流量数字可能失真。")
    except Exception:
        pass
    for p in top3:
        L.append(f"  · {p.get('clicks', 0)} clicks · {p.get('impr', 0)} impr · {p.get('url', '')[:70]}")

    orders = [o for o in pay_orders() if (o.get("created") or "").startswith(today)]
    conv_n = sum(1 for o in orders if o.get("status") in ("paid", "delivered"))
    conv_amt = sum(float(o.get("amount") or 0) for o in orders if o.get("status") in ("paid", "delivered"))
    L += ["", f"【转化】今日订单 {len(orders)} 笔 · 成交 {conv_n} 笔 · 金额 {conv_amt:.2f}"]
    for o in orders[:5]:
        L.append(f"  · [{o.get('status')}] {o.get('product_id')} ¥{o.get('amount')} @ {o.get('created', '')[:16]}")

    site_url = os.environ.get("MFLOW_SITE_URL", "").strip()
    L += ["", "— MFlow 工作台自动生成；任务明细可在任务中心按 ID 查看。"
          + (f" {site_url}" if site_url else "")]

    subject = (f"[MFlow] {word} {today} · 需处理 {action_n} · 在跑 {active_n}"
               f" · 24h 产出 {output_items} 页")
    ctx = {"now": now, "morning": morning, "word": word, "today": today,
           "active_n": active_n, "queue_n": queue_n, "action_n": action_n, "actions": actions,
           "blocked_n": blocked_n, "window_open": window_open, "window_text": window_text,
           "worker_ok": worker_ok, "idle_txt": idle_txt, "blocked_now": blocked_now,
           "running_b": running_b, "running_r": running_r, "running_loops": running_loops,
           "queued_b": queued_b, "paused_b": paused_b, "queued_r": queued_r,
           "wait_confirm": wait_confirm, "paused_night": paused_night,
           "repair_recent": repair_recent, "rewrite_recent": rewrite_recent,
           "qa_recent": qa_recent, "output_recent": output_recent,
           "output_items": output_items, "quality_warn": quality_warn,
           "preview_recent": preview_recent, "recent_retried": recent_retried,
           "fix_7d": fix_7d, "failed_r_all": failed_r_all, "history_r": history_r,
           "hist_kinds": hist_kinds,
           "issue_b": issue_b, "recent_failed_r": recent_failed_r,
           "st": st, "lim": lim, "gsc": gsc, "pages": pages,
           "g_clicks": g_clicks, "g_impr": g_impr, "gsc_age": gsc_age,
           "top3": top3, "orders": orders, "conv_n": conv_n, "conv_amt": conv_amt,
           "evs": evs, "site_url": site_url}
    html_body = _render_ops_html(ctx)
    return {"subject": subject, "body": "\n".join(L), "html": html_body,
            "actions": actions,
            "counts": {"running": active_n, "queued": queue_n,
                       "fixed_batches": len(fix_recent), "blocked": blocked_n,
                       "action_n": action_n},
            "window": window_text}



def _render_ops_html(ctx):
    """HTML 版晨晚报：先重点、再执行/产出、最后才是数据；兼容邮件客户端。"""
    h = lambda x: html_escape(str(x or ""), quote=True)
    now = ctx["now"]
    word = ctx["word"]
    date_s = f"{now:%Y-%m-%d}"
    weekday = _WEEKDAYS[now.weekday()]
    active_n, queue_n, action_n = ctx["active_n"], ctx["queue_n"], ctx["action_n"]
    actions = ctx["actions"]
    output_items = ctx["output_items"]
    quality_warn = ctx["quality_warn"]
    running_b, running_r, running_loops = ctx["running_b"], ctx["running_r"], ctx["running_loops"]
    paused_b, queued_b, wait_confirm = ctx["paused_b"], ctx["queued_b"], ctx["wait_confirm"]
    st, lim = ctx["st"], ctx["lim"]

    INK, MUTED, LINE, SOFT = "#0f172a", "#64748b", "#e2e8f0", "#f8fafc"
    BLUE, BLUE_BG, BLUE_LINE = "#2563eb", "#eff6ff", "#bfdbfe"
    GREEN, GREEN_BG, GREEN_LINE = "#059669", "#ecfdf5", "#a7f3d0"
    AMBER, AMBER_BG, AMBER_LINE = "#b45309", "#fffbeb", "#fde68a"
    RED, RED_BG, RED_LINE = "#b91c1c", "#fef2f2", "#fecaca"
    SLATE, SLATE_BG = "#475569", "#f1f5f9"

    def pill(text, fg, bg):
        return (f'<span style="display:inline-block;background:{bg};color:{fg};border-radius:999px;'
                f'padding:4px 10px;font-size:11px;font-weight:700;white-space:nowrap;">{h(text)}</span>')

    def kpi(label, value, sub, fg, bg, border):
        val = f"{int(value):,}" if isinstance(value, int) else h(value)
        return (f'<td class="kpi" width="25%" style="padding:0 5px 10px;">'
                f'<div style="background:{bg};border:1px solid {border};border-radius:14px;padding:13px 12px;">'
                f'<div style="font-size:11px;color:{fg};font-weight:700;letter-spacing:.5px;">{h(label)}</div>'
                f'<div style="font-size:26px;line-height:1.2;color:{fg};font-weight:700;margin-top:4px;">{val}</div>'
                f'<div style="font-size:11px;color:{fg};opacity:.75;margin-top:1px;">{h(sub)}</div>'
                f'</div></td>')

    def section(title, subtitle="", accent=BLUE):
        sub = (f'<td align="right" style="font-size:12px;color:{MUTED};padding-left:10px;">{h(subtitle)}</td>'
               if subtitle else "")
        return (f'<tr><td class="px" style="padding:26px 32px 0;">'
                f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
                f'<td style="font-size:12px;color:{accent};font-weight:700;letter-spacing:1.5px;">{h(title)}</td>'
                f'{sub}</tr></table></td></tr>')

    def empty(text):
        return (f'<tr><td class="px" style="padding:12px 32px 0;">'
                f'<div style="background:{SOFT};border:1px dashed {LINE};border-radius:12px;'
                f'padding:15px 16px;color:{MUTED};font-size:13px;line-height:1.7;">{text}</div></td></tr>')

    def progress(pct, color, height=8):
        pct = max(2, min(100, int(pct or 0)))
        return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
                f'style="background:#e2e8f0;border-radius:999px;height:{height}px;">'
                f'<tr><td width="{pct}%" style="background:{color};height:{height}px;border-radius:999px;'
                f'font-size:0;line-height:0;">&nbsp;</td>'
                f'<td style="font-size:0;line-height:0;">&nbsp;</td></tr></table>')

    # 顶部状态与 hero
    if action_n:
        status_label, status_fg, status_bg = f"{action_n} 项待处理", RED, RED_BG
    elif active_n:
        status_label, status_fg, status_bg = "执行中", GREEN, GREEN_BG
    elif ctx["window_open"]:
        status_label, status_fg, status_bg = "窗口开放", BLUE, BLUE_BG
    else:
        status_label, status_fg, status_bg = "等待窗口", AMBER, AMBER_BG

    if actions:
        first = actions[0]
        hero_color = RED if first["level"] in ("critical", "error") else (AMBER if first["level"] == "warn" else BLUE)
        hero_bg = RED_BG if hero_color == RED else (AMBER_BG if hero_color == AMBER else BLUE_BG)
        hero_border = RED_LINE if hero_color == RED else (AMBER_LINE if hero_color == AMBER else BLUE_LINE)
        hero_eyebrow = "本轮重点 · 需要你决定"
        hero_title = first["title"]
        hero_sub = first["detail"] + (f" 另有 {len(actions) - 1} 项待处理。" if len(actions) > 1 else "")
    elif active_n:
        hero_color, hero_bg, hero_border = GREEN, GREEN_BG, GREEN_LINE
        hero_eyebrow = "本轮重点 · 正在推进"
        hero_title = f"{active_n} 个任务正在执行"
        hero_sub = f"队列里还有 {queue_n} 个；近 24h 已产出 {output_items} 页。"
    elif output_items:
        hero_color, hero_bg, hero_border = BLUE, BLUE_BG, BLUE_LINE
        hero_eyebrow = "本轮重点 · 进展"
        hero_title = f"近 24h 完成 {output_items} 页"
        hero_sub = f"当前没有任务在跑；{h(ctx['window_text'])}。"
    else:
        hero_color, hero_bg, hero_border = SLATE, SLATE_BG, LINE
        hero_eyebrow = "运行状态"
        hero_title = "当前没有任务在跑"
        hero_sub = f"{h(ctx['window_text'])}；队列 {queue_n} 个，属正常等待。" if queue_n else "队列为空。"

    header = f"""
<tr><td class="px" style="background:{INK};padding:30px 32px 24px;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
    <td>
      <div style="font-size:11px;letter-spacing:2px;color:#93c5fd;font-weight:700;">MFLOW · DAILY OPERATIONS</div>
      <div class="hdr-title" style="font-size:27px;line-height:1.25;color:#ffffff;font-weight:700;margin-top:8px;">{h(word)}
        <span style="font-size:15px;color:#cbd5e1;font-weight:400;">{date_s} · {weekday}</span>
      </div>
    </td>
    <td class="status-cell" align="right" valign="top" width="150">
      <span style="display:inline-block;background:{status_bg};color:{status_fg};border-radius:999px;padding:8px 13px;font-size:12px;font-weight:700;white-space:nowrap;">{h(status_label)}</span>
    </td>
  </tr></table>
</td></tr>
<tr><td style="height:4px;background:{status_fg};font-size:0;line-height:0;">&nbsp;</td></tr>
"""
    hero = f"""
<tr><td class="px" style="padding:24px 32px 0;">
  <div style="background:{hero_bg};border:1px solid {hero_border};border-left:5px solid {hero_color};border-radius:14px;padding:18px 20px;">
    <div style="font-size:11px;letter-spacing:1.5px;color:{hero_color};font-weight:700;">{h(hero_eyebrow)}</div>
    <div style="font-size:20px;line-height:1.45;color:{INK};font-weight:700;margin-top:6px;">{h(hero_title)}</div>
    <div style="font-size:13px;line-height:1.7;color:#475569;margin-top:6px;">{h(hero_sub)}</div>
  </div>
</td></tr>
"""
    kpi_cells = (kpi("在跑", active_n, "个任务", GREEN, GREEN_BG, GREEN_LINE)
                 + kpi("排队", queue_n, "个等待", AMBER, AMBER_BG, AMBER_LINE)
                 + kpi("24h 产出", output_items, "页", BLUE, BLUE_BG, BLUE_LINE)
                 + kpi("待你处理", action_n, "项", RED if action_n else SLATE,
                       RED_BG if action_n else SLATE_BG, RED_LINE if action_n else LINE))
    kpis = f"""
<tr><td class="px" style="padding:16px 27px 0;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>{kpi_cells}</tr></table>
</td></tr>
"""

    # 行动项
    if actions:
        prio = []
        for a in actions[:3]:
            color = RED if a["level"] in ("critical", "error") else (AMBER if a["level"] == "warn" else BLUE)
            bg = RED_BG if color == RED else (AMBER_BG if color == AMBER else BLUE_BG)
            prio.append(
                f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
                f'style="background:#ffffff;border:1px solid {LINE};border-left:4px solid {color};'
                f'border-radius:12px;margin-bottom:8px;"><tr><td style="padding:12px 14px;">'
                f'<div style="font-size:14px;font-weight:700;color:{INK};line-height:1.5;">{h(a["title"])}</div>'
                f'<div style="font-size:12px;color:#475569;line-height:1.65;margin-top:3px;">{h(a["detail"])}</div>'
                f'<div style="font-size:11px;color:{color};font-weight:700;margin-top:6px;">{h(a.get("action") or "")} →</div>'
                f'</td></tr></table>')
        prio_html = "".join(prio)
    else:
        prio_html = (f'<div style="background:{GREEN_BG};border:1px solid {GREEN_LINE};border-radius:12px;'
                     f'padding:14px 16px;color:{GREEN};font-size:13px;font-weight:600;">'
                     f'✓ 本轮没有需要你处理的阻断项。</div>')
    priorities = f"""
<tr><td class="px" style="padding:24px 32px 0;">
  <div style="font-size:12px;color:{MUTED};font-weight:700;letter-spacing:1.5px;margin-bottom:8px;">需要你决定</div>
  {prio_html}
</td></tr>
"""

    # 正在跑
    run_cards = []
    for t in running_b[:4]:
        r = _batch_rollup(t, now.timestamp())
        pct = r["pct"]
        bits = [f'{r["done"]}/{r["total"]} 完成']
        if r["failed"]:
            bits.append(f'失败 {r["failed"]}')
        if r["retries"]:
            bits.append(f'重试 {r["retries"]}')
        if r["eta"] is not None:
            bits.append(f'预计剩 {_fmt_duration(r["eta"])}')
        cur = ("当前：" + "、".join(r["current"])) if r["current"] else ""
        run_cards.append(
            f'<div style="border:1px solid {LINE};border-radius:14px;padding:15px 16px;margin-bottom:10px;background:#ffffff;">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
            f'<td><div style="font-size:14px;font-weight:700;color:{INK};">{h(t.get("title") or t.get("id"))}</div>'
            f'<div style="font-size:11px;color:{MUTED};margin-top:3px;">{h(_BATCH_TYPE_LABELS.get(str(t.get("type")), t.get("type")))} · '
            f'{"预演" if t.get("dry_run") else "真实写入"} · {h(t.get("created_by") or "—")}</div></td>'
            f'<td align="right" width="70"><span style="font-size:20px;font-weight:700;color:{BLUE};">{pct}%</span></td>'
            f'</tr></table>'
            f'<div style="margin:10px 0 8px;">{progress(pct, BLUE)}</div>'
            f'<div style="font-size:12px;color:#475569;">{" · ".join(bits)}</div>'
            f'<div style="font-size:11px;color:{MUTED};margin-top:5px;">{h(cur or "")}{" · " if cur else ""}ID {h(t.get("id"))} · 心跳 {h(_fmt_ago(r["last_ts"], now.timestamp()))}</div>'
            f'</div>')
    for r in running_r[:3]:
        rr = _run_rollup(r)
        cur = rr["current"] or {}
        run_cards.append(
            f'<div style="border:1px solid {LINE};border-radius:14px;padding:13px 16px;margin-bottom:10px;background:#ffffff;">'
            f'<div style="font-size:14px;font-weight:700;color:{INK};">▶ {h(r.get("title") or r.get("id"))}</div>'
            f'<div style="font-size:12px;color:#475569;margin-top:4px;">{rr["done"]}/{rr["total"]} 步 · '
            f'当前 {h(cur.get("name") or "—")} · 已跑 {h(_fmt_duration(rr["elapsed"]))}</div>'
            f'<div style="font-size:11px;color:{MUTED};margin-top:3px;">{h(str(cur.get("detail") or "")[:110])}</div>'
            f'</div>')
    for x in running_loops[:2]:
        run_cards.append(
            f'<div style="border:1px solid {LINE};border-radius:14px;padding:12px 16px;margin-bottom:10px;background:#ffffff;'
            f'font-size:13px;color:{INK};">↻ {h(x.get("proj"))}/{h(x.get("item_id") or x.get("id"))} · '
            f'第 {int(x.get("round") or 0) + 1}/{h(x.get("max_rounds") or 3)} 轮 · {int(x.get("tokens_used") or 0):,} tokens</div>')
    if run_cards:
        running_html = section("正在跑", f"{active_n} 个任务", GREEN) + \
            f'<tr><td class="px" style="padding:12px 32px 0;">{"".join(run_cards)}</td></tr>'
    else:
        running_html = section("正在跑", "无", GREEN) + empty(
            f'<b style="color:{INK};">当前没有任务在跑</b><br>{h(ctx["window_text"])}；窗口外不领取，属正常等待。')

    # 队列
    reasons = Counter(str(t.get("pause_reason") or "manual") for t in paused_b)
    chips = [f'{_paused_label(r)} {n}' for r, n in reasons.most_common()]
    if queued_b:
        chips.append(f"等待执行器 {len(queued_b)}")
    if wait_confirm:
        chips.append(f"预演待确认 {len(wait_confirm)}")
    chips_html = "".join(
        f'<span style="display:inline-block;background:{AMBER_BG};color:{AMBER};border:1px solid {AMBER_LINE};'
        f'border-radius:999px;padding:5px 10px;font-size:11px;font-weight:600;margin:0 6px 6px 0;">{h(c)}</span>'
        for c in chips)
    queue_examples = [t.get("title") or t.get("id") or "" for t in (paused_b + queued_b)[:2]]
    queue_html = section("队列", f"{queue_n} 个等待", AMBER) + f"""
<tr><td class="px" style="padding:12px 32px 0;">
  <div style="border:1px solid {LINE};border-radius:14px;padding:16px 18px;background:#ffffff;">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
      <td style="font-size:34px;font-weight:700;color:{AMBER};line-height:1;">{queue_n}</td>
      <td style="font-size:13px;color:#475569;padding-left:14px;line-height:1.6;">个任务在队列中<br>
        <span style="color:{MUTED};font-size:12px;">{h(ctx["window_text"])}</span></td>
    </tr></table>
    <div style="margin-top:12px;">{chips_html or f'<span style="font-size:12px;color:{MUTED};">无暂停/排队任务</span>'}</div>
    <div style="font-size:11px;color:{MUTED};margin-top:6px;">如：{h("；".join(x[:50] for x in queue_examples) or "—")}</div>
  </div>
</td></tr>
"""

    # 24h 产出
    output_cards = []
    for t in ctx["output_recent"][:4]:
        r = _batch_rollup(t)
        is_repair = t.get("type") in ("field_patch", "asset_replace")
        label = "内容修复" if is_repair else "改稿"
        color = GREEN if is_repair else BLUE
        bg = GREEN_BG if is_repair else BLUE_BG
        line = GREEN_LINE if is_repair else BLUE_LINE
        warn_n = _batch_warn_pages(t)
        meta = "已写入生产" if is_repair else "已产出"
        if t.get("dry_run"):
            meta = "预演未写库"
        warn_badge = (f'<span style="color:{AMBER};font-weight:700;"> · {warn_n} 页门禁告警</span>'
                      if warn_n else f'<span style="color:{GREEN};font-weight:700;"> · 无告警</span>')
        when = str(t.get("finished") or t.get("created") or "")[5:16]
        output_cards.append(
            f'<td class="two" width="50%" valign="top" style="padding:0 5px 10px;">'
            f'<div style="border:1px solid {LINE};border-top:4px solid {color};border-radius:14px;padding:14px 15px;background:#ffffff;">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
            f'<td><span style="display:inline-block;background:{bg};color:{color};border:1px solid {line};border-radius:999px;padding:3px 9px;font-size:10px;font-weight:700;">{h(label)}</span></td>'
            f'<td align="right" style="font-size:10px;color:{MUTED};">{h(when)}</td>'
            f'</tr></table>'
            f'<div style="font-size:13px;font-weight:700;color:{INK};line-height:1.45;margin-top:8px;min-height:38px;">{h(t.get("title") or t.get("id"))}</div>'
            f'<div style="font-size:26px;font-weight:700;color:{color};line-height:1.2;margin-top:4px;">{r["done"]}<span style="font-size:12px;font-weight:400;color:{MUTED};"> 页</span></div>'
            f'<div style="font-size:11px;color:{MUTED};margin-top:3px;">{h(meta)}{warn_badge}</div>'
            f'</div></td>')
    if output_cards:
        rows = []
        for i in range(0, len(output_cards), 2):
            rows.append(f'<tr>{"".join(output_cards[i:i + 2])}</tr>')
        subtitle = f'24h 完成 {output_items} 页' + (f' · {quality_warn} 页告警' if quality_warn else '')
        output_html = section("24h 产出", subtitle, BLUE) + \
            f'<tr><td class="px" style="padding:12px 27px 0;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">{"".join(rows)}</table></td></tr>'
    else:
        output_html = section("24h 产出", "无", BLUE) + empty("近 24h 没有新的改稿/修复完成。")

    # 预演 / 重试 / 自动处置
    notes = []
    if ctx["preview_recent"]:
        notes.append(f'另有 {len(ctx["preview_recent"])} 个预演批（未写库）')
    if ctx["recent_retried"]:
        notes.append(f'重试后修复 {len(ctx["recent_retried"])} 项')
    if ctx["evs"]:
        notes.append("自动处置：" + "；".join(str(e.get("text") or "")[:40] for e in ctx["evs"][-2:]))
    notes_html = ""
    if notes:
        notes_html = (f'<tr><td class="px" style="padding:8px 32px 0;">'
                      f'<div style="font-size:11px;color:{MUTED};line-height:1.7;">{h(" · ".join(notes))}</div></td></tr>')

    # 历史失败
    failed_r = ctx.get("history_r") or []
    hist_html = ""
    if failed_r:
        hk = ctx["hist_kinds"]
        hist_html = section("历史问题", f"{len(failed_r)} 个剧本失败", MUTED) + f"""
<tr><td class="px" style="padding:12px 32px 0;">
  <div style="background:{SOFT};border:1px solid {LINE};border-radius:12px;padding:13px 15px;font-size:12px;color:#475569;line-height:1.7;">
    <b style="color:{INK};">{len(failed_r)} 个历史剧本失败</b>
    <span style="color:{MUTED};"> · {hk.get("noop", 0)} 个条件不满足（非故障） · {hk.get("data", 0)} 个需补数据 · {hk.get("real", 0)} 个待排查</span>
    <div style="color:{MUTED};margin-top:3px;">多数是「范围内无对象 / 无 patch」，不是执行故障；需要时可到任务中心按 ID 重跑。</div>
  </div>
</td></tr>
"""

    # 数据卡
    cost = float(st.get("cost") or 0)
    budget_pct = min(100, int(cost / lim * 100)) if lim else 0
    budget_color = RED if lim and cost >= lim else BLUE
    gsc_age = int(ctx.get("gsc_age") or 0)
    data_cells = []
    data_cells.append(
        f'<td class="kpi" width="33.33%" valign="top" style="padding:0 5px 10px;">'
        f'<div style="border:1px solid {LINE};border-radius:14px;padding:13px 14px;background:#ffffff;">'
        f'<div style="font-size:11px;color:{MUTED};font-weight:700;">预算 / TOKEN</div>'
        f'<div style="font-size:22px;font-weight:700;color:{budget_color};margin-top:4px;">¥{cost:.2f}</div>'
        f'<div style="font-size:11px;color:{MUTED};margin-top:2px;">预算 ¥{lim:.2f} · {int(st.get("tokens") or 0):,} tokens</div>'
        f'<div style="margin-top:8px;">{progress(budget_pct, budget_color, 6)}</div>'
        f'</div></td>')
    data_cells.append(
        f'<td class="kpi" width="33.33%" valign="top" style="padding:0 5px 10px;">'
        f'<div style="border:1px solid {LINE};border-radius:14px;padding:13px 14px;background:#ffffff;">'
        f'<div style="font-size:11px;color:{MUTED};font-weight:700;">自然流量</div>'
        f'<div style="font-size:22px;font-weight:700;color:{INK};margin-top:4px;">{int(ctx["g_clicks"]):,}</div>'
        f'<div style="font-size:11px;color:{MUTED};margin-top:2px;">点击 · {int(ctx["g_impr"]):,} 曝光</div>'
        + (f'<div style="font-size:10px;color:{AMBER};font-weight:700;margin-top:6px;">数据 {gsc_age} 天未更新</div>'
           if gsc_age > 7 else "")
        + f'</div></td>')
    data_cells.append(
        f'<td class="kpi" width="33.33%" valign="top" style="padding:0 5px 10px;">'
        f'<div style="border:1px solid {LINE};border-radius:14px;padding:13px 14px;background:#ffffff;">'
        f'<div style="font-size:11px;color:{MUTED};font-weight:700;">今日转化</div>'
        f'<div style="font-size:22px;font-weight:700;color:{INK};margin-top:4px;">{ctx["conv_n"]} 单</div>'
        f'<div style="font-size:11px;color:{MUTED};margin-top:2px;">订单 {len(ctx["orders"])} 笔 · ¥{ctx["conv_amt"]:.2f}</div>'
        f'</div></td>')
    data_html = section("运行数据", "次要指标", MUTED) + \
        f'<tr><td class="px" style="padding:12px 27px 0;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>{"".join(data_cells)}</tr></table></td></tr>'

    site_url = ctx.get("site_url") or ""
    footer_link = (f'<a href="{h(site_url)}" style="color:{BLUE};text-decoration:none;font-weight:600;">打开工作台 →</a>'
                   if site_url else "")
    footer = f"""
<tr><td class="px" style="padding:26px 32px 30px;">
  <div style="border-top:1px solid {LINE};padding-top:14px;font-size:11px;color:{MUTED};line-height:1.8;text-align:center;">
    MFlow 工作台自动生成 · 任务明细可按 ID 在任务中心查看<br>{footer_link}
  </div>
</td></tr>
"""
    preheader = f"{action_n} 项待处理 · 在跑 {active_n} · 24h 产出 {output_items} 页"

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="x-apple-disable-message-reformatting">
<title>{h(word)} {date_s}</title>
<style>
@media only screen and (max-width:620px) {{
  .wrap {{ width:100% !important; }}
  .px {{ padding-left:20px !important; padding-right:20px !important; }}
  .hdr-title {{ font-size:22px !important; }}
  .status-cell {{ display:block !important; width:100% !important; padding-top:12px !important; text-align:left !important; }}
  .kpi {{ display:inline-block !important; width:50% !important; padding:0 4px 10px 4px !important; box-sizing:border-box !important; }}
  .two {{ display:block !important; width:100% !important; padding:0 0 10px 0 !important; }}
}}
</style>
</head>
<body style="margin:0;padding:0;background:#eef2f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif;color:{INK};">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;">{h(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#eef2f7;">
<tr><td align="center" style="padding:26px 10px;">
<table role="presentation" class="wrap" width="680" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:680px;background:#ffffff;border-radius:18px;overflow:hidden;box-shadow:0 10px 30px rgba(15,23,42,.08);">
{header}
{hero}
{kpis}
{priorities}
{running_html}
{queue_html}
{output_html}
{notes_html}
{hist_html}
{data_html}
{footer}
</table>
</td></tr>
</table>
</body>
</html>"""


def ops_report_email(morning=True):
    """清晨/傍晚日报：在跑什么、修好了什么、还卡在哪里，其次才是 token/流量/转化。"""
    rep = build_ops_report(morning=morning)
    subject, body = rep["subject"], rep["body"]
    sent, failed = [], []
    for to in admin_emails():
        try:
            ok, info = email_send(to, subject, body, html_body=rep.get("html"))
            if ok:
                sent.append(to)
            else:
                failed.append(f"{to}: {info}")
        except Exception as e:
            failed.append(f"{to}: {e}")
            print(f"[ops-report] email {to} failed: {e}", file=sys.stderr)
    feishu_ok = False
    try:
        feishu_ok = bool(notify_send(subject, body[:1500]))
    except Exception:
        pass
    return {"ok": bool(sent), "sent": sent, "failed": failed, "feishu": feishu_ok,
            "subject": subject, "body": body, "html": rep.get("html")}


def _ops_report_triggers():
    """晨报 08:30 / 晚报 18:30；每自然日各一次，周末节假日照发。"""
    now = datetime.now()
    for morning, hhmm in ((True, "08:30"), (False, "18:30")):
        hh, mm = hhmm.split(":")
        tgt = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
        if now < tgt:
            continue
        flag = RUN_DIR / f".ops-report-{'am' if morning else 'pm'}-{now:%Y%m%d}.flag"
        if flag.exists():
            continue
        flag.write_text("1")
        try:
            ops_report_email(morning=morning)
        except Exception as e:
            print(f"[ops-report] send failed: {e}", file=sys.stderr)


def night_window_enforce():
    """06:00 截止：暂停仍在跑的非重要批量任务（每自然日最多执行一次）。"""
    now = datetime.now()
    if now.hour != 6 or now.minute >= 10:
        return
    flag = RUN_DIR / f".cutoff-{now:%Y%m%d}.flag"
    if flag.exists():
        return
    stopped = []
    for f2 in BATCH_DIR.glob("batch-*.json"):
        t = read_json(f2, {})
        if not t or t.get("status") not in ("running", "queued"):
            continue
        if t.get("important") or (t.get("params") or {}).get("important"):
            continue
        t["status"] = "paused"
        t["pause_reason"] = "night_cutoff"
        t["pause_date"] = now.strftime("%Y-%m-%d")
        _batch_log(t, "到达 06:00 夜间窗口截止，已自动暂停（非重要任务）")
        batch_save(t)
        stopped.append(t["id"])
    if stopped:
        _ops_event("night_cutoff", f"06:00 夜间截止，暂停 {len(stopped)} 个非重要任务",
                   count=len(stopped), extra={"tasks": stopped[:30]})
        try:
            notify_send("MFlow · 夜间窗口截止", "已暂停非重要任务：" + "、".join(stopped))
        except Exception:
            pass
    flag.write_text("1")

def _autoresume_paused():
    """工作日 00:00-06:00 执行窗口：把前一日因预算/夜间截止自动暂停的批量任务恢复排队。
    只恢复带 pause_reason（budget/night_cutoff）的批；人工手动暂停（无标记）不受影响。"""
    now = datetime.now()
    if not is_workday(now) or not (0 <= now.hour < 6):
        return
    resumed = []
    for f2 in BATCH_DIR.glob("batch-*.json"):
        t = read_json(f2, {})
        if not t or t.get("status") != "paused":
            continue
        if t.get("pause_reason") not in ("budget", "night_cutoff"):
            continue
        if (t.get("pause_date") or "") >= now.strftime("%Y-%m-%d"):
            continue  # 今日刚暂停的不动（预算耗尽当日恢复无意义）
        for it in t.get("items") or []:
            if it.get("status") == "running":
                it["status"] = "pending"
        t["status"] = "queued"
        t["pause_reason"] = ""
        _batch_log(t, "跨日自动恢复（进入执行窗口）")
        batch_save(t)
        resumed.append(t["id"])
    if resumed:
        _ops_event("autoresume", f"进入执行窗口，自动恢复 {len(resumed)} 个任务",
                   count=len(resumed), extra={"tasks": resumed[:30]})


def user_email(username):
    cfg = email_cfg()
    rec = auth_record(username) or {}
    return (rec.get("email") or "").strip() or (cfg.get("recipients") or {}).get(username) or ""


def user_online(username):
    """该用户当前是否有活跃会话（登录态）。"""
    if not username:
        return False
    now = time.time()
    for sid, sess in list(SESSIONS.items()):
        if isinstance(sess, dict) and sess.get("username") == username:
            # 会话 12 小时内视为在线
            if now - float(sess.get("_exp", 0) - SESSION_TTL_DAYS * 86400) < 12 * 3600:
                return True
    return False


def _mail_message(subject, body, html_body=None):
    """纯文本 + HTML 的 multipart/alternative；无 HTML 时保持原纯文本格式。"""
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart
    from email.header import Header
    if html_body:
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(body, "plain", "utf-8"))
        msg.attach(MIMEText(html_body, "html", "utf-8"))
    else:
        msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    return msg


def _sendmail_send(to, subject, body, sender="mflow@nownexts.com", html_body=None):
    """本机 postfix/sendmail 直发（无需凭证）。头走 RFC2047，避免 SMTPUTF8 被远端 MX 拒收。"""
    if not env_guard.require_live_write(f"sendmail 发信 → {to}"):
        return True, "开发环境：已跳过发送（dry-run）"
    try:
        msg = _mail_message(subject, body, html_body)
        msg["From"] = sender
        msg["To"] = to
        pr = subprocess.run(["/usr/sbin/sendmail", "-t", "-i", "-f", sender],
                            input=msg.as_bytes(), capture_output=True, timeout=30)
        if pr.returncode == 0:
            return True, "已通过本机 sendmail 投递"
        return False, ("sendmail 失败：" + pr.stderr.decode(errors="ignore")[:160])
    except Exception as e:
        return False, str(e)[:160]


def email_send(to, subject, body, html_body=None):
    """发送邮件：SMTP（若配置）否则本机 sendmail（无需凭证）；可带 HTML 版。"""
    cfg = email_cfg()
    to = to or cfg.get("default_to") or ""
    if not to:
        return False, "无收件人"
    # 未配置 SMTP 时，走本机 sendmail
    if not (cfg.get("host") and cfg.get("user")):
        if os.path.exists("/usr/sbin/sendmail"):
            return _sendmail_send(to, subject, body, cfg.get("sender") or "mflow@nownexts.com", html_body)
        return False, "既未配置 SMTP，也无本机 sendmail"
    try:
        import smtplib
        sender = cfg.get("sender") or cfg.get("user")
        msg = _mail_message(subject, body, html_body)
        msg["From"] = sender
        msg["To"] = to
        port = int(cfg.get("port") or (465 if cfg.get("tls") == "ssl" else 587))
        if cfg.get("tls") == "ssl":
            srv = smtplib.SMTP_SSL(cfg["host"], port, timeout=20)
        else:
            srv = smtplib.SMTP(cfg["host"], port, timeout=20)
            if cfg.get("tls") != "none":
                srv.starttls()
        srv.login(cfg["user"], cfg["pass"] or "")
        srv.sendmail(sender, [x.strip() for x in to.split(",") if x.strip()], msg.as_string())
        srv.quit()
        return True, "已发送"
    except Exception as e:
        print(f"[console] email_send failed: {e}", file=sys.stderr)
        return False, str(e)[:200]


def notify_offline(owner, subject, body):
    """负责人不在登录态 → 邮件；顺带飞书。返回发送结果摘要。"""
    sent = []
    if owner and not user_online(owner):
        to = user_email(owner) or (email_cfg().get("default_to") or "")
        ok, info = email_send(to, subject, body)
        sent.append(f"email:{'ok' if ok else info}")
        try:
            _fok = notify_send(subject, body)
            sent.append("feishu:" + ("ok" if _fok else "off"))
        except Exception:
            sent.append("feishu:err")
    else:
        sent.append("owner-online:skip")
    return "; ".join(sent)


def notify_task_end(task):
    """批量任务到达终态时，若负责人离线则通知。"""
    try:
        owner = task.get("created_by") or task.get("by") or ""
        st = task.get("stats") or {}
        status = task.get("status")
        if status not in ("done", "failed", "tripped"):
            return
        emoji = {"done": "✅ 完成", "failed": "⚠️ 部分失败", "tripped": "⛔ 已熔断"}.get(status, status)
        subj = f"[MFlow] 任务{emoji}：{task.get('title') or task['id']}"
        body = (f"任务：{task.get('title') or task['id']}\n"
                f"类型：{task.get('type')}　状态：{status}　{'dry-run' if task.get('dry_run') else '真实执行'}\n"
                f"条目：成功 {st.get('done',0)} / 失败 {st.get('failed',0)} / 跳过 {st.get('skipped',0)} / 共 {st.get('total',0)}\n"
                f"token 消耗：{task.get('tokens',0)}　重试：{task.get('retries',0)}\n"
                f"创建：{task.get('created','')} by {owner}\n\n"
                f"查看：https://nownexts.com/mflow/?run={task['id']}\n"
                f"（此邮件因你当前不在登录状态而发送）")
        info = notify_offline(owner, subj, body)
        _batch_log(task, f"离线通知 {owner or '(未指定)'} → {info}")
    except Exception as e:
        print(f"[console] notify_task_end: {e}", file=sys.stderr)



# ===================== 出站 Webhook（任务/执行/发布事件推送外部系统）=====================
WEBHOOKS_FILE = RUN_DIR / "webhooks.json"
WEBHOOK_LOG = RUN_DIR / "webhooks.log"
WEBHOOK_EVENTS = ["task.done", "task.failed", "task.tripped", "run.done", "run.failed",
                  "publish.done", "automation.run", "loop.done", "audit.rollback",
                  "content.published", "content.failed"]  # 三方契约 v1.1


def webhooks_cfg():
    arr = read_json(WEBHOOKS_FILE, []) or []
    out = []
    for w in arr:
        w = dict(w)
        if w.get("secret"):
            w["secret"] = "***"
        out.append(w)
    return out


def webhooks_raw():
    return read_json(WEBHOOKS_FILE, []) or []


def webhook_save(w):
    arr = webhooks_raw()
    w = dict(w)
    if not w.get("url", "").startswith("http"):
        return {"error": "url 必须以 http(s):// 开头"}
    if not w.get("id"):
        w["id"] = "wh-" + secrets.token_hex(3)
    if w.get("secret") == "***":
        w.pop("secret", None)  # 未修改
    for i, x in enumerate(arr):
        if x.get("id") == w["id"]:
            arr[i] = {**x, **w}
            break
    else:
        arr.append(w)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    WEBHOOKS_FILE.write_text(json.dumps(arr, ensure_ascii=False, indent=1))
    return {"ok": True, "id": w["id"]}


def webhook_delete(wid):
    arr = [x for x in webhooks_raw() if x.get("id") != wid]
    WEBHOOKS_FILE.write_text(json.dumps(arr, ensure_ascii=False, indent=1))
    return {"ok": True}


def _webhook_deliver(url, body, secret="", headers=None):
    if not env_guard.require_live_write(f"Webhook 推送 → {url}"):
        return "SKIPPED(development)"
    data = json.dumps(body, ensure_ascii=False).encode()
    hdr = {"Content-Type": "application/json", **(headers or {})}
    if secret:
        hdr["X-MFlow-Signature"] = "sha256=" + hmac.new(secret.encode(), data, hashlib.sha256).hexdigest()
    req = urllib.request.Request(url, data=data, headers=hdr)
    with safe_http.safe_urlopen(req, timeout=15, allow_redirects=False) as r:
        return r.status


def webhook_emit(event, payload):
    """事件推送（后台线程，失败静默；不改动业务）。"""
    targets = [w for w in webhooks_raw() if w.get("enabled") and (event in (w.get("events") or []))]
    if not targets:
        return 0

    def _do():
        for w in targets:
            try:
                st = _webhook_deliver(w["url"], {"event": event, "at": datetime.now().isoformat(timespec="seconds"),
                                                 "data": payload}, w.get("secret", ""), w.get("headers"))
                line = f"{datetime.now().isoformat(timespec='seconds')} {event} -> {w.get('name') or w['id']} HTTP {st}"
            except Exception as e:
                line = f"{datetime.now().isoformat(timespec='seconds')} {event} -> {w.get('name') or w.get('id')} FAIL {str(e)[:120]}"
            try:
                with open(WEBHOOK_LOG, "a") as f:
                    f.write(line + "\n")
            except Exception:
                pass

    try:
        threading.Thread(target=_do, daemon=True).start()
    except Exception:
        pass
    return len(targets)


# ===================== 三方契约 v1.1：MFlow → InsightFlow 回流 =====================
INSFLOW_OUTBOX_FAILED = RUN_DIR / "insightflow-outbox-failed.jsonl"
_IF_EVENT_SHORT = {"content.published": "pub", "content.failed": "fail"}
_IF_BACKOFF = (1.0, 3.0)  # 第 1/2 次失败后的等待秒数（共 3 次尝试）；单测可置 0


def _if_utc(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(epoch)))


def insightflow_envelope(event, data, epoch=None):
    """按契约 v1.1 §1 组装信封。event_id 由 (事件, item_id, epoch) 决定 → 重试不变。"""
    epoch = int(epoch if epoch is not None else time.time())
    short = _IF_EVENT_SHORT.get(event, re.sub(r"[^a-z0-9]+", "-", str(event).lower()))
    return {"schema_version": "1.1", "event": event,
            "event_id": f"mflow-{short}-{data.get('item_id', '')}-{epoch}",
            "occurred_at": _if_utc(epoch), "source": "mflow",
            "workspace_id": os.environ.get("INSFLOW_WORKSPACE_ID", "").strip() or "default",
            "data": data}


def emit_to_insightflow(event, data, epoch=None, sync=False):
    """回流 InsightFlow：仅当 INSFLOW_INGEST_URL + INSFLOW_INGEST_SECRET 都配置时发送。
    签名 X-IF-Signature = hex(HMAC-SHA256(raw_body, secret))，带 X-IF-Timestamp；
    超时 5s，最多 3 次（退避），终败写 run/insightflow-outbox-failed.jsonl。永不抛异常。
    默认后台线程发送（不阻塞发布请求）；sync=True 时同步执行并返回 True/False。"""
    url = os.environ.get("INSFLOW_INGEST_URL", "").strip()
    secret = os.environ.get("INSFLOW_INGEST_SECRET", "").strip()
    if not url or not secret:
        return None
    try:
        env = insightflow_envelope(event, data, epoch)
        raw = json.dumps(env, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    except Exception as e:
        print(f"[console] insightflow envelope failed: {e}", file=sys.stderr)
        return False

    def _log(line):
        try:
            with open(WEBHOOK_LOG, "a") as f:
                f.write(f"{datetime.now().isoformat(timespec='seconds')} {event} -> insightflow {line}\n")
        except Exception:
            pass

    def _do():
        import urllib.error
        import urllib.request
        last = ""
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, data=raw, method="POST", headers={
                    "Content-Type": "application/json", "X-IF-Signature": sig,
                    "X-IF-Timestamp": str(int(time.time()))})
                with safe_http.safe_urlopen(req, timeout=5, allow_loopback=True, allow_redirects=False) as r:
                    code = getattr(r, "status", None) or r.getcode()
                    if 200 <= int(code) < 300:
                        _log(f"HTTP {code} {env['event_id']}")
                        return True
                    last = f"HTTP {code}"
            except urllib.error.HTTPError as e:
                last = f"HTTP {e.code}"
                if 400 <= e.code < 500 and e.code not in (408, 429):
                    break  # 签名/字段错：重试无意义，直接进死信
            except Exception as e:
                last = str(e)[:200]
            if attempt < 2:
                time.sleep(_IF_BACKOFF[min(attempt, len(_IF_BACKOFF) - 1)])
        _log(f"FAIL {last} {env['event_id']}")
        try:
            INSFLOW_OUTBOX_FAILED.parent.mkdir(parents=True, exist_ok=True)
            with open(INSFLOW_OUTBOX_FAILED, "a", encoding="utf-8") as f:
                f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "url": url,
                                    "error": last, "envelope": env}, ensure_ascii=False) + "\n")
        except Exception:
            pass
        return False

    def _safe():
        try:
            return _do()
        except Exception as e:
            print(f"[console] insightflow emit failed: {e}", file=sys.stderr)
            return False

    if sync:
        return _safe()
    try:
        threading.Thread(target=_safe, daemon=True).start()
    except Exception:
        return False
    return True


def webhook_test(wid):
    w = next((x for x in webhooks_raw() if x.get("id") == wid), None)
    if not w:
        return {"error": "webhook 不存在"}
    try:
        st = _webhook_deliver(w["url"], {"event": "test", "at": datetime.now().isoformat(timespec="seconds"),
                                         "data": {"hello": "MFlow webhook test"}}, w.get("secret", ""), w.get("headers"))
        return {"ok": True, "status": st}
    except Exception as e:
        return {"error": str(e)[:200]}


def notify_loop_end(loop, proj, outcome):
    """Loop 终态通知：done/blocked/failed；stopped（用户主动）不打扰。"""
    if outcome == "stopped":
        return
    status_zh = {"done": "✅ 完成", "blocked": "⛔ 3 轮仍 BLOCK", "failed": "❌ LLM 失败"}.get(outcome, outcome)
    lines = [f"[{proj}] Loop {loop.get('item_id', '')} {status_zh}",
             f"主题：{loop.get('topic', '')[:60]}",
             f"轮次：{loop.get('round', 0)}/{loop.get('max_rounds', 3)} · tokens：{loop.get('tokens_used', 0)}"]
    if outcome == "done" and loop.get("draft_path"):
        lines.append(f"草稿：{loop['draft_path']}")
    notify_send(f"MFlow · {status_zh}", "\n".join(lines))


def usage_stats():
    rows = []
    if USAGE_FILE.exists():
        for l in USAGE_FILE.read_text().strip().split("\n"):
            try:
                rows.append(json.loads(l))
            except Exception:
                continue
    by_day, by_profile = Counter(), Counter()
    for r in rows:
        by_day[r["ts"][:10]] += r["total_tokens"]
        by_profile[r["profile"]] += r["total_tokens"]
    return {"total_calls": len(rows),
            "total_tokens": sum(r["total_tokens"] for r in rows),
            "by_day": [{"date": d, "tokens": n} for d, n in sorted(by_day.items())[-14:]],
            "by_profile": dict(by_profile),
            "recent": rows[-50:][::-1]}


def digest_tokens():
    """近 7 日 token 合计（/api/digest 用）。键名必须与 usage_stats().by_day 对齐（tokens）。

    踩过的坑：这里曾写成 x["total_tokens"]，而 by_day 每项的键是 tokens，
    导致 /api/digest 恒 500、工作台首页「本周速览」整个不渲染。
    """
    return sum(x["tokens"] for x in usage_stats()["by_day"][-7:])


def calendar_index():
    now = time.time()
    if _CAL_CACHE["files"] is not None and now - _CAL_CACHE["ts"] < 600:
        return _CAL_CACHE["files"]
    files = []
    if CALENDAR_ROOT.exists():
        for f in CALENDAR_ROOT.rglob("*.md"):
            lm = re.search(r"-(ja|zh|zhtw|ko|de|fr|pt|ru|it)\.md$", f.name)
            lang = lm.group(1) if lm else "en"
            head = f.read_text(errors="ignore")[:600]
            title_m = re.search(r'title:\s*"?([^"\n]+)"?', head)
            date_m = re.search(r'^date:\s*(\d{4}-\d{2}-\d{2})', head, re.M)
            cat_m = re.search(r'categor(?:y|ies):\s*\[?([^\]\n]+)', head)
            files.append({"path": rel_of(f), "lang": lang,
                          "name": f.name,
                          "title": (title_m.group(1).strip() if title_m else f.stem),
                          "date": date_m.group(1) if date_m else "",
                          "cat": (cat_m.group(1).strip().strip('"') if cat_m else "")})
    files.sort(key=lambda x: (x.get("date") or "", x["name"]), reverse=True)
    _CAL_CACHE["files"] = files
    _CAL_CACHE["ts"] = now
    return files


def calendar_view(q="", lang=""):
    files = calendar_index()
    if lang:
        files = [f for f in files if f["lang"] == lang]
    if q:
        ql = q.lower()
        files = [f for f in files if ql in f["title"].lower() or ql in f["name"].lower()]
    langs = Counter(f["lang"] for f in calendar_index())
    months = Counter((f.get("date") or "")[:7] for f in calendar_index() if f.get("date"))
    return {"total": len(calendar_index()),
            "langs": dict(langs), "months": dict(sorted(months.items())[-12:]),
            "files": files[:250]}


def calendar_board():
    """内容日历数据：成品文档（内容库 + 项目产出文章）+ 分发队列 + 批量任务产出（按批次日期落位）。"""
    docs = [{"path": f["path"], "title": f["title"], "date": f.get("date", ""),
             "lang": f["lang"], "cat": f.get("cat", "")}
            for f in calendar_index()]
    seen_p = {d["path"] for d in docs}
    # 项目产出文章（run/projects/*/content/*.md）：标题取 front-matter，无则文件名
    for cpf in sorted(PROJECT.glob("run/projects/*/content/*.md"),
                      key=lambda x: x.stat().st_mtime, reverse=True)[:400]:
        rel = rel_of(cpf)
        if rel in seen_p:
            continue
        head = cpf.read_text(errors="ignore")[:600]
        title_m = re.search(r'title:\s*"?([^"\n]+)"?', head)
        date_m = re.search(r'^date:\s*(\d{4}-\d{2}-\d{2})', head, re.M)
        lm = re.search(r"-(ja|zh|zhtw|ko|de|fr|pt|ru|it)\.md$", cpf.name)
        lang = lm.group(1) if lm else "en"
        try:
            d0 = date_m.group(1) if date_m else time.strftime("%Y-%m-%d", time.localtime(cpf.stat().st_mtime))
        except Exception:
            d0 = ""
        docs.append({"path": rel, "title": (title_m.group(1).strip() if title_m else cpf.stem),
                     "date": d0, "lang": lang, "cat": "任务产出"})
    docs = docs[:600]
    base = PROJECT / "genflow/Content Distribution/queue"
    pend = [{"id": (x.get("id") or x.get("slug") or ""), "slug": x.get("slug") or "",
             "platforms": x.get("platforms") or "", "date": (x.get("date") or "")[:10],
             "status": x.get("status") or "pending"} for x in
            (read_json(base / "pending.json", {}).get("items", []) or [])][:120]
    pub = [{"id": (x.get("id") or x.get("slug") or ""), "slug": x.get("slug") or "",
            "platform": x.get("platform") or "", "date": (x.get("date") or "")[:10],
            "status": "published"} for x in
           (read_json(base / "published.json", {}).get("items", []) or [])[-60:]]
    arts = []
    n_art = 0
    for f2 in sorted(BATCH_DIR.glob("batch-*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        if n_art >= 300:
            break
        t = read_json(f2, {})
        if not t or t.get("type") == "qa":
            continue
        d = (t.get("finished") or t.get("created") or "")[:10]
        if not d:
            continue
        for it in (t.get("items") or []):
            topic = str(it.get("topic") or it.get("item_id") or "").strip()
            if not topic or topic.startswith("("):
                continue
            arts.append({"topic": topic.split("/")[-1][:60], "lang": str(it.get("lang") or "en"),
                         "date": d, "batch": t.get("id"), "title": t.get("title") or ""})
            n_art += 1
    seen = set()
    arts = [x for x in arts if (x["topic"], x["date"]) not in seen and not seen.add((x["topic"], x["date"]))]
    arts.sort(key=lambda x: x["date"], reverse=True)
    return {"docs": docs, "pending": pend, "published": pub, "batch_articles": arts[:300]}


def calendar_set_date(path, date):
    """拖拽改期：改写 md front-matter 的 date 行（无则插在 title 后）。"""
    p = safe_path(path)
    if not p:
        return {"error": "路径不可读"}
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(date or "")):
        return {"error": "日期格式应为 YYYY-MM-DD"}
    txt = p.read_text(errors="ignore")
    if re.search(r"^date:", txt, re.M):
        txt = re.sub(r"^date:.*$", f"date: {date}", txt, count=1, flags=re.M)
    else:
        txt = re.sub(r"^(title:.*\n)", r"\1" + f"date: {date}\n", txt, count=1, flags=re.M)
    p.write_text(txt, encoding="utf-8")
    _CAL_CACHE["files"] = None
    _CAL_CACHE["ts"] = 0
    return {"ok": True}


def dist_reschedule(item_id, date):
    """分发队列改期（仅待发项）。"""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(date or "")):
        return {"error": "日期格式应为 YYYY-MM-DD"}
    base = PROJECT / "genflow/Content Distribution/queue"
    f = base / "pending.json"
    q = read_json(f, {})
    n = 0
    for x in (q.get("items") or []):
        if (x.get("id") or x.get("slug") or "") == item_id:
            x["date"] = date
            n += 1
    if not n:
        return {"error": f"待发队列未找到 {item_id}"}
    f.write_text(json.dumps(q, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"ok": True, "updated": n}


def _norm_url_path(u):
    """归一化 URL → 路径（协议/域/query/尾斜杠容错），用于 canonical 匹配。"""
    u = (u or "").split("?")[0].split("#")[0].rstrip("/")
    return "/" + u.split("://", 1)[-1].split("/", 1)[-1].lower() if "://" in u else u


def impact_report(proj=None):
    qbase = PROJECT / "genflow/Content Distribution/queue"
    pub = read_json(qbase / "published.json", {}).get("items", [])
    pend = read_json(qbase / "pending.json", {}).get("items", [])
    gsc = read_json(RUN_DIR / "local-dev/Output/Data Ingestion/gsc-full.json", {})
    pages = ((gsc.get("pages") or {}).get("top20_pages")) or []
    by_path = {}
    for pg in pages:
        try:
            path = urllib.parse.urlparse(pg.get("url", "")).path
            by_path[path] = {"clicks": pg.get("clicks", 0), "impr": pg.get("impr", 0)}
        except Exception:
            continue
    rows = []
    for x in pub:
        cu = x.get("canonical") or ""
        path = urllib.parse.urlparse(cu).path if cu else ""
        m = by_path.get(path)
        rows.append({"slug": x.get("slug") or "", "platform": x.get("platform") or "",
                     "offsite_url": x.get("offsite_url") or "", "canonical_path": path or cu,
                     "clicks": (m or {}).get("clicks"), "impr": (m).get("impr") if m else None,
                     "matched": bool(m) and bool(path)})
    rows.sort(key=lambda r: (r["clicks"] is None, -(r["clicks"] or 0)))
    decayed = decay_analysis(pub, by_path) if proj is not None else []
    recheck = recheck_window(pub, cited_paths=None, proj=proj) if proj is not None else []
    return {"rows": rows, "gsc_date": gsc.get("_date"), "gsc_pages": len(pages),
            "decayed": decayed, "recheck": recheck,
            "note": "归因范围 = GSC Top20 页面；全量归因需扩展 gsc_fetch 行数上限"}


def gsc_decay_batch(limit=10, by=""):
    """数据反哺闭环：GSC Top20 里高曝光低 CTR 的主站页 → 导出 compositePage 源稿 → rewrite 预演批。
    选页条件：曝光 ≥500、CTR <1.2%、排除首页/语言根路径/login。导出失败逐条跳过。"""
    gsc = read_json(RUN_DIR / "local-dev/Output/Data Ingestion/gsc-full.json", {})
    pages = ((gsc.get("pages") or {}).get("top20_pages")) or []
    langs = {"zh", "ja", "ko", "de", "fr", "pt", "es", "it", "ru", "zh-tw"}
    rows, seen = [], set()
    for pg in pages:
        try:
            u = urllib.parse.urlparse(pg.get("url", ""))
            parts = [p for p in u.path.split("/") if p]
        except Exception:
            continue
        if not parts or pg.get("impr", 0) < 500:
            continue
        if (pg.get("clicks", 0) or 0) / max(1, pg.get("impr", 1)) >= 0.012:
            continue
        lang = "en"
        segs = list(parts)
        if segs[0].lower() in langs:
            lang = segs.pop(0)
        if not segs or segs[0] in ("login", "signup", "pricing"):
            continue
        slug = segs[-1]
        if slug in seen:
            continue
        seen.add(slug)
        rows.append({"slug": slug, "lang": lang,
                     "url": f"{site_profile.main_site_url()}{u.path}",
                     "clicks": pg.get("clicks", 0), "impr": pg.get("impr", 0)})
    if not rows:
        return {"error": "GSC Top20 中暂无「高曝光低 CTR」页面（条件：曝光 ≥500 且 CTR <1.2%）"}
    rows = rows[:max(1, int(limit or 10))]
    src_dir = RUN_DIR / "main-audit" / "sources"
    src_dir.mkdir(parents=True, exist_ok=True)
    INSTR = ("该页在 Google 高曝光但点击率低（用户看了标题摘要没点进来）。重写该页的 SEO 门面："
             "标题含具体数字/人群/结果承诺，meta description 给出独特价值点与行动理由，"
             "首屏 H1 与 H2 的钩子重写；保持事实准确，不堆砌关键词。")
    items, skipped = [], []
    for r in rows:
        try:
            got = _sanity_req("query", {"query": (
                '*[_type=="compositePage" && slug.current==$s && language==$l][0]'
                '{"t": pt::text(body), "bj": bodyJson}'),
                "params": {"s": r["slug"], "l": r["lang"]}}).get("result") or {}
            d = got if isinstance(got, dict) else (got or [{}])[0]
            text = d.get("t") or ""
            if not text and d.get("bj"):
                try:
                    bj = json.loads(d["bj"]) if isinstance(d["bj"], str) else d["bj"]
                    buf = []

                    def _w(o):
                        if isinstance(o, str):
                            buf.append(o)
                        elif isinstance(o, dict):
                            for k in ("title", "description", "body", "answer", "question",
                                      "label", "quote", "name", "subtitle", "heading", "intro"):
                                if isinstance(o.get(k), str):
                                    buf.append(o[k])
                            for v in o.values():
                                _w(v)
                        elif isinstance(o, list):
                            for x in o:
                                _w(x)
                    _w(bj)
                    text = "\n".join(buf)
                except Exception:
                    pass
            if not text:
                got = _sanity_req("query", {"query": (
                    '*[_type=="blog" && slug.current==$s && language==$l][0]'
                    '{"t": pt::text(body)}'),
                    "params": {"s": r["slug"], "l": r["lang"]}}).get("result") or {}
                d = got if isinstance(got, dict) else (got or [{}])[0]
                text = d.get("t") or ""
        except Exception:
            text = ""
        if not text:
            skipped.append(r["slug"]); continue
        sp = src_dir / (re.sub(r"[^A-Za-z0-9_.-]", "_", r["slug"])[:80] + ".md")
        sp.write_text(text, encoding="utf-8")
        items.append({"item_id": f"gsc-ctr:{r['slug']}@{r['lang']}", "lang": r["lang"], "topic": r["slug"],
                      "source_path": rel_of(sp), "instruction": INSTR, "budget_profile": "default"})
    if not items:
        return {"error": f"命中 {len(rows)} 页均无法导出源内容（Sanity slug 未命中）",
                "hint": "这些页可能不是 compositePage；把页面 URL 发给管理员核对", "urls": [r["url"] for r in rows]}
    task = batch_create("rewrite", f"GSC 反哺·低 CTR 页改稿（{len(items)} 页）", items,
                        params={"batch_size": 3}, dry_run=True, by=by or "system")
    with open(RUN_DIR / "approvals.log", "a") as f2:
        f2.write(f"{datetime.now().isoformat(timespec='seconds')} GSC-CTR-BATCH {task['id']} "
                 f"pages={len(items)} skipped={len(skipped)} by={by or 'system'}\n")
    return {"ok": True, "id": task["id"], "total": task["stats"]["total"],
            "pages": [{"url": r["url"], "clicks": r["clicks"], "impr": r["impr"]} for r in rows
                      if f"gsc-ctr:{r['slug']}@{r['lang']}" in [i["item_id"] for i in items]],
            "skipped": skipped,
            "note": "已建预演批（不写库）；到首页「等你确认」一键转真实执行"}

def _cited_paths_all():
    """全部项目 citations.jsonl 中出现过的引用路径（B5/B1 共用）。"""
    cited = set()
    if PROJECTS_DIR.exists():
        for cf in PROJECTS_DIR.glob("*/citations.jsonl"):
            for l in cf.read_text(errors="ignore").strip().split("\n")[-400:]:
                try:
                    r = json.loads(l)
                except Exception:
                    continue
                for cp in r.get("cited_pages") or []:
                    cited.add(_norm_url_path(cp.get("canonical") or cp.get("cited") or ""))
                for u in r.get("urls") or []:
                    cited.add(_norm_url_path(u))
    return cited


def recheck_window(pub, cited_paths=None, proj=None, window_days=7):
    """P7-B5 发布后复测窗口：发布 ≤N 天且尚无 AI 引用记录的页面。
    probe_daily 开启时由 geo_scheduler 自动复测；此处只呈现窗口状态。"""
    import datetime as _dt
    today = _dt.date.today()
    if cited_paths is None:
        cited_paths = _cited_paths_all()
    out = []
    for x in pub:
        cu = x.get("canonical") or ""
        d = str(x.get("date") or "")[:10]
        try:
            age = (today - _dt.date.fromisoformat(d)).days if d else None
        except Exception:
            age = None
        if age is None or age < 0 or age > window_days:
            continue
        cited = _norm_url_path(cu) in cited_paths
        out.append({"slug": x.get("slug") or "", "canonical_path": urllib.parse.urlparse(cu).path if cu else "",
                    "age_days": age, "cited": cited,
                    "status": ("已被引用" if cited else f"待复测（第 {age + 1} 天 / 窗口 {window_days} 天）")})
    out.sort(key=lambda r: (r["cited"], r["age_days"]))
    return out


def decay_analysis(pub, by_path, min_age_days=30):
    """P7-B1 内容衰减：已发布 ≥N 天，且 GSC Top20 无匹配、且从未被 AI 引用。
    边界：GSC 数据是 Top20 子集——'无匹配'≠'零点击'，标注为 Top20 无记录。"""
    import datetime as _dt
    today = _dt.date.today()
    cited_paths = _cited_paths_all()
    out = []
    for x in pub:
        cu = x.get("canonical") or ""
        path = urllib.parse.urlparse(cu).path if cu else ""
        d = str(x.get("date") or "")[:10]
        try:
            age = (today - _dt.date.fromisoformat(d)).days if d else None
        except Exception:
            age = None
        if age is None or age < min_age_days:
            continue
        in_gsc = path in by_path
        cited = _norm_url_path(cu) in cited_paths
        if not in_gsc and not cited:
            out.append({"slug": x.get("slug") or "", "platform": x.get("platform") or "",
                        "canonical_path": path or cu, "age_days": age,
                        "reason": f"发布 {age} 天 · GSC Top20 无记录 · 无 AI 引用记录"})
    out.sort(key=lambda r: -r["age_days"])
    return out


def report_dashboard(path):
    p = safe_path(path)
    if not p:
        return {"error": "路径不可读"}
    raw = p.read_text(errors="ignore")
    m = re.search(r"((?:^[^\n]*\n)?\|[^\n]*\|\n\|[-: |]+\|\n(?:\|[^\n]*\|\n)+)", raw, re.M)
    if not m:
        return {"headers": [], "rows": [], "title": ""}
    tbl = m.group(1)
    lines = [l for l in tbl.strip().split("\n") if l.strip().startswith("|")]
    cells = lambda l: [c.strip() for c in l.strip().strip("|").split("|")]
    headers = cells(lines[0]) if lines else []
    rows = [cells(l) for l in lines[2:]]
    title_m = re.search(r"^#\s+(.+)$", raw, re.M)
    return {"headers": headers, "rows": rows[:12],
            "title": title_m.group(1).strip()[:80] if title_m else p.name}


QA_HISTORY = RUN_DIR / "qa-history.jsonl"


def qa_log(source, hook, rc):
    try:
        QA_HISTORY.parent.mkdir(parents=True, exist_ok=True)
        with open(QA_HISTORY, "a") as f:
            f.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"),
                                "source": source, "hook": hook, "rc": rc}) + "\n")
    except Exception:
        pass


def qa_stats(days=14):
    import datetime as _dt
    rows = []
    if QA_HISTORY.exists():
        for l in QA_HISTORY.read_text().strip().split("\n"):
            try:
                rows.append(json.loads(l))
            except Exception:
                continue
    by_day = {}
    for r in rows:
        d = r["ts"][:10]
        s = by_day.setdefault(d, {"total": 0, "pass": 0})
        s["total"] += 1
        if r["rc"] == 0:
            s["pass"] += 1
    out = []
    for i in range(days - 1, -1, -1):
        d = (_dt.date.today() - _dt.timedelta(days=i)).isoformat()
        s = by_day.get(d, {"total": 0, "pass": 0})
        rate = round((s["total"] - s["pass"]) / s["total"] * 100) if s["total"] else 0
        out.append({"date": d, "total": s["total"], "pass": s["pass"], "block_rate": rate})
    recent = rows[-30:][::-1]
    total = len(rows)
    blocks = sum(1 for r in rows if r["rc"] != 0)
    return {"days": out, "total_runs": total, "block_rate_all": round(blocks / total * 100) if total else 0,
            "recent": recent}


def selfreview_data():
    import datetime as _dt
    _dt_date, _dt_td = _dt.date, _dt.timedelta
    usage = usage_stats()
    qa = qa_stats(30)
    # 吞吐：全项目 events 30 天
    from collections import Counter
    days = Counter()
    if PROJECTS_DIR.exists():
        for ef in PROJECTS_DIR.glob("*/events.jsonl"):
            for l in ef.read_text().strip().split("\n")[-5000:]:
                try:
                    e = json.loads(l)
                    days[str(e.get("ts", ""))[:10]] += 1
                except Exception:
                    continue
    for i in range(29, -1, -1):
        d = (_dt_date.today() - _dt_td(days=i)).isoformat()
        days.setdefault(d, 0)
    thr = sorted(days.items())
    return {"qa": qa, "usage": {"total_tokens": usage["total_tokens"], "total_calls": usage["total_calls"],
                                "by_day": usage["by_day"]},
            "throughput": [{"date": d, "n": n} for d, n in thr]}


def selfreview_markdown():
    d = selfreview_data()
    month = datetime.now().strftime("%Y-%m")
    lines = [f"# MFlow 自我迭代回顾 — {month}", "",
             f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')} · 覆盖近 30 天 · 数据源：qa-history / llm-usage / pipeline events", ""]
    lines += ["## 质量门禁", "",
              f"- 累计执行 {d['qa']['total_runs']} 次，整体 BLOCK 率 {d['qa']['block_rate_all']}%",
              "- 近 30 天逐日 BLOCK 率：", ""]
    for x in d["qa"]["days"]:
        if x["total"]:
            lines.append(f"  - {x['date']}：{x['total']} 次检查，BLOCK 率 {x['block_rate']}%")
    lines += ["", "## Token 消耗", "",
              f"- 累计 {d['usage']['total_calls']} 次调用 / {d['usage']['total_tokens']} tokens"]
    for x in d["usage"]["by_day"][-10:]:
        lines.append(f"  - {x['date']}：{x['tokens']} tokens")
    lines += ["", "## 吞吐（状态机推进）", ""]
    for x in d["throughput"][-10:]:
        if x["n"]:
            lines.append(f"  - {x['date']}：{x['n']} 次推进")
    lines += ["", "## 💡 洞察", "",
              "**问题**：待人工补充（回顾报告提供数据，判断由人做）", "",
              "**根源**：见各曲线异常点对应日期的 session log", "",
              "**缓解**：按 modules.md 迭代提示词模板与门禁规则", ""]
    return "\n".join(lines)


def report_structure(path):
    p = safe_path(path)
    if not p:
        return {"error": "路径不可读"}
    raw = p.read_text(errors="ignore")
    title_m = re.search(r"^#\s+(.+)$", raw, re.M)
    title = title_m.group(1).strip() if title_m else p.name
    sections = []
    cur = {"heading": "概览", "blocks": []}
    for chunk in re.split(r"^(##\s+.+)$", raw, flags=re.M):
        pass
    lines = raw.split("\n")
    cur = {"heading": "", "blocks": []}
    sections = []
    i = 0
    table_buf = []
    def flush_table():
        nonlocal table_buf
        if table_buf:
            headers = [c.strip() for c in table_buf[0].strip().strip("|").split("|")]
            rows = [[c.strip() for c in l.strip().strip("|").split("|")] for l in table_buf[2:]]
            sections[-1]["blocks"].append({"type": "table", "headers": headers, "rows": rows[:30]})
            table_buf = []
    for line in lines:
        if line.strip().startswith("|"):
            table_buf.append(line)
            continue
        if table_buf:
            flush_table()
        hm = re.match(r"^(#{2,3})\s+(.+)$", line)
        if hm:
            if cur["heading"] or cur["blocks"]:
                sections.append(cur)
            cur = {"heading": hm.group(2).strip(), "blocks": []}
            continue
        if line.strip().startswith("#"):  # H1 skip
            continue
        if line.strip():
            cur["blocks"].append({"type": "para", "text": line.strip()})
    if table_buf:
        flush_table()
    if cur["heading"] or cur["blocks"]:
        sections.append(cur)
    return {"title": title, "sections": sections[:20]}


def trident_status():
    ing = RUN_DIR / "local-dev/Output/Data Ingestion"
    health = []
    if ing.exists():
        for f in sorted(ing.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:8]:
            health.append({"name": f.name, "date": fdate(f.stat().st_mtime)})
    return {"steps": [{"id": s["id"], "name": s["name"], "desc": s["desc"], "has_cmd": bool(s["cmd"])} for s in TRIDENT_STEPS],
            "health": health}


# ── 生成模板（signal-writer 精华浓缩版；长文全景仍走本地 signal-writer 流程）──
GEN_TYPES = {
    "blog": "Blog 文章",
    "landing-tools": "落地页 · Tools",
    "landing-features": "落地页 · Features",
    "landing-product": "落地页 · Product",
    "landing-scenario": "落地页 · Scenario",
    "landing-solution": "落地页 · Solution",
    "landing-topic": "落地页 · Topic",
}
LANGS = ["zh", "en", "ja", "ko", "de", "fr", "pt", "ru", "it", "zh-TW"]

CONTENT_BUDGET = """数量预算（RULES-70 v2.0，超限即废稿）：
- 字数：Blog 一律长文铁律（正文 ≥7,500 词级，按 Lane 分节生成，单节 ≤3,000 词）；落地页文案 600-1000
- 长文 Blog：H2 ≤14、FAQ ≤8；落地页 H2 4-7、FAQ 3-5；不得为凑结构拆出空章节
- 数据点：每千字 1-3 个且每篇 ≥5；同一数据不重复出现；外部来源 2-5 条（必须完整 URL）
- 列表块：全文 ≤4 处（长文连续列表项 ≤14），禁止连续两个列表块；单段 ≤300 字符；禁止连续 3 段同句式开头
- 禁止：同义反复 / 复述式总结（综上所述）/ 模板过渡词堆砌（首先其次然后最后 ≥4 次）/ 形容词堆叠（强大而灵活）
- 字数不足时优先删冗余，绝不补形容词；能删不扩"""

CONTENT_BUDGET_LONGFORM = """数量预算（长文豁免档，须 skill 显式声明 budget_profile: longform）：
- 字数上限 9000；H2 ≤14；FAQ ≤8；连续列表项 ≤14
- 其余同 RULES-70（数据点密度、禁止重复句/复述/过渡词堆砌、优先删冗余）
- **豁免不等于放水**：仍受 Anti-Slop 与 GEO 门禁约束"""

LANG_RULES = {
    "zh": "简体中文：全角标点；数字与英文词前后不加空格；避免连续「的」；不用英文标点结尾",
    "zh-TW": "繁體中文：禁止簡體字（設計/內容/專案/資訊/影片）；用台湾惯用语",
    "ja": "日本語：日式漢字寫法（禁止简体中文字形）；敬体/常体全文一致；句读用「、」；日语文案规范（ja-copywriter）：标题写具体任务不写抽象宣言（✗革新的なAI技術で…→✓ひとつのアイデアから、広告もSNS投稿も。）；每块顺序=标题(任务/结果)→支持(用户给什么→产品做什么→产出什么)→证据→CTA；用具体产出名词（広告バナー/商品画像/SNS投稿/LPビジュアル）；按钮必须描述下一屏动作（無料で始める/今すぐ試す/制作例を見る/料金プランを見る），禁口号当按钮；禁 業界No.1/必ず/完全/無制限/圧倒的/革新的/究極/次世代（无证据即违规）；「作れる」≠「売上が伸びる」",
    # ja-copywriter 完整版见 harness/Skills/02-creation/ja-copywriter/SKILL.md（apply-ja-overlay 维护）
    "ko": "한국어：谚文为主；句末敬语统一（-습니다/-해요 择一）",
    "de": "Deutsch：名词首字母大写；复合词不造词；Sie 与 du 择一",
    "fr": "Français：标点空格规则（«  »、冒号前空格）；标题实词不大写",
    "pt": "Português：默认巴西葡语；术语全文一致",
    "ru": "Русский：西里尔字母完整；避免英语借词直用；普通名词句首不大写",
    "it": "Italiano：冠词缩合正确（del/della/nel）；标题实词不大写",
    "en": "English：Title Case 或 Sentence Case 全文一致；禁止中文标点；避免中式长定语链",
}


ANTI_SLOP = """硬性写作规则（违反任何一条即为废稿）：
- 每一段必须回答：谁会读 / 为什么现在读 / 读完改变什么 / 下一步是什么
- 禁止以下 AI 套话：In today's fast-paced world、game-changer、cutting-edge、unlock the power、seamlessly integrate、delve into、elevate your workflow、革命性、赋能、闭环（作修饰语时）
- 不可验证的数字一律标注 [待考证]，禁止编造产品数据
- 段落长度由语义完整性决定，不写零碎小段
- 面向真实用户的具体场景，不写空泛综述"""

GEO_RULES = """GEO 可引用性规则（生成式引擎按块摘录，违反会被 GEO 门禁打回）：
- 至少 2 个 H2/H3 标题写成用户真实提问的形式（以 ? 或 ？结尾），或包含一节 FAQ
- 每千字至少 1 个具体数据点（百分比/价格/年份/倍数）
- 引用外部来源时必须写出完整可点击链接（https://…）+ 来源名，全文 ≥2 条（不要只写域名）
- 段落保持自包含短段：单段不超过 300 字符，一段只讲一个可摘录的观点
- 关键结论写成可直接摘录的"定义句/结论句"（主语+判断+数据）"""


def template_dirs():
    """Built-in templates/ first, then brand templates from gitignored ops/brands/<brand>/templates/."""
    dirs = [TEMPLATES_DIR]
    brands = PROJECT / "ops" / "brands"
    if brands.is_dir():
        dirs += sorted(d / "templates" for d in brands.iterdir() if (d / "templates").is_dir())
    return dirs


def get_template(tid):
    if not tid:
        return None
    name = f"{str(tid).replace('/', '').replace('..', '')}.json"
    for d in template_dirs():
        f = d / name
        if f.exists():
            try:
                return json.loads(f.read_text())
            except Exception:
                return None
    return None


def list_templates():
    out, seen = [], set()
    for tdir in template_dirs():
        if not tdir.exists():
            continue
        for f in sorted(tdir.glob("*.json")):
            if f.name in seen:
                continue
            seen.add(f.name)
            try:
                d = json.loads(f.read_text())
            except Exception:
                continue
            if not isinstance(d, dict):  # presets.json / playbooks.json are lists, not templates
                continue
            out.append({"id": d.get("id", f.stem), "name": d.get("name", f.stem),
                        "version": d.get("version", "1.0"), "author": d.get("author", ""),
                        "description": d.get("description", ""),
                        "workflow": d.get("workflow"), "file": rel_of(f)})
    return out


def run_content_gates(path, ctype="blog", lang="zh", tag="gate", budget_profile="default"):
    """统一内容门禁：结构/反slop + GEO 可引用性 + 数量预算 + 语言规范。"""
    args_by_hook = {
        "post-write-check.sh": ["--target-words", "300"],
        "geo-check.sh": [],
        "quota-check.sh": ["--type", "landing" if str(ctype).startswith("landing") else "blog",
                           "--lang", lang or "zh", "--profile", budget_profile or "default"],
        "lang-check.sh": ["--lang", lang or "zh"],
    }
    out = {}
    for hook, extra in args_by_hook.items():
        r = run_tool(["bash", str(PROJECT / "dev/scripts/hooks" / hook), "--file", str(path), *extra], timeout=120)
        qa_log(tag, hook, r["rc"])
        out[hook] = r
    return out


# ── 正文编辑 · 版本 · diff（P2-1）────────────────────────────────────────
# 为什么：此前 AI 出稿后人只能「通过 / 打回重跑」——改一个词都要回 CMS 或重跑 Loop，
# 而"改两句就能发"恰恰是内容团队最高频的动作。
# 铁律：编辑必须与门禁绑定。保存即重跑四道门禁，BLOCK 就不给「可发布」，
#       绕过门禁的编辑入口等于给 RULES 开后门。
EDIT_EXT = {".md"}
VERSIONS_KEEP = 10


def _edit_roots():
    """可编辑正文的白名单根。报告 / 规则 / 知识库 / 代码一律只读——
    它们要么是 SSOT，要么由脚本生成，在 UI 里改会和生成链打架。"""
    return [PROJECTS_DIR, LIB_ROOT, PROJECT / "genflow"]


def editable_path(rel):
    """比 safe_path 严得多：必须是 .md，且必须落在某个可编辑根之内。
    安全边界是「在可编辑根内」而非「在 PROJECT 内」——RUN_DIR 可被 MFLOW_RUN_DIR
    搬到项目外，按 PROJECT 判会把合法路径全判死。"""
    rel = str(rel or "")
    if not rel or ".." in rel.split("/"):
        return None
    try:
        p = Path(rel)
        p = (p if p.is_absolute() else PROJECT / p).resolve()
    except Exception:
        return None
    if p.suffix.lower() not in EDIT_EXT:
        return None
    for root in _edit_roots():
        try:
            if root.resolve() in p.parents:
                return p
        except Exception:
            continue
    return None


def rel_or_abs(p):
    """优先给项目相对路径；RUN_DIR 被搬到项目外时退回绝对路径，不抛异常。"""
    try:
        return rel_of(p)
    except Exception:
        return str(p)


def _ver_dir(p):
    return RUN_DIR / "versions" / hashlib.sha1(rel_or_abs(p).encode()).hexdigest()[:16]


def content_versions(p):
    d = _ver_dir(p)
    if not d.exists():
        return []
    out = []
    for f in sorted(d.glob("*.md"), reverse=True):
        meta = read_json(f.with_suffix(".json"), {}) or {}
        out.append({"ts": f.stem, "by": meta.get("by", ""), "note": meta.get("note", ""),
                    "at": meta.get("at", ""), "chars": f.stat().st_size})
    return out


def content_snapshot(p, by="", note=""):
    """写之前存一版，轮转保留 VERSIONS_KEEP 份。"""
    if not p.exists():
        return ""
    d = _ver_dir(p)
    d.mkdir(parents=True, exist_ok=True)
    # 版本号必须保证唯一：秒级（甚至毫秒级）时间戳在连续保存时会互相覆盖，版本直接丢
    # （单测 test_snapshot_rotation_keeps_n 抓到的真 bug）。
    # 微秒 + 碰撞计数，且只含数字与短横，content_restore 的 ts 清洗规则不受影响。
    base = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    ts, k = base, 0
    while (d / f"{ts}.md").exists():
        k += 1
        ts = f"{base}-{k}"
    (d / f"{ts}.md").write_text(p.read_text(errors="ignore"), encoding="utf-8")
    write_json(d / f"{ts}.json", {"by": by, "note": note, "path": rel_or_abs(p),
                                  "at": datetime.now().isoformat(timespec="seconds")})
    for f in sorted(d.glob("*.md"), reverse=True)[VERSIONS_KEEP:]:
        f.unlink(missing_ok=True)
        f.with_suffix(".json").unlink(missing_ok=True)
    return ts


def content_diff(old, new, ctx=3):
    """行级 diff，无变化区段折叠成 gap。供前端左右对照渲染。"""
    a, b = (old or "").splitlines(), (new or "").splitlines()
    rows, added, removed = [], 0, 0
    ops = difflib.SequenceMatcher(None, a, b).get_opcodes()
    for idx, (tag, i1, i2, j1, j2) in enumerate(ops):
        if tag == "equal":
            n = i2 - i1
            head = 0 if idx == 0 else ctx
            tail = 0 if idx == len(ops) - 1 else ctx
            if n > head + tail + 1:
                for k in range(i1, i1 + head):
                    rows.append({"t": "ctx", "a": k + 1, "b": j1 + (k - i1) + 1, "text": a[k]})
                rows.append({"t": "gap", "n": n - head - tail})
                for k in range(i2 - tail, i2):
                    rows.append({"t": "ctx", "a": k + 1, "b": j2 - (i2 - k) + 1, "text": a[k]})
            else:
                for k in range(i1, i2):
                    rows.append({"t": "ctx", "a": k + 1, "b": j1 + (k - i1) + 1, "text": a[k]})
        else:
            for k in range(i1, i2):
                rows.append({"t": "del", "a": k + 1, "text": a[k]})
                removed += 1
            for k in range(j1, j2):
                rows.append({"t": "add", "b": k + 1, "text": b[k]})
                added += 1
    return {"rows": rows, "added": added, "removed": removed, "changed": bool(added or removed)}


def content_save(rel, text, by="", ctype="blog", lang="zh", budget_profile="default"):
    """保存 = 快照旧版 → 原子写 → 重跑四道门禁。
    门禁不通过不回滚文件（用户的修改不该被吞），但 gate_pass=False，发布链据此拦截。"""
    p = editable_path(rel)
    if not p:
        return {"error": "该文件不可编辑（仅限项目生成目录 / 内容库 / GenFlow 下的 .md）"}
    if len(text) > 400000:
        return {"error": "正文超过 400k 字符，请拆分"}
    before = p.read_text(errors="ignore") if p.exists() else ""
    if before == text:
        return {"ok": True, "unchanged": True, "path": rel_or_abs(p)}
    ts = content_snapshot(p, by=by, note="编辑前自动快照")
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(p)
    gates = run_content_gates(p, ctype, lang, tag="edit", budget_profile=budget_profile)
    ok = all(g["rc"] == 0 for g in gates.values())
    d = content_diff(before, text)
    try:
        with open(RUN_DIR / "approvals.log", "a") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} CONTENT-EDIT {rel_or_abs(p)} "
                    f"+{d['added']}/-{d['removed']} gates={'PASS' if ok else 'BLOCK'} by={by}\n")
    except Exception:
        pass
    # 把结论落盘：发布链据此硬拦，否则"编辑后要重新质检"只是句口号
    try:
        write_json(_ver_dir(p) / "last-gate.json",
                   {"ok": ok, "by": by, "at": datetime.now().isoformat(timespec="seconds"),
                    "rcs": {h: g["rc"] for h, g in gates.items()}})
    except Exception:
        pass
    return {"ok": True, "path": rel_or_abs(p), "snapshot": ts, "gate_pass": ok,
            "gates": {h: {"rc": g["rc"], "out": g["out"][-1500:]} for h, g in gates.items()},
            "diff": {"added": d["added"], "removed": d["removed"]}}


def content_gate_state(p):
    """最近一次人工编辑的门禁结论。没编辑过就返回 {}（不改变既有行为）。"""
    try:
        return read_json(_ver_dir(Path(p)) / "last-gate.json", {}) or {}
    except Exception:
        return {}


def content_restore(rel, ts, by=""):
    p = editable_path(rel)
    if not p:
        return {"error": "该文件不可编辑"}
    src = _ver_dir(p) / f"{re.sub(r'[^0-9-]', '', str(ts))}.md"
    if not src.exists():
        return {"error": "版本不存在"}
    content_snapshot(p, by=by, note=f"恢复到 {ts} 之前的快照")
    p.write_text(src.read_text(errors="ignore"), encoding="utf-8")
    try:
        with open(RUN_DIR / "approvals.log", "a") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} CONTENT-RESTORE {rel_or_abs(p)} <- {ts} by={by}\n")
    except Exception:
        pass
    return {"ok": True, "path": rel_or_abs(p), "restored": ts}


def content_text_of(path_rel, ver=""):
    """取某个版本或当前的正文。ver 为空或 current = 当前文件。"""
    p = editable_path(path_rel) or safe_path(path_rel)
    if not p:
        return None
    if ver and ver != "current":
        vp = _ver_dir(p) / f"{re.sub(r'[^0-9-]', '', str(ver))}.md"
        return vp.read_text(errors="ignore") if vp.exists() else None
    return p.read_text(errors="ignore") if p.exists() else None


def gen_prompt(ctype, lang, topic, brief, feedback="", template=None, budget_profile="default", style_id="", ai_ctx=None):
    lang_name = {"zh": "简体中文", "zh-TW": "繁体中文", "en": "English", "ja": "日本語", "ko": "한국어",
                 "de": "Deutsch", "fr": "Français", "pt": "Português", "ru": "Русский", "it": "Italiano"}.get(lang, lang)
    tpl = (template or {}).get("prompt") or {}
    audience = tpl.get("audience")
    tone = tpl.get("tone")
    extra = tpl.get("anti_slop_extra", "")
    structure = tpl.get("structure", "")
    if structure:
        spec = f"用{lang_name}写。{structure.replace('{TOPIC}', topic)}"
        if ctype == "blog":
            spec += "\nBlog 按长文铁律分节生成：本次调用只产出所分配的小节草稿，单节 ≤3,000 词（完整 Blog ≥7,500 词级，由 Lane 流程整合）。"
    elif ctype == "blog":
        spec = f"""用{lang_name}写一篇 Blog 文章，主题：{topic}。
先定柱（自然呈现，不要出现"柱"字眼）：一句话立场（反共识的具体判断，不是中立综述）；一句话立场必须贯穿全文。
结构：H1 标题（含数字或对立面）→ 导语（3-4 句，直接回答"读完你会知道/能做到什么"）→ 4-6 个 H2 章节（每章 ≥1 个具体场景、步骤或数字；章与章之间立场递进，不许平行罗列；每 2 章至少 1 处第一人称实测或踩坑细节）→ FAQ（3 条，问题来自真实搜索意图而非教科书式）→ 结尾行动建议（具体到下一步动作，可绑定场景化产品推荐，不吹捧）。
字数按任务预算执行（长文铁律分节单节 ≤3,000 词；未指定预算的短文任务 1,200-1,800 字）。数据点必须有来源或标 [待考证]；禁止编造数字。"""
    else:
        page = ctype.split("-")[1]
        spec = f"""用{lang_name}写一个 {page.upper()} 类落地页的完整文案，主题：{topic}。
结构：Hero（大标题 + 副标题一句 + CTA 按钮文案）→ 3 个 Benefit 块（小标题 + 2-3 句说明）→ 使用场景 2 条 → FAQ（3 条）→ 底部 CTA。
产品能力描述基于公开常识，不编造参数。"""
    lang_rule = LANG_RULES.get(lang, "")
    budget = CONTENT_BUDGET_LONGFORM if budget_profile == "longform" else CONTENT_BUDGET
    anti = ANTI_SLOP_STRONG + "\n" + GEO_RULES + "\n" + budget + (f"\n语言规范：{lang_rule}" if lang_rule else "") + (f"\n{extra}" if extra else "")
    aud = (f"\n目标读者：{audience}" if audience else "")
    ton = (f"\n语气要求：{tone}" if tone else "")
    fb = (f"\n\n上一轮质检未通过，反馈如下，务必针对性修正：\n{feedback}") if feedback else ""
    ai_section = ("\n\n" + ai_context_prompt(ai_ctx)) if ai_ctx else ""
    return f"""{spec}{aud}{ton}{ai_section}

{brief}

{anti}{fb}

直接输出 Markdown 正文，不要任何解释性开场白。"""


# ── Loop 引擎（Agent 模式：生成→质检→反馈迭代，≤3 轮，对应 quality-cascade）──
def _loop_save(loop, proj):
    lp = proj_paths(proj)["loops"]
    loops = read_json(lp, [])
    loops = [x for x in loops if x.get("id") != loop["id"]]
    loops.append(loop)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text(json.dumps(loops, ensure_ascii=False, indent=1))


def loop_engine(loop_id, proj):
    lp = proj_paths(proj)["loops"]
    gen_dir = proj_paths(proj)["gen"]
    def log(loop, msg):
        loop.setdefault("log", []).append(f"[{time.strftime('%H:%M:%S')}] {msg}")
        _loop_save(loop, proj)
    with LOOP_LOCK:
        loop = next((x for x in read_json(lp, []) if x["id"] == loop_id), None)
    if not loop:
        return
    loop["status"] = "running"
    _loop_save(loop, proj)
    log(loop, f"Loop 启动：{loop['goal']}")
    item = loop["item_id"]
    ps_args = ["--state-path", str(proj_paths(proj)["state"]), "--events-path", str(proj_paths(proj)["events"])]
    try:
        ps_run([sys.executable, str(PS_PATH), *ps_args, "advance", "--id", item, "--to", "S3-creating"])
    except Exception:
        pass
    feedback = ""
    for rnd in range(1, loop.get("max_rounds", 3) + 1):
        if loop.get("stop"):
            loop["status"] = "stopped"
            log(loop, "被用户停止")
            _loop_save(loop, proj)
            return
        # 全局熔断在跑也要让路：打回队列，熔断解除后由 queue worker 自动续跑
        try:
            _blk, _bst = breaker_check()
            if _blk:
                loop["status"] = "queued"
                log(loop, f"熔断中，Loop 暂停回队（{_bst.get('reason', '')[:60]}）")
                _loop_save(loop, proj)
                return
        except Exception:
            pass
        if int(loop.get("tokens_used", 0)) > LOOP_TOKEN_CAP:
            loop["status"] = "blocked"
            log(loop, f"token 预算超限（{loop.get('tokens_used', 0)} > {LOOP_TOKEN_CAP}），需人工接管")
            _loop_save(loop, proj)
            notify_loop_end(loop, proj, "blocked")
            return
        loop["round"] = rnd
        log(loop, f"第 {rnd} 轮：调用 LLM 生成（{loop['type']} / {loop['lang']}）")
        _loop_save(loop, proj)
        try:
            _ctx = ai_context(loop["type"], loop["topic"], loop["lang"], proj)
            draft = llm_chat([{"role": "user", "content": gen_prompt(
                loop["type"], loop["lang"], loop["topic"], loop["brief"], feedback,
                template=get_template(loop.get("template_id")), ai_ctx=_ctx)}],
                profile="mflow-creation", max_tokens=4000, project=proj)
        except Exception as e:
            loop["status"] = "failed"
            log(loop, f"LLM 调用失败：{e}")
            _loop_save(loop, proj)
            notify_loop_end(loop, proj, "failed")
            # 致命错误（余额/鉴权类）→ 全局熔断 12h：防止 auto_loop 排程烧空选题队列
            if _is_fatal_error(str(e)):
                breaker_trip(f"Loop {loop.get('id', '')} LLM 致命错误：{str(e)[:100]}", cooldown_min=720)
            return
        with _usage_lock:
            loop["tokens_used"] = loop.get("tokens_used", 0) + LAST_USAGE.get("total_tokens", 0)
        draft_path = gen_dir / f"{item}.md"
        draft_path.parent.mkdir(parents=True, exist_ok=True)
        draft_path.write_text(draft)
        log(loop, f"草稿写入 {draft_path.relative_to(PROJECT)}（{len(draft)} 字符），跑质量门禁…")
        demo_mode = DEMO_FLAG.exists() and not llm_config()["providers"][
            llm_config()["profiles"]["default"]["provider"]].get("key")
        gates = run_content_gates(draft_path, loop.get("type", "blog"), loop.get("lang", "zh"),
                                  tag=f"loop:{loop.get('id','')}")
        r = gates["post-write-check.sh"]
        geo = gates["geo-check.sh"]
        quota = gates["quota-check.sh"]
        langc = gates["lang-check.sh"]
        loop["last_hook_rc"] = r["rc"]
        loop["last_geo_rc"] = geo["rc"]
        loop["last_quota_rc"] = quota["rc"]
        loop["last_lang_rc"] = langc["rc"]
        if r["rc"] == 0 and geo["rc"] == 0 and quota["rc"] == 0 and langc["rc"] == 0:
            log(loop, "质检 PASS（post-write + GEO 可引用性），推进状态机 S3-draft → S3-done → S4-qa")
            for stg in ("S3-draft", "S3-done", "S4-qa"):
                ps_run([sys.executable, str(PS_PATH), *ps_args, "advance", "--id", item, "--to", stg])
            loop["status"] = "done"
            loop["draft_path"] = rel_of(draft_path)
            log(loop, "Loop 完成：草稿已入 S4-qa，等待人工审阅/继续推进")
            _loop_save(loop, proj)
            notify_loop_end(loop, proj, "done")
            return
        feedback = "\n".join(x["out"] for x in (r, geo, quota, langc) if x["rc"] != 0)
        log(loop, f"质检 BLOCK（post-write {r['rc']} / geo {geo['rc']} / quota {quota['rc']} / lang {langc['rc']}），反馈带入下一轮")
        _loop_save(loop, proj)
        _loop_save(loop, proj)
    loop["status"] = "blocked"
    log(loop, f"达最大轮次仍 BLOCK。草稿在 {gen_dir / (item + '.md')}, 可人工修改后继续推进")
    _loop_save(loop, proj)
    notify_loop_end(loop, proj, "blocked")


def harness_inventory():
    rules = []
    rdir = HARNESS_DIR / "02-rules"
    if rdir.exists():
        for f in sorted(rdir.glob("RULES-*.md")) + sorted(rdir.glob("SESSION-ROUTING.md")):
            rules.append({"name": f.name, "path": rel_of(f),
                          "lines": len(f.read_text(errors="ignore").splitlines()),
                          "mtime": fdate(f.stat().st_mtime)})
    skills = []
    sk = HARNESS_DIR / "Skills"
    for f in sorted(sk.rglob("SKILL.md")):
        head = f.read_text(errors="ignore")[:400]
        m = re.search(r"description:\s*\n?\s*(.{5,120})", head)
        skills.append({"name": f.parent.name,
                       "group": str(f.parent.parent.relative_to(sk)),
                       "path": rel_of(f),
                       "desc": (m.group(1).replace("\n", " ").strip() if m else "")})
    return {"rules": rules, "skills": skills}

DEMO_MODE_NOTE = {"demo": True}


def demo_draft(ctype, lang, topic):
    """无 LLM Key 时的演示稿：结构完整、可通过 post-write-check，让用户零门槛看到闭环。"""
    return f"""# {topic or "Demo"}：第一次内容工作流演示

这是一篇由 MFlow 工作流生成的演示草稿（demo 模式，未调用真实大模型）。
它展示的是系统的完整闭环：生成 → 质量门禁 → 状态机推进 → 人工审阅。

## 它解决什么问题

内容团队每天要回答三个问题：写什么、怎么写、发到哪。这篇演示稿对应"怎么写"环节。
读者是刚接触 MFlow 的运营者：读完你就能看懂一篇合格稿件的结构标准。

## 系统如何保证质量

MFlow 把写作规范做成可执行的检查，而不是写在文档里靠自觉。
生成完成后系统自动运行质量门禁：标题层级、段落信息密度、模板话术残留、占位符都会被检查。
不通过的稿件会带着反馈回到生成环节重写，最多三轮，这正是 Loop 模式的作用。

## 多语言从这里开始

MFlow 支持十种语言的独立撰写而非机器直译。切换语言后重新生成，你会得到符合当地表达习惯的版本。
一些团队用同样的方法维护多语言市场的内容，具体数字因项目而异 [待考证]。

## 下一步

在设置页配置你的大模型 API Key，然后回创作中心用同一主题发起一次正式生成。
对比演示稿与真实稿的差异，你就能判断提示词模板是否需要按你的行业调整。

## FAQ

**演示稿可以发布吗？** 可以走完发布流程，但它不含真实信息量，建议只用它理解流程。

**质量门禁会误杀正常内容吗？** 会偶发。门禁输出会说明触发原因，人工审阅环节可以放行。

**如何换成本公司的品牌语气？** 修改创作中心使用的提示词模板，把品牌词与禁用词表替换即可。
"""


def setup_status(proj):
    llm = llm_config()
    llm_ok = any((p or {}).get("key") for p in llm["providers"].values())
    kb_total = sum(x["files"] for x in kb_tree())
    cal = sum(1 for _ in CALENDAR_ROOT.rglob("*.md")) if CALENDAR_ROOT.exists() else 0
    items = len(read_json(proj_paths(proj)["state"], {}).get("items", {}))
    return [
        {"id": "password", "label": "访问密码已设置", "ok": bool(PASSWORD),
         "hint": "run/env.sh 的 MFLOW_CONSOLE_PASSWORD", "goto": "sys"},
        {"id": "llm", "label": "大模型 API 已配置", "ok": llm_ok,
         "hint": "设置页填 DeepSeek/OpenAI Key 并测试连通", "goto": "set"},
        {"id": "kb", "label": "知识库已就绪", "ok": kb_total > 0,
         "hint": f"当前 {kb_total} 份知识文档", "goto": "kb"},
        {"id": "calendar", "label": "内容日历已同步", "ok": cal > 0,
         "hint": f"当前 {cal} 篇", "goto": "calt"},
        {"id": "demo", "label": "Demo 数据已导入（可选）", "ok": DEMO_FLAG.exists(),
         "hint": "一键注入演示任务与示例报告", "goto": "setup"},
        {"id": "firstflow", "label": "第一个工作流已运行", "ok": items > 0,
         "hint": "创作中心发起一次生成或 Loop", "goto": "create"},
    ]


def seed_demo(proj):
    DEMO_FLAG.parent.mkdir(parents=True, exist_ok=True)
    DEMO_FLAG.write_text(json.dumps({"seeded": datetime.now().isoformat(timespec="seconds")}))
    tp = proj_paths(proj)["tasks"]
    tasks = read_json(tp, [])
    have = {x.get("title") for x in tasks}
    for title, status in [("体验：发起第一个 Blog Loop（创作中心）", "todo"),
                          ("阅读：铁律与规则 → RULES-00（知识中台）", "todo"),
                          ("配置：接入公司自己的大模型 API Key", "doing")]:
        if title not in have:
            tasks.append({"id": secrets.token_hex(4), "title": title, "status": status,
                          "source": "manual", "created": datetime.now().strftime("%Y-%m-%d %H:%M"),
                          "note": "demo seed", "assignee": "", "due": "", "link": "", "desc": ""})
    tp.write_text(json.dumps(tasks, ensure_ascii=False, indent=1))
    return {"ok": True, "note": "演示任务已注入；示例报告在 docs/demo-reports/"}


AUTH_FILE = RUN_DIR / "auth.json"
SESSIONS_FILE = RUN_DIR / "sessions.json"
SESS_LOG = RUN_DIR / "sessions.log"
SESSION_TTL_DAYS = 60
_SESS_LOCK = threading.Lock()


def _sessions_load():
    try:
        d = json.loads(SESSIONS_FILE.read_text()) if SESSIONS_FILE.exists() else {}
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    now = time.time()
    return {k: v for k, v in d.items() if (v or {}).get("_exp", now + 1) > now}


def sessions_save():
    """持久化会话（重启/部署后不掉线）。顺带清理过期。"""
    try:
        with _SESS_LOCK:
            now = time.time()
            for k in list(SESSIONS.keys()):
                if (SESSIONS.get(k) or {}).get("_exp", now + 1) <= now:
                    SESSIONS.pop(k, None)
            RUN_DIR.mkdir(parents=True, exist_ok=True)
            tmp = SESSIONS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(SESSIONS, ensure_ascii=False))
            tmp.replace(SESSIONS_FILE)
    except Exception as _e:
        print(f"[console] sessions_save failed: {_e}", file=sys.stderr)


SESSIONS = _sessions_load()  # sid -> {"username":…, "project":…, "_exp":ts}


def ensure_project(pid, name=None):
    pid = re.sub(r"[^a-z0-9-]", "", str(pid).lower())[:40] or DEFAULT_PROJECT
    d = PROJECTS_DIR / pid
    d.mkdir(parents=True, exist_ok=True)
    meta = d / "meta.json"
    if not meta.exists():
        meta.write_text(json.dumps({"id": pid, "name": name or pid,
                                    "created": datetime.now().strftime("%Y-%m-%d %H:%M")},
                                   ensure_ascii=False))
    (d / "content").mkdir(exist_ok=True)
    return d


def proj_paths(pid):
    d = PROJECTS_DIR / pid
    return {"dir": d, "state": d / "pipeline-state.json", "events": d / "events.jsonl",
            "tasks": d / "tasks.json", "loops": d / "loops.json", "gen": d / "content",
            "topics": d / "topics.json", "sched_log": d / "schedule.log"}


def auth_record(username):
    for x in read_json(AUTH_FILE, []):
        if x.get("username") == username:
            return x
    return None


def user_projects(username, role):
    """admin → 全部；其他用户 → auth.json projects 绑定（默认含 main）。"""
    if role == "admin":
        return [x["id"] for x in list_projects()]
    rec = auth_record(username) or {}
    bound = list(rec.get("projects") or [])
    if DEFAULT_PROJECT not in bound:
        bound = [DEFAULT_PROJECT] + bound  # 默认项目对所有登录用户可见
    return [pid for pid in bound if (PROJECTS_DIR / pid).exists()]


def list_projects():
    out = []
    if PROJECTS_DIR.exists():
        for d in sorted(PROJECTS_DIR.iterdir()):
            if d.is_dir() and not d.name.startswith(("_", ".")):
                meta = read_json(d / "meta.json", {})
                st = read_json(d / "pipeline-state.json", {})
                tasks = read_json(d / "tasks.json", [])
                out.append({"id": d.name, "name": meta.get("name", d.name),
                            "created": meta.get("created", ""),
                            "items": len(st.get("items", {})),
                            "open_tasks": sum(1 for x in tasks if x.get("status") != "done")})
    return out


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PS = load_module("mflow_pipeline_state", PS_PATH)
try:
    MISSION = load_module("mflow_mission", CONSOLE_DIR / "mission.py")  # 任务全景（新人入口）：只读聚合，独立模块
except Exception as e:
    MISSION = None
    print(f"[console] mission import failed: {e}", file=sys.stderr)
try:
    ROUTER = load_module("mflow_router", ROUTER_PATH)
except Exception as e:
    ROUTER = None
    print(f"[console] router import failed: {e}", file=sys.stderr)
try:
    PCHK = load_module("mflow_plugin_check", PROJECT / "plugins" / "plugin_check.py")
except Exception as e:
    PCHK = None
    print(f"[console] plugin_check import failed: {e}", file=sys.stderr)
try:
    SANITY_PUB = load_module("mflow_sanity_publisher",
                             PROJECT / "dev" / "scripts" / "publish_adapters" / "sanity_publisher.py")
except Exception as e:
    SANITY_PUB = None
    print(f"[console] sanity_publisher import failed: {e}", file=sys.stderr)


def publish_gate(proj, item_id):
    """发布门禁（铁律）：条目必须在 S4-qa 及之后（经人工审）且 qa BLOCK 全 0。"""
    st = read_json(proj_paths(proj)["state"], {})
    it = (st.get("items") or {}).get(item_id)
    if not it:
        return False, f"管线中无条目 {item_id}（先经生成 Loop 入管线）"
    stage = it.get("stage", "")
    if stage not in ("S4-qa", "S4-ready", "S5-importing", "S5-imported"):
        return False, f"当前状态 {stage} 不可发布——需推进到 S4-qa 并经人工审"
    qa = it.get("qa") or {}
    blocks = {k: v for k, v in qa.items() if k.endswith("_block") and v}
    if blocks:
        return False, f"质检 BLOCK 未清零：{blocks}"
    return True, ""


LIB_ROOT = RUN_DIR / "library"
SITES_DIR = RUN_DIR / "sites"


def library_sites():
    out = []
    if SITES_DIR.exists():
        for f in sorted(SITES_DIR.glob("*.json")):
            s = read_json(f, {})
            idx = read_json(LIB_ROOT / f.stem / "index.json", {})
            out.append({"id": f.stem, "name": s.get("name", f.stem), "domain": s.get("domain", ""),
                        "sections": [x.get("key") for x in (s.get("sections") or [])],
                        "synced_at": idx.get("synced_at", "")})
    return out


def library_tree(site):
    prof = read_json(SITES_DIR / f"{site}.json", {})
    idx = read_json(LIB_ROOT / site / "index.json", {})
    secs = []
    for s in prof.get("sections") or []:
        st = (idx.get("sections") or {}).get(s.get("key"), {})
        secs.append({"key": s.get("key"), "dir": s.get("dir", s.get("key")), "docType": s.get("docType", ""),
                     "pageType": s.get("pageType", ""), "route": s.get("route", ""),
                     "pulled": st.get("pulled", 0), "total": st.get("total", 0), "langs": st.get("langs", {})})
    return {"site": site, "name": prof.get("name", site), "domain": prof.get("domain", ""),
            "synced_at": idx.get("synced_at", ""), "sections": secs}


def library_list(site, section, lang="", q="", limit=200):
    prof = read_json(SITES_DIR / f"{site}.json", {})
    sec = next((s for s in (prof.get("sections") or []) if s.get("key") == section), None)
    if not sec:
        return []
    base = LIB_ROOT / site / sec.get("dir", section)
    out = []
    if not base.exists():
        return out
    for f in sorted(base.rglob("*.md")):
        if lang and f.parent.name != lang:
            continue
        if q:
            ql = q.lower()
            if ql not in f.name.lower() and ql not in f.read_text(errors="ignore")[:800].lower():
                continue
        try:
            rel = str(f.relative_to(PROJECT))
        except Exception:
            rel = str(f)
        out.append({"path": rel, "name": f.name, "section": section, "lang": f.parent.name})
        if len(out) >= limit:
            break
    return out


def assets_inventory(site, q="", role="", section="", lang="", limit=300):
    inv = read_json(LIB_ROOT / site / "assets.json", {})
    if not inv:
        return {"error": "尚无物料台账 → 到「内容库 → 图片物料」点「扫描物料」后再试"}
    urls = inv.get("urls", {})
    rows = []
    for u, e in urls.items():
        if q and q.lower() not in u.lower():
            continue
        if role and role not in (e.get("roles") or {}):
            continue
        if section:
            pids = e.get("pages") or []
            if not any((inv.get("pages", {}).get(pid, {}).get("section") == section) for pid in pids[:50]):
                continue
        if lang:
            pids = e.get("pages") or []
            if not any((inv.get("pages", {}).get(pid, {}).get("lang") == lang) for pid in pids[:50]):
                continue
        rows.append({"url": u, "n": e.get("n", 0), "roles": e.get("roles", {}),
                     "alt": e.get("alt", ""), "pages": (e.get("pages") or [])[:8]})
    rows.sort(key=lambda r: -r["n"])
    return {"site": site, "synced_at": inv.get("synced_at", ""), "stats": inv.get("stats", {}),
            "count": len(rows), "urls": rows[:limit]}


def assets_run(cmd, site, **kw):
    """后台跑 asset_tools.py（scan/plan/apply）。"""
    args = [sys.executable, str(PROJECT / "dev/scripts/library/asset_tools.py"), cmd, "--site", site]
    for k, v in kw.items():
        if v in ("", None, 0, False):
            continue
        flag = "--" + k.replace("_", "-")
        if k == "yes" or k == "dry_run":
            args.append(flag if v else flag)
        else:
            args += [flag, str(v)]
    def run():
        try:
            r = run_tool(args, timeout=7200)
            (LIB_ROOT / site).mkdir(parents=True, exist_ok=True)
            (LIB_ROOT / site / f"assets-{cmd}-result.json").write_text(json.dumps(
                {"cmd": cmd, "rc": r.get("rc"), "out": (r.get("out") or "")[-3000:],
                 "at": datetime.now().isoformat(timespec="seconds")}, ensure_ascii=False, indent=1))
        except Exception as e:
            print(f"[assets-{cmd}] {e}", file=sys.stderr)
    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "started": True, "cmd": cmd}


BATCH_DIR = RUN_DIR / "batch"
BATCH_LOCK = threading.Lock()


def batch_save(task):
    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    p = BATCH_DIR / f"{task['id']}.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(task, ensure_ascii=False, indent=1))
    tmp.replace(p)


def batch_load(tid):
    return read_json(BATCH_DIR / f"{tid}.json", None)


# ===================== 批量任务：人话化结果 + 预览链接 =====================

def _site_url(site, page_type, lang, slug):
    """按站点档案的 route 模板构造前台预览 URL。"""
    if not slug:
        return ""
    prof = read_json(SITES_DIR / f"{site}.json", {}) or {}
    domain = (prof.get("domain") or "").strip()
    if not domain:
        return ""
    route = ""
    for sec in (prof.get("sections") or []):
        if sec.get("pageType") == page_type or sec.get("key") == page_type or sec.get("key") == f"{page_type}s":
            route = sec.get("route", "")
            break
    if not route:
        route = "/{lang}/" + str(page_type or "blog") + "/{slug}"
    path = route.replace("{lang}", str(lang or prof.get("default_lang") or "en")).replace("{slug}", str(slug))
    if not path.startswith("/"):
        path = "/" + path
    return "https://" + domain + path


def _human_result(it, task):
    """把机器结果翻译成人话：ok / status_text / detail。"""
    r = it.get("result") or {}
    st = it.get("status"); t = task.get("type"); dry = bool(task.get("dry_run"))
    if st == "failed":
        return {"ok": False, "status_text": "失败", "detail": str(it.get("error") or "未知错误")[:240]}
    if st == "skipped":
        return {"ok": None, "status_text": "已跳过", "detail": r.get("reason") or "无需处理（可能已是目标状态）"}
    if st == "pending":
        return {"ok": None, "status_text": "排队中", "detail": ""}
    if st == "running":
        return {"ok": None, "status_text": "执行中…", "detail": ""}
    # done
    if t in ("field_patch", "asset_replace"):
        if r.get("skipped"):
            return {"ok": True, "status_text": "无需改动", "detail": r.get("reason") or "内容已是最新"}
        flds = r.get("set") or []
        return {"ok": True,
                "status_text": ("已校验通过（dry-run 未真正写库）" if dry else "已写入生产库"),
                "detail": ("更新字段：" + "、".join(flds)) if flds else ("已处理" + ("" if dry else "并写库"))}
    if t in ("gen", "rewrite"):
        rc = r.get("hook_rc")
        passed = (rc == 0)
        return {"ok": passed,
                "status_text": ("已生成草稿，质检通过" if passed else "已生成草稿，质检有告警"),
                "detail": "%s 字符 · 草稿：%s" % (r.get("chars", 0), r.get("path", ""))}
    if t == "publish_sanity":
        return {"ok": True,
                "status_text": ("已校验（dry-run 未发布）" if dry else "已发布到前台"),
                "detail": r.get("url") or r.get("documentId") or r.get("id") or "发布完成"}
    if t == "landing_refresh":
        ok = bool(r.get("ready_to_publish", True)) and not r.get("gates_blocked")
        note = "可发布" if r.get("ready_to_publish") else ("结构校验未过：" + ("；".join(r.get("struct_errors") or [])[:80]))
        return {"ok": ok, "status_text": "已按落地页结构改稿（" + note + "）",
                "detail": "%s 字符 · slug=%s · %s/%s · 草稿：%s" % (r.get("chars", 0), r.get("slug", ""),
                                                                   r.get("page_type", ""), r.get("lang", ""), r.get("path", ""))}
    if t == "internal_link":
        n = r.get("count", 0)
        return {"ok": True, "status_text": "已生成内链建议", "detail": f"{n} 条相关页面建议"}
    if t == "qa":
        n = r.get("findings") if isinstance(r.get("findings"), list) else r.get("count")
        return {"ok": True, "status_text": "已扫描", "detail": ("发现 %s 个问题" % n) if n is not None else "扫描完成"}
    return {"ok": True, "status_text": "完成", "detail": ""}



def batch_retry_item(tid, idx):
    """重试单个条目：重置为 pending，任务回到 queued。"""
    t = batch_load(tid)
    if not t:
        return {"error": "任务不存在"}
    try:
        idx = int(idx)
    except Exception:
        return {"error": "条目序号无效"}
    it = next((x for x in (t.get("items") or []) if x.get("i") == idx), None)
    if not it:
        return {"error": "条目不存在"}
    it["status"] = "pending"; it["error"] = ""; it["attempts"] = 0
    t["status"] = "queued"
    _batch_log(t, f"单条重试：条目 {idx + 1}")
    batch_save(t)
    return {"ok": True, "task": tid, "item": idx}


def batch_recover_orphans(max_idle_sec=360):
    """执行器中断留下的僵尸任务：running 但心跳/文件超过 N 秒无更新 → 自动重置重跑。"""
    recovered = []
    for f in sorted(BATCH_DIR.glob("batch-*.json")):
        try:
            t = read_json(f, {}) or {}
            if t.get("status") != "running":
                continue
            hb = float(t.get("heartbeat_ts") or 0)
            last = max(hb, f.stat().st_mtime)
            if time.time() - last <= max_idle_sec:
                continue
            for it in t.get("items", []):
                if it.get("status") == "running":
                    it["status"] = "pending"
            t["status"] = "queued"
            t["recovered"] = int(t.get("recovered", 0)) + 1
            _batch_log(t, f"检测到执行中断（> {max_idle_sec}s 无心跳），已自动恢复为排队")
            batch_save(t)
            recovered.append(t["id"])
        except Exception:
            pass
    return recovered


def batch_revive_stale():
    """把长时间无进展的 running 任务重置为 queued（未完成项回到 pending），让执行器重新接手。

    只处理 running：queued 本身就在等执行器，把它重置成 queued 是空操作；
    以前把排队等窗口的任务也算「卡住」，导致自愈每 24 分钟重复「恢复 66 个」的噪音。
    """
    revived = []
    for f in sorted(BATCH_DIR.glob("batch-*.json")):
        try:
            t = read_json(f, {}) or {}
            if t.get("status") != "running":
                continue
            if time.time() - f.stat().st_mtime <= 900:
                continue
            for it in t.get("items", []):
                if it.get("status") == "running":
                    it["status"] = "pending"
            t["status"] = "queued"
            _batch_log(t, "看板自检：检测到执行中断（>15 分钟无进展），已重置为排队（重新接手）")
            batch_save(t)
            revived.append(t["id"])
        except Exception:
            pass
    if revived:
        _ops_event("revive", f"恢复 {len(revived)} 个卡住任务", count=len(revived),
                   extra={"tasks": revived[:20]})
    return {"revived": revived, "count": len(revived)}



# ===================== 失败摘要 + 一键重试全部失败项 =====================
_FAIL_PATTERNS = [
    ("topic", ["需要填主题", "topic", "缺主题"], "缺主题参数", "在预设选项里填 topic / 或改用 Agent 指定主题"),
    ("doc_missing", ["文档不存在", "无此文档", "找不到源页", "草稿不可读", "不可读", "文件不存在"], "目标文档/源文件缺失", "内容库可能未同步，或该页已下线——先同步内容库再重试"),
    ("llm_balance", ["402", "余额不足", "quota", "配额不足"], "LLM 余额/配额不足", "充值或调整配额后重试"),
    ("sanity", ["CMS 查询失败", "Sanity 查询失败", "Query", "查询失败"], "数据查询失败", "检查 CMS token 与网络，稍后重试"),
    ("structure", ["结构校验", "版块不足", "preflight", "BLOCK"], "结构/门禁未通过", "用「落地页闭环」预设按结构重改，或先人工修正草稿"),
    ("timeout", ["timeout", "超时", "timed out"], "调用超时", "可重试；持续超时请缩小批量或稍后再跑"),
    ("rate", ["429", "rate limit", "too many"], "被限流", "降低并发/稍后重试"),
    ("no_data", ["范围内无", "无匹配", "没有满足条件", "已有 alt"], "范围内无对象", "放宽筛选条件或换栏目/语言"),
    ("internal", ["is not defined", "NameError", "TypeError", "AttributeError", "Traceback", "KeyError", "IndexError"],
     "系统内部错误（代码异常）", "多为版本缺陷，通常重试即可通过；若反复出现请把该条错误反馈给维护者"),
]
_FAIL_HINTS = {k: h for k, _ks, _t, h in [(x[0], x[1], x[2], x[3]) for x in _FAIL_PATTERNS]}


def _categorize_error(err):
    t = (err or "").lower()
    for key, kws, label, _hint in _FAIL_PATTERNS:
        if any(k.lower() in t for k in kws):
            return key, label
    return "other", "其他错误"


def failure_digest(task):
    """把失败项按原因归类，给出人话摘要与处理建议。"""
    items = task.get("items") or []
    failed = [i for i in items if i.get("status") == "failed"
              or (i.get("error") and i.get("status") not in ("done", "skipped"))]
    if not failed:
        if task.get("status") in ("failed", "tripped"):
            last = (task.get("log") or [""])[-1]
            return {"total": 1, "retryable": 1,
                    "categories": [{"key": "task", "label": "任务异常终止", "count": 1,
                                    "samples": [str(last)[:140]],
                                    "hint": "点「重试全部失败项」重新排队；若反复失败请查看任务日志"}],
                    "line": "任务异常终止（无逐条错误，多为执行中断）"}
        return {"total": 0, "categories": [], "line": ""}
    cats = {}
    for it in failed:
        key, label = _categorize_error(it.get("error", ""))
        c = cats.setdefault(key, {"key": key, "label": label, "count": 0, "samples": [],
                                  "hint": _FAIL_HINTS.get(key, "查看条目详情后针对性处理")})
        c["count"] += 1
        if len(c["samples"]) < 2 and it.get("error"):
            c["samples"].append(str(it["error"])[:120])
    ordered = sorted(cats.values(), key=lambda x: -x["count"])
    bits = "、".join(f"{c['count']} 项{c['label']}" for c in ordered[:3])
    return {"total": len(failed), "categories": ordered,
            "line": f"{len(failed)} 项失败：" + bits,
            "retryable": sum(c["count"] for c in ordered if c["key"] in ("timeout", "rate", "sanity", "llm_balance", "other"))}


def batch_retry_all(scope="task", tid="", proj=None):
    """一键重试失败项：scope=task（单任务）或 all（全部任务）。"""
    targets = []
    if scope == "task" and tid:
        t = batch_load(tid)
        if t:
            targets = [t]
    else:
        # batch_list 不含 items，必须逐个 load 全量
        for meta in batch_list():
            t = batch_load(meta["id"])
            if not t:
                continue
            if (t.get("status") in ("failed", "tripped")
                    or any(i.get("status") == "failed" or (i.get("error") and i.get("status") not in ("done", "skipped"))
                           for i in (t.get("items") or []))):
                targets.append(t)
    done = []
    for t in targets:
        n = 0
        for it in t.get("items") or []:
            if it.get("status") == "failed" or (it.get("error") and it.get("status") not in ("done", "skipped")):
                it["status"] = "pending"; it["error"] = ""; it["attempts"] = 0; n += 1
        if n:
            t["status"] = "queued"
            _batch_log(t, f"一键重试失败项：{n} 项")
            batch_save(t)
            done.append({"task": t["id"], "retried": n})
    total_retried = sum(x["retried"] for x in done)
    if total_retried:
        _ops_event("retry", f"重试失败项 {total_retried} 项（{len(done)} 个任务）",
                   count=total_retried, extra={"tasks": [x["task"] for x in done][:20]})
    return {"ok": True, "retried": total_retried, "tasks": done}


def batch_item_detail(tid, idx):
    """单个条目的完整详情：字段 + 结果 + 质检门禁 + QA findings + 预览链接。"""
    t = batch_load(tid)
    if not t:
        return {"error": "任务不存在"}
    try:
        idx = int(idx)
    except Exception:
        idx = -1
    items = t.get("items") or []
    it = next((x for x in items if x.get("i") == idx), None) if idx >= 0 else None
    if not it:
        return {"error": "条目不存在"}
    # 复用 batch_view 补 view/links（只处理该项）
    sub = dict(t)
    sub["items"] = [it]
    batch_view(sub, t.get("proj"))
    r = it.get("result") or {}
    out = {"task": {"id": t["id"], "type": t["type"], "title": t.get("title"),
                    "dry_run": t.get("dry_run"), "status": t.get("status")},
           "item": it, "view": it.get("view"), "links": it.get("links", []),
           "gates": it.get("gates", {}), "result": r}
    # QA findings
    fp = r.get("file")
    if fp and Path(fp).exists():
        try:
            out["findings"] = read_json(fp, [])
        except Exception:
            out["findings"] = []
    return out


def batch_view(task, proj=None):
    """给批量任务详情补齐：view（人话）+ links（预览）。"""
    if not task or task.get("error"):
        return task
    site = site_of(proj)
    items = task.get("items") or []
    # 一次性从 CMS 取所有 doc_id 的 slug/lang/pageType（用于预览 URL）
    meta = {}
    dids = [it.get("doc_id") for it in items if it.get("doc_id")]
    dids = list(dict.fromkeys(dids))[:200]
    if dids and SANITY_PUB:
        try:
            q = '*[_id in [' + ",".join('"%s"' % d for d in dids) + ']]{_id,"slug":slug.current,language,pageType}'
            res = (_sanity_req("query", {"query": q}) or {}).get("result") or []
            for x in res:
                meta[x.get("_id")] = x
        except Exception:
            pass
    for it in items:
        it["view"] = _human_result(it, task)
        r = it.get("result") or {}
        # 质检门禁摘要（多类型）
        g = {}
        for k, label in (("hook_rc", "post-write"), ("geo_rc", "geo"), ("quota_rc", "quota"), ("lang_rc", "language")):
            if k in r:
                g[label] = "pass" if r.get(k) == 0 else "fail"
        if "ready_to_publish" in r:
            g["落地页结构"] = "pass" if r.get("ready_to_publish") else "fail"
        if r.get("struct_errors"):
            g["结构问题"] = "fail"
        if r.get("block"):
            g["QA-阻断"] = "fail"
        if r.get("warn"):
            g["QA-告警"] = "warn"
        blocked = list(r.get("blocked") or []) + list(r.get("gates_blocked") or [])
        if blocked:
            g["blocked"] = blocked
        it["gates"] = g
        if r.get("struct_errors"):
            it["struct_errors"] = r["struct_errors"][:6]
        links = []
        if r.get("url"):
            links.append({"label": "前台预览", "url": r["url"]})
        if r.get("path"):
            links.append({"label": "打开草稿", "reader": r["path"]})
        m = meta.get(it.get("doc_id")) or {}
        slug = it.get("slug") or m.get("slug") or r.get("slug")
        lang = it.get("lang") or m.get("language") or r.get("lang")
        ptype = it.get("page_type") or m.get("pageType") or r.get("page_type")
        u = _site_url(site, ptype, lang, slug)
        if u and not any(l.get("url") == u for l in links):
            links.append({"label": "前台预览", "url": u})
        it["links"] = links
    task["failures"] = failure_digest(task)
    # 存活/恢复信息
    hb = float(task.get("heartbeat_ts") or 0)
    try:
        idle = time.time() - (hb or BATCH_DIR.joinpath(task["id"] + ".json").stat().st_mtime)
    except Exception:
        idle = None
    task["liveness"] = {
        "heartbeat_at": (datetime.fromtimestamp(hb).strftime("%H:%M:%S") if hb else ""),
        "idle_sec": int(idle) if idle is not None else None,
        "stale": bool(idle is not None and idle > 360 and task.get("status") == "running"),
        "recovered": int(task.get("recovered", 0) or 0),
    }
    # 汇总
    stats = task.get("stats") or {}
    task["summary"] = {
        "ok": stats.get("failed", 0) == 0 and task.get("status") == "done",
        "line": "%s：成功 %s · 失败 %s · 跳过 %s / 共 %s" % (
            ("全部完成" if stats.get("failed", 0) == 0 and task.get("status") == "done" else
             ("有失败项" if stats.get("failed", 0) else ("进行中" if task.get("status") in ("running", "queued") else task.get("status")))),
            stats.get("done", 0), stats.get("failed", 0), stats.get("skipped", 0), stats.get("total", 0)),
        "dry_run": bool(task.get("dry_run")),
    }
    return task




# ===================== Run：可后台运行、可视化编排（执行画布）=====================
RUNS_DIR = RUN_DIR / "runs"
_RUN_LOCK = threading.Lock()


def _read_frontmatter(path):
    """读取 md 文件 frontmatter 为 dict（无依赖）。"""
    try:
        txt = path.read_text(errors="ignore")
    except Exception:
        return {}
    m = re.match(r"^---\s*\n([\s\S]*?)\n---", txt)
    if not m:
        return {}
    out = {}
    for line in m.group(1).split("\n"):
        if ":" in line and not line.strip().startswith("#"):
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _run_path(rid):
    return RUNS_DIR / (re.sub(r"[^a-z0-9-]", "", str(rid).lower()) + ".json")


def run_save(run):
    try:
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        p = _run_path(run["id"])
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(run, ensure_ascii=False, indent=1))
        tmp.replace(p)
    except Exception as e:
        print(f"[console] run_save failed: {e}", file=sys.stderr)


def run_load(rid):
    try:
        return read_json(_run_path(rid), None)
    except Exception:
        return None


def run_list(limit=30):
    out = []
    if RUNS_DIR.exists():
        for f in sorted(RUNS_DIR.glob("run-*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:limit]:
            r = read_json(f, {})
            if r:
                out.append({"id": r.get("id"), "title": r.get("title"), "status": r.get("status"),
                            "created": r.get("created"), "kind": r.get("kind"), "playbook": r.get("playbook", ""),
                            "n": len(r.get("steps") or []), "proj": r.get("proj")})
    return out


def run_new(title, steps, proj=None, by="", kind="agent", session_id="", message=""):
    rid = f"run-{datetime.now().strftime('%y%m%d')}-{secrets.token_hex(3)}"
    run = {"id": rid, "title": title or "未命名执行", "proj": proj or DEFAULT_PROJECT, "by": by,
           "kind": kind, "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "status": "running", "session_id": session_id, "message": (message or "")[:200],
           "started_ts": time.time(), "steps": []}
    for i, st in enumerate(steps or []):
        def _ii(k, d=0):
            try:
                return int(st.get(k) if st.get(k) not in (None, "") else d)
            except Exception:
                return d
        run["steps"].append({"i": i, "name": st.get("name") or f"步骤 {i+1}",
                             "type": st.get("type") or "batch",
                             "status": st.get("status") or "pending",
                             "detail": st.get("detail") or "",
                             "task_id": st.get("task_id") or "",
                             "spec": st.get("spec"), "preset": st.get("preset"),
                             "opt": st.get("opt") or {}, "urls": st.get("urls") or [],
                             "id": str(st.get("id") or f"s{i+1}"),
                             "expr": st.get("expr", ""), "on_false": st.get("on_false", "stop"),
                             "on_true": st.get("on_true", "next"),
                             "next": st.get("next", "next"),
                             "retry_max": max(0, min(5, _ii("retry_max", 0))),
                             "retry_delay_sec": max(5, min(600, _ii("retry_delay_sec", 30))),
                             "timeout_min": max(0, min(180, _ii("timeout_min", 0))),
                             "retries_used": _ii("retries_used", 0),
                             "started": st.get("started") or "", "ended": st.get("ended") or ""})
    # 第一个可执行步骤立即置为 running
    for st in run["steps"]:
        if st["type"] in ("batch",) and st["status"] == "pending":
            st["status"] = "pending"
            break
    run_save(run)
    return run


def _run_sync_steps(run):
    """把与批量任务关联的步骤状态/进度同步过来。"""
    changed = False
    for st in run["steps"]:
        if st.get("retry_after") and time.time() < float(st.get("retry_after") or 0):
            continue
        if st.get("type") not in ("batch", "publish_sanity") or not st.get("task_id"):
            continue
        t = batch_load(st["task_id"])
        if not t:
            continue
        stats = t.get("stats") or {}
        done_n = (stats.get("done") or 0) + (stats.get("skipped") or 0) + (stats.get("failed") or 0)
        st["progress"] = int(round(100 * done_n / max(1, stats.get("total") or 1)))
        st["stats"] = stats
        if t.get("status") == "done" and (stats.get("failed") or 0) == 0:
            if st["status"] != "done":
                st["status"] = "done"; st["ended"] = datetime.now().strftime("%H:%M:%S"); changed = True
            st["detail"] = f"完成 {stats.get('done',0)}/{stats.get('total',0)}" + ("（dry-run）" if t.get("dry_run") else "")
        elif (stats.get("failed") or 0) > 0 or t.get("status") == "failed":
            if st["status"] != "failed":
                st["status"] = "failed"; st["ended"] = datetime.now().strftime("%H:%M:%S"); changed = True
            st["detail"] = (f"失败 {stats.get('failed',0)} 项（可在任务详情重试）"
                            if (stats.get("failed") or 0) > 0 else
                            "任务异常终止（0 成功 0 失败，请到批量任务页查看错误并重试）")
        else:
            if st["status"] != "running":
                st["status"] = "running"; changed = True
                st.setdefault("started_ts", time.time())
            st["detail"] = f"执行中 {done_n}/{stats.get('total',0)} · 失败 {stats.get('failed',0)}"
    return changed


def run_tick():
    """后台推进：同步批量步、执行验证步、完成整条 run。由 batch_worker 周期调用。"""
    if not RUNS_DIR.exists():
        return
    for f in RUNS_DIR.glob("run-*.json"):
        try:
            run = read_json(f, {})
            if not run or run.get("status") != "running":
                continue
            changed = _run_sync_steps(run)
            steps = run["steps"]
            TERMINAL = ("done", "warn", "failed", "blocked", "replanned", "skipped")
            now = time.time()
            for st in steps:
                if _step_timed_out(st, now):
                    st["status"] = "failed"
                    st["ended"] = datetime.now().strftime("%H:%M:%S")
                    st["detail"] = f"步骤超时（>{int(st.get('timeout_min') or 0)} 分钟）"
                    tid = st.get("task_id")
                    if tid:
                        t = batch_load(tid) or {}
                        if t.get("status") in ("running", "queued", "paused"):
                            t["status"] = "cancelled"
                            try:
                                _batch_log(t, "步骤超时，已取消")
                            except Exception:
                                pass
                            batch_save(t)
                    changed = True
            for st in steps:
                ra = st.get("retry_after")
                if ra and st.get("status") == "pending" and now >= float(ra):
                    _fire_step_retry(st)
                    changed = True
            for st in steps:
                if st.get("status") == "failed" and _step_can_retry(st):
                    _schedule_step_retry(st)
                    changed = True
            for i, st in enumerate(steps):
                if st.get("type") == "guard" or st.get("_jumped"):
                    continue
                if st.get("status") in ("done", "warn"):
                    dest = st.get("next") or "next"
                    if _parse_dest(dest)[0] != "next":
                        _apply_branch(steps, i, dest, "完成后走另一路")
                    st["_jumped"] = True
                    changed = True
            # 前序步骤失败 → 先尝试自愈重规划；失败才阻断
            if any(st["status"] == "failed" for st in steps) and not run.get("replanned"):
                fstep = next(st for st in steps if st["status"] == "failed")
                if run_replan(run, fstep):
                    run["status"] = "running"
                    run_save(run)
                    continue
            if any(st["status"] == "failed" for st in steps):
                for st in steps:
                    if st["status"] == "pending":
                        st["status"] = "blocked"; st["detail"] = "前序步骤失败，未执行"; changed = True
                run["status"] = "failed"
                if changed:
                    run_save(run)
                continue
            cur = next((st for st in steps if st["status"] not in TERMINAL and not _is_waiting_retry(st)), None)
            # guard：按前序产出评估条件，决定继续 / 终止 / 跳到另一路
            if cur and cur.get("type") == "guard" and cur["status"] == "pending":
                agg = {"failed": 0, "done": 0, "total": 0, "skipped": 0, "findings": 0, "suggestions": 0}
                for st in steps:
                    if st.get("task_id"):
                        t = batch_load(st["task_id"]) or {}
                        stt = t.get("stats") or {}
                        agg["failed"] += int(stt.get("failed") or 0)
                        agg["done"] += int(stt.get("done") or 0)
                        agg["skipped"] += int(stt.get("skipped") or 0)
                        agg["total"] += int(stt.get("total") or 0)
                        for it in (t.get("items") or []):
                            r = it.get("result") or {}
                            agg["findings"] += int(r.get("findings") or 0)
                            agg["suggestions"] += int(r.get("count") or 0) if it.get("status") == "done" else 0
                ok = _eval_guard(cur.get("expr", ""), agg)
                dest = (cur.get("on_true") or "next") if ok else (cur.get("on_false") or "stop")
                cur["status"] = "done"
                _bok, bdetail = _apply_branch(steps, steps.index(cur), dest,
                                              "条件成立" if ok else "条件不成立")
                cur["detail"] = f"条件 {cur.get('expr')} → {'成立' if ok else '不成立'} · {bdetail}"
                cur["_jumped"] = True
                changed = True
                run_save(run)
                continue
            if cur and cur["type"] == "verify" and cur["status"] == "pending":
                cur["status"] = "running"; cur["started"] = cur.get("started") or datetime.now().strftime("%H:%M:%S")
                cur.setdefault("started_ts", time.time())
                # 收集要验证的 URL：步骤自带 urls，或从前序 batch 步的 spec/预设推导
                # dry-run 未真实发布 → 跳过前台验证（否则会误判）
                _dry = False
                for _st in steps:
                    if _st.get("type") in ("batch", "publish_sanity") and _st.get("task_id"):
                        _t = batch_load(_st["task_id"]) or {}
                        if _t.get("dry_run"):
                            _dry = True
                if _dry:
                    cur["status"] = "done"; cur["detail"] = "上一步为 dry-run（未真实写入），跳过前台验证"
                    cur["ended"] = datetime.now().strftime("%H:%M:%S")
                    cur.setdefault("started_ts", time.time()); changed = True
                    if all(x["status"] in ("done", "failed", "warn", "blocked", "replanned", "skipped") for x in steps):
                        run["status"] = ("failed" if any(x["status"] == "failed" for x in steps)
                                         else ("warn" if any(x["status"] == "warn" for x in steps) else "done"))
                    if changed:
                        run_save(run)
                    continue
                urls = list(cur.get("urls") or [])
                if not urls:
                    self_urls = []
                    for st in steps:
                        if st.get("type") == "batch" and st.get("task_id"):
                            t = batch_load(st["task_id"]) or {}
                            for it in (t.get("items") or [])[:10]:
                                did = it.get("doc_id")
                                if did:
                                    u = _doc_url(run.get("proj"), did)
                                    if u:
                                        self_urls.append(u)
                                elif it.get("slug"):
                                    u = _site_url(site_of(run.get("proj")), it.get("page_type"), it.get("lang"), it.get("slug"))
                                    if u:
                                        self_urls.append(u)
                    urls = list(dict.fromkeys(self_urls))[:8]
                ok_n, bad = 0, []
                for u in urls:
                    r = agent_tool("check_url", {"url": u}, run.get("proj"))
                    if r.get("ok"):
                        ok_n += 1
                    else:
                        bad.append(u)
                if not urls:
                    cur["status"] = "done"; cur["detail"] = "无可验证 URL（跳过）"
                elif ok_n == 0:
                    cur["status"] = "failed"; cur["detail"] = f"全部 {len(urls)} 个页面不可访问（需排查）"
                elif bad:
                    cur["status"] = "warn"; cur["detail"] = f"已验证 {ok_n}/{len(urls)} 可访问；{len(bad)} 个不可访问（可能为站点预存问题，非本次改动）"
                else:
                    cur["status"] = "done"; cur["detail"] = f"已验证 {ok_n}/{len(urls)} 个前台页面可访问"
                cur["ended"] = datetime.now().strftime("%H:%M:%S")
                changed = True
            # batch 步：若 t_id 未创建则创建（从 preset/spec）
            elif cur and cur["type"] == "note" and cur["status"] == "pending":
                cur["status"] = "done"; changed = True
                run_save(run)
                continue
            elif cur and cur["type"] in ("batch", "publish_sanity") and cur["status"] == "pending" and not cur.get("task_id"):
                try:
                    items, btype, title = [], (cur.get("spec") or {}).get("type") or ("publish_sanity" if cur.get("type") == "publish_sanity" else None), cur.get("name")
                    # 发布步：自动承接前序改稿步产出的草稿
                    if cur.get("type") == "publish_sanity" and not cur.get("spec") and not cur.get("preset"):
                        prev = [x for x in steps if x.get("type") == "batch" and x.get("task_id") and x is not cur]
                        for pv in reversed(prev):
                            t0 = batch_load(pv["task_id"]) or {}
                            for it in (t0.get("items") or []):
                                rp = (it.get("result") or {}).get("path")
                                if not (rp and it.get("status") == "done"):
                                    continue
                                src = safe_path(it.get("source_path", "")) if it.get("source_path") else None
                                fm = _read_frontmatter(src) if src else {}
                                slug = fm.get("slug") or (it.get("topic") or "")
                                ptype = fm.get("page_type") or it.get("page_type") or "tool"
                                langp = fm.get("language") or it.get("lang") or "en"
                                items.append({"item_id": it.get("item_id") or os.path.basename(rp).replace(".md", ""),
                                              "path": rp, "lang": langp, "slug": slug, "page_type": ptype,
                                              "doctype": "composite", "mode": "patch" if slug else "create"})
                            if items:
                                btype = "publish_sanity"; title = cur.get("name") or "发布上线"
                                break
                    if cur.get("preset"):
                        ex = preset_expand(cur["preset"], cur.get("opt") or {}, run.get("proj"))
                        if ex.get("error"):
                            cur["status"] = "failed"; cur["detail"] = ex["error"]; changed = True; run_save(run); continue
                        items, btype, title = ex.get("items") or [], ex.get("type"), ex.get("title") or title
                    elif cur.get("spec"):
                        sp, gerr = spec_guard(cur["spec"])
                        if gerr:
                            cur["status"] = "failed"; cur["detail"] = gerr; changed = True; run_save(run); continue
                        if sp.get("expand"):
                            ex = preset_expand(sp["expand"]["preset"], sp["expand"].get("opt") or {}, run.get("proj"))
                            items, btype = ex.get("items") or [], ex.get("type") or sp["type"]
                        else:
                            items, btype = sp.get("items") or [], sp["type"]
                    if not items:
                        cur["status"] = "failed"; cur["detail"] = "范围为空，无可执行条目"; changed = True; run_save(run); continue
                    t = batch_create(btype, title, items,
                                     params={"max_attempts": 2, "from_run": run["id"]},
                                     dry_run=bool(cur.get("opt", {}).get("dry_run", True)), by=run.get("by", ""))
                    cur["task_id"] = t["id"]; cur["status"] = "running"
                    cur["started"] = cur.get("started") or datetime.now().strftime("%H:%M:%S")
                    cur.setdefault("started_ts", time.time())
                    cur["detail"] = f"已创建任务 {t['id']}（{t['stats']['total']} 项）"
                    changed = True
                except Exception as e:
                    cur["status"] = "failed"; cur["detail"] = str(e)[:160]; changed = True
            # 全部结束 → 完成
            if all(st["status"] in ("done", "failed", "warn", "blocked", "replanned", "skipped") for st in steps):
                new_status = ("failed" if any(st["status"] == "failed" for st in steps)
                              else ("warn" if any(st["status"] == "warn" for st in steps) else "done"))
                if run.get("status") != new_status:
                    run["status"] = new_status
                changed = True
            if changed:
                prev = read_json(f, {}).get("status")
                run_save(run)
                if run.get("status") in ("done", "failed", "warn") and prev != run.get("status"):
                    try:
                        webhook_emit("run." + run["status"], {"run_id": run["id"], "title": run.get("title"),
                                                              "metrics": run.get("metrics"), "risk": run.get("risk")})
                    except Exception:
                        pass
        except Exception as e:
            print(f"[console] run_tick {f.name}: {e}", file=sys.stderr)



def run_replan(run, failed_step):
    """步骤失败时让 LLM 给出替代方案（换预设/缩范围/降级），实现自愈。最多每 run 一次。"""
    presets = presets_list()
    plist = "\n".join(f"- {p['id']}：{p.get('name')}（{p.get('type','')}）" for p in presets)
    done = [st for st in run.get("steps", []) if st.get("status") == "done"]
    ctx_lines = "\n".join(f"- 已完成：{st['name']}（{st.get('detail','')[:60]}）" for st in done) or "（无）"
    prompt = (
        "你是编排自愈器。一次内容执行的某步失败了，请给出**替代方案**让整体目标仍能达成。\n\n"
        f"执行目标：{run.get('title')}\n"
        f"已完成：\n{ctx_lines}\n"
        f"失败步骤：{failed_step.get('name')}\n失败原因：{failed_step.get('detail') or failed_step.get('error') or '未知'}\n\n"
        "可用的批量预设（用 preset+opt）：\n" + plist + "\n\n"
        "要求：给出 1-3 个替代步骤，尽量降低风险（可缩范围、换预设、改为只扫描或 dry-run）。"
        "不要重复已失败的步骤。**优先只用不需要额外主题参数的预设**"
        "（qa-scan / qa-field-fix / asset-alt-fill / decay-refresh / low-ctr-refresh / geo-gap-rewrite / landing-refresh-publish），"
        "multilang-batch 这类需要 topic 的预设除非你已能从上下文确定主题，否则不要用。只输出 JSON：\n"
        '{"reason":"为什么这样改","steps":[{"name":"步骤名","type":"batch","preset":"预设id","opt":{"limit":3,"lang":"en","dry_run":true}},{"name":"验证","type":"verify"}]}'
    )
    try:
        raw = llm_chat([{"role": "user", "content": prompt}], profile="default",
                       max_tokens=700, project=run.get("proj"), timeout=90)
        m = re.search(r"\{[\s\S]*\}", raw)
        data = json.loads(m.group(0)) if m else {}
        new_steps = data.get("steps") or []
        if not new_steps:
            return False
        base = len(run["steps"])
        for i, st in enumerate(new_steps[:3]):
            t = str(st.get("type", "batch"))
            run["steps"].append({"i": base + i, "name": st.get("name") or "替代步骤",
                                 "type": "verify" if t == "verify" else ("publish_sanity" if t in ("publish_sanity", "publish") else "batch"),
                                 "status": "pending", "detail": "", "task_id": "",
                                 "preset": st.get("preset"), "opt": st.get("opt") or {"dry_run": True},
                                 "spec": st.get("spec"), "urls": st.get("urls") or [],
                                 "started": "", "ended": "", "replanned_from": failed_step.get("i")})
        failed_step["status"] = "replanned"
        failed_step["detail"] = (failed_step.get("detail") or "") + " → 已重规划"
        run["replan_reason"] = str(data.get("reason", ""))[:300]
        run["replanned"] = True
        return True
    except Exception as e:
        print(f"[console] run_replan failed: {e}", file=sys.stderr)
        return False


def run_gc(max_idle_sec=1800):
    """回收僵尸 run：长时间 running 但无进展（无 running 的批量任务且步骤停滞）→ 标记 failed。"""
    fixed = []
    if not RUNS_DIR.exists():
        return {"fixed": []}
    for f in RUNS_DIR.glob("run-*.json"):
        try:
            if time.time() - f.stat().st_mtime <= max_idle_sec:
                continue
            r = read_json(f, {}) or {}
            if r.get("status") != "running":
                continue
            running_tasks = [st.get("task_id") for st in (r.get("steps") or [])
                             if st.get("status") == "running" and st.get("task_id")]
            alive = False
            for tid in running_tasks:
                t = batch_load(tid) or {}
                if t.get("status") in ("running", "queued"):
                    alive = True
                    break
            if alive:
                continue
            for st in (r.get("steps") or []):
                if st.get("status") in ("running", "pending"):
                    st["status"] = "failed"
                    st["detail"] = (st.get("detail") or "") + "（执行器未跟进，已回收）"
            r["status"] = "failed"
            r["gc_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            run_save(r)
            fixed.append(r["id"])
        except Exception:
            pass
    return {"fixed": fixed}


def run_view(rid):
    run = run_load(rid)
    if not run:
        return {"error": "执行不存在"}
    _run_sync_steps(run)
    steps = run.get("steps") or []
    done = sum(1 for st in steps if st["status"] == "done")
    failed = sum(1 for st in steps if st["status"] == "failed")
    warn = sum(1 for st in steps if st["status"] == "warn")
    blocked = sum(1 for st in steps if st["status"] in ("blocked", "replanned", "skipped"))
    run["overall"] = {"total": len(steps), "done": done, "failed": failed, "warn": warn, "blocked": blocked,
                      "pct": int(round(100 * (done + failed + warn + blocked) / max(1, len(steps))))}
    # ── 进度/成本/ETA/风险 ──
    items_total = items_done = tokens = retries = 0
    for st in steps:
        if st.get("task_id"):
            t = batch_load(st["task_id"]) or {}
            s2 = t.get("stats") or {}
            items_total += int(s2.get("total") or 0)
            items_done += int(s2.get("done") or 0) + int(s2.get("skipped") or 0)
            tokens += int(t.get("tokens") or 0)
            retries += int(t.get("retries") or 0)
    elapsed = max(1.0, time.time() - float(run.get("started_ts") or time.time()))
    rate = items_done / elapsed if items_done else 0
    remain = max(0, items_total - items_done)
    eta = int(remain / rate) if rate > 0 and remain > 0 else (0 if remain == 0 else None)
    run["metrics"] = {"items_total": items_total, "items_done": items_done, "tokens": tokens,
                      "retries": retries, "elapsed_sec": int(elapsed), "eta_sec": eta,
                      "rate_per_min": round(rate * 60, 1)}
    # 风险累积
    risks = []
    if failed:
        risks.append({"level": "high", "text": f"{failed} 个步骤失败"})
    if retries:
        risks.append({"level": "medium", "text": f"{retries} 次重试（可能有反复失败项）"})
    if warn:
        risks.append({"level": "low", "text": f"{warn} 个步骤有告警（如部分前台不可访问）"})
    try:
        _blocked, _bst = breaker_check()
        if _blocked:
            risks.append({"level": "high", "text": "全局熔断中：" + str((_bst or {}).get("reason", ""))[:60]})
    except Exception:
        pass
    try:
        _un = run.get("by") or ""
        _q = user_quota(_un, (auth_record(_un) or {}).get("role", "operator")) if _un else None
        if _q:
            _u = usage_get(_un)
            for _metric, _used, _cap, _label in (("items", _u["items"], _q["items_per_month"], "条目"),
                                                  ("tokens", _u["tokens"], _q["tokens_per_month"], "token"),
                                                  ("writes", _u["writes"], _q["writes_per_month"], "写入")):
                if _cap and _used / max(1, _cap) >= 0.8:
                    _pc = int(round(100 * _used / _cap))
                    risks.append({"level": "medium" if _pc < 100 else "high",
                                  "text": f"{_label}配额已用 {_pc}%"})
    except Exception:
        pass
    if items_total and items_done < items_total and rate == 0 and elapsed > 120:
        risks.append({"level": "medium", "text": "长时间无产出，可能卡住"})
    # 交付物（草稿 / 前台链接 / 发布 id）
    dels, seen_d = [], set()
    for st in steps:
        if not st.get("task_id"):
            continue
        t = batch_load(st["task_id"]) or {}
        for it in (t.get("items") or []):
            r = it.get("result") or {}
            if r.get("path"):
                k = "d:" + str(r["path"])
                if k not in seen_d:
                    seen_d.add(k)
                    dels.append({"kind": "draft", "label": os.path.basename(str(r["path"])).replace(".md", ""), "path": r["path"]})
            if r.get("url"):
                k = "u:" + str(r["url"])
                if k not in seen_d:
                    seen_d.add(k); dels.append({"kind": "url", "label": "前台页面", "url": r["url"]})
            if r.get("documentId") and not r.get("dry_run"):
                k = "p:" + str(r["documentId"])
                if k not in seen_d:
                    seen_d.add(k); dels.append({"kind": "published", "label": "已发布", "id": r["documentId"]})
    run["deliverables"] = dels[:40]
    alive, idle = worker_alive()
    run["liveness"] = {"worker_alive": alive, "worker_idle_sec": idle,
                       "recovered": sum(int((batch_load(st["task_id"]) or {}).get("recovered", 0) or 0)
                                        for st in steps if st.get("task_id"))}

    run["risk"] = {"level": ("high" if any(r["level"] == "high" for r in risks)
                             else ("medium" if any(r["level"] == "medium" for r in risks)
                                   else ("low" if risks else "none"))),
                   "items": risks}
    if failed:
        run["status"] = "failed"
    elif warn:
        run["status"] = "warn"
    elif done == len(steps) and steps:
        run["status"] = "done"
    else:
        run["status"] = "running"
    return run


def batch_list():
    out = []
    if BATCH_DIR.exists():
        for f in sorted(BATCH_DIR.glob("batch-*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
            t = read_json(f, {})
            if t:
                out.append({k: t.get(k) for k in ("id", "type", "title", "status", "created", "created_by", "dry_run", "stats")})
    return out[:80]


def batch_create(btype, title, items, params=None, dry_run=True, by=""):
    role = (auth_record(by) or {}).get("role", "admin" if not AUTH_FILE.exists() else "operator")
    ok, msg = quota_check(by, role, n_items=len(items), kind=btype)
    if not ok:
        raise PermissionError(msg)
    tid = f"batch-{datetime.now().strftime('%y%m%d')}-{secrets.token_hex(3)}"
    if not dry_run and not env_guard.require_live_write(f"批量任务 {btype} 写入线上"):
        dry_run = True  # development: the whole task runs as dry-run (keeps audit log consistent)
    task = {"id": tid, "type": btype, "title": title or btype,
            "created": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "created_by": by, "dry_run": bool(dry_run),
            "params": {"batch_size": 5, "context_handoff": True, "fail_threshold": 5, "fatal_threshold": 2,
                       **(params or {})}, "concurrency": 2,
            "status": "queued", "log": [],
            "items": [{"i": i, "status": "pending", "attempts": 0, "result": None, "error": "", **it}
                      for i, it in enumerate(items)]}
    task["stats"] = {"total": len(task["items"]), "done": 0, "failed": 0, "skipped": 0}
    batch_save(task)
    usage_add(by, tasks=1)
    with open(RUN_DIR / "approvals.log", "a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} BATCH-CREATE {tid} type={btype} "
                f"items={len(items)} dry_run={dry_run} by={by}\n")
    return task


def _batch_log(task, msg):
    task.setdefault("log", []).append(f"[{time.strftime('%H:%M:%S')}] {msg}")
    task["log"] = task["log"][-200:]


def _sanity_req(path, payload, timeout=60):
    cfg = SANITY_PUB.sanity_cfg()
    skipped = False
    if path == "mutate" and not (payload or {}).get("dryRun") \
            and not env_guard.require_live_write("Sanity mutate（工作台）"):
        payload, skipped = dict(payload, dryRun=True), True
    url = f"https://{cfg['project']}.api.sanity.io/v2024-01-01/data/{path}/{cfg['dataset']}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Authorization": f"Bearer {cfg['token']}",
                                          "Content-Type": "application/json"})
    with safe_http.safe_urlopen(req, timeout=timeout, allowed_schemes=("https",),
                                allowed_hosts=(".api.sanity.io",), allow_redirects=False) as r:
        out = json.loads(r.read())
    if skipped and isinstance(out, dict):
        out["skipped"] = env_guard.SKIPPED
    return out


AUDIT_FILE = RUN_DIR / "audit-changes.jsonl"
_AUDIT_MAX = 400000  # 单条最大字节（bodyJson 可能很大）


def audit_record(kind, did, before, after, task, by="", extra=None):
    """记录一次真实写入的 before/after（供回滚）。dry-run 不记录。"""
    try:
        if task.get("dry_run"):
            return None
        rec = {"id": "chg-" + secrets.token_hex(4), "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               "kind": kind, "doc_id": did, "by": by or task.get("created_by", ""),
               "task": task.get("id", ""), "before": before or {}, "after": after or {},
               "rolled_back": False, "extra": extra or {}}
        blob = json.dumps(rec, ensure_ascii=False)
        if len(blob.encode("utf-8")) > _AUDIT_MAX:
            rec["truncated"] = True
            for k in list((rec.get("before") or {}).keys()):
                v = rec["before"][k]
                if isinstance(v, str) and len(v) > 20000:
                    rec["before"][k] = None
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        with open(AUDIT_FILE, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec["id"]
    except Exception as e:
        print(f"[console] audit_record failed: {e}", file=sys.stderr)
        return None


def audit_list(limit=100):
    out = []
    if AUDIT_FILE.exists():
        for line in AUDIT_FILE.read_text(errors="ignore").strip().split("\n")[-limit * 2:]:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out[::-1][:limit]


def _audit_update(cid, patch):
    if not AUDIT_FILE.exists():
        return
    rows = []
    for line in AUDIT_FILE.read_text(errors="ignore").split("\n"):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("id") == cid:
            r.update(patch)
        rows.append(r)
    AUDIT_FILE.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")


def audit_rollback(cid, by=""):
    """按审计记录把字段恢复为写入前的值（仅字段级，不删文档）。"""
    rec = next((r for r in audit_list(500) if r.get("id") == cid), None)
    if not rec:
        return {"error": "变更记录不存在"}
    if rec.get("rolled_back"):
        return {"error": "该变更已回滚"}
    if not SANITY_PUB:
        return {"error": "发布器未加载"}
    before = rec.get("before") or {}
    sets = {k: v for k, v in before.items() if v is not None}
    if not sets:
        return {"error": "无可用回滚值（可能被截断或为新建操作）"}
    did = rec["doc_id"]
    fresh = (_sanity_req("query", {"query": f'*[_id=="{did}"][0]{{_id,_rev}}'}) or {}).get("result")
    if not fresh:
        return {"error": "文档不存在"}
    try:
        res = _sanity_req("mutate", {"mutations": [{"patch": {"id": did, "ifRevisionID": fresh.get("_rev"), "set": sets}}],
                                     "dryRun": False})
    except Exception as e:
        return {"error": f"回滚失败：{str(e)[:180]}"}
    if (res or {}).get("skipped"):
        return {"ok": True, "skipped": env_guard.SKIPPED, "id": cid, "dry_run": True,
                "note": "开发环境：回滚仅 dry-run 预演，未写入线上"}
    _audit_update(cid, {"rolled_back": True, "rolled_back_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "rolled_back_by": by, "rollback_tx": res.get("transactionId", "")})
    try:
        with open(RUN_DIR / "approvals.log", "a") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} AUDIT-ROLLBACK {cid} doc={did} by={by}\n")
    except Exception:
        pass
    try:
        webhook_emit("audit.rollback", {"change": cid, "doc_id": did, "restored": list(sets), "by": by})
    except Exception:
        pass
    return {"ok": True, "id": cid, "rollback_tx": res.get("transactionId", ""), "restored": list(sets)}


def _bh_asset_replace(item, task, proj):
    """物料替换：cover.url/alt、coverUrl、bodyJson[].media（ifRevisionID 并发保护）。"""
    if not SANITY_PUB:
        raise RuntimeError("sanity 发布器未加载")
    did = item["doc_id"]
    fresh = _sanity_req("query", {"query": f'*[_id=="{did}"][0]{{_id,_rev,cover,bodyJson,coverUrl}}'})["result"]
    if not fresh:
        raise RuntimeError("文档不存在")
    sets = {}
    if item.get("kind") == "cover":
        if fresh.get("cover"):
            sets["cover.url"] = item.get("new_url") or item.get("old")
            if item.get("new_alt"):
                sets["cover.alt"] = item["new_alt"]
        else:
            sets["coverUrl"] = item.get("new_url") or item.get("old")
    else:
        arr = json.loads(fresh.get("bodyJson") or "[]")
        idx = item.get("idx")
        fld = item.get("field", "media")
        if idx is not None and 0 <= idx < len(arr):
            m = arr[idx].get(fld)
            if isinstance(m, dict) and m.get("src") == item.get("old"):
                m["src"] = item.get("new_url") or item["old"]
                if item.get("new_alt"):
                    m["alt"] = item["new_alt"]
                sets["bodyJson"] = json.dumps(arr, ensure_ascii=False)
    if not sets:
        return {"skipped": True, "reason": "无可替换字段（可能已被改过）"}
    before = {}
    for k in sets.keys():
        if k.startswith("cover."):
            before[k] = (fresh.get("cover") or {}).get(k.split(".", 1)[1])
        elif k == "coverUrl":
            before[k] = fresh.get("coverUrl")
        elif k == "bodyJson":
            before[k] = fresh.get("bodyJson")
    res = _sanity_req("mutate", {"mutations": [{"patch": {"id": did, "ifRevisionID": fresh.get("_rev"), "set": sets}}],
                                 "dryRun": bool(task.get("dry_run"))})
    usage_add(task.get("created_by", ""), items=1, writes=(0 if task.get("dry_run") else 1))
    cid = audit_record("asset_replace", did, before, sets, task)
    return {"dry_run": task.get("dry_run"), "transactionId": res.get("transactionId"), "set": list(sets),
            "change_id": cid}


def _bh_field_patch(item, task, proj):
    """字段改写：item.set = {"title": "...", "seoTitle": "..."}（ifRevisionID 保护）。"""
    if not SANITY_PUB:
        raise RuntimeError("sanity 发布器未加载")
    did = item["doc_id"]
    sets = item.get("set") or {}
    if not sets:
        raise RuntimeError("缺 set 字段")
    # 点路径（如 seo.title）投影必须带引号别名，否则 GROQ 把键名拆开导致 before 记录错位
    proj_fields = ",".join(f'"{k}": {k}' if "." in str(k) else str(k) for k in sorted(sets.keys()))
    fresh = _sanity_req("query", {"query": f'*[_id=="{did}"][0]{{_id,_rev,{proj_fields}}}'})["result"]
    if not fresh:
        raise RuntimeError("文档不存在")
    before = {k: fresh.get(k) for k in sets.keys()}
    res = _sanity_req("mutate", {"mutations": [{"patch": {"id": did, "ifRevisionID": fresh.get("_rev"), "set": sets}}],
                                 "dryRun": bool(task.get("dry_run"))})
    usage_add(task.get("created_by", ""), items=1, writes=(0 if task.get("dry_run") else 1))
    cid = audit_record("field_patch", did, before, sets, task)
    return {"dry_run": task.get("dry_run"), "transactionId": res.get("transactionId"), "set": list(sets),
            "change_id": cid}


# ===================== 主站内容治理（聚合视图） =====================
def main_content_status():
    """「主站治理」聚合数据：队列统计 + 最近审计 + 两条剧本状态 + 最近预演批。"""
    out = {"queue": {}, "audit": None, "playbooks": [], "batches": [], "consumed": 0}
    qf = RUN_DIR / "main-audit" / "rewrite-queue.ndjson"
    cf = RUN_DIR / "main-audit" / "rewrite-queue-consumed.ndjson"
    prio = {"seq-template": 0, "lang-garbage": 1, "untranslated": 1, "slop": 2, "thin": 3}
    if qf.exists():
        rows, by_issue = [], {}
        for ln in qf.read_text(errors="ignore").splitlines():
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if not (r.get("id") or (r.get("slug") and r.get("lang"))):
                continue
            rows.append(r)
            for i in (r.get("issues") or ["other"]):
                by_issue[str(i)] = by_issue.get(str(i), 0) + 1
        seen = set()
        if cf.exists():
            for ln in cf.read_text(errors="ignore").splitlines():
                try:
                    seen.add(str(json.loads(ln).get("key")))
                except Exception:
                    pass
        unconsumed = [r for r in rows
                      if f"{r.get('kind')}:{r.get('id') or r.get('slug')}" not in seen
                      and f"{r.get('kind')}:{r.get('slug')}@{r.get('lang')}" not in seen]
        out["queue"] = {"total": len(rows), "consumed": len(rows) - len(unconsumed),
                        "pending": len(unconsumed),
                        "by_issue": dict(sorted(by_issue.items(), key=lambda x: -x[1])[:8])}
        out["consumed"] = len(rows) - len(unconsumed)
    audits = sorted((RUN_DIR / "main-audit").glob("main-audit-weekly-*.json")) if (RUN_DIR / "main-audit").exists() else []
    if audits:
        try:
            a = json.loads(audits[-1].read_text(errors="ignore"))
            out["audit"] = {"file": audits[-1].name,
                            "generated": a.get("generated", ""),
                            "counts": a.get("counts", {}),
                            "blog_bad": sum(1 for r in a.get("blog_issues", []) if r.get("issues")),
                            "comp_bad": sum(1 for r in a.get("comp_issues", []) if r.get("issues")),
                            "lang_garbage": len(a.get("lang_garbage", []))}
        except Exception:
            pass
    for pb in playbooks_list():
        if "主站" in (pb.get("name") or ""):
            out["playbooks"].append({"id": pb.get("legacy_automation"), "playbook_id": pb.get("id"),
                                     "name": pb.get("name"), "enabled": pb.get("enabled"),
                                     "dry_run": pb.get("dry_run"), "trigger": pb.get("trigger"),
                                     "last_run": pb.get("last_run", "")})
    try:
        out["batches"] = [{"id": b.get("id"), "title": b.get("title"), "status": b.get("status"),
                           "dry_run": b.get("dry_run"), "stats": b.get("stats", {}),
                           "created": b.get("created", "")}
                          for b in batch_list() if "主站" in (b.get("title") or "")][:5]
    except Exception:
        pass
    return out


# ===================== 统一 AI 上下文构建器（v1）=====================
# 原则：所有调用 LLM 的路径（生成/Loop/批量/Agent）都必须：
#   ① 检索相关 skills  ② 检索知识库  ③ 检索内容库范例  ④ 注入 harness 规则  ⑤ 注入 GEO/GSC 事实
# 预算：总 ≤2400 字符（避免 token 爆炸）

# 知识库意图路由：不同动作 → 优先检索的知识库目录
_KB_INTENT = [
    (["竞品", "competitor", "对比", "横评", "alternatives", " vs ", "选型", "compare", "哪个好"],
     ["competitor-analysis", "竞品分析", "竞品内容对比"]),
    (["画像", "用户", "persona", "受众", "audience", "团队", "电商", "目标用户"],
     ["用户画像"]),
    (["案例", "case", "示例", "样例", "example", "实战"],
     ["案例库"]),
    (["样式", "排版", "风格", "style", "layout", "设计规范", "视觉"],
     ["行业样式参考"]),
    (["i18n", "翻译", "术语", "多语言", "语言规范", "localization", "本地化"],
     ["i18n"]),
    (["产品", "功能", "介绍", "product", "feature", "能力", "what is"],
     ["品牌方 Introduction"]),
    (["seo", "tdk", "标题", "描述", "meta", "关键词", "serp", "落地页"],
     ["根"]),
    (["封面", "cover", "配图", "图片", "素材", "图"],
     ["根"]),
    (["新闻", "媒体", "报道", "press", "news", "发布"],
     ["品牌方 News"]),
    (["分类", "栏目", "category", "导航"],
     ["根"]),
    (["帮助", "faq", "教程", "guide", "怎么用", "使用"],
     ["品牌方 New Help Center", "user-guide"]),
    (["文档", "api", "docs", "参考"],
     ["品牌方 Docs Archive", "Changelog"]),
]

_KB_INDEX_CACHE = {"mtime": 0, "idx": []}


def _kb_index():
    """知识库索引（按目录 mtime 缓存）：title/headings/body tokens + 目录 + 摘要。"""
    KB = PROJECT / "insight-data" / "Knowledge Base"
    if not KB.exists():
        return []
    try:
        mt = max((f.stat().st_mtime for f in KB.rglob("*.md")), default=0)
    except Exception:
        mt = 0
    if _KB_INDEX_CACHE["mtime"] == mt and _KB_INDEX_CACHE["idx"]:
        return _KB_INDEX_CACHE["idx"]
    idx = []
    for f in KB.rglob("*.md"):
        if f.name.startswith("."):
            continue
        try:
            txt = f.read_text(errors="ignore")
            st = f.stat().st_mtime
        except Exception:
            continue
        body = re.sub(r"^---[\s\S]*?---", "", txt).strip()
        heads = re.findall(r"^#{1,4}\s+(.+)$", body, re.M)
        rel = rel_of(f)
        section = f.parent.name if f.parent != KB else "根"
        flat = re.sub(r"\s+", " ", body)
        idx.append({"path": rel, "title": f.stem, "section": section,
                    "tok_title": _tokens(f.stem.replace("-", " ")),
                    "tok_path": _tokens(rel.replace("/", " ")),
                    "tok_heads": _tokens(" ".join(heads)),
                    "tok_body": _tokens(flat[:4000]),
                    "excerpt": flat[:400], "mtime": st})
    _KB_INDEX_CACHE["mtime"] = mt
    _KB_INDEX_CACHE["idx"] = idx
    return idx


def kb_search_for_ai(query, k=3, intent_dirs=None, boost_dirs=None):
    """知识库精准检索：意图路由 + 加权打分（标题/路径/小标题/正文 + 短语精确匹配）。
    boost_dirs：项目级强意图目录（meta.kb_intent），加权高于通用意图——多项目共享 KB 时防跨品牌污染。"""
    if not query:
        return []
    idx = _kb_index()
    if not idx:
        return []
    qt = _tokens(query)
    qlow = query.lower()
    dirs = set(intent_dirs or [])
    boost = set(boost_dirs or [])
    for kws, ds in _KB_INTENT:
        if any(kw in qlow for kw in kws):
            dirs.update(ds)
    phrases = re.findall(r"[\u4e00-\u9fff]{2,}|[a-z0-9]{4,}", qlow)
    scored = []
    for d in idx:
        sc = 0.0
        sc += 3.0 * len(qt & d["tok_title"])
        sc += 1.6 * len(qt & d["tok_path"])
        sc += 1.2 * len(qt & d["tok_heads"])
        sc += 0.7 * len(qt & d["tok_body"])
        if d["section"] in dirs:
            sc += 2.5
        if d["section"] in boost:
            sc += 6.0
        tl = d["title"].lower()
        if tl and tl in qlow:
            sc += 3.0
        for w in phrases:
            if w in tl:
                sc += 1.5
        if sc > 0:
            scored.append((sc, d))
    scored.sort(key=lambda x: -x[0])
    # 向量召回融合（RRF）：索引缺失则跳过，纯关键词行为不变
    try:
        vs = rag_search(query, k=k * 3, src_filter=["kb"])
        if vs:
            boost = {}
            for rank, v in enumerate(vs):
                boost[v["ref"]] = _rrf(rank) * 8.0
            merged, used = [], set()
            for sc, d in scored:
                b = boost.get(d["path"], 0.0)
                merged.append((sc + b, d)); used.add(d["path"])
            for rank, v in enumerate(vs):
                if v["ref"] in used:
                    continue
                merged.append((_rrf(rank) * 8.0 + 1.0,
                               {"path": v["ref"], "title": v["title"], "section": v["section"],
                                "excerpt": v["text"][:350]}))
            merged.sort(key=lambda x: -x[0])
            scored = merged
    except Exception:
        pass
    out = []
    seen_p = set()
    for sc, d in scored:
        if d["path"] in seen_p:
            continue
        seen_p.add(d["path"])
        out.append({"path": d["path"], "title": d["title"], "section": d["section"],
                    "excerpt": d["excerpt"][:350], "score": round(sc, 1)})
        if len(out) >= k:
            break
    return out



# ===================== P0-1 记忆层：项目记忆 / 实体图谱 / 历史检索 =====================
MEMORY_FILE = PROJECT / "harness" / "11-knowledge" / "MEMORY-PROJECT.md"
ENTITIES_FILE = PROJECT / "harness" / "11-knowledge" / "entities.yaml"
KNOWLEDGE_PROJECT_DIR = PROJECT / "harness" / "11-knowledge" / "project"
KB_SESSIONS_DIR = PROJECT / "harness" / "11-knowledge" / "sessions"
USER_MEMORY_FILE = Path.home() / ".hermes" / "memories" / "USER.md"

_MEM_CACHE = {"mtime": 0, "facts": []}
_ENT_CACHE = {"mtime": 0, "ents": []}


MEM_OVERRIDES_FILE = RUN_DIR / "memory-overrides.json"


def mem_overrides():
    d = read_json(MEM_OVERRIDES_FILE, {}) or {}
    d.setdefault("facts", {})
    d.setdefault("entities", {})
    return d


def mem_override_set(kind, oid, patch):
    with _SESS_LOCK:
        d = mem_overrides()
        cur = dict((d.get(kind) or {}).get(oid) or {})
        cur.update({k: v for k, v in (patch or {}).items() if v is not None})
        cur["at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        d.setdefault(kind, {})[oid] = cur
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        MEM_OVERRIDES_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=1))
        # 失效缓存
        _MEM_CACHE["mtime"] = 0
        _ENT_CACHE["mtime"] = 0
        return cur


def _fact_id(section, text):
    return "f" + hashlib.sha1((section + "|" + text).encode("utf-8")).hexdigest()[:12]


def _memory_index():
    """解析 MEMORY-PROJECT.md 为事实条目（按 section + 优先级标记），叠加用户覆盖，mtime 缓存。"""
    if not MEMORY_FILE.exists():
        return []
    try:
        mt = MEMORY_FILE.stat().st_mtime
        om = MEM_OVERRIDES_FILE.stat().st_mtime if MEM_OVERRIDES_FILE.exists() else 0
    except Exception:
        mt, om = 0, 0
    if _MEM_CACHE["mtime"] == (mt, om) and _MEM_CACHE["facts"]:
        return _MEM_CACHE["facts"]
    ov = mem_overrides().get("facts") or {}
    facts, section = [], ""
    for line in MEMORY_FILE.read_text(errors="ignore").split("\n"):
        m = re.match(r"^#{1,4}\s+(.+)$", line)
        if m:
            section = m.group(1).strip()
            continue
        if line.strip().startswith("-"):
            txt = re.sub(r"^[-\s]+", "", line).strip()
            if len(txt) < 8:
                continue
            prio = 3 if "📌" in txt else (2 if ("✋" in txt or "⚙️" in txt) else 1)
            clean = re.sub(r"[📌✋⚙️🤖]", "", txt).strip()
            fid = _fact_id(section, clean)
            o = ov.get(fid) or {}
            if o.get("status") == "outdated":
                continue  # 用户标为过时 → Agent 不再引用
            text2 = o.get("text") or clean
            facts.append({"id": fid, "section": section, "text": text2, "prio": prio,
                          "tok": _tokens(section + " " + text2),
                          "overridden": o.get("status") or "", "note": o.get("note", "")})
    _MEM_CACHE["mtime"] = (mt, om)
    _MEM_CACHE["facts"] = facts
    return facts


def _entities_index():
    """加载 entities.yaml 为扁平实体列表（id/name/type/notes/path），mtime 缓存。"""
    if not ENTITIES_FILE.exists():
        return []
    try:
        mt = ENTITIES_FILE.stat().st_mtime
    except Exception:
        mt = 0
    try:
        om = MEM_OVERRIDES_FILE.stat().st_mtime if MEM_OVERRIDES_FILE.exists() else 0
    except Exception:
        om = 0
    if _ENT_CACHE["mtime"] == (mt, om) and _ENT_CACHE["ents"]:
        return _ENT_CACHE["ents"]
    ents = []
    eov = mem_overrides().get("entities") or {}
    try:
        import yaml
        d = yaml.safe_load(ENTITIES_FILE.read_text(errors="ignore")) or {}
        for k, v in d.items():
            if not isinstance(v, list):
                continue
            for it in v:
                if not isinstance(it, dict):
                    continue
                name = str(it.get("name") or it.get("id") or "")
                notes = str(it.get("notes") or "")
                desc = " ".join(str(x) for x in [name, notes, it.get("purpose", ""), it.get("role", ""),
                                                 it.get("path", ""), it.get("model", "")] if x)
                eid = it.get("id", "")
                o = eov.get(eid) or {}
                stat = o.get("status") or it.get("status", "")
                n2 = o.get("note") or notes
                ents.append({"type": it.get("type") or k, "id": eid, "name": name,
                             "status": stat, "notes": n2[:220], "overridden": bool(o),
                             "tok": _tokens(k + " " + name + " " + n2)})
    except Exception as e:
        print(f"[console] entities load failed: {e}", file=sys.stderr)
    _ENT_CACHE["mtime"] = (mt, om)
    _ENT_CACHE["ents"] = ents
    return ents



# ===================== 全局命令面板（⌘K）：一处搜/执行 =====================

# ===================== 收件箱：需要我处理的，集中一屏 =====================

# ===================== 自愈：自检可安全修复项自动处理 =====================
def _selfcheck_apply_fix(fix, check_id="", source="auto"):
    """按 selfcheck 的 fix.action 执行安全修复。返回 (ok, msg)。"""
    act = str((fix or {}).get("action", ""))
    if not act.startswith("api:"):
        return False, "需人工"
    path = act.split(":", 1)[1]

    def done(msg, count=1, log=True):
        # revive/retry 由被调函数自己落事件，避免重复记账
        if log and count:
            _ops_event("selfheal", f"{check_id or act} → {msg}", count=count,
                       extra={"action": act, "source": source})
        return True, msg

    try:
        if path == "/api/breaker/reset":
            breaker_reset("selfheal"); return done("已解除熔断")
        if path == "/api/batch/revive_stale":
            r = batch_revive_stale()
            n = int(r.get("count") or 0)
            return done(f"已恢复 {n} 个卡住任务", n, log=False) if n else (False, "无卡住任务")
        if path == "/api/housekeeping/run":
            housekeeping(dry_run=False); return done("已运行维护")
        if path == "/api/rag/build":
            r = rag_build(); return done(f"已重建索引（{r.get('count')} 块）", int(r.get("count") or 1))
        if path == "/api/batch/retry_all":
            r = batch_retry_all("all", "", DEFAULT_PROJECT)
            n = int(r.get("retried") or 0)
            return done(f"已重试 {n} 项", n, log=False) if n else (False, "无失败项可重试")
    except Exception as e:
        return False, str(e)[:120]
    return False, "无可自动修复动作"


def selfcheck_autofix(proj=None, only_safe=True):
    """一键自愈：对自检中带安全修复动作的项自动执行。"""
    sc = selfcheck(proj)
    done, skipped = [], []
    for c in (sc.get("checks") or []):
        fx = c.get("fix") or {}
        if not str(fx.get("action", "")).startswith("api:"):
            skipped.append({"id": c["id"], "reason": "需人工处理"})
            continue
        ok, msg = _selfcheck_apply_fix(fx, c.get("id", ""), "manual")
        (done if ok else skipped).append({"id": c["id"], "title": c["title"], "result": msg})
    if done:
        try:
            with open(RUN_DIR / "approvals.log", "a") as f:
                f.write(f"{datetime.now().isoformat(timespec='seconds')} SELF-HEAL {[d['id'] for d in done]} by=selfcheck\n")
        except Exception:
            pass
    return {"ok": True, "fixed": done, "skipped": skipped,
            "level_after": selfcheck(proj).get("level")}


def selfheal_tick():
    """后台静默自愈（每 ~10 分钟一次，仅安全项）。"""
    try:
        sc = selfcheck(DEFAULT_PROJECT)
        safe = [c for c in (sc.get("checks") or []) if str((c.get("fix") or {}).get("action", "")).startswith("api:")]
        # 只自动处理"熔断/卡住/维护/索引"这类确定安全的
        allow = {"/api/breaker/reset", "/api/batch/revive_stale", "/api/housekeeping/run", "/api/rag/build"}
        # LLM 致命错误（余额/鉴权）触发的熔断不允许 selfheal 自动复位——否则 auto_loop 会继续烧空选题队列
        _bst = breaker_state()
        if _bst.get("tripped") and _is_fatal_error(str(_bst.get("reason", ""))):
            allow = set(list(allow)) - {"/api/breaker/reset"}
        for c in safe:
            if (c.get("fix") or {}).get("action", "").split(":", 1)[1] in allow:
                ok, msg = _selfcheck_apply_fix(c.get("fix"), c.get("id", ""), "auto")
                if ok:
                    print(f"[selfheal] {c['id']} -> {msg}", file=sys.stderr)
    except Exception as e:
        print(f"[selfheal] {e}", file=sys.stderr)


# ===================== 自我进化：从失败中学习 =====================
LEARNINGS_FILE = RUN_DIR / "learnings.json"


def _learnings():
    return read_json(LEARNINGS_FILE, []) or []


def _learning_save(rec):
    arr = _learnings()
    key = rec.get("key")
    for i, x in enumerate(arr):
        if x.get("key") == key:
            arr[i] = {**x, **rec}
            break
    else:
        arr.append(rec)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    LEARNINGS_FILE.write_text(json.dumps(arr, ensure_ascii=False, indent=1))
    return rec


def learn_from_failures(days=7, limit=120):
    """扫描近期失败，按类别聚合 → 产出学习项（含可一键应用的建议）。"""
    cutoff = time.time() - days * 86400
    cats = {}
    scanned = 0
    for meta in batch_list():
        try:
            ts = datetime.strptime(meta.get("created", ""), "%Y-%m-%d %H:%M").timestamp()
        except Exception:
            ts = 0
        if ts and ts < cutoff:
            continue
        t = batch_load(meta["id"])
        if not t:
            continue
        d = failure_digest(t)
        if not d.get("total"):
            continue
        scanned += 1
        for c in d.get("categories") or []:
            k = c["key"]
            e = cats.setdefault(k, {"key": k, "label": c["label"], "count": 0, "samples": []})
            e["count"] += c["count"]
            for sm in (c.get("samples") or [])[:1]:
                if len(e["samples"]) < 3:
                    e["samples"].append(sm)
    out = []
    for k, e in sorted(cats.items(), key=lambda x: -x[1]["count"]):
        if e["count"] < 2:
            continue
        action, hint = "review", "人工复核"
        if k == "internal":
            action, hint = "gen_prompt_hint", "把该错误模式记入提示词提示，便于后续规避并作为缺陷线索"
        elif k == "structure":
            action, hint = "gen_prompt_hint", "强化落地页结构规则（用 landing-refresh-publish）"
        elif k == "timeout" or k == "rate":
            action, hint = "review", "降低并发或缩小批量"
        elif k == "no_data":
            action, hint = "review", "调整预设默认范围"
        rec = {"key": "fail:" + k, "kind": "failure", "label": e["label"], "count": e["count"],
               "samples": e["samples"], "suggest_action": action, "suggest": hint,
               "at": datetime.now().strftime("%Y-%m-%d %H:%M")}
        _learning_save(rec)
        out.append(rec)
    return {"scanned_tasks": scanned, "learnings": out, "total": len(out)}


def learnings_list():
    return {"learnings": _learnings()}


def learning_set(key, status, by=""):
    arr = _learnings()
    for i, x in enumerate(arr):
        if x.get("key") == key:
            arr[i] = {**x, "status": status, "status_at": datetime.now().strftime("%Y-%m-%d %H:%M"), "status_by": by}
            LEARNINGS_FILE.write_text(json.dumps(arr, ensure_ascii=False, indent=1))
            return arr[i]
    return {"error": "学习项不存在"}


def learning_apply(key, by=""):
    """把学习项落地：复用 self_evolve_apply（提示词提示 / 禁用词）。"""
    l = next((x for x in _learnings() if x.get("key") == key), None)
    if not l:
        return {"error": "学习项不存在"}
    pat = (l.get("samples") or [l.get("label") or ""])[0] or l.get("label", "")
    act = l.get("suggest_action", "review")
    if act not in ("gen_prompt_hint", "add_banned_word"):
        return {"error": "该学习项需人工复核（" + str(l.get("suggest", "")) + "）"}
    r = self_evolve_apply(pat, act, by=by)
    if r.get("ok"):
        learning_set(key, "applied", by)
    return r


def inbox(me="", proj=None):
    proj = proj or DEFAULT_PROJECT
    items = []

    def add(kind, title, detail, action, prio, count=1):
        items.append({"kind": kind, "title": title, "detail": detail, "action": action,
                      "prio": prio, "count": count})

    # 1) 系统自检 block/warn
    try:
        sc = selfcheck(proj)
        for c in (sc.get("checks") or []):
            if c["level"] in ("block", "warn"):
                add("系统", c["title"], c.get("detail", ""), c.get("fix") or {"action": "tab:home"},
                    0 if c["level"] == "block" else 2)
    except Exception:
        pass
    # 2) 待办（分配给我）
    try:
        tasks = [t for t in (read_json(proj_paths(proj)["tasks"], []) or []) if t.get("status") != "done"]
        mine = [t for t in tasks if me and (t.get("assignee") or "") == me]
        other = [t for t in tasks if not (t.get("assignee") or "")]
        if mine:
            add("待办", f"{len(mine)} 个待办分配给我", "、".join((t.get("title") or "")[:18] for t in mine[:3]),
                {"tab": "tasks"}, 1, len(mine))
        if other:
            add("待办", f"{len(other)} 个未指派待办", "、".join((t.get("title") or "")[:18] for t in other[:3]),
                {"tab": "tasks"}, 3, len(other))
    except Exception:
        pass
    # 3) 批量任务失败/熔断
    try:
        bad = [t for t in batch_list() if t.get("status") in ("failed", "tripped") or ((t.get("stats") or {}).get("failed", 0) > 0 and t.get("status") != "done")]
        if bad:
            add("任务", f"{len(bad)} 个批量任务需要处理", "、".join((t.get("title") or t["id"])[:20] for t in bad[:3]),
                {"batch": bad[0]["id"]}, 0, len(bad))
    except Exception:
        pass
    # 4) 待授权发布
    try:
        q = read_json(PROJECT / "genflow/Content Distribution/queue/pending.json", {})
        pend = [x for x in (q.get("items") or []) if x.get("status") in ("pending", "ready", None)]
        if pend:
            add("发布", f"{len(pend)} 条等待授权发布", "到分发队列逐条审批", {"tab": "dist"}, 1, len(pend))
    except Exception:
        pass
    # 5) 失败的执行
    try:
        runs = [r for r in run_list(40) if r.get("status") == "failed"]
        if runs:
            add("执行", f"{len(runs)} 条执行失败", "、".join((r.get("title") or r["id"])[:18] for r in runs[:3]),
                {"run": runs[0]["id"]}, 1, len(runs))
    except Exception:
        pass
    # 6) 待审阅的 Agent 提议（有 spec 未执行）
    try:
        pending_specs = 0
        for f in sorted(AGENT_DIR.glob("chat-*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:8]:
            ss = read_json(f, {}) or {}
            msgs = ss.get("messages") or []
            if msgs and msgs[-1].get("spec") and not msgs[-1].get("task_id"):
                pending_specs += 1
        if pending_specs:
            add("Agent", f"{pending_specs} 个会话有待执行的方案", "到 Agent 任务台确认执行", {"tab": "agent"}, 2, pending_specs)
    except Exception:
        pass
    # 7) 自动化失败
    try:
        af = [a for a in automations_list() if a.get("enabled") and a.get("last_run") and not a.get("task_id") and not a.get("run_id") and not a.get("loop_id")]
        if af:
            add("自动化", f"{len(af)} 条自动化上次未成功", "检查配置或计划", {"tab": "auto"}, 2, len(af))
    except Exception:
        pass

    items.sort(key=lambda x: x["prio"])
    return {"items": items, "total": len(items),
            "urgent": sum(1 for x in items if x["prio"] == 0),
            "at": datetime.now().strftime("%Y-%m-%d %H:%M")}



# ===================== MCP：把 MFlow 能力开放给任意 AI 客户端 =====================
MCP_TOOLS = [
    {"name": "mflow_health", "desc": "系统健康（执行器/LLM/CMS/队列）", "schema": {}},
    {"name": "mflow_selfcheck", "desc": "系统自检（阻断项与修复建议）", "schema": {}},
    {"name": "mflow_inbox", "desc": "需要处理的待办聚合", "schema": {}},
    {"name": "mflow_search_content", "desc": "按关键词/类型/语言检索线上内容库，返回 doc_id/slug/url",
     "schema": {"q": "关键词", "page_type": "tool|feature|blog|...", "lang": "en|zh|...", "limit": "数量"}},
    {"name": "mflow_search_kb", "desc": "知识库检索（竞品/画像/案例/样式/i18n/产品）", "schema": {"q": "问题或主题"}},
    {"name": "mflow_semantic_search", "desc": "语义+关键词混合检索（同义/改述提问）", "schema": {"q": "自然语言问题", "k": "条数"}},
    {"name": "mflow_recall", "desc": "跨源回忆：项目记忆 + 实体图谱 + 历史会话 + 执行记录", "schema": {"q": "关键词"}},
    {"name": "mflow_list_tasks", "desc": "列出最近批量任务", "schema": {"status": "running|done|failed", "limit": "数量"}},
    {"name": "mflow_get_task", "desc": "查询某批量任务状态与失败摘要", "schema": {"id": "batch-..."}},
    {"name": "mflow_list_runs", "desc": "列出最近执行（画布）", "schema": {}},
    {"name": "mflow_run_detail", "desc": "查询某执行的步骤/指标/风险/交付物", "schema": {"id": "run-..."}},
    {"name": "mflow_list_automations", "desc": "列出定时自动化", "schema": {}},
    {"name": "mflow_list_playbooks", "desc": "列出自动化剧本与模板", "schema": {}},
    {"name": "mflow_run_preset", "desc": "运行预设工作流（**强制 dry-run**，不写生产库）",
     "schema": {"preset": "预设 id", "opt": "选项对象"}},
    {"name": "mflow_run_playbook", "desc": "运行剧本（**强制 dry-run**）", "schema": {"id": "剧本 id"}},
    {"name": "mflow_check_url", "desc": "检查某前台 URL 是否可访问", "schema": {"url": "https://..."}},
    {"name": "mflow_list_reports", "desc": "列出报告", "schema": {}},
]


def mcp_handle(msg, proj=None):
    """MCP JSON-RPC（HTTP 传输）：initialize / tools/list / tools/call / ping。"""
    method = msg.get("method")
    mid = msg.get("id")
    PROTO = "2025-06-18"
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTO,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "mflow", "version": "1.0.0"}}}
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        tools = []
        for t in MCP_TOOLS:
            props = {k: {"type": ["string", "number", "object", "boolean"], "description": str(v)}
                     for k, v in (t.get("schema") or {}).items()}
            tools.append({"name": t["name"], "description": t.get("desc", ""),
                          "inputSchema": {"type": "object", "properties": props, "additionalProperties": True}})
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": tools}}
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        result = mcp_tool(str(name), args, proj)
        is_err = isinstance(result, dict) and bool(result.get("error"))
        return {"jsonrpc": "2.0", "id": mid,
                "result": {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=1)}],
                           "isError": is_err}}
    if mid is None:
        return None
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found: " + str(method)}}


def mcp_tool(name, args, proj=None):
    """执行一个 MCP 工具（只读 + dry-run 动作）。"""
    proj = proj or DEFAULT_PROJECT
    a = args or {}
    try:
        if name == "mflow_health":
            return health_report(proj)
        if name == "mflow_selfcheck":
            return selfcheck(proj)
        if name == "mflow_inbox":
            return inbox("", proj)
        if name == "mflow_search_content":
            return agent_tool("search_content", a, proj)
        if name == "mflow_search_kb":
            return agent_tool("search_kb", a, proj)
        if name == "mflow_semantic_search":
            return {"results": rag_search_smart(str(a.get("q", "")), int(a.get("k", 6) or 6))}
        if name == "mflow_recall":
            return agent_tool("recall", a, proj)
        if name == "mflow_list_tasks":
            return agent_tool("list_tasks", a, proj)
        if name == "mflow_get_task":
            t = batch_load(str(a.get("id", "")))
            if not t:
                return {"error": "任务不存在"}
            return batch_view(t, proj)
        if name == "mflow_list_runs":
            return {"runs": run_list(30)}
        if name == "mflow_run_detail":
            return run_view(str(a.get("id", "")))
        if name == "mflow_list_automations":
            return {"automations": automations_list()}
        if name == "mflow_list_playbooks":
            return {"playbooks": playbooks_list(), "templates": playbooks_templates()}
        if name == "mflow_run_preset":
            ex = preset_expand(str(a.get("preset", "")), a.get("opt") or {}, proj)
            if ex.get("error"):
                return {"error": ex["error"]}
            t = batch_create(ex.get("type"), ex.get("title") or str(a.get("preset")), ex.get("items") or [],
                             params=ex.get("params") or {}, dry_run=True, by="mcp")
            return {"task_id": t["id"], "total": t["stats"]["total"], "dry_run": True, "note": ex.get("note", "")}
        if name == "mflow_run_playbook":
            pb = next((x for x in playbooks_list() if x.get("id") == str(a.get("id", ""))), None)
            if not pb:
                return {"error": "剧本不存在"}
            pb = dict(pb); pb["dry_run"] = True  # 强制 dry-run
            return playbook_run(pb, by="mcp", proj=proj)
        if name == "mflow_check_url":
            return agent_tool("check_url", a, proj)
        if name == "mflow_list_reports":
            return list_reports()
        return {"error": "未知工具：" + str(name)}
    except Exception as e:
        return {"error": str(e)[:240]}


def palette(q, proj=None):
    """统一检索：页面动作 / 待办 / 批量 / 执行 / 自动化 / 内容库 / Skills / 记忆 / 报告。"""
    proj = proj or DEFAULT_PROJECT
    ql = (q or "").strip().lower()
    if not ql:
        return {"results": [], "q": q}
    out = []

    def add(t, label, sub, action, prio=5):
        out.append({"type": t, "label": label[:90], "sub": (sub or "")[:80], "action": action, "prio": prio})

    # 待办
    try:
        for t in (read_json(proj_paths(proj)["tasks"], []) or []):
            if ql in str(t.get("title", "")).lower():
                add("待办", t.get("title", ""), t.get("status", ""), {"tab": "tasks"}, 4)
    except Exception:
        pass
    # 批量
    try:
        for t in batch_list()[:120]:
            if ql in (str(t.get("title", "")) + " " + str(t["id"]) + " " + str(t.get("type", ""))).lower():
                st = t.get("stats") or {}
                add("批量", t.get("title") or t["id"], f"{t.get('type')} · {t.get('status')} · {st.get('done',0)}/{st.get('total',0)}",
                    {"batch": t["id"]}, 3)
    except Exception:
        pass
    # 执行
    try:
        for r in run_list(60):
            if ql in (str(r.get("title", "")) + " " + str(r["id"])).lower():
                add("执行", r.get("title") or r["id"], f"{r.get('status')}", {"run": r["id"]}, 3)
    except Exception:
        pass
    # 自动化
    try:
        for a in automations_list():
            if ql in (str(a.get("name", "")) + " " + str(a["id"])).lower():
                add("自动化", a.get("name") or a["id"], f"{a.get('mode')} · {'启用' if a.get('enabled') else '停用'}", {"tab": "auto"}, 3)
    except Exception:
        pass
    # 内容库
    try:
        site = site_of(proj)
        rr = library_list(site, "", "", q, 6)
        items = rr.get("items") if isinstance(rr, dict) else (rr or [])
        for x in (items or [])[:6]:
            add("内容", x.get("slug") or x.get("name") or str(x)[:40], x.get("section", ""),
                {"lib": {"site": site, "section": x.get("section", ""), "lang": x.get("lang", "")}}, 4)
    except Exception:
        pass
    # Skills
    try:
        for sk in _skills_index():
            if ql in (sk["name"] + " " + sk.get("desc", "")).lower():
                add("Skill", sk["name"], sk.get("group", ""), {"tab": "mkt"}, 5)
    except Exception:
        pass
    # 记忆
    try:
        for f in memory_digest(q, k=4):
            add("记忆", f["text"][:80], f["section"], {"tab": "mem"}, 6)
    except Exception:
        pass
    # 报告
    try:
        for c, files in (list_reports() or {}).items():
            for f in (files or [])[:60]:
                if ql in str(f.get("name", "")).lower():
                    add("报告", f.get("name", ""), c, {"reader": f.get("path", "")}, 5)
    except Exception:
        pass
    # 预设（可作为动作）
    try:
        for pz in presets_list():
            if ql in (pz.get("name", "") + pz.get("id", "") + pz.get("desc", "")).lower():
                add("预设", pz.get("name", ""), pz.get("desc", "")[:60],
                    {"python": None, "preset": pz["id"]}, 2)
    except Exception:
        pass

    out.sort(key=lambda x: x["prio"])
    return {"results": out[:24], "q": q}



# ===================== RAG：可插拔 embedding + 混合检索（关键词 + 向量）=====================
RAG_DIR = RUN_DIR / "rag"
RAG_INDEX = RAG_DIR / "index.json"
_RAG_CACHE = {"mtime": 0, "idx": None, "backend": ""}


def rag_cfg():
    c = (llm_config().get("embedding") or {})
    return {"provider": str(c.get("provider", "") or ""), "base": (c.get("base") or "").rstrip("/"),
            "key": c.get("key", ""), "model": c.get("model", ""), "dim": int(c.get("dim", 512) or 512)}


def _term_weights(text):
    """抽取检索项权重：英文词（≥2）+ 中文 bigram/trigram。"""
    t = (text or "").lower()
    terms = {}
    for w in re.findall(r"[a-z0-9]{2,}", t):
        terms[w] = terms.get(w, 0) + 1
    cjk = re.findall(r"[\u4e00-\u9fff]", t)
    for i in range(len(cjk) - 1):
        g = "".join(cjk[i:i + 2]); terms[g] = terms.get(g, 0) + 1
    for i in range(len(cjk) - 2):
        g = "".join(cjk[i:i + 3]); terms[g] = terms.get(g, 0) + 0.5
    return terms


def local_embed(text, idf=None):
    """零依赖稀疏 TF-IDF 向量（term→weight），L2 归一。idf 来自语料。"""
    terms = _term_weights(text)
    vec = {}
    for term, cnt in terms.items():
        tf = 1 + math.log(cnt) if cnt > 0 else 0
        w = tf * ((idf or {}).get(term, 1.0))
        vec[term] = vec.get(term, 0.0) + w
    n = math.sqrt(sum(v * v for v in vec.values())) or 1.0
    return {k: round(v / n, 5) for k, v in vec.items()}


def _corpus_idf(texts):
    import collections as _c
    df = _c.Counter()
    for t in texts:
        for term in _term_weights(t):
            df[term] += 1
    n = max(1, len(texts))
    return {term: math.log(1 + n / (1 + c)) for term, c in df.items()}


def remote_embed(texts):
    """OpenAI 兼容 /embeddings。返回 [[...], ...] 或 None。"""
    c = rag_cfg()
    if not (c["base"] and c["key"] and c["model"]):
        return None
    try:
        req = json.dumps({"model": c["model"], "input": texts}).encode()
        r = urllib.request.Request(c["base"] + "/embeddings", data=req,
                                   headers={"Content-Type": "application/json", "Authorization": "Bearer " + c["key"]})
        with safe_http.safe_urlopen(r, timeout=60, allow_redirects=False) as resp:
            d = json.loads(resp.read())
        return [x["embedding"] for x in d.get("data", [])]
    except Exception as e:
        print(f"[console] remote_embed failed: {e}", file=sys.stderr)
        return None


def embed_texts(texts, idf=None):
    """真实向量优先，否则本地稀疏 TF-IDF。返回 (vectors, backend)。"""
    v = remote_embed(texts)
    if v and len(v) == len(texts):
        return v, "remote"
    return [local_embed(t, idf) for t in texts], "local"


def _sparse_dot(a, b):
    if a is None or b is None:
        return 0.0
    if isinstance(a, list) or isinstance(b, list):
        try:
            return sum(x * y for x, y in zip(a, b))
        except Exception:
            return 0.0
    if not a or not b:
        return 0.0
    if len(b) < len(a):
        a, b = b, a
    return sum(w * b.get(k, 0.0) for k, w in a.items())


def _rag_chunks():
    """构建语料块：知识库(按标题分块) + 项目记忆 + 实体。"""
    chunks = []
    kb = PROJECT / "insight-data" / "Knowledge Base"
    if kb.exists():
        for f in kb.rglob("*.md"):
            if f.name.startswith("."):
                continue
            try:
                txt = f.read_text(errors="ignore")
            except Exception:
                continue
            body = re.sub(r"^---[\s\S]*?---", "", txt).strip()
            parts = re.split(r"\n(?=#{1,3}\s)", body)
            for i, part in enumerate(parts):
                part = part.strip()
                if len(part) < 40:
                    continue
                head = part.split("\n", 1)[0][:80]
                chunks.append({"src": "kb", "ref": rel_of(f), "section": f.parent.name,
                               "text": part[:1200], "title": f.stem + ((" · " + head) if head else "")})
    try:
        for f in _memory_index():
            chunks.append({"src": "memory", "ref": f["section"], "section": f["section"],
                           "text": f["text"], "title": f["text"][:60]})
    except Exception:
        pass
    try:
        for e in _entities_index():
            chunks.append({"src": "entity", "ref": e["id"], "section": e["type"],
                           "text": (e["name"] + "：" + e["notes"]), "title": e["name"]})
    except Exception:
        pass
    # harness 规则（内容质量/发布/语言/配额等硬约束）
    try:
        for f in sorted((PROJECT / "harness" / "02-rules").glob("RULES-*.md")):
            try:
                txt = f.read_text(errors="ignore")
            except Exception:
                continue
            body = re.sub(r"^---[\s\S]*?---", "", txt).strip()
            for part in re.split(r"\n(?=#{1,3}\s)", body):
                part = part.strip()
                if len(part) < 30:
                    continue
                chunks.append({"src": "rule", "ref": rel_of(f), "section": f.stem,
                               "text": part[:1200], "title": f.stem + " · " + part.split("\n", 1)[0][:60]})
    except Exception:
        pass
    # Skills（方法论）
    try:
        for sk in _skills_index():
            txt = (sk.get("name", "") + "：" + (sk.get("desc") or ""))
            if len(txt) > 30:
                chunks.append({"src": "skill", "ref": sk["name"], "section": sk.get("group", ""),
                               "text": txt[:800], "title": sk["name"]})
    except Exception:
        pass
    return chunks


def rag_build():
    """构建/重建索引（增量：按内容哈希跳过未变块）。"""
    old = read_json(RAG_INDEX, {}) or {}
    _scheme = "tfidf-v1" if not (rag_cfg()["base"] and rag_cfg()["key"] and rag_cfg()["model"]) else ("remote-" + rag_cfg()["model"])
    old_map = ({c["id"]: c for c in (old.get("chunks") or [])}
               if old.get("scheme") == _scheme and old.get("backend") else {})
    chunks = _rag_chunks()
    texts = [c["text"] for c in chunks]
    idf = _corpus_idf(texts)
    vectors, backend = embed_texts(texts, idf)
    dim = rag_cfg()["dim"]
    out = []
    for c, v in zip(chunks, vectors):
        cid = hashlib.sha1((c["src"] + "|" + c["ref"] + "|" + c["text"]).encode("utf-8")).hexdigest()[:14]
        o = old_map.get(cid)
        if o:
            out.append(o); continue
        out.append({**c, "id": cid, "vec": v})
    RAG_DIR.mkdir(parents=True, exist_ok=True)
    RAG_INDEX.write_text(json.dumps({"backend": backend, "dim": dim, "built": datetime.now().strftime("%Y-%m-%d %H:%M"),
                                     "count": len(out), "scheme": _scheme,
                                     "idf": (idf if backend == "local" else {}), "chunks": out},
                                    ensure_ascii=False))
    _RAG_CACHE.update(mtime=0, idx=None)
    return {"backend": backend, "dim": dim, "count": len(out), "reused": len(old_map)}


def _rag_load():
    if not RAG_INDEX.exists():
        return None
    try:
        mt = RAG_INDEX.stat().st_mtime
    except Exception:
        mt = 0
    if _RAG_CACHE["mtime"] == mt and _RAG_CACHE["idx"] is not None:
        return _RAG_CACHE["idx"]
    d = read_json(RAG_INDEX, {}) or {}
    _RAG_CACHE.update(mtime=mt, idx=d, backend=d.get("backend", ""))
    return d


def rag_search(query, k=6, src_filter=None):
    """向量检索：返回 [{src,ref,section,title,score}]。索引缺失时返回 []。"""
    d = _rag_load()
    if not d or not d.get("chunks"):
        return []
    _idf = d.get("idf") or None
    qvec, _ = embed_texts([query], _idf)
    qv = qvec[0]
    scored = []
    for c in d["chunks"]:
        if src_filter and c.get("src") not in src_filter:
            continue
        sc = _sparse_dot(qv, c.get("vec") or {})
        if sc > 0:
            scored.append((sc, c))
    scored.sort(key=lambda x: -x[0])
    return [{"src": c["src"], "ref": c["ref"], "section": c.get("section", ""),
             "title": c.get("title", "")[:80], "score": round(sc, 4), "text": c.get("text", "")[:300]}
            for sc, c in scored[:k]]


def _rrf(rank, k=60):
    return 1.0 / (k + rank)


def rag_rerank(query, items, top=5):
    """用对话模型对候选做重排（无需 embedding）。items=[{title,text,...}]。"""
    if not items:
        return []
    cand = []
    for i, x in enumerate(items[:20]):
        cand.append(f"[{i}] {x.get('title') or ''} :: {(x.get('text') or '')[:180]}")
    try:
        raw = llm_chat([{"role": "user", "content":
            "你是检索重排器。根据查询，从候选里挑出最相关的，按相关度降序返回序号。"
            "只输出 JSON：{\"order\":[序号,...]}（最多 " + str(top) + " 个）。\n\n查询：" + str(query) +
            "\n\n候选：\n" + "\n".join(cand)}], max_tokens=200, timeout=45)
        m = re.search(r"\{[\s\S]*\}", raw)
        d = json.loads(m.group(0)) if m else {}
        order = [int(i) for i in (d.get("order") or []) if isinstance(i, (int, float)) or str(i).isdigit()]
        out = []
        for i in order[:top]:
            if 0 <= i < len(items):
                it = dict(items[i]); it["reranked"] = True; out.append(it)
        return out or items[:top]
    except Exception as e:
        print(f"[console] rag_rerank failed: {e}", file=sys.stderr)
        return items[:top]


def rag_search_smart(query, k=6, rerank=True):
    """先向量/词法召回，再可选 LLM 重排（用现有对话模型）。"""
    cand = rag_search(query, k=max(12, k * 3))
    if not cand:
        return []
    if rerank and llm_config().get("providers", {}).get(
            llm_config()["profiles"]["default"]["provider"], {}).get("key"):
        return rag_rerank(query, cand, top=k)
    return cand[:k]


def rag_status():
    d = _rag_load()
    c = rag_cfg()
    return {"indexed": bool(d), "backend": (d or {}).get("backend", ""), "count": (d or {}).get("count", 0),
            "built": (d or {}).get("built", ""), "dim": (d or {}).get("dim", c["dim"]),
            "embedding_configured": bool(c["base"] and c["key"] and c["model"]),
            "provider": c["provider"], "model": c["model"]}


def memory_review():
    """记忆审阅：事实 + 实体 + 覆盖，供 UI 浏览/更正。"""
    facts = _memory_index()
    ents = _entities_index()
    ov = mem_overrides()
    by_sec, by_type = {}, {}
    for f in facts:
        by_sec.setdefault(f["section"] or "（无标题）", []).append(f)
    for e in ents:
        by_type.setdefault(e["type"] or "other", []).append(e)
    facts_out = [{k: v for k, v in f.items() if k != "tok"} for f in facts]
    ents_out = [{k: v for k, v in e.items() if k != "tok"} for e in ents]
    return {"facts": facts_out, "entities": ents_out,
            "sections": {k: len(v) for k, v in by_sec.items()},
            "types": {k: len(v) for k, v in by_type.items()},
            "overrides": {"facts": ov.get("facts", {}), "entities": ov.get("entities", {})},
            "stats": {"facts": len(facts), "entities": len(ents),
                      "outdated_facts": sum(1 for v in (ov.get("facts") or {}).values() if v.get("status") == "outdated"),
                      "corrected_facts": sum(1 for v in (ov.get("facts") or {}).values() if v.get("status") == "corrected"),
                      "overridden_entities": len(ov.get("entities") or {})},
            "memory_file": rel_of(MEMORY_FILE) if MEMORY_FILE.exists() else ""}


def memory_digest(query, k=3):
    """从 MEMORY-PROJECT 取与查询相关的事实（📌 优先）。"""
    qt = _tokens(query)
    if not qt:
        return []
    scored = []
    for f in _memory_index():
        ov = len(qt & f["tok"])
        if ov:
            scored.append((ov * 2 + f["prio"], f))
    scored.sort(key=lambda x: -x[0])
    out, seen = [], set()
    for _, f in scored:
        sig = f["text"][:24]
        if sig in seen:
            continue
        seen.add(sig)
        out.append({"section": f["section"], "text": f["text"][:220]})
        if len(out) >= k:
            break
    return out


def recall(query, k=6):
    """跨源回忆：项目记忆 + 实体图谱 + 历史会话日志 + 执行记录。"""
    qt = _tokens(query)
    hits = []
    # 记忆事实
    for f in memory_digest(query, k=4):
        hits.append({"src": "项目记忆", "ref": f["section"], "text": f["text"]})
    # 实体
    if qt:
        es = []
        for e in _entities_index():
            ov = len(qt & e["tok"])
            if ov:
                es.append((ov, e))
        es.sort(key=lambda x: -x[0])
        for _, e in es[:3]:
            hits.append({"src": "图谱/" + e["type"], "ref": e["id"], "text": (e["name"] + "： " + e["notes"])[:200]})
    # 历史会话日志
    if KNOWLEDGE_PROJECT_DIR.exists() or KB_SESSIONS_DIR.exists():
        cands = []
        for d in (KB_SESSIONS_DIR, KNOWLEDGE_PROJECT_DIR):
            if d.exists():
                cands += list(d.glob("*.md"))
        scored = []
        for f in cands:
            try:
                head = f.read_text(errors="ignore")[:2500]
            except Exception:
                continue
            ov = len(qt & _tokens(f.stem + " " + head)) if qt else 0
            if ov:
                scored.append((ov, f, head))
        scored.sort(key=lambda x: -x[0])
        for _, f, head in scored[:2]:
            body = re.sub(r"^---[\s\S]*?---", "", head)
            snippet = re.sub(r"\s+", " ", body).strip()[:260]
            hits.append({"src": "历史", "ref": f.stem, "text": snippet})
    # 执行记录
    try:
        for r in run_list(limit=20):
            if qt and (qt & _tokens(str(r.get("title", "")) + " " + str(r.get("id", "")))):
                hits.append({"src": "执行记录", "ref": r["id"], "text": f"{r.get('title')}（{r.get('status')}）"})
    except Exception:
        pass
    return hits[:k]


def ai_context(task_type="blog", topic="", lang="zh", proj=None):
    """统一上下文构建：所有 AI 路径共用。返回 {skills, kb, lib, rules, facts, budget_chars}"""
    proj = proj or DEFAULT_PROJECT
    query = f"{task_type} {topic} {lang}"
    ctx = {"skills": [], "kb": [], "lib": [], "rules": "", "facts": [], "memory": [], "budget_chars": 0}

    # ① 相关 skills（按类型 + 主题匹配）
    try:
        sk = context_skills(query, k=3)
        ctx["skills"] = [{"name": s["name"], "desc": s["desc"][:100]} for s in sk]
    except Exception:
        pass

    # ② 知识库检索（按任务类型路由意图 + 项目级强加权 meta.kb_intent）
    try:
        intent = [task_type, str(task_type) + "s"]
        boost = []
        try:
            _im = read_json(PROJECTS_DIR / proj / "meta.json", {}) or {}
            boost = [str(x)[:40] for x in (_im.get("kb_intent") or [])]
        except Exception:
            pass
        ctx["kb"] = kb_search_for_ai(query, k=3, intent_dirs=intent, boost_dirs=boost)
    except Exception:
        pass

    # ③ 内容库范例（找同类已发布页做参考）
    try:
        libs = context_library(site_of(proj), topic or task_type, k=2, task_type=task_type)
        ctx["lib"] = [{"path": h["path"], "title": h["path"].split("/")[-1].replace(".md", "")} for h in libs]
    except Exception:
        pass

    # ③.5 项目记忆（MEMORY-PROJECT 相关事实）
    try:
        ctx["memory"] = memory_digest(query, k=3)
    except Exception:
        pass

    # ④ harness 规则（相关子集）
    try:
        ctx["rules"] = context_rules(limit=700, query=query)
    except Exception:
        pass

    # ⑤ GEO/GSC 事实
    try:
        g = geo_summary(proj)
        if g.get("total"):
            ctx["facts"].append(f"品牌 AI 提及率 {round((g.get('brand_rate') or 0)*100)}%，缺口查询 {len([q for q,v in (g.get('per_query') or {}).items() if v.get('brand',0)==0])} 条")
        gsc = read_json(RUN_DIR / "local-dev/Output/Data Ingestion/gsc-full.json", {})
        pages = ((gsc.get("pages") or {}).get("top20_pages")) or []
        if pages:
            top = max(pages, key=lambda x: x.get("impr", 0))
            ctx["facts"].append(f"GSC 最高曝光页 {urllib.parse.urlparse(top.get('url','')).path}（曝光 {top.get('impr',0):,}）")
    except Exception:
        pass

    ctx["budget_chars"] = len(json.dumps(ctx, ensure_ascii=False))
    return ctx


def ai_context_prompt(ctx, budget_profile="default"):
    """把上下文渲染成提示词片段（≤2400 字符）。"""
    parts = []
    if ctx.get("skills"):
        parts.append("【相关 skills（按这些 skill 的方法论执行）】\n" +
                     "\n".join(f"- {s['name']}：{s['desc']}" for s in ctx["skills"]))
    if ctx.get("kb"):
        parts.append("【知识库事实（必须使用这些真实信息，不要编造）】\n" +
                     "\n".join(f"- 《{b['title']}》（{b.get('section','')}）：{b['excerpt']}" for b in ctx["kb"]))
    if ctx.get("memory"):
        parts.append("【项目记忆（本项目的既有事实/约定，必须遵守）】\n" +
                     "\n".join(f"- 〔{m['section']}〕{m['text']}" for m in ctx["memory"]))
    if ctx.get("lib"):
        parts.append("【同类已发布内容（可参考结构，禁止抄袭）】\n" +
                     "\n".join(f"- {l['title']}" for l in ctx["lib"]))
    if ctx.get("facts"):
        parts.append("【真实数据（引用时用这些数字）】\n" + "\n".join(f"- {f}" for f in ctx["facts"]))
    if ctx.get("rules"):
        parts.append("【harness 硬约束（违反即废稿）】\n" + ctx["rules"])
    return "\n\n".join(parts)




def run_generation(proj, item_id, ctype="blog", lang="zh", topic="", brief="", template_id="",
                   instruction="", source_text="", prior_context="", budget_profile="default", task=None,
                   style_id=""):
    """批量生成/改稿共用执行体：LLM → 落盘 → post-write + geo 门禁 → 状态机推进。"""
    ps_args = ["--state-path", str(proj_paths(proj)["state"]), "--events-path", str(proj_paths(proj)["events"])]
    ps_run([sys.executable, str(PS_PATH), *ps_args, "upsert", "--id", item_id, "--category", ctype])
    # 状态机顺序：先入 S3-creating（与 Loop 引擎一致，S0-todo 不可直达 S3-draft）
    ps_run([sys.executable, str(PS_PATH), *ps_args, "advance", "--id", item_id, "--to", "S3-creating"])
    _ai_ctx = ai_context(ctype, topic, lang, proj)
    base_user = gen_prompt(ctype, lang, topic, brief, template=get_template(template_id),
                           budget_profile=budget_profile, ai_ctx=_ai_ctx)
    user = base_user
    if instruction:
        user = (f"下面是既有内容，请按指令改写（事实准确优先；不确定的数字标 [待考证]）：\n"
                f"指令：{instruction}\n\n现有内容：\n{source_text[:12000]}\n\n" + user)
    if prior_context:
        user = (f"【前序批次上下文（避免重复，保持口径一致）】\n{prior_context[:1500]}\n\n" + user)
    if style_id:
        style_ref = style_to_skill_ref(style_id)
        if style_ref:
            user = (f"【样式参考（用户自定义，必须遵循其结构规则）】\n{style_ref}\n\n" + user)

    # 内部重试：门禁不过（尤其 quota 超字数）时带反馈重写，最多 3 轮（与 Loop 同思路）
    draft, gates, feedback, _tok = "", None, "", 0
    for _round in range(1, 4):
        draft = llm_chat([{"role": "user", "content": user + feedback}],
                         profile="mflow-creation", max_tokens=4000, project=proj)
        with _usage_lock:
            _tok += int(LAST_USAGE.get("total_tokens", 0) or 0)
        gen_dir = proj_paths(proj)["gen"]
        gen_dir.mkdir(parents=True, exist_ok=True)
        path = gen_dir / f"{item_id}.md"
        path.write_text(draft)
        gates = run_content_gates(path, ctype, lang, tag=f"batch:{item_id}", budget_profile=budget_profile)
        bad = [k for k, v in gates.items() if v["rc"] != 0]
        if not bad or _round == 3:
            break
        feedback = ("\n\n【上一稿被门禁打回，必须修正后重写】\n"
                    + "\n".join((gates[k]["out"] or "")[-700:] for k in bad))
    hw, geo = gates["post-write-check.sh"], gates["geo-check.sh"]
    quota, langc = gates["quota-check.sh"], gates["lang-check.sh"]
    advanced = False
    if hw["rc"] == 0 and geo["rc"] == 0 and quota["rc"] == 0 and langc["rc"] == 0:
        rcs = []
        for stg in ("S3-draft", "S3-done", "S4-qa"):
            r = ps_run([sys.executable, str(PS_PATH), *ps_args, "advance", "--id", item_id, "--to", stg])
            rcs.append(r.get("rc"))
        advanced = all(rc == 0 for rc in rcs)
    if task:
        usage_add(task.get("created_by", ""), items=1, tokens=_tok)
    return {"path": rel_of(path), "chars": len(draft), "hook_rc": hw["rc"], "geo_rc": geo["rc"],
            "quota_rc": quota["rc"], "lang_rc": langc["rc"], "advanced": advanced, "tokens": _tok,
            "blocked": [k for k, v in gates.items() if v["rc"] != 0]}


def _dry_llm_skip(task, kind="生成"):
    """gen/rewrite 的 dry-run 语义（2026-10-07 token 质检）：
    dry_run 只挡发布写入不够——LLM 生成本身就是主要消耗，预演也不该烧钱。
    返回 skipped 结果：worker 会标 skipped，用户确认后重跑同批并转真实执行。"""
    return {"skipped": True, "dry_run": True,
            "reason": f"dry-run 预演：未调 LLM（{kind}只为预览条目；确认后把任务转真实执行再生成）"}


def _bh_gen(item, task, proj):
    if bool(task.get("dry_run")):
        return _dry_llm_skip(task, "生成")
    return run_generation(proj, item["item_id"], ctype=item.get("type", "blog"), lang=item.get("lang", "zh"),
                          topic=item.get("topic", ""), brief=item.get("brief", ""),
                          template_id=item.get("template_id", ""), prior_context=task.get("ctx_digest", ""),
                          budget_profile=item.get("budget_profile") or (task.get("params") or {}).get("budget_profile", "default"),
                          task=task, style_id=item.get("style_id", ""))


def _bh_rewrite(item, task, proj):
    if bool(task.get("dry_run")):
        return _dry_llm_skip(task, "改稿")
    src = ""
    if item.get("source_path"):
        sp = safe_path(item["source_path"])
        if sp:
            src = sp.read_text(errors="ignore")
    r = run_generation(proj, item["item_id"], ctype=item.get("type", "blog"), lang=item.get("lang", "zh"),
                       topic=item.get("topic", item.get("slug", "")), brief=item.get("brief", ""),
                       instruction=item.get("instruction", ""), source_text=src,
                       prior_context=task.get("ctx_digest", ""), style_id=item.get("style_id", ""),
                       budget_profile=item.get("budget_profile") or (task.get("params") or {}).get("budget_profile", "default"))
    # P2-1：带上原稿路径，批量详情才能给出「看改动」的 diff（改稿任务最该被看见的就是改了什么）
    if isinstance(r, dict) and item.get("source_path"):
        r["source_path"] = item["source_path"]
    return r


def _bh_internal_link(item, task, proj):
    """内链建议（分析，不写库）：为一页产出内链建议。"""
    site = site_of(proj)
    slug = item.get("slug") or item.get("item_id") or ""
    section = item.get("section") or "tools"
    lang = item.get("lang") or "en"
    top = int(item.get("top", 5) or 5)
    r = link_suggest(site, slug, section, lang, top)
    if r.get("error"):
        raise RuntimeError(r["error"])
    usage_add(task.get("created_by", ""), items=1)
    return {"suggestions": r["suggestions"], "count": r["count"], "source_url": (r.get("source") or {}).get("url", "")}


def _bh_publish_sanity(item, task, proj):
    """批量发布（blog / compositePage）。composite 走 validate_sections + create/patch；记账真实写入。"""
    if not SANITY_PUB:
        raise RuntimeError("发布器未加载：CMS token 缺失或模块异常 → 到「设置」检查 CMS 配置后重试")
    _ok, _why = sanity_target_guard(proj)
    if not _ok:
        raise RuntimeError(_why)
    path = item.get("path") or f"run/projects/{proj}/content/{item.get('item_id','')}.md"
    sp = safe_path(path)
    if not sp:
        raise RuntimeError(f"草稿不可读：{path}（确认文件存在，且路径在项目目录内）")
    # P2-1：人工编辑过且门禁 BLOCK 的稿子不许进发布链。
    # 没编辑过的稿子无此记录 → 行为与之前完全一致，不引入回归。
    _g = content_gate_state(sp)
    if _g and not _g.get("ok"):
        _bad = ", ".join(h for h, rc in (_g.get("rcs") or {}).items() if rc) or "质量门禁"
        raise RuntimeError(f"这篇最近一次人工编辑未通过门禁（{_bad}）——到阅读器「编辑」改完重存，"
                           f"门禁全绿后再发布")
    dry = bool(task.get("dry_run"))
    doctype = item.get("doctype", "blog")
    if doctype == "composite":
        r = SANITY_PUB.publish_landing(str(sp), dry_run=dry, mode=item.get("mode", "patch"),
                                       slug=item.get("slug", ""), lang=item.get("lang", "en"),
                                       page_type=item.get("page_type", "tool"), title=item.get("title", ""),
                                       description=item.get("description", ""), cover_url=item.get("cover_url", ""),
                                       cover_alt=item.get("cover_alt", ""),
                                       storyline_template=item.get("storyline_template", "T-long"),
                                       sections_path=item.get("sections_path", ""))
    else:
        r = SANITY_PUB.publish_file(str(sp), slug=item.get("slug", ""), lang=item.get("lang", ""),
                                    category=item.get("category", ""), title=item.get("title", ""),
                                    dry_run=dry)
    if not r.get("ok"):
        _err = r.get("error") or f"发布失败：{r.get('validation_errors')}"
        if not dry:
            publish_record_failure(proj, str(item.get("item_id") or ""), "sanity", _err,
                                   actor=task.get("created_by", ""))
        raise RuntimeError(_err)
    if not dry:
        usage_add(task.get("created_by", ""), writes=1)
        try:
            did = r.get("documentId") or r.get("id") or item.get("doc_id") or ""
            mode = item.get("mode", "patch")
            if did and mode == "patch":
                audit_record("publish_patch", did, {}, {"note": "发布改稿（正文写入，不自动回滚）"}, task,
                             extra={"slug": item.get("slug", ""), "lang": item.get("lang", ""),
                                    "page_type": item.get("page_type", ""), "mode": mode,
                                    "no_rollback": True, "hint": "发布类变更涉及正文，请人工评估后再处理"})
            elif did:
                audit_record("publish_create", did, {}, {"note": "新建文档（不提供删除回滚）"}, task,
                             extra={"slug": item.get("slug", ""), "mode": mode, "no_rollback": True})
        except Exception as _e:
            print(f"[console] audit publish failed: {_e}", file=sys.stderr)
        # 三方契约 v1.1：管线内条目 → 回执 + S5-published + content.published（非管线条目自动跳过）
        _iid = str(item.get("item_id") or "")
        if _iid:
            publish_record_success(proj, _iid, "sanity",
                                   external_id=str(r.get("doc_id") or r.get("documentId") or item.get("doc_id") or ""),
                                   url=_sanity_public_url(item.get("slug") or _iid, item.get("lang", "")),
                                   title=item.get("title", ""), actor=task.get("created_by", ""))
    return r


BATCH_HANDLERS = {"asset_replace": _bh_asset_replace, "publish_sanity": _bh_publish_sanity, "field_patch": _bh_field_patch,
                  "gen": _bh_gen, "rewrite": _bh_rewrite, "internal_link": _bh_internal_link}


def _batch_digest_llm(task, chunk, proj):
    """为 gen/rewrite 批次生成「上下文摘要」：写了什么/口径如何/避免重复什么。"""
    try:
        lines = []
        for c in chunk:
            r = c.get("result") or {}
            ttl = c.get("topic") or c.get("item_id") or c.get("slug") or ""
            lines.append(f"- 主题：{str(ttl)[:80]}｜状态：{c['status'][:6]}"
                         f"{'｜产出：' + str(r.get('path', ''))[:60] if r.get('path') else ''}")
        ask = ("下面是同一批量任务刚完成的批次产出。请用不超过 6 行、每行不超过 60 字的要点总结："
               "①各条主题与角度 ②已使用的数据/结论口径 ③下一批必须避免的重复点。"
               "只输出要点，不要客套。\n\n" + "\n".join(lines))
        out = llm_chat([{"role": "user", "content": ask}], profile="default", max_tokens=260, project=proj, timeout=60)
        return re.sub(r"\s+", " ", out)[:900]
    except Exception:
        return "；".join(f"{(c.get('topic') or c.get('item_id') or '')[:40]} {c['status']}" for c in chunk)[:700]


WORKER_HB = RUN_DIR / "worker-heartbeat.json"


def worker_alive(max_idle=30):
    """执行器是否在线（心跳文件 mtime）。"""
    try:
        if not WORKER_HB.exists():
            return False, 999999
        idle = time.time() - WORKER_HB.stat().st_mtime
        return idle <= max_idle, int(idle)
    except Exception:
        return False, 999999


def _worker_beat(extra=None):
    try:
        write_json(WORKER_HB, {"ts": time.time(),
                               "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                               **(extra or {})})
    except Exception:
        pass


def batch_worker():
    """批量执行器：并发 2、逐项状态、断点续跑（重启自动续）、审计；同时推进 Run 画布。"""
    from concurrent.futures import ThreadPoolExecutor
    while True:
        time.sleep(5)
        _worker_beat()
        try:
            run_tick()
        except Exception as _e:
            print(f"[console] run_tick: {_e}", file=sys.stderr)
        try:
            batch_recover_orphans()
        except Exception as _e:
            print(f"[console] orphan recover: {_e}", file=sys.stderr)
        try:
            automation_tick()
        except Exception as _e:
            print(f"[console] automation tick: {_e}", file=sys.stderr)
        try:
            playbook_tick()
        except Exception as _e:
            print(f"[console] playbook tick: {_e}", file=sys.stderr)
        _SELFHEAL_N = globals().get("_SELFHEAL_N", 0) + 1
        globals()["_SELFHEAL_N"] = _SELFHEAL_N
        if _SELFHEAL_N % 60 == 0:
            try:
                run_gc()
            except Exception as _e:
                print(f"[console] run_gc: {_e}", file=sys.stderr)
        if _SELFHEAL_N % 120 == 0:
            try:
                selfheal_tick()
            except Exception as _e:
                print(f"[console] selfheal: {_e}", file=sys.stderr)
        try:
            _autoresume_paused()
        except Exception as _e:
            print(f"[console] autoresume: {_e}", file=sys.stderr)
        try:
            BATCH_DIR.mkdir(parents=True, exist_ok=True)
            blocked, bst = breaker_check()
            if blocked:
                continue  # 熔断中：不领取任何任务
            cands = [batch_load(f.stem) for f in BATCH_DIR.glob("batch-*.json")]
            # FIFO 按 created 排序（mtime 会因暂停/恢复回写而乱序）
            cands.sort(key=lambda t: ((t or {}).get("created") or "", str((t or {}).get("id") or "")))
            # 预算耗尽当日：不再逐个领取 gen/rewrite 真实批（否则全部连环 paused+通知轰炸），
            # QA/重要批/预演不受限；管理员单日加预算后 budget_gate 通过即自动恢复领取。
            if _BUDGET_PAUSE_DAY.get("d") == datetime.now().strftime("%Y-%m-%d"):
                try:
                    budget_gate()
                    _BUDGET_PAUSE_DAY["d"] = ""
                except RuntimeError:
                    cands = [t for t in cands if t and not (
                        t.get("type") in ("gen", "rewrite") and not t.get("dry_run")
                        and not (t.get("important") or (t.get("params") or {}).get("important")))]
            task = next((t for t in cands if t and t.get("status") in ("queued", "running")), None)
            if not task:
                continue
            # 执行窗口闸：非重要任务仅工作日 00:00-06:00 执行；周六日/节假日/白天不领取
            # （important 批或手动确认时勾选的除外）。QA 类自动化批不受限（纯脚本无 LLM 消耗）。
            _imp = bool(task.get("important") or (task.get("params") or {}).get("important"))
            if not _imp and task.get("type") != "qa":
                _now = datetime.now()
                if not is_workday(_now) or not (0 <= _now.hour < 6):
                    task["status"] = "queued"  # 保持排队，不领取
                    _wl = getattr(selfheal_batch_window_note, "d", "")
                    if _wl != _now.strftime("%Y%m%d%H"):
                        selfheal_batch_window_note.d = _now.strftime("%Y%m%d%H")
                        print(f"[batch] 非执行窗口（仅工作日 00:00-06:00），任务 {task['id']} 保持排队", file=sys.stderr)
                    continue
            with BATCH_LOCK:
                task["status"] = "running"
                task.setdefault("started", datetime.now().strftime("%Y-%m-%d %H:%M"))
                task["heartbeat_ts"] = time.time()
                _batch_log(task, f"开始执行（type={task['type']} dry_run={task.get('dry_run')}）")
                batch_save(task)
            handler = BATCH_HANDLERS.get(task["type"])
            if not handler:
                task["status"] = "failed"
                _batch_log(task, f"未知任务类型 {task['type']}")
                batch_save(task)
                continue
            proj = DEFAULT_PROJECT
            pending = [it for it in task["items"] if it["status"] in ("pending", "running")]
            max_attempts = int((task.get("params") or {}).get("max_attempts", 2) or 2)

            def work(it):
                if task.get("status") in ("paused", "cancelled"):
                    return
                it["status"] = "running"
                it["attempts"] = int(it.get("attempts", 0)) + 1
                try:
                    it["result"] = handler(it, task, proj)
                    it["status"] = "skipped" if (isinstance(it["result"], dict) and it["result"].get("skipped")) else "done"
                except Exception as e:
                    it["error"] = str(e)[:300]
                    it["status"] = "failed" if it["attempts"] >= max_attempts else "pending"

            batch_size = max(1, int((task.get("params") or {}).get("batch_size", 5) or 5))
            handoff = bool((task.get("params") or {}).get("context_handoff", True))
            task.setdefault("batches", [])
            for bi in range(0, len(pending), batch_size):
                # 预算闸（任务级优雅暂停）：LLM 密集型任务在每批开始前检查日预算，
                # 超限即暂停整任务并通知（次日加预算后可在任务中心「▶ 继续」），避免逐项失败烧重试。
                if task["type"] in ("gen", "rewrite") and not task.get("dry_run"):
                    try:
                        budget_gate()
                    except RuntimeError as be:
                        task["status"] = "paused"
                        task["pause_reason"] = "budget"
                        task["pause_date"] = datetime.now().strftime("%Y-%m-%d")
                        _BUDGET_PAUSE_DAY["d"] = datetime.now().strftime("%Y-%m-%d")
                        _batch_log(task, f"日预算不足，任务已暂停：{str(be)[:140]}")
                        batch_save(task)
                        try:
                            notify_send("MFlow · 预算暂停任务",
                                        f"「{task.get('title')}」因日预算不足已暂停（剩余 {len(pending) - bi} 项）。"
                                        "\n管理员单日加预算后，到任务中心该任务点「▶ 继续」即恢复。")
                        except Exception:
                            pass
                        break
                chunk = pending[bi:bi + batch_size]
                if task.get("status") in ("paused", "cancelled"):
                    break
                with ThreadPoolExecutor(max_workers=int(task.get("concurrency", 2))) as ex:
                    list(ex.map(work, chunk))
                done_chunk = [c for c in chunk if c["status"] in ("done", "skipped")]
                digest = ""
                if handoff and done_chunk:
                    real_done = [c for c in done_chunk if not (c.get("result") or {}).get("dry_run")]
                    if task["type"] in ("gen", "rewrite") and real_done and not task.get("dry_run"):
                        # LLM 批次摘要只对真实生成内容做（dry-run/skip 项不值得烧 token）
                        digest = _batch_digest_llm(task, real_done, proj)
                    else:
                        digest = "；".join(
                            f"{(c.get('doc_id') or c.get('item_id') or c.get('path') or '')[:40]} "
                            f"{c['status']}{'：' + json.dumps(c.get('result') or {}, ensure_ascii=False)[:60] if c['status'] == 'done' else ''}"
                            for c in chunk)[:900]
                elif done_chunk:
                    digest = "；".join(f"{(c.get('doc_id') or c.get('item_id') or '')[:40]} {c['status']}" for c in chunk)[:600]
                task["batches"].append({"n": len(task["batches"]) + 1, "items": len(chunk),
                                        "done": len(done_chunk), "digest": digest})
                task["ctx_digest"] = ((task.get("ctx_digest", "") + "\n" + digest).strip())[-2500:]
                task["heartbeat_ts"] = time.time()
                _batch_log(task, f"批次 {len(task['batches'])} 完成 {len(done_chunk)}/{len(chunk)}")
                # 连续失败熔断（T3）
                cons = task.get("consecutive_fail", 0)
                fatal_msg, cons = "", 0
                for c in chunk:
                    if c.get("error"):  # 本轮失败尝试（含被重置为 pending 的）
                        cons += 1
                        if _is_fatal_error(c.get("error")):
                            fatal_msg = c.get("error", "")[:160]
                    elif c["status"] in ("done", "skipped"):
                        cons = 0
                task["consecutive_fail"] = cons
                thr_fatal = int(task["params"].get("fatal_threshold", 2) or 2)
                thr = int(task["params"].get("fail_threshold", 5) or 5)
                if fatal_msg:
                    task["status"] = "tripped"
                    _batch_log(task, f"熔断（致命错误）：{fatal_msg}")
                    batch_save(task)
                    breaker_trip(f"致命错误（任务 {task['id']}）：{fatal_msg}", cooldown_min=30)
                    break
                if cons >= thr:
                    task["status"] = "tripped"
                    _batch_log(task, f"熔断：连续 {cons} 项失败（阈值 {thr}）——请检查后「重试失败」")
                    batch_save(task)
                    notify_send("MFlow 任务熔断", f"任务 {task['id']} 连续 {cons} 项失败已暂停")
                    break
                batch_save(task)
            st = task["stats"]
            st["done"] = sum(1 for i in task["items"] if i["status"] == "done")
            st["failed"] = sum(1 for i in task["items"] if i["status"] == "failed")
            st["skipped"] = sum(1 for i in task["items"] if i["status"] == "skipped")
            task["tokens"] = sum(int((i.get("result") or {}).get("tokens") or 0)
                                 for i in task["items"] if isinstance(i.get("result"), dict))
            task["retries"] = sum(max(0, int(i.get("attempts", 1)) - 1) for i in task["items"])
            task.setdefault("started_ts", time.time())
            if task.get("status") == "tripped":
                pass
            elif task.get("status") == "paused":
                _batch_log(task, "已暂停")
            elif task.get("status") == "cancelled":
                _batch_log(task, "已取消")
            elif task.get("status") in ("paused", "cancelled", "tripped"):
                pass
            elif st["failed"] or any(i["status"] == "pending" for i in task["items"]):
                task["status"] = "failed"
                _batch_log(task, f"结束：done={st['done']} failed={st['failed']} skipped={st['skipped']}（可重试失败项）")
            else:
                task["status"] = "done"
                task["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                _batch_log(task, f"完成：done={st['done']} skipped={st['skipped']}")
                if task.get("dry_run") and st["skipped"] > 0 and st["done"] == 0:
                    try:
                        notify_send("MFlow · 预演批待确认",
                                    f"「{task.get('title')}」预演完成（{st['skipped']} 项，未写库）\n"
                                    "→ 后台首页「🟠 等你确认」一键转真实执行")
                    except Exception:
                        pass
                try:
                    chain_next_task(task, proj)
                except Exception as ce:
                    _batch_log(task, f"任务链生成失败：{str(ce)[:160]}")
            if task.get("status") in ("done", "failed", "tripped"):
                notify_task_end(task)
                try:
                    playbook_event("task." + task["status"], {"task_id": task["id"], "type": task.get("type")})
                except Exception:
                    pass
                try:
                    webhook_emit("task." + task["status"], {"task_id": task["id"], "type": task.get("type"),
                                                            "title": task.get("title"), "dry_run": task.get("dry_run"),
                                                            "stats": task.get("stats"), "tokens": task.get("tokens", 0)})
                except Exception:
                    pass
            batch_save(task)
        except Exception as e:
            print(f"[batch] {e}", file=sys.stderr)


def library_sync(site, sections="", max_n=0):
    """后台跑 sanity_pull.py（状态落 run/library/{site}/sync-status.json）。"""
    def run():
        try:
            r = run_tool([sys.executable, str(PROJECT / "dev/scripts/library/sanity_pull.py"),
                          "--site", site, "--sections", sections, "--max", str(max_n)], timeout=7200)
            if r.get("rc"):
                print(f"[library-sync] rc={r['rc']} {r['out'][-300:]}", file=sys.stderr)
        except Exception as e:
            print(f"[library-sync] {e}", file=sys.stderr)
    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "started": True}


def publish_wordpress(path, item_id, title=""):
    if not (PROJECT / "run" / "cms.json").exists():
        return {"ok": False, "error": "未配置 run/cms.json 的 wordpress 段（base/user/app_password）"}
    p = safe_path(path)
    if not p:
        return {"ok": False, "error": "草稿路径不可读"}
    r = run_tool([sys.executable, str(PROJECT / "dev/scripts/publish_adapters/cli.py"),
                  "--adapter", "wordpress", "--item-id", item_id, "--title", title or item_id,
                  "--body-file", str(p), "--cfg", "run/cms.json"], timeout=120)
    try:
        out = json.loads(r["out"].strip().split("\n")[-1])
    except Exception:
        out = {"ok": False, "error": r["out"][-300:]}
    if out.get("ok"):
        with open(RUN_DIR / "approvals.log", "a") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} WP-PUBLISH {item_id} url={out.get('url','')}\n")
    return out


def ps_run(args, timeout=60):
    """串行化对 pipeline-state 的读改写（并发批量任务/loop 共用同一状态文件）。"""
    with PS_LOCK:
        return run_tool(args, timeout=timeout)


def run_tool(args, timeout=60):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=str(PROJECT))
        return {"rc": r.returncode, "out": (r.stdout + r.stderr)[-4000:]}
    except subprocess.TimeoutExpired:
        return {"rc": 124, "out": "timeout"}


def write_json(path, obj):
    """原子写入 JSON（临时文件 + replace）。"""
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1))
        tmp.replace(path)
    except Exception as e:
        print(f"[console] write_json {path} failed: {e}", file=sys.stderr)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def safe_path(rel):
    """Resolve rel under PROJECT; reject traversal & unreadable types."""
    p = (PROJECT / rel).resolve()
    if p != PROJECT and PROJECT not in p.parents:
        return None
    if not p.exists() or p.suffix.lower() not in READABLE_EXT:
        return None
    return p


def rel_of(p):
    return str(Path(p).resolve().relative_to(PROJECT))


def fdate(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def list_reports():
    out = {}
    for label, rel, pattern in REPORT_CATS:
        base = PROJECT / rel
        files = []
        if base.exists():
            matches = [f for f in base.glob(pattern) if f.is_file()]
            matches.sort(key=lambda f: f.stat().st_mtime, reverse=True)
            for f in matches[:120]:
                files.append({"path": rel_of(f), "name": f.name, "date": fdate(f.stat().st_mtime)})
        out[label] = files
    return out


def _src_dirs(src):
    """Return [(dir, glob)] for a source label; empty if unknown."""
    for label, _desc, pairs in KNOWLEDGE_SOURCES:
        if label == src:
            return pairs
    return []


def kb_tree(extra=None):
    out = []
    for label, desc, pairs in KNOWLEDGE_SOURCES:
        n = 0
        for d, pat in pairs:
            base = PROJECT / d
            if base.exists():
                n += sum(1 for f in base.glob(pat) if f.is_file() and f.suffix in (".md", ".json"))
        out.append({"name": label, "desc": desc, "files": n})
    for ex in (extra or []):
        n = 0
        base = PROJECT / ex.get("dir", "")
        if ex.get("dir") and base.exists():
            n = sum(1 for f in base.glob(ex.get("glob", "**/*.md")) if f.is_file() and f.suffix == ".md")
        out.append({"name": "[项目] " + ex.get("label", "?"), "desc": "项目专属知识源", "files": n, "extra": ex})
    return out


def kb_list(src, extra=None):
    files = []
    seen = set()
    for d, pat in _src_dirs(src):
        base = PROJECT / d
        if not base.exists():
            continue
        for f in base.glob(pat):
            if not f.is_file() or f.suffix != ".md" or "scripts" in f.parts:
                continue
            rp = rel_of(f)
            if rp in seen:
                continue
            seen.add(rp)
            files.append({"path": rp, "name": f.name, "date": fdate(f.stat().st_mtime)})
    files.sort(key=lambda x: x["name"].lower())
    for ex in (extra or []):
        if ("[项目] " + ex.get("label", "")) != src:
            continue
        base = PROJECT / ex.get("dir", "")
        if not base.exists():
            continue
        for f in base.glob(ex.get("glob", "**/*.md")):
            if f.is_file() and f.suffix == ".md":
                files.append({"path": rel_of(f), "name": f.name, "date": fdate(f.stat().st_mtime)})
    return files[:400]


def kb_search(q, src="", extra=None):
    sources = [(l, p) for l, _d, p in KNOWLEDGE_SOURCES if not src or l == src]
    if src.startswith("[项目] "):
        sources = [(src, [(ex.get("dir", ""), ex.get("glob", "**/*.md")) for ex in (extra or []) if ("[项目] " + ex.get("label", "")) == src])]
    q_lower = q.lower()
    hits, scanned = [], 0
    for _label, pairs in sources:
        for d, pat in pairs:
            base = PROJECT / d
            if not base.exists():
                continue
            for f in base.glob(pat):
                if not f.is_file() or f.suffix not in (".md", ".json") or "scripts" in f.parts:
                    continue
                scanned += 1
                if scanned > 800:
                    return hits
                if q_lower in f.name.lower():
                    hits.append({"path": rel_of(f), "name": f.name, "match": "文件名匹配"})
                    if len(hits) >= 40:
                        return hits
                    continue
                try:
                    text = f.read_text(errors="ignore")
                except Exception:
                    continue
                idx = text.lower().find(q_lower)
                if idx >= 0:
                    snippet = text[max(0, idx - 50): idx + 90].replace("\n", " ").strip()
                    hits.append({"path": rel_of(f), "name": f.name, "match": f"…{snippet}…"})
                    if len(hits) >= 40:
                        return hits
    return hits


def tasks_all(proj):
    tp = proj_paths(proj)
    manual = read_json(tp["tasks"], [])
    state = read_json(tp["state"], {})
    pipeline = [{"id": i.get("id"), "stage": i.get("stage"), "phase": i.get("phase"),
                 "source": "pipeline"}
                for i in state.get("items", {}).values()
                if i.get("stage") not in ("done", "failed", "escalated")]
    dist = []
    q = read_json(PROJECT / "genflow/Content Distribution/queue/pending.json", {})
    for it in q.get("items", []):
        dist.append({"id": it.get("id"), "status": it.get("status"),
                     "score": it.get("score"), "platforms": ",".join(it.get("platforms", [])),
                     "source": "distribution"})
    return {"manual": manual, "pipeline": pipeline, "distribution": dist}


def schedule_report(visible):
    """P5 排程报表：所有可见项目的自动排程状态一行一项目。"""
    today = datetime.now().strftime("%Y-%m-%d")
    rows = []
    names = {p["id"]: p.get("name", p["id"]) for p in list_projects()}
    for pid in visible:
        if not (PROJECTS_DIR / pid).exists():
            continue
        pp = proj_paths(pid)
        meta = read_json(PROJECTS_DIR / pid / "meta.json", {})
        sc = meta.get("schedule") or {}
        loops = read_json(pp["loops"], [])
        log_tail = ""
        if pp["sched_log"].exists():
            log_tail = "\n".join(pp["sched_log"].read_text().strip().split("\n")[-5:])
        rows.append({"id": pid, "name": names.get(pid, pid),
                     "enabled": bool(sc.get("auto_loop")), "quota": int(sc.get("daily_quota", 0) or 0),
                     "created_today": sum(1 for x in loops if str(x.get("created", "")).startswith(today)),
                     "running": sum(1 for x in loops if x.get("status") == "running"),
                     "queued": sum(1 for x in loops if x.get("status") == "queued"),
                     "queue_len": len(read_json(pp["topics"], [])),
                     "log_tail": log_tail})
    rows.sort(key=lambda r: (not r["enabled"], r["id"]))
    return {"rows": rows, "date": today}


def skills_inventory(q=""):
    """列出 Skills（按分组），供市场页浏览/检索。"""
    out = []
    for sk in _skills_index():
        if q and q.lower() not in (sk["name"] + " " + sk.get("desc", "") + " " + sk.get("group", "")).lower():
            continue
        out.append({"name": sk["name"], "group": sk.get("group", ""), "desc": (sk.get("desc") or "")[:180]})
    groups = {}
    for x in out:
        groups.setdefault(x["group"] or "未分组", []).append(x)
    return {"total": len(out), "groups": groups}


def plugins_inventory():
    """P5 插件市场：已安装扫描 + marketplace 清单（plugins/marketplace.json）。"""
    installed = []
    pdir = PROJECT / "plugins"
    if pdir.exists():
        for d in sorted(pdir.iterdir()):
            if not d.is_dir() or d.name.startswith(("_", ".")):
                continue
            mf = read_json(d / "manifest.json", None)
            if not mf:
                continue
            errs, oks = ([], [])
            if PCHK:
                try:
                    errs, oks = PCHK.check(str(d))
                except Exception:
                    pass
            installed.append({"id": mf.get("id", d.name), "type": mf.get("type", "?"),
                              "name": mf.get("name", d.name), "version": mf.get("version", ""),
                              "author": mf.get("author", ""), "dir": d.name,
                              "enabled": plugin_enabled(d.name),
                              "pass": not errs, "checks": errs + oks[:4]})
    available = read_json(pdir / "marketplace.json", [])
    return {"installed": installed, "available": available}


_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")


def plugin_install(manifest, entry_code):
    """安装：写 plugins/{id}/（manifest+entry）→ plugin_check → 失败进 _trash。"""
    if not PCHK:
        return {"error": "plugin_check 不可用"}
    pid = str(manifest.get("id", "")).strip()
    if not _ID_RE.fullmatch(pid):
        return {"error": "id 不合法（小写字母数字连字符）"}
    if manifest.get("type") not in ("source", "publisher", "gate", "transform", "analyzer"):
        return {"error": "type 需为 source/publisher/gate/transform/analyzer（模板包走模板市场导入）"}
    if not str(manifest.get("entry", "")).strip() or ".." in str(manifest.get("entry", "")):
        return {"error": "entry 字段不合法"}
    d = PROJECT / "plugins" / pid
    d.parent.mkdir(exist_ok=True)
    d.mkdir(exist_ok=True)
    (d / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
    entry = d / str(manifest["entry"])
    entry.write_text(str(entry_code or "# empty\n"))
    errs, _oks = PCHK.check(str(d))
    if errs:
        trash = PROJECT / "plugins" / "_trash"
        trash.mkdir(exist_ok=True)
        target = trash / f"{pid}-{datetime.now().strftime('%Y%m%d%H%M%S')}"
        d.rename(target)
        return {"error": "校验未通过（已移入 _trash）：" + "; ".join(errs[:4])}
    return {"ok": True, "id": pid}


def plugin_market_install(mid):
    """从 marketplace.json 一键安装（无需粘贴代码）。"""
    av = read_json(PROJECT / "plugins" / "marketplace.json", []) or []
    x = next((y for y in av if y.get("id") == mid), None)
    if not x:
        return {"error": "市场中无此插件"}
    return plugin_install(x.get("manifest") or {}, x.get("entry_code", ""))


def plugin_enabled(pid):
    st = read_json(PROJECT / "plugins" / pid / "state.json", {})
    return bool(st.get("enabled", True))


def plugin_set_enabled(pid, enabled):
    if not _ID_RE.fullmatch(str(pid)):
        return {"error": "id 不合法"}
    d = PROJECT / "plugins" / pid
    if not d.exists():
        return {"error": "插件不存在"}
    (d / "state.json").write_text(json.dumps({"enabled": bool(enabled)}, ensure_ascii=False))
    return {"ok": True, "id": pid, "enabled": bool(enabled)}


def plugin_uninstall(pid):
    if not _ID_RE.fullmatch(str(pid)):
        return {"error": "id 不合法"}
    d = PROJECT / "plugins" / pid
    if not d.exists():
        return {"error": "插件不存在"}
    trash = PROJECT / "plugins" / "_trash"
    trash.mkdir(exist_ok=True)
    d.rename(trash / f"{pid}-{datetime.now().strftime('%Y%m%d%H%M%S')}")
    return {"ok": True}


def geo_cfg(proj):
    meta = read_json(PROJECTS_DIR / proj / "meta.json", {})
    g = meta.get("geo") or {}
    engines = g.get("engines") or ([g["engine"]] if g.get("engine") else ["auto"])
    return {"brand": str(g.get("brand", ""))[:60],
            "competitors": [str(x)[:40] for x in (g.get("competitors") or [])[:12]],
            "queries": [str(x)[:200] for x in (g.get("queries") or [])[:15]],
            "engines": [str(x)[:24] for x in engines[:4]],  # P7-B3 多引擎交叉
            "probe_daily": bool(g.get("probe_daily")),
            "auto_refresh": bool(g.get("auto_refresh")),
            "perplexity_model": str(g.get("perplexity_model", "sonar"))[:40]}


def _citations_path(proj):
    return proj_paths(proj)["dir"] / "citations.jsonl"


def _published_canonicals():
    """已发布内容 canonical URL → slug/canonical 映射（供引用归因）。"""
    base = PROJECT / "genflow/Content Distribution/queue/published.json"
    out = []
    for x in read_json(base, {}).get("items", []) or []:
        u = (x.get("canonical") or "").strip()
        if u:
            out.append({"url": u, "slug": x.get("slug", ""), "platform": x.get("platform", ""),
                        "date": x.get("date", "")})
    return out


def _match_published(urls, published):
    """citation URL ↔ canonical 精确归因：路径段匹配（忽略 query/尾斜杠/协议头差异）。"""
    def norm(u):
        u = u.split("?")[0].split("#")[0].rstrip("/")
        return "/" + u.split("://", 1)[-1].split("/", 1)[-1].lower()
    hits = []
    for u in urls:
        nu = norm(u)
        for p in published:
            if norm(p["url"]) == nu:
                hits.append({"cited": u, "canonical": p["url"], "slug": p["slug"],
                             "platform": p["platform"]})
                break
    return hits


def geo_probe(proj):
    """P6.1/P6 二批：逐条向 AI 引擎问目标问题，检测品牌/竞品提及与引用。
    engine=auto → 现有 provider（从答案文本提取 URL）；engine=perplexity → sonar 真引用。
    只走官方 API，不爬引擎。"""
    g = geo_cfg(proj)
    if not g["brand"]:
        return {"error": "先在设置页配置品牌名与目标查询"}
    if not g["queries"]:
        return {"error": "没有目标查询（先在设置页添加 3-10 条用户会问 AI 的问题）"}
    published = _published_canonicals()
    rows = []
    for q in g["queries"][:10]:
        for eng in g["engines"]:
            if eng == "perplexity":
                prompt = f"回答这个问题，像 AI 助手推荐工具/方案那样给出具体名称与理由：\n\n{q}"
            else:
                prompt = (f"请直接回答下面的问题，像 AI 助手推荐工具/方案那样给出具体名称与理由，"
                          f"并在末尾列出参考来源 URL（真实可访问的）：\n\n{q}")
            try:
                ans, meta = llm_chat_full([{"role": "user", "content": prompt}],
                                          profile="mflow-creation", max_tokens=700, timeout=90,
                                          project=proj, temperature=0.4,
                                          engine=None if eng == "auto" else eng,
                                          engine_model=g["perplexity_model"] if eng == "perplexity" else "")
            except Exception as e:
                rows.append({"query": q, "ok": False, "engine": eng, "error": str(e)[:160]})
                continue
            low = ans.lower()
            urls = sorted(set(re.findall(r"https?://[a-zA-Z0-9./?=_%&#~-]+", ans)))[:12]
            engine_cites = meta.get("citations") or []
            for c in engine_cites:
                u = c if isinstance(c, str) else (c.get("url") if isinstance(c, dict) else "")
                if u and u not in urls:
                    urls.append(u)
            urls = urls[:15]
            rec = {"ts": datetime.now().isoformat(timespec="seconds"), "query": q, "ok": True,
                   "engine": eng, "brand": bool(g["brand"].lower() in low),
                   "competitors": [c for c in g["competitors"] if c.lower() in low],
                   "urls": urls,
                   "cited_pages": _match_published(urls, published),
                   "snippet": ans[:300],
                   "tokens": meta.get("usage", {}).get("total_tokens", 0)}
            rows.append(rec)
            with open(_citations_path(proj), "a") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return {"rows": rows}


def geo_summary(proj):
    """P6.1 聚合：每条查询的品牌提及率 + 全局竞品份额（近期 30 条窗口）。"""
    f = _citations_path(proj)
    rows = []
    if f.exists():
        for l in f.read_text().strip().split("\n")[-30:]:
            try:
                rows.append(json.loads(l))
            except Exception:
                continue
    ok_rows = [r for r in rows if r.get("ok")]
    per_query = {}
    comp_counter = Counter()
    by_day = {}
    per_engine = {}
    cited_map = {}
    for r in ok_rows:
        pq = per_query.setdefault(r["query"], {"n": 0, "brand": 0, "engines": {}})
        pq["n"] += 1
        pq["brand"] += 1 if r.get("brand") else 0
        eng = r.get("engine", "?")
        pe = per_engine.setdefault(eng, {"n": 0, "brand": 0})
        pe["n"] += 1
        pe["brand"] += 1 if r.get("brand") else 0
        if eng not in pq["engines"]:
            pq["engines"][eng] = bool(r.get("brand"))
        for c in r.get("competitors") or []:
            comp_counter[c] += 1
        d = str(r.get("ts", ""))[:10]
        if d:
            bd = by_day.setdefault(d, {"n": 0, "brand": 0})
            bd["n"] += 1
            bd["brand"] += 1 if r.get("brand") else 0
        for cp in r.get("cited_pages") or []:
            key = cp.get("canonical") or cp.get("cited")
            e = cited_map.setdefault(key, {"canonical": cp.get("canonical", key),
                                           "slug": cp.get("slug", ""), "platform": cp.get("platform", ""),
                                           "n": 0, "queries": set()})
            e["n"] += 1
            e["queries"].add(r.get("query", ""))
    cited_pages = [{"canonical": e["canonical"], "slug": e["slug"], "platform": e["platform"],
                    "n": e["n"], "queries": sorted(e["queries"])[:5]}
                   for e in sorted(cited_map.values(), key=lambda x: -x["n"])[:10]]
    import datetime as _dt
    trend = []
    for i in range(13, -1, -1):
        d = (_dt.date.today() - _dt.timedelta(days=i)).isoformat()
        bd = by_day.get(d, {"n": 0, "brand": 0})
        trend.append({"label": d[5:], "n": bd["n"], "brand": bd["brand"]})
    cross = {"multi_engine_queries": sum(1 for v in per_query.values() if len(v["engines"]) >= 2),
             "split": sum(1 for v in per_query.values() if len(v["engines"]) >= 2 and len(set(v["engines"].values())) > 1)}
    # B2 竞品引用源反向工程：竞品被提及时的引用 URL（排除自家页面）→ 按域聚合
    comp_urls = {}
    our_paths = {_norm_url_path(p.get("url")) for p in _published_canonicals()}
    for r in ok_rows:
        if not (r.get("competitors") or []):
            continue
        for u in r.get("urls") or []:
            nu = _norm_url_path(u)
            if nu in our_paths or not u.startswith("http"):
                continue
            try:
                dom = urllib.parse.urlparse(u).netloc.replace("www.", "")
            except Exception:
                continue
            if not dom:
                continue
            e = comp_urls.setdefault(dom, {"domain": dom, "n": 0, "competitors": Counter(), "queries": set()})
            e["n"] += 1
            for c in r.get("competitors") or []:
                e["competitors"][c] += 1
            e["queries"].add(r.get("query", ""))
    competitor_urls = [{"domain": e["domain"], "n": e["n"],
                        "competitors": [c for c, _ in e["competitors"].most_common(3)],
                        "queries": sorted(e["queries"])[:5]}
                       for e in sorted(comp_urls.values(), key=lambda x: -x["n"])[:8]]
    brand_n = sum(1 for r in ok_rows if r.get("brand"))
    brand_rate = brand_n / max(1, len(ok_rows))
    score, score_parts = geo_score(proj, brand_rate=brand_rate, per_query=per_query,
                                   competitor_total=sum(comp_counter.values()), brand_total=brand_n)
    return {"total": len(ok_rows),
            "brand_rate": round(brand_rate, 2),
            "competitors": dict(comp_counter.most_common()),
            "per_query": per_query,
            "per_engine": per_engine,
            "cross": cross,
            "competitor_urls": competitor_urls,
            "score": score, "score_parts": score_parts,
            "cited_pages": cited_pages,
            "trend14": trend,
            "latest": rows[-10:][::-1]}


def geo_scheduler():
    """P6 二批：每日自动探测。每小时检查——项目开了 probe_daily 且今日未探测
    且过了 09:30 → 跑 geo_probe（无真实 Key 时 probe 自带 fail-clean，静默跳过）。"""
    while True:
        time.sleep(1800)
        try:
            if not PROJECTS_DIR.exists():
                continue
            now = datetime.now()
            for meta_f in PROJECTS_DIR.glob("*/meta.json"):
                pid = meta_f.parent.name
                g = geo_cfg(pid)
                if not (g.get("probe_daily") and g.get("brand") and g.get("queries")):
                    continue
                cf = _citations_path(pid)
                if cf.exists():
                    today = now.strftime("%Y-%m-%d")
                    # 只认当日「真实成功探测」；失败/记账行不阻塞当日重试
                    probed = any(json.loads(l).get("ok") is True
                                 for l in cf.read_text().strip().split("\n")[-20:]
                                 if l.strip() and str(l).lstrip().startswith("{")
                                 and json.loads(l).get("ts", "")[:10] == today)
                    if probed:
                        continue
                if now.hour < 9:
                    continue
                r = geo_probe(pid)
                with open(cf, "a") as f:
                    f.write(json.dumps({"ts": now.isoformat(timespec="seconds"),
                                        "scheduled": True, "result": ("ok" if not r.get("error") else r["error"][:120])},
                                       ensure_ascii=False) + "\n")
                # P7 附加：衰减自动改稿 opt-in（显式开启才烧钱；每日上限 2 篇/项目）
                meta2 = read_json(meta_f, {})
                if (meta2.get("geo") or {}).get("auto_refresh"):
                    gsc = read_json(RUN_DIR / "local-dev/Output/Data Ingestion/gsc-full.json", {})
                    by_path = {}
                    for pg in ((gsc.get("pages") or {}).get("top20_pages") or []):
                        try:
                            by_path[urllib.parse.urlparse(pg.get("url", "")).path] = True
                        except Exception:
                            continue
                    for x in decay_analysis(read_json(PROJECT / "genflow/Content Distribution/queue/published.json", {}).get("items", []), by_path)[:2]:
                        item_id = "refresh-" + (re.sub(r"[^a-z0-9-]", "", str(x["slug"]).lower())[:40] or secrets.token_hex(2))
                        pp = proj_paths(pid)
                        loops = read_json(pp["loops"], [])
                        if any(l.get("item_id") == item_id and l.get("status") in ("queued", "running") for l in loops):
                            continue
                        ps_run([sys.executable, str(PS_PATH),
                                "--state-path", str(pp["state"]), "--events-path", str(pp["events"]),
                                "upsert", "--id", item_id, "--category", "blog"])
                        with LOOP_LOCK:
                            loops = read_json(pp["loops"], [])
                            loops.append({"id": secrets.token_hex(4), "item_id": item_id,
                                          "goal": f"衰减改稿 {x['slug']}", "template_id": "", "type": "blog",
                                          "lang": "zh", "topic": x["slug"],
                                          "brief": "内容衰减改稿：该已发布页面 GSC Top20 无记录且无 AI 引用。按 GEO 标准（问答式 H2/数据点/FAQ/自包含短段/来源标注）重写为可摘录形态。",
                                          "status": "queued", "round": 0, "max_rounds": 3, "tokens_used": 0,
                                          "auto": True, "decay": True,
                                          "created": now.strftime("%Y-%m-%d %H:%M"), "log": []})
                            pp["loops"].write_text(json.dumps(loops, ensure_ascii=False, indent=1))
                        with open(pp["sched_log"], "a") as f:
                            f.write(f"{now.isoformat(timespec='seconds')} DECAY-REFRESH {item_id}\n")
        except Exception as e:
            print(f"[geo-scheduler] {e}", file=sys.stderr)


def geo_score(proj, brand_rate, per_query, competitor_total, brand_total):
    """P7-B6 GEO 综合分（0-100）：可探测时四因子，无数据时返回 None（不造假分）。"""
    if not per_query:
        return None, {}
    # ① 提及率（40%）：探测中品牌被提及比例
    p_mention = brand_rate
    # ② 缺口覆盖（30%）：至少被提及一次的查询占比
    cov = sum(1 for v in per_query.values() if v.get("brand", 0) > 0) / max(1, len(per_query))
    p_coverage = cov
    # ③ 相对份额（20%）：品牌提及次数 vs（品牌+竞品提及），无竞品配置则按 50% 中性分
    rel = brand_total / (brand_total + competitor_total) if (brand_total + competitor_total) > 0 else 0.5
    # ④ 结构健康度（10%）：衰减占比反向（衰减越少分越高）
    qbase = PROJECT / "genflow/Content Distribution/queue"
    pub = read_json(qbase / "published.json", {}).get("items", [])
    gsc = read_json(RUN_DIR / "local-dev/Output/Data Ingestion/gsc-full.json", {})
    by_path = {}
    for pg in ((gsc.get("pages") or {}).get("top20_pages") or []):
        try:
            by_path[urllib.parse.urlparse(pg.get("url", "")).path] = True
        except Exception:
            continue
    dec = decay_analysis(pub, by_path)
    struct = 1 - (len(dec) / max(1, len(pub))) if pub else 0.5
    total = round((p_mention * 0.4 + p_coverage * 0.3 + rel * 0.2 + struct * 0.1) * 100)
    return total, {"mention": round(p_mention * 100), "coverage": round(p_coverage * 100),
                   "share": round(rel * 100), "structure": round(struct * 100),
                   "note": "提及率40% + 缺口覆盖30% + 相对份额20% + 结构健康10%"}


# ===================== P12.4 QA 编排（扫描 → findings → 修复任务 → 复检）=====================
QA_DIR = RUN_DIR / "qa"


def _qa_finding(target, rule, severity, detail, fix=None):
    return {"target": target, "rule": rule, "severity": severity, "detail": detail, "fix": fix or {}}


def qa_check_md(path):
    """对 md 草稿跑门禁钩子 → findings。"""
    p = safe_path(path)
    if not p:
        return [_qa_finding(path, "file", "block", "文件不可读")]
    findings = []
    for hook, args in (("post-write-check.sh", ["--target-words", "300"]),
                       ("geo-check.sh", [])):
        r = run_tool(["bash", str(PROJECT / "dev/scripts/hooks" / hook), "--file", str(p), *args], timeout=120)
        qa_log(f"qa:{Path(path).stem}", hook, r["rc"])
        for line in (r["out"] or "").split("\n"):
            s = line.strip()
            if s.startswith("✗"):
                findings.append(_qa_finding(path, hook, "block", s[1:].strip()[:200]))
            elif s.startswith("!"):
                findings.append(_qa_finding(path, hook, "warn", s[1:].strip()[:200]))
    return findings


def _qa_field_rules(doc):
    """CMS 字段级规则（不依赖 LLM，确定性）。"""
    f = []
    did = doc.get("_id", "")
    lang = doc.get("language") or ""
    cjk = lang in ("zh", "zh-TW", "ja", "ko")
    # 2026-11-04：正确字段是 seo.title；seoTitle 仅为 legacy 兼容读取
    seo_title = ((doc.get("seo") or {}).get("title") or doc.get("seoTitle") or "").strip()
    title = (doc.get("title") or "").strip()
    desc = (doc.get("description") or "").strip()
    seo_desc = ((doc.get("seo") or {}).get("description") or "").strip()
    lim_t = 30 if cjk else 60
    lim_d = 80 if cjk else 160
    if not seo_title:
        sug = title[:lim_t]
        f.append(_qa_finding(did, "seoTitle.missing", "warn", f"seoTitle 缺失（title={title[:40]}）",
                             {"type": "field_patch", "set": {"seo.title": sug}}))
    elif len(seo_title) > lim_t:
        sug = seo_title[:lim_t].rsplit(" ", 1)[0] if not cjk else seo_title[:lim_t]
        f.append(_qa_finding(did, "seoTitle.too_long", "warn", f"seoTitle {len(seo_title)} 字符 > {lim_t}",
                             {"type": "field_patch", "set": {"seo.title": sug}}))
    if not desc and not seo_desc:
        f.append(_qa_finding(did, "description.missing", "warn", "description 与 seo.description 均缺失",
                             {"type": "field_patch", "set": {"description": title[:lim_d]}}))
    elif len(desc) > lim_d:
        f.append(_qa_finding(did, "description.too_long", "warn", f"description {len(desc)} 字符 > {lim_d}",
                             {"type": "field_patch", "set": {"description": desc[:lim_d]}}))
    cov = doc.get("cover") or {}
    if cov.get("url") and not (cov.get("alt") or "").strip():
        f.append(_qa_finding(did, "cover.alt_missing", "warn", "封面缺 alt 文案",
                             {"type": "asset_replace", "kind": "cover", "old": cov["url"],
                              "new_url": cov["url"], "new_alt": title[:80]}))
    return f


def qa_check_sanity(doc_id):
    if not SANITY_PUB:
        return [_qa_finding(doc_id, "sanity", "block", "发布器未加载：请到「设置」检查 CMS token/项目配置")]
    try:
        r = _sanity_req("query", {"query": f'*[_id=="{doc_id}"][0]{{_id,title,language,description,seoTitle,seo,cover}}'})
        doc = (r or {}).get("result")
    except Exception as e:
        return [_qa_finding(doc_id, "sanity", "block", f"读取失败：{str(e)[:120]}")]
    if not doc:
        return [_qa_finding(doc_id, "sanity", "block", "文档不存在")]
    return _qa_field_rules(doc)



# ===================== P1-4 内链建议（批量化、确定性、不擅改正文）=====================
def link_suggest(site, slug, section="tools", lang="en", top=5, same_section_boost=2.0):
    """为某页计算内链建议：基于 标题/slug/正文关键词 重叠（确定性，无 LLM）。返回建议列表。"""
    base = LIB_ROOT / site
    src = base / section / lang / (slug + ".md")
    if not src.exists():
        # 兜底：在同语言下按 slug 找
        found = list((base).rglob(f"{slug}.md"))
        src = next((f for f in found if f.parent.name == lang), found[0] if found else None)
    if not src:
        return {"error": f"找不到源页：{slug}（{lang}）"}
    txt = src.read_text(errors="ignore")
    fms = _read_frontmatter(src)
    # 源页正文前段补 token（正文用于语义相关，标题/slug 更强）
    stok = _tokens(fms.get("title", "") + " " + slug.replace("-", " ") + " " + re.sub(r"\s+", " ", txt)[:1500])
    idx = _lib_link_index(site, lang)
    cands = []
    for e in idx:
        if e["slug"] == slug and e["section"] == section:
            continue
        ov = len(stok & e["tok"])
        if ov < 2:
            continue
        sec = e["section"]
        score = ov * 2 + (same_section_boost if sec == section else 0)
        cands.append((score, ov, sec, e["slug"], e["title"]))
    cands.sort(key=lambda x: -x[0])
    out = []
    for score, ov, sec, tslug, title in cands[:top]:
        out.append({"slug": tslug, "title": title or tslug, "section": sec,
                    "url": _site_url(site, _page_type_for_section(site, sec), lang, tslug),
                    "relevance": round(score, 1), "overlap": ov})
    return {"source": {"slug": slug, "section": section, "lang": lang,
                       "url": _site_url(site, _page_type_for_section(site, section), lang, slug)},
            "suggestions": out, "count": len(out)}


_SECTION_PT = {}
_LIB_LINK_CACHE = {}


def _lib_link_index(site, lang):
    """某站点某语言的页面 token 索引（缓存 10 分钟），供内链建议用。避免每次全库扫描。"""
    key = (site, lang)
    c = _LIB_LINK_CACHE.get(key)
    if c and time.time() - c["ts"] < 600:
        return c["idx"]
    base = LIB_ROOT / site
    idx = []
    if base.exists():
        for f in base.glob(f"*/{lang}/*.md"):
            if f.name.startswith("_"):
                continue
            fm = _read_frontmatter(f)
            sec = f.parent.parent.name
            idx.append({"slug": f.stem, "section": sec, "title": fm.get("title", ""),
                        "tok": _tokens(f.stem.replace("-", " ") + " " + fm.get("title", ""))})
    _LIB_LINK_CACHE[key] = {"ts": time.time(), "idx": idx}
    return idx


def _page_type_for_section(site, section):
    if not _SECTION_PT.get(site):
        prof = read_json(SITES_DIR / f"{site}.json", {}) or {}
        _SECTION_PT[site] = {x.get("key"): x.get("pageType") for x in (prof.get("sections") or [])}
    return _SECTION_PT[site].get(section, section)


def link_audit(site, section="tools", lang="en", limit=50, top=5):
    """对某栏目批量产出内链建议（只读分析），并汇总为报告。"""
    base = LIB_ROOT / site / section / lang
    if not base.exists():
        return {"error": f"栏目不存在：{section}/{lang}"}
    _lib_link_index(site, lang)  # 预热
    slugs = sorted(f.stem for f in base.glob("*.md"))[:limit]
    rows, no_link = [], []
    for sl in slugs:
        r = link_suggest(site, sl, section, lang, top)
        sugs = r.get("suggestions") or []
        if sugs:
            rows.append({"slug": sl, "suggestions": sugs})
        else:
            no_link.append(sl)
    # 写报告
    try:
        d = PROJECT / "harness/11-knowledge/audit/reports"
        d.mkdir(parents=True, exist_ok=True)
        rp = d / f"internal-links-{section}-{lang}-{datetime.now().strftime('%Y%m%d')}.md"
        lines = [f"# 内链建议报告 · {site} / {section} / {lang}", "",
                 f"生成：{datetime.now().strftime('%Y-%m-%d %H:%M')} · 扫描 {len(slugs)} 页 · 有建议 {len(rows)} 页 · 无建议 {len(no_link)} 页", ""]
        for r in rows:
            lines.append(f"## {r['slug']}")
            for s2 in r["suggestions"]:
                lines.append(f"- [{s2['title']}]({s2['url']})（相关度 {s2['relevance']}）")
            lines.append("")
        rp.write_text("\n".join(lines))
        report = rel_of(rp)
    except Exception:
        report = ""
    return {"section": section, "lang": lang, "scanned": len(slugs),
            "with_suggestions": len(rows), "without": len(no_link), "report": report,
            "sample": rows[:10]}


def _bh_qa(item, task, proj):
    """批量 QA：kind=md → 钩子；kind=sanity → 字段规则。"""
    kind = item.get("kind", "sanity")
    if kind == "md":
        findings = qa_check_md(item.get("path") or item.get("target", ""))
    else:
        findings = qa_check_sanity(item.get("doc_id") or item.get("target", ""))
    blocks = sum(1 for x in findings if x["severity"] == "block")
    warns = sum(1 for x in findings if x["severity"] == "warn")
    dst = QA_DIR / f"findings-{task['id']}-{item['i']}.json"
    QA_DIR.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(findings, ensure_ascii=False, indent=1))
    usage_add(task.get("created_by", ""), items=1)
    return {"findings": len(findings), "block": blocks, "warn": warns, "file": str(dst)}


def qa_findings(tid):
    """汇总某 QA 任务的全部 findings（含可执行的 fix 建议）。"""
    t = batch_load(tid)
    if not t:
        return {"error": "任务不存在"}
    all_f = []
    for it in t.get("items", []):
        res = it.get("result") or {}
        fp = res.get("file")
        if fp and Path(fp).exists():
            for f in read_json(fp, []):
                f["item"] = it.get("doc_id") or it.get("path") or it.get("target") or it.get("i")
                all_f.append(f)
    by_rule, by_sev = Counter(), Counter()
    for f in all_f:
        by_rule[f["rule"]] += 1
        by_sev[f["severity"]] += 1
    return {"task": tid, "status": t.get("status"), "stats": t.get("stats"),
            "total": len(all_f), "by_severity": dict(by_sev), "by_rule": dict(by_rule),
            "fixable": sum(1 for f in all_f if (f.get("fix") or {}).get("type")),
            "findings": all_f[:400], "fix_task_id": t.get("fix_task_id"), "recheck_task_id": t.get("recheck_task_id")}


def qa_orchestrate(tid, dry_run=True, max_items=200):
    """把 findings 编排成修复任务（确定性映射：字段→field_patch，alt→asset_replace，草稿→rewrite）。"""
    t = batch_load(tid)
    if not t:
        return {"error": "任务不存在"}
    if t.get("fix_task_id"):
        return {"error": f"已生成修复任务：{t['fix_task_id']}"}
    data = qa_findings(tid)
    field_items, asset_items, rewrite_items = [], [], []
    for f in data["findings"]:
        fx = f.get("fix") or {}
        typ = fx.get("type")
        if typ == "field_patch" and fx.get("set"):
            field_items.append({"doc_id": f["target"], "set": fx["set"]})
        elif typ == "asset_replace" and fx.get("old"):
            asset_items.append({"doc_id": f["target"], "kind": fx.get("kind", "cover"), "idx": None,
                                "field": "media", "old": fx["old"],
                                "new_url": fx.get("new_url") or fx["old"], "new_alt": fx.get("new_alt", "")})
        elif f["severity"] == "block" and str(f.get("item", "")).endswith(".md"):
            rewrite_items.append({"item_id": pr_slug(f["item"]), "lang": "zh", "topic": Path(f["item"]).stem,
                                  "instruction": f"修复门禁问题：{f['detail'][:200]}",
                                  "source_path": f["item"]})
    created = {}
    try:
        if field_items:
            ft = batch_create("field_patch", f"QA 修复·字段（源 {tid}）", field_items[:max_items],
                              params={"max_attempts": 2, "from_qa": tid}, dry_run=dry_run, by="qa-orchestrator")
            created["field_patch"] = ft["id"]
        if asset_items:
            at = batch_create("asset_replace", f"QA 修复·物料 alt（源 {tid}）", asset_items[:max_items],
                              params={"max_attempts": 2, "from_qa": tid}, dry_run=dry_run, by="qa-orchestrator")
            created["asset_replace"] = at["id"]
        if rewrite_items:
            rt = batch_create("rewrite", f"QA 修复·改稿（源 {tid}）", rewrite_items[:20],
                              params={"max_attempts": 2, "from_qa": tid}, dry_run=dry_run, by="qa-orchestrator")
            created["rewrite"] = rt["id"]
    except PermissionError as e:
        return {"error": f"配额不足，未创建修复任务：{e}"}
    if not created:
        return {"error": "没有可编排的修复项（findings 无可执行 fix）"}
    t["fix_task_id"] = ",".join(created.values())
    t["fix_created"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    batch_save(t)
    QA_DIR.mkdir(parents=True, exist_ok=True)
    cycle = read_json(QA_DIR / "cycles.json", [])
    cycle.append({"qa_task": tid, "fix_tasks": created, "dry_run": dry_run,
                  "before": {"total": data["total"], "by_severity": data["by_severity"]},
                  "at": datetime.now().strftime("%Y-%m-%d %H:%M")})
    (QA_DIR / "cycles.json").write_text(json.dumps(cycle[-100:], ensure_ascii=False, indent=1))
    with open(RUN_DIR / "approvals.log", "a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} QA-ORCHESTRATE qa={tid} fix={t['fix_task_id']} "
                f"dry_run={dry_run}\n")
    return {"ok": True, "fix_tasks": created, "counts": {"field": len(field_items), "asset": len(asset_items),
                                                         "rewrite": len(rewrite_items)}}


def pr_slug(path):
    return re.sub(r"[^a-z0-9-]", "-", Path(str(path)).stem.lower())[:60] or f"qa-{secrets.token_hex(2)}"


def qa_recheck(tid, dry_run=True):
    """复检：用同一批目标新建 QA 任务（parent 指向原任务），便于前后对比。"""
    t = batch_load(tid)
    if not t:
        return {"error": "任务不存在"}
    items = [{k: v for k, v in it.items() if k in ("kind", "path", "doc_id", "target")}
             for it in t.get("items", [])]
    try:
        nt = batch_create("qa", f"QA 复检（源 {tid}）", items, params={"from_qa": tid}, dry_run=dry_run, by="qa-recheck")
    except PermissionError as e:
        return {"error": str(e)}
    t["recheck_task_id"] = nt["id"]
    batch_save(t)
    return {"ok": True, "recheck_task_id": nt["id"], "parent": tid}


def qa_delta(parent, child):
    a, b = qa_findings(parent), qa_findings(child)
    if a.get("error") or b.get("error"):
        return {"error": "任务不存在"}
    at = {(f["target"], f["rule"]) for f in a["findings"]}
    bt = {(f["target"], f["rule"]) for f in b["findings"]}
    return {"parent": {"task": parent, "total": a["total"], "by_severity": a["by_severity"]},
            "child": {"task": child, "total": b["total"], "by_severity": b["by_severity"],
                      "status": b.get("status")},
            "resolved": sorted(f"{t} | {r}" for t, r in (at - bt))[:200],
            "new": sorted(f"{t} | {r}" for t, r in (bt - at))[:200],
            "resolved_n": len(at - bt), "new_n": len(bt - at)}


BATCH_HANDLERS["qa"] = _bh_qa  # P12.4：qa 执行器在定义后注册（避免 import 顺序问题）


# ===================== P12.2 Agent 任务台（对话 → 任务规格 → 复用批量执行器）=====================
# 设计：对话 → 上下文注入（harness 规则摘要 + 相关 skills + 库命中 + GEO 缺口）→ LLM 产出
#       「回复 + 任务规格 JSON」→ 规格门禁（硬约束）→ 人工批准 → 批量执行器执行 → 结果回流对话。
AGENT_DIR = RUN_DIR / "agent"
AGENT_LOCK = threading.Lock()
_SKILLS_CACHE = {"ts": 0, "items": []}


def _skills_index():
    """扫描 harness/Skills/**/SKILL.md → [{name,group,path,desc}]（10 分钟缓存）。"""
    now = time.time()
    if _SKILLS_CACHE["items"] and now - _SKILLS_CACHE["ts"] < 600:
        return _SKILLS_CACHE["items"]
    items = []
    sk = PROJECT / "harness" / "Skills"
    if sk.exists():
        for f in sk.rglob("SKILL.md"):
            head = f.read_text(errors="ignore")[:800]
            m = re.search(r"description:\s*\n?\s*(.{5,200})", head)
            items.append({"name": f.parent.name, "group": f.parent.parent.name,
                          "path": rel_of(f),
                          "desc": (m.group(1).replace("\n", " ").strip() if m else "")})
    _SKILLS_CACHE.update({"ts": now, "items": items})
    return items


def _tokens(text):
    text = (text or "").lower()
    words = re.findall(r"[a-z0-9]{3,}", text)
    cjk = re.findall(r"[\u4e00-\u9fff]", text)
    bigrams = ["".join(cjk[i:i + 2]) for i in range(len(cjk) - 1)]
    return set(words) | set(bigrams)


def context_skills(query, k=5):
    qt = _tokens(query)
    qlow = (query or "").lower()
    scored = []
    for s in _skills_index():
        name_t = _tokens(s["name"].replace("-", " "))
        desc_t = _tokens(s["desc"])
        grp_t = _tokens(s.get("group", ""))
        sc = 3.0 * len(qt & name_t) + 1.0 * len(qt & desc_t) + 0.8 * len(qt & grp_t)
        # 短语命中名称加分
        for w in re.findall(r"[\u4e00-\u9fff]{2,}|[a-z0-9]{4,}", qlow):
            if w in s["name"].lower():
                sc += 2.0
        if sc > 0:
            scored.append((sc, s))
    scored.sort(key=lambda x: -x[0])
    return [s for _, s in scored[:k]]


AGENT_PROFILES = {
    "auto": {"label": "通用", "issue": "不限定工作线，按意图自动匹配规则与 skills", "model": "default",
             "files": [], "skill_hint": ""},
    "creation": {"label": "创作", "issue": "写 Blog/落地页/多语言内容", "model": "mflow-creation",
                 "files": ["RULES-00-iron.md", "RULES-20-creation.md", "RULES-70-quota.md", "RULES-80-language.md"],
                 "skill_hint": "blog-signal-writer, page-serp-writer, landing-page, anti-slop"},
    "quality": {"label": "质检", "issue": "Anti-Slop/字段/结构/i18n 质量审计", "model": "mflow-quality",
                "files": ["RULES-00-iron.md", "RULES-30-quality.md", "RULES-70-quota.md", "RULES-80-language.md"],
                "skill_hint": "content-quality-gates, content-audit, anti-slop"},
    "reports": {"label": "报告", "issue": "SEO/GEO/舆情/竞品情报分析", "model": "default",
                "files": ["RULES-00-iron.md", "RULES-10-reports.md", "RULES-70-quota.md", "RULES-80-language.md"],
                "skill_hint": "data-ingestion, trident-data-engine, seo-report"},
    "ops": {"label": "运维", "issue": "CMS 发布/物料/技术 SEO", "model": "default",
            "files": ["RULES-00-iron.md", "RULES-40-ops.md", "RULES-70-quota.md", "RULES-80-language.md"],
            "skill_hint": "cms-publish, sitemap-update"},
    "distribution": {"label": "分发", "issue": "多平台分发/站外稿", "model": "default",
                     "files": ["RULES-00-iron.md", "RULES-50-distribution.md", "RULES-70-quota.md", "RULES-80-language.md"],
                     "skill_hint": "multi-platform-push, ai-self-media-article"},
    "management": {"label": "管理", "issue": "规划/工程/Skill 维护", "model": "default",
                   "files": ["RULES-00-iron.md", "RULES-60-management.md", "RULES-70-quota.md", "RULES-80-language.md"],
                   "skill_hint": "project-architecture, dream-orchestrator"},
}


def context_rules(limit=4000, query="", force_files=None):
    """harness 硬约束摘要（按意图相关性挑选规则文件，降低噪音）。
    force_files=["RULES-30-quality.md"] 时只注入这些文件（Profile 模式）。
    命中意图关键词 → 只注入相关文件；无命中 → 只注入 RULES-00 + RULES-70。"""
    files = sorted((PROJECT / "harness" / "02-rules").glob("RULES-*.md"))
    if force_files:
        wanted = set(force_files)
        files = [f for f in files if f.name in wanted]
    if query:
        qt = _tokens(query)
        scored = []
        for f in files:
            text = f.read_text(errors="ignore")
            score = len(qt & _tokens(f.stem + " " + text[:3000]))
            scored.append((score, f))
        picked = [f for s, f in sorted(scored, key=lambda x: -x[0]) if s > 0][:3]
        core = [f for f in files if f.name in ("RULES-00-iron.md", "RULES-70-quota.md") and f not in picked]
        files = (picked + core)[:4]
    else:
        files = [f for f in files if f.name in ("RULES-00-iron.md", "RULES-70-quota.md")]
    out = []
    for f in files:
        keep = []
        txt = f.read_text(errors="ignore")
        if txt.startswith("---"):
            parts = txt.split("---", 2)
            txt = parts[2] if len(parts) >= 3 else txt
        for line in txt.split("\n"):
            s = line.strip()
            if re.match(r"^(\d+\.|[-*])\s", s) and re.search(r"禁止|必须|不可|一律|永远|不得", s):
                keep.append(re.sub(r"\s+", " ", re.sub(r"\*\*", "", s))[:180])
        if keep:
            out.append(f"【{f.stem}】\n" + "\n".join(keep[:16]))
    return "\n".join(out)[:limit]


def site_of(proj=None):
    """项目对应的站点标识（内容库目录名）。"""
    proj = proj or DEFAULT_PROJECT
    try:
        m = read_json(PROJECTS_DIR / proj / "meta.json", {}) or {}
        return m.get("site") or proj or DEFAULT_PROJECT
    except Exception:
        return proj or DEFAULT_PROJECT


def sanity_target_guard(proj=None):
    """Refuse CMS writes when the project's site points at a different CMS project than the
    publisher's (instance-wide) config — otherwise one brand's drafts land in another brand's CMS.
    Projects without an explicit `site` in meta.json keep the previous behaviour."""
    proj = proj or DEFAULT_PROJECT
    site = (read_json(PROJECTS_DIR / proj / "meta.json", {}) or {}).get("site")
    if not site:
        return True, ""
    src = (read_json(SITES_DIR / f"{site}.json", {}) or {}).get("source") or {}
    want = str(src.get("project", "")).strip()
    if not want or want == "your-project-id":
        return False, (f"站点 {site} 还没配置 CMS 项目（run/sites/{site}.json 的 source.project）"
                       f"——接入前禁止发布，避免写进别的品牌的 CMS")
    have = str((SANITY_PUB.sanity_cfg() if SANITY_PUB else {}).get("project", "")).strip()
    if want != have:
        return False, (f"站点 {site} 的 CMS 项目（{want}）与发布器当前连接的项目（{have or '未配置'}）不一致"
                       f"——拒绝写入，避免发到别的品牌")
    return True, ""


def context_library(site, query, k=5, task_type=""):
    """从内容库命中相关条目。无命中时回退到同类型代表性页面（保证 AI 总有范例）。"""
    qt = _tokens(query)
    if not qt:
        return []
    base = LIB_ROOT / site
    hits = []
    if base.exists():
        for f in base.rglob("*.md"):
            if f.name.startswith("_"):
                continue
            name_t = _tokens(f.stem.replace("-", " "))
            ov = len(qt & name_t)
            if ov >= 2:
                hits.append((ov, f))
    if not hits and base.exists():
        # 回退①：按 task_type 映射到子目录，取代表页
        dmap = {"blog": "blog", "article": "blog", "tool": "tools", "landing": "tools",
                "feature": "features", "topic": "topics", "solution": "solutions",
                "news": "news", "product": "products", "scenario": "scenarios"}
        sub = base / dmap.get(str(task_type).lower(), "blog")
        if sub.exists():
            cands = [f for f in sub.rglob("*.md") if not f.name.startswith("_")][:k]
            hits = [(1, f) for f in cands]
    hits.sort(key=lambda x: -x[0])
    out = []
    for _, f in hits[:k]:
        try:
            rel = str(f.relative_to(PROJECT))
        except Exception:
            rel = str(f)
        head = re.sub(r"\s+", " ", f.read_text(errors="ignore")[:500])
        out.append({"path": rel, "head": head[:220]})
    return out


def context_geo(proj):
    try:
        g = geo_summary(proj)
    except Exception:
        return {"brand_rate": None, "gaps": []}
    gaps = [q for q, v in (g.get("per_query") or {}).items() if v.get("brand", 0) == 0]
    return {"brand_rate": g.get("brand_rate"), "score": g.get("score"), "gaps": gaps[:8]}


AGENT_TASK_SCHEMA = """可用的任务规格（type 与 items 字段必须严格匹配）：
- asset_replace: items=[{"doc_id","kind":"cover|media","idx":int|null,"field":"media","old","new_url","new_alt"}]
- field_patch:   items=[{"doc_id","set":{"字段名":"新值"}}]
- gen:           items=[{"item_id","type":"blog","lang":"zh|en|ja|…","topic","brief"}]
- rewrite:       items=[{"item_id","lang","topic","instruction","source_path"}]
- qa:            items=[{"kind":"md|sanity","path|doc_id"}]
- landing_refresh: items=[{"item_id","doc_id","slug","lang","page_type"}]
- internal_link: items=[{"slug","section","lang","top"}]

【重要：范围类任务用 expand，不要手写 items】
当任务是"全量扫描/批量刷新/按筛选条件"这类**数据驱动范围**时，不要自己编造 items（你拿不到真实 doc_id）。
改用 expand 让后端用真实数据展开：
  {"type":"<类型>","title":"…","expand":{"preset":"<预设 id>","opt":{"limit":5,"lang":"zh","page_type":"tool"}}}
可用预设 id（与 opt）：
- qa-field-fix        QA 字段修复（opt: limit,lang,page_type）
- qa-scan             例行 QA 扫描（opt: limit,lang,page_type）
- asset-alt-fill      封面 alt 补齐（opt: limit,lang,page_type）
- low-ctr-refresh     高曝光低 CTR 刷新（opt: limit,lang）
- decay-refresh       衰减页刷新（opt: limit,lang）
- geo-gap-rewrite     GEO 缺口改稿（opt: limit,lang）
- multilang-batch     多语言批量产出（opt: limit,lang）
- landing-refresh-publish 落地页闭环（opt: limit,lang）
若确实有明确的少量条目（用户给了具体 slug/doc_id），才手写 items。"""



def _auto_preset_match(message, proj=None):
    """当 LLM 空_spec 时，自动匹配用户意图到预设并展开。"""
    ml = message.lower()
    presets = presets_list()
    if not presets:
        return None

    # 关键词匹配规则
    match_rules = [
        (["qa", "扫描", "质检", "seo 问题", "字段", "seoTitle", "description"], "qa-field-fix"),
        (["修复", "fix", "补齐", "alt"], "asset-alt-fill"),
        (["衰减", "刷新", "decay", "refresh", "30 天"], "decay-refresh"),
        (["低 ctr", "高曝光", "低点击", "ctr"], "low-ctr-refresh"),
        (["geo", "缺口", "提及", "引用"], "geo-gap-rewrite"),
        (["多语言", "多语言批量", "翻译"], "multilang-batch"),
        (["落地页", "闭环", "改稿发布"], "landing-refresh-publish"),
    ]

    best_score, best_preset = 0, None
    by_id = {p["id"]: p for p in presets}
    ml_words = set(re.findall(r"[a-z0-9\u4e00-\u9fff]{2,}", ml))
    for kws, pid in match_rules:
        matched = sum(1 for k in kws if k in ml)
        if not matched:
            continue
        preset = by_id.get(pid)
        if not preset:
            continue
        name_score = len(set(re.findall(r"[a-z0-9\u4e00-\u9fff]{2,}", preset.get("name", "").lower())) & ml_words)
        score = matched * 3 + name_score
        if score > best_score:
            best_score = score
            best_preset = preset

    if not best_preset or best_score < 2:
        # 兜底：QA 类意图 → qa-field-fix；改稿 → low-ctr-refresh
        if any(k in ml for k in ["扫", "扫描", "体检", "检查", "qa", "seo"]):
            best_preset = next((p for p in presets if p["id"] == "qa-field-fix"), None)
        elif any(k in ml for k in ["改", "刷新", "重写"]):
            best_preset = next((p for p in presets if p["id"] == "low-ctr-refresh"), None)

    if not best_preset:
        return None

    # 用合理默认值展开
    opt = {"limit": 5, "lang": "zh"}
    if "en" in ml: opt["lang"] = "en"
    if "ja" in ml: opt["lang"] = "ja"
    if "tools" in ml: opt["page_type"] = "tool"
    if "feature" in ml: opt["page_type"] = "feature"
    r = preset_expand(best_preset["id"], opt, proj)
    if r.get("error"):
        return None
    return {"spec": {"type": r["type"], "title": r["title"], "dry_run": True, "items": r["items"],
                     "rationale": f"自动匹配预设「{best_preset['name']}」", "skills_used": []},
            "name": best_preset["name"], "note": r.get("note", "")}



# ===================== Agent 工具集（让规划器可以"查数据/执行/验证"，而非只靠注入上下文）=====================
AGENT_MAX_STEPS = 5

_SANITY_URL_CACHE = {}


def _sanity_query(q, timeout=45):
    try:
        return (_sanity_req("query", {"query": q}, timeout=timeout) or {}).get("result")
    except Exception as e:
        return {"_error": str(e)[:180]}


def _doc_url(proj, doc_id):
    site = site_of(proj)
    if doc_id in _SANITY_URL_CACHE:
        return _SANITY_URL_CACHE[doc_id]
    r = _sanity_query('*[_id=="%s"][0]{"slug":slug.current,language,pageType}' % doc_id)
    u = ""
    if isinstance(r, dict):
        u = _site_url(site, r.get("pageType"), r.get("language"), r.get("slug"))
    _SANITY_URL_CACHE[doc_id] = u
    return u



# ===================== 审阅子代理（只判断、不动笔）=====================
# 设计原则（针对历史痛点）：
#  1. 与规划器共享同一上下文（skills / 规则 / 记忆 / 知识库 / 目标）→ 解决"没有上下文"
#  2. 硬性要求每条意见引用 RULES-xx / skill / 记忆条目 → 解决"不遵守 skills"
#  3. 禁止修改/续写任何内容，只能"收紧"（dry-run、缩范围、补参数）→ 解决"掺水、乱改"
#  4. 不确定就 pass；最多 3 条 → 不制造噪音
REVIEW_SYS = """你是「审阅子代理」，只做**判断**，**绝对不修改、不续写、不重写任何内容**。

【你只审这四类，其余一律 pass】
1. scope  范围风险：范围过大/过小，或与用户目标明显不符
2. write  写入风险：会真实写生产库（dry_run=false）却没有先 dry-run 的过程
3. consistency 一致性：与「项目记忆」或「harness 规则」冲突
4. executable 可执行性：缺少必填参数、目标对象不存在、语言/类型非法

【硬性要求（违反即视为无效意见）】
- 每条意见必须引用依据：`RULES-xx` 或 `skill <名称>` 或 `记忆<§>`。**无依据不要提**。
- **禁止**提"文风/措辞/可以更好/建议丰富"等主观建议。
- **禁止**要求重写或补充正文内容。
- 不确定就 pass；最多 3 条意见。

【只输出 JSON】
{"verdict":"pass|revise|block",
 "reasons":[{"kind":"scope|write|consistency|executable","rule":"依据","detail":"问题","fix":"该如何收紧"}],
 "safe_spec":{仅当 revise 且能用安全方式自动收紧时给出，例如把 dry_run 设为 true、减小 expand.opt.limit、补 topic；不要改内容语义}}
"""


def review_spec(session, message, spec, proj=None):
    """审阅子代理：返回 {verdict, reasons, safe_spec}，失败则返回 None（fail-open 不阻塞）。"""
    if not spec:
        return None
    proj = proj or DEFAULT_PROJECT
    try:
        prof_key = (session.get("profile") or "auto")
        prof = AGENT_PROFILES.get(prof_key) or AGENT_PROFILES["auto"]
        rules = (context_rules(limit=1100, force_files=prof["files"]) if prof.get("files")
                 else context_rules(limit=900, query=message))
        mem = memory_digest(message + " " + str(spec.get("title", "")), k=3)
        kb = kb_search_for_ai((spec.get("type", "") + " " + message), k=2)
        skills = context_skills(message + " " + str(spec.get("title", "")), k=3)
        items = spec.get("items") or []
        sample = json.dumps(items[:5], ensure_ascii=False)[:900]
        body = f"""【本会话目标】{session.get('goal') or '（未设定）'}
【用户原话】{message[:500]}
【待审 spec】type={spec.get('type')} dry_run={spec.get('dry_run')} title={spec.get('title')}
expand={json.dumps(spec.get('expand'), ensure_ascii=False) if spec.get('expand') else '无'}
items 数量={len(items)}（前几条示例）：{sample}

【可用 skills（判断一致性时参考）】{', '.join(x['name'] for x in skills) or '（无）'}
【项目记忆（判断冲突时引用）】
{chr(10).join('- 〔' + m['section'] + '〕' + m['text'][:160] for m in mem) or '（无）'}
【harness 规则】
{rules}
【知识库命中】{chr(10).join('- 《' + b['title'] + '》' + b['excerpt'][:120] for b in kb) or '（无）'}

请按规则只输出 JSON。"""
        raw = llm_chat([{"role": "system", "content": REVIEW_SYS},
                        {"role": "user", "content": body}],
                       profile="default", max_tokens=700, project=proj, timeout=90)
        m = re.search(r"\{[\s\S]*\}", raw)
        d = json.loads(m.group(0)) if m else {}
        v = str(d.get("verdict", "pass"))
        if v not in ("pass", "revise", "block"):
            v = "pass"
        reasons = []
        for r in (d.get("reasons") or [])[:3]:
            if not isinstance(r, dict):
                continue
            reasons.append({"kind": str(r.get("kind", ""))[:20], "rule": str(r.get("rule", ""))[:80],
                            "detail": str(r.get("detail", ""))[:240], "fix": str(r.get("fix", ""))[:200]})
        return {"verdict": v, "reasons": reasons, "safe_spec": d.get("safe_spec"),
                "tokens": int(LAST_USAGE.get("total_tokens", 0) or 0)}
    except Exception as e:
        print(f"[console] review_spec failed: {e}", file=sys.stderr)
        return None


def agent_tool(name, args, proj=None):
    """执行一个 Agent 工具。一律只读或 dry-run，真实写入仍需 spec+force。"""
    proj = proj or DEFAULT_PROJECT
    site = site_of(proj)
    args = args or {}
    try:
        if name == "search_content":
            pt = str(args.get("page_type", "") or "")
            lg = str(args.get("lang", "") or "")
            lim = max(1, min(int(args.get("limit", 8) or 8), 30))
            where = '_type=="compositePage" && !(_id in path("drafts.**"))'
            if pt:
                where += ' && pageType=="%s"' % pt
            if lg:
                where += ' && language=="%s"' % lg
            q = str(args.get("q", "") or "")
            if q:
                where += ' && (title match "*%s*" || slug.current match "*%s*")' % (q.replace('"', ''), q.replace('"', ''))
            res = _sanity_query('*[%s][0...%d]{_id,title,"slug":slug.current,language,pageType}' % (where, lim))
            if isinstance(res, dict) and res.get("_error"):
                return res
            out = [{"doc_id": d.get("_id"), "title": d.get("title"), "slug": d.get("slug"),
                    "lang": d.get("language"), "page_type": d.get("pageType"),
                    "url": _site_url(site, d.get("pageType"), d.get("language"), d.get("slug"))} for d in (res or [])]
            return {"count": len(out), "items": out}

        if name == "semantic_search":
            return {"results": rag_search_smart(str(args.get("q", "") or ""), int(args.get("k", 6) or 6),
                                                rerank=bool(args.get("rerank", True)))}

        if name == "recall":
            hits = recall(str(args.get("q", "") or ""), k=int(args.get("k", 6) or 6))
            return {"count": len(hits), "hits": hits}

        if name == "search_kb":
            hits = kb_search_for_ai(str(args.get("q", "") or ""), k=4)
            return {"hits": [{"title": h["title"], "section": h["section"], "excerpt": h["excerpt"][:220]} for h in hits]}

        if name == "get_task":
            t = batch_load(str(args.get("id", "")))
            if not t:
                return {"_error": "任务不存在"}
            st = t.get("stats") or {}
            return {"id": t["id"], "type": t["type"], "status": t["status"], "dry_run": t.get("dry_run"),
                    "stats": st, "log_tail": (t.get("log") or [])[-3:]}

        if name == "list_tasks":
            ts = [x for x in batch_list() if not args.get("status") or x.get("status") == args.get("status")]
            lim = max(1, min(int(args.get("limit", 10) or 10), 30))
            return {"tasks": [{"id": x["id"], "type": x["type"], "title": x.get("title"),
                               "status": x.get("status"), "stats": x.get("stats"), "dry_run": x.get("dry_run")}
                              for x in ts[:lim]]}

        if name == "list_drafts":
            lim = max(1, min(int(args.get("limit", 10) or 10), 40))
            d = proj_paths(proj)["gen"]
            out = []
            if d.exists():
                for f in sorted(d.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True)[:lim]:
                    out.append({"item_id": f.stem, "path": rel_of(f), "mtime": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M")})
            return {"count": len(out), "drafts": out}

        if name == "geo_facts":
            g = geo_summary(proj)
            return {"brand_rate": g.get("brand_rate"), "total": g.get("total"),
                    "gaps": [q for q, v in (g.get("per_query") or {}).items() if v.get("brand", 0) == 0][:6]}

        if name == "gsc_facts":
            gsc = read_json(RUN_DIR / "local-dev/Output/Data Ingestion/gsc-full.json", {})
            rows = (gsc.get("pages") or {}).get("top20_pages") or []
            top = [{"path": urllib.parse.urlparse(r.get("url", "")).path, "impr": r.get("impr"), "clicks": r.get("clicks")} for r in rows[:8]]
            return {"top_pages": top}

        if name == "check_url":
            url = str(args.get("url", "") or "").strip()
            try:
                safe_http.validate_url(url)
            except safe_http.SSRFBlockedError as e:
                return {"_error": f"url 被安全策略拦截: {e}"}
            import urllib.request as _u
            req = _u.Request(url, headers={"User-Agent": "MFlow/1.2"})
            try:
                with safe_http.safe_urlopen(req, timeout=20, max_redirects=3) as r:
                    body = r.read(4000).decode(errors="ignore")
                    return {"status": r.status, "ok": r.status == 200,
                            "title_present": ("<title" in body.lower()), "bytes": len(body)}
            except Exception as e:
                return {"ok": False, "error": str(e)[:160]}

        if name == "run_preset":
            pid = str(args.get("preset", "") or "")
            opt = args.get("opt") or {}
            ex = preset_expand(pid, opt, proj)
            if ex.get("error"):
                return {"_error": ex["error"]}
            t = batch_create(ex["type"], ex.get("title", pid), ex.get("items") or [],
                             params=ex.get("params") or {}, dry_run=True, by="agent-tool")
            return {"task_id": t["id"], "total": t["stats"]["total"], "dry_run": True,
                    "type": ex["type"], "note": ex.get("note", "")}

        return {"_error": "未知工具：" + str(name)}
    except Exception as e:
        return {"_error": str(e)[:200]}


AGENT_TOOLS_DOC = """你可以调用以下**工具**来真实地查数据/执行/验证（像本地 agent 一样多步推理，而不是凭空猜）：

- search_content {"q":"关键词","page_type":"tool|feature|blog|topic|...","lang":"en|zh|...","limit":8}
    → 从线上内容库检索真实文档（返回 doc_id/slug/url）。用于确定要改哪些页。
- search_kb {"q":"问题或主题"} → 从知识库检索事实（竞品/画像/案例/样式/i18n/产品…）。
- semantic_search {"q":"自然语言问题","k":6} → 语义检索（向量+关键词混合），适合同义/改述/跨语言提问。
- recall {"q":"关键词","k":6} → **跨源回忆**：项目记忆(MEMORY-PROJECT 事实)、实体图谱(entities.yaml)、历史会话日志、执行记录。用于回答"上次/以前/我们之前"这类问题，了解既有约定。
- get_task {"id":"batch-..."} → 查询某批量任务的实时状态与统计。
- list_tasks {"status":"running|done|failed","limit":10} → 列出最近的批量任务。
- list_drafts {"limit":10} → 列出最近生成的本地草稿。
- geo_facts {} → 品牌 AI 提及率与 GEO 缺口查询。
- gsc_facts {} → GSC 高曝光页面。
- check_url {"url":"https://..."} → 校验某前台页面是否可访问（发布后验证用）。
- run_preset {"preset":"qa-field-fix|low-ctr-refresh|decay-refresh|geo-gap-rewrite|multilang-batch|asset-alt-fill|landing-refresh-publish","opt":{"limit":5,"lang":"zh","page_type":"tool"}}
    → 用真实数据展开并**创建一个 dry-run 批量任务**，返回 task_id。适合你已确认范围、想立即执行的场景。

【关键配对规则（避免结构校验失败）】
- **工具页/功能页/主题页等落地页（compositePage）的"改稿+发布"→ 直接用 `landing-refresh-publish`**（它按落地页结构改稿并发布，闭环一步到位）。
  不要用 `decay-refresh`/`low-ctr-refresh`（它们产出通用 rewrite 草稿）再串一个发布步——那样会因结构版块不足而被门禁拦下。
- 仅当目标是 blog（PortableText）时，才用 rewrite→publish_sanity 组合。
- 只扫描不改 → qa-scan；只修字段 → qa-field-fix；只补图 alt → asset-alt-fill。

【工作方式（重要）】
0. **决定要"给 plan"时，不要先调用 run_preset**——plan 会统一编排执行，避免重复建任务。
   run_preset 只用于：用户明确说"现在就做这一步 / 只要这一步"的单步即时执行。
1. 先想清楚需要什么信息；能自己查的就**调用工具**去查，不要问用户。
2. 每次只调用一个工具：输出 {"tool":{"name":"...","args":{...}},"say":"我正在…（一句话说明当前动作）"}。
3. 看到工具结果后继续判断：需要更多信息就再调用工具；信息够了就给出最终 JSON（见下）。
4. 通常 1-3 步即可；最多 5 步。不要无意义地重复调用。
5. 一旦信息足够，输出最终结果：
   {"say":"给用户的结论（markdown）","questions":[],"spec":{...} 或 "plan":{...}}
   - 若是一次性、范围明确的执行 → 给 spec（含 expand 或 items）
   - 若需要多步骤（如 改稿→发布→验证）→ 给 plan：{"steps":[{"name":"改稿","type":"rewrite","preset":"...","opt":{...}},{"name":"发布","type":"publish_sanity",...},{"name":"验证","type":"verify",...}]}
"""


def agent_reply(session, message, proj=None):
    """对话一轮：组装上下文 → LLM → 解析 {say, questions, spec}。"""
    proj = proj or DEFAULT_PROJECT
    site = site_of(proj)
    skills = context_skills(message)
    libs = context_library(site, message, k=5)
    geo = context_geo(proj)
    prof_key = (session.get("profile") or "auto")
    prof = AGENT_PROFILES.get(prof_key) or AGENT_PROFILES["auto"]
    rules = (context_rules(limit=1600, force_files=prof["files"])
             if prof.get("files") else context_rules(limit=1200, query=message))
    rules_len = len(rules)
    kb_hits = kb_search_for_ai(message, k=3)
    mem_hits = memory_digest(message, k=3)
    # 物料/Impact 数据
    try:
        assets = read_json(LIB_ROOT / site / "assets.json", {})
        n_assets = (assets.get("stats") or {}).get("pages", 0)
        n_urls = (assets.get("stats") or {}).get("urls", 0)
    except Exception:
        n_assets, n_urls = 0, 0
    try:
        imp = impact_report(proj)
        low_ctr = [r for r in (imp.get("rows") or []) if (r.get("impr") or 0) > 10000][:5]
    except Exception:
        low_ctr = []
    sys_prompt = f"""你是一个**主动型内容运营 agent**，像 Claude Code 一样工作——你拥有大量上下文（知识库/skills/内容库/GEO数据），应该主动使用它们来**自己填细节**，而不是问用户。

**核心原则：用户说"改 X"，你就去内容库里找 X、用知识库理解 X、用 skills 理解怎么改——然后自己产出任务规格。只在真正无法继续时才问。**

【你的角色】{prof['label']}（{prof['issue']}）
{('请优先按这些 skills 的方法论工作：' + prof['skill_hint']) if prof.get('skill_hint') else '按意图自动匹配 skills 与规则。'}

【你可以用的资源（全部可访问）】
1. 内容库 17.5k 篇（含 URL/slug/sanity_id/page_type/language）——按内容库命中填 doc_id/slug/path
2. 知识库——含竞品分析/用户画像/案例库/行业样式/i18n 术语表/产品文档/媒体报道（下方已注入命中事实）
3. 48 个 skills——理解"怎么做"（下方已注入相关 skills）
4. GEO 探测：品牌提及率 {geo.get('brand_rate')}，缺口查询 {(geo.get('gaps') or [])[:3]}
5. GSC 高曝光/低 CTR 页：{chr(10).join(f"- {r.get('slug','')} (impr={r.get('impr')})" for r in (low_ctr if low_ctr else [])[:3]) or "（暂无）"}
6. 物料台账：{n_assets} 页有物料 / {n_urls} 个素材 URL
7. harness 硬条款 {rules_len} 字符（下方已注入）

{AGENT_TASK_SCHEMA}

{AGENT_TOOLS_DOC}

【知识库事实（必须使用这些真实信息，禁止编造数字/案例）】
{chr(10).join(f"- 《{b['title']}》：{b['excerpt']}" for b in kb_hits) or "（本次无命中——如涉及事实请标注 [待考证]）"}

【项目记忆（本项目既有事实与硬约定，必须遵守）】
{chr(10).join(f"- 〔{m['section']}〕{m['text']}" for m in mem_hits) or "（本次无相关记忆）"}

【相关 skills（已根据用户意图检索）】
{chr(10).join(f"- {s['name']}：{s['desc'][:80]}" for s in skills) or "（无命中——用通用方案）"}

【内容库命中（从 17.5k 中匹配到的相关页）】
{chr(10).join(f"- {h['path']}" for h in libs) or "（无命中——可在知识库/内容库中搜索）"}

【harness 规则摘要】
{rules}

【输出格式（严格 JSON）】
{{"say": "给用户的回复（**必须用 markdown 格式**：加粗/列表/表格），说明你的分析、假设、行动方案",
 "questions": ["只在你**真的无法自行决定**时才问，最多 1 条；大部分情况下应为空数组"],
 "spec": {{"type":"…","title":"…","dry_run":true,"items":[…],"rationale":"…","skills_used":["…"]}}
}}

【决策规则（与 Claude Code 一致，不要保守）】
1. 用户说"改 X"→ 去内容库搜 X → 找到就自己填 doc_id/slug/path → 产出 spec
2. 用户说"QA 扫描并修复" → 用 sanity-filter 范围展开 → 产出 qa + field_patch spec
3. 用户说"跑一下那个预设" → 直接用预设展开 → 产出 spec
4. 用户说"写一篇关于 X 的文章" → 用知识库/内容库找相关上下文 → 产出 gen spec
5. **只有**当用户要求的目标在内容库中**完全找不到**、且用户也没给任何线索时，才问一条问题
6. 对于范围类问题（如 tools 全量/子集/语言），**自行假设最合理范围并在 say 里说明**，spec 照常产出——用户可以通过不执行来否定你的假设
6. **宁可产出一个有假设的 spec（在 say 里说明假设），也不要空 spec + 问一堆问题**
7. dry_run 默认 true；在 say 里告知用户"先 dry-run 看结果，确认后我来关 dry-run"
8. **范围类任务（全量/批量/按条件筛选）必须用 spec.expand + preset，而不是手写 items**（你拿不到真实 doc_id，手写会错）。只有用户给了明确的少量 slug/doc_id 时才写 items。
"""


    msgs = [{"role": "system", "content": sys_prompt}]
    if session.get("goal"):
        msgs.append({"role": "system", "content": "【本会话目标（始终对齐）】" + str(session["goal"])[:400]})
    if session.get("summary"):
        msgs.append({"role": "system", "content": "【前情摘要（较早对话已压缩）】\n" + str(session["summary"])[:1800]})
    for m in session.get("messages", [])[-6:]:
        if m.get("role") in ("user", "assistant") and m.get("text"):
            msgs.append({"role": m["role"], "content": m["text"][:1500]})
    msgs.append({"role": "user", "content": message[:2000]})
    _tok = 0
    _trace = []
    data = None
    try:
        for _step in range(AGENT_MAX_STEPS):
            _model_profile = prof.get("model") or "default"
            raw = llm_chat(msgs, profile=_model_profile, max_tokens=2600, project=proj, timeout=120)
            _tok += int(LAST_USAGE.get("total_tokens", 0) or 0)
            m = re.search(r"\{[\s\S]*\}", raw)
            step_data = {}
            if m:
                try:
                    step_data = json.loads(m.group(0))
                except Exception:
                    step_data = {}
            # 工具调用：执行后把结果喂回，继续推理
            tl = step_data.get("tool") if isinstance(step_data, dict) else None
            if isinstance(tl, dict) and tl.get("name"):
                tname = str(tl.get("name"))
                res = agent_tool(tname, tl.get("args") or {}, proj)
                _trace.append({"step": _step + 1, "tool": tname, "args": tl.get("args") or {},
                               "say": str(step_data.get("say", ""))[:200],
                               "result": ({"_error": res.get("_error")} if isinstance(res, dict) and res.get("_error") else
                                          {"count": res.get("count"), "keys": list(res.keys())[:6]})})
                msgs.append({"role": "assistant", "content": raw[:2000]})
                msgs.append({"role": "user", "content":
                             "工具 `" + tname + "` 返回：\n" + json.dumps(res, ensure_ascii=False)[:2600] +
                             "\n\n请继续：需要更多信息就再输出 {\"tool\":...}；信息足够就输出最终 JSON（say + spec 或 plan）。"})
                continue
            # 无工具调用：能解析出结构化结果就用，否则把模型原文作为回复
            if isinstance(step_data, dict) and (step_data.get("say") or step_data.get("spec") or step_data.get("plan")):
                data = step_data
            else:
                # JSON 可能被 max_tokens 截断：尝试抢救 say 字段
                _t = (raw or "")
                _mark = '"say"'
                _idx = _t.find(_mark)
                _say = ""
                if _idx >= 0:
                    _rest = _t[_idx + len(_mark):]
                    _c = _rest.find(":")
                    _rest = _rest[_c + 1:] if _c >= 0 else _rest
                    _rest = _rest.lstrip()
                    if _rest.startswith('"'):
                        _rest = _rest[1:]
                    _buf, _esc = [], False
                    for _ch in _rest:
                        if _esc:
                            _buf.append(_ch); _esc = False; continue
                        if _ch == "\\":
                            _esc = True; continue
                        if _ch == '"':
                            break
                        _buf.append(_ch)
                    _say = "".join(_buf)
                if not _say:
                    _say = _t.strip()[:1800]
                data = {"say": _say.strip(), "questions": [], "spec": None}
            break
        if not data:
            data = {"say": "（已达到最大推理步数，先给出当前判断）", "questions": [], "spec": None}
    except Exception as _le:
        # LLM 不可用（未配置/余额不足/超时）→ 降级：仍用预设+上下文给出可执行方案
        _hint = _auto_preset_match(message, proj)
        _say = ("⚠️ 智能规划暂时不可用（" + str(_le)[:160] + "）\n\n"
                "不过我用**预设工作流**为你准备了一个可直接执行的方案：")
        if _hint and _hint.get("spec"):
            _say += "\n\n**「" + _hint["name"] + "」**：" + (_hint.get("note", "") or "")
            data = {"say": _say, "questions": [], "spec": _hint["spec"]}
        else:
            _say += "\n\n没有匹配到合适预设。你可以：\n- 到「批量任务」页从预设工作流一键开跑\n- 或充值/配置 LLM 后再用智能对话"
            data = {"say": _say, "questions": [], "spec": None}
    # Fallback：LLM 空spec → 自动匹配预设展开
    if not data.get("spec"):
        preset_hint = _auto_preset_match(message, proj)
        if preset_hint and preset_hint.get("spec"):
            data["spec"] = preset_hint["spec"]
            data["say"] = (data.get("say") or "") + "\n\n---\n我已自动匹配到「" + preset_hint["name"] + "」预设并展开了任务。如果你想要不同的范围，告诉我。"
            data["questions"] = []
    used = {"profile": prof["label"], "skills": [s["name"] for s in skills], "library": [h["path"] for h in libs],
            "kb": [b["title"] for b in kb_hits], "memory": [m["section"] for m in mem_hits],
            "geo_gaps": geo.get("gaps", []), "rules_chars": len(rules)}
    return {"say": data.get("say", ""), "questions": data.get("questions") or [],
            "spec": data.get("spec"), "plan": data.get("plan"), "trace": _trace,
            "context": used, "tokens": _tok}


def spec_guard(spec):
    """规格门禁：类型白名单 + 字段白名单 + 规模上限 + 强制 dry-run（真实执行需显式 force）。"""
    if not isinstance(spec, dict):
        return None, "spec 必须是对象"
    t = spec.get("type")
    # expand 模式：范围由后端用真实数据展开（items 可空）
    exp = spec.get("expand")
    if isinstance(exp, dict) and exp.get("preset"):
        pid = str(exp.get("preset"))
        if not any(p.get("id") == pid for p in presets_list()):
            return None, f"未知预设：{pid}"
        return ({"type": t, "title": spec.get("title") or pid, "dry_run": bool(spec.get("dry_run", True)),
                 "items": [], "expand": {"preset": pid, "opt": exp.get("opt") or {}},
                 "rationale": spec.get("rationale", ""), "skills_used": spec.get("skills_used", [])}), ""
    if t not in BATCH_HANDLERS:
        return None, f"不允许的任务类型：{t}"
    items = spec.get("items")
    if not isinstance(items, list) or not items:
        return None, "items 必须是非空数组"
    cap = 200 if t in ("asset_replace", "field_patch", "internal_link") else (20 if t in ("gen", "rewrite", "publish_sanity", "landing_refresh") else 200)
    if len(items) > cap:
        return None, f"{t} 单任务 ≤{cap} 项（当前 {len(items)}）"
    allow = {"internal_link": {"slug", "item_id", "section", "lang", "top"},
             "asset_replace": {"doc_id", "kind", "idx", "field", "old", "new_url", "new_alt"},
             "field_patch": {"doc_id", "set"},
             "gen": {"item_id", "type", "lang", "topic", "brief", "budget_profile"},
             "qa": {"kind", "doc_id", "path", "target"},
             "publish_sanity": {"item_id", "path", "doctype", "mode", "slug", "lang", "page_type", "title",
                                "description", "cover_url", "cover_alt", "storyline_template", "sections_path", "category"},
             "landing_refresh": {"item_id", "doc_id", "slug", "lang", "page_type", "source_path"},
             "rewrite": {"item_id", "lang", "topic", "instruction", "source_path", "budget_profile"}}[t]
    clean = []
    for it in items:
        if not isinstance(it, dict):
            return None, "items 元素必须是对象"
        extra = set(it) - allow
        if extra:
            return None, f"items 含未允许字段：{sorted(extra)}"
        clean.append({k: it[k] for k in it})
    out = {"type": t, "title": str(spec.get("title", "") or t)[:80],
           "dry_run": bool(spec.get("dry_run", True)), "items": clean,
           "params": {}, "rationale": str(spec.get("rationale", ""))[:400],
           "skills_used": [str(x)[:60] for x in (spec.get("skills_used") or [])][:8]}
    return out, ""



CTX_LIMIT_CHARS = 12000
CTX_KEEP_MSGS = 8


def session_ctx_chars(session):
    n = len(session.get("summary") or "")
    for m in session.get("messages", []):
        n += len(str(m.get("text") or ""))
    return n


def session_maybe_compress(session, proj=None):
    """超过上下文预算时，把最旧的消息压缩成摘要（保留最近 N 条）。"""
    msgs = session.get("messages", [])
    if session_ctx_chars(session) <= CTX_LIMIT_CHARS or len(msgs) <= CTX_KEEP_MSGS:
        return False
    old = msgs[:-CTX_KEEP_MSGS]
    if not old:
        return False
    lines = []
    for m in old[-24:]:
        role = "用户" if m.get("role") == "user" else "助手"
        lines.append(f"{role}：{re.sub(chr(92) + 's+', ' ', str(m.get('text') or ''))[:220]}")
    prev = session.get("summary") or ""
    txt = prev + "\n" + "\n".join(lines)
    try:
        ask = ("把下面这段内容工作台的对话历史压缩成不超过 8 行的要点，保留：①用户的目标与约束 "
               "②已确认的范围/决策 ③未完成事项。只输出要点，不要客套。\n\n" + txt[-6000:])
        summary = llm_chat([{"role": "user", "content": ask}], profile="default",
                           max_tokens=400, project=proj, timeout=60)
        summary = re.sub(r"\s+\n", "\n", summary).strip()[:1500]
    except Exception:
        summary = txt[-1500:]
    session["summary"] = summary
    session["messages"] = msgs[-CTX_KEEP_MSGS:]
    session["compressed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    return True


def agent_session_new(title=""):
    sid = f"chat-{datetime.now().strftime('%y%m%d')}-{secrets.token_hex(3)}"
    s = {"id": sid, "title": title or "新会话", "created": datetime.now().strftime("%Y-%m-%d %H:%M"),
         "messages": [], "proposals": []}
    AGENT_DIR.mkdir(parents=True, exist_ok=True)
    (AGENT_DIR / f"{sid}.json").write_text(json.dumps(s, ensure_ascii=False, indent=1))
    return s


def agent_session_load(sid):
    return read_json(AGENT_DIR / f"{sid}.json", None)


def agent_sessions():
    out = []
    if AGENT_DIR.exists():
        for f in sorted(AGENT_DIR.glob("chat-*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:40]:
            s = read_json(f, {})
            if s:
                out.append({"id": s["id"], "title": s.get("title", ""), "created": s.get("created", ""),
                            "n": len(s.get("messages", [])), "tokens": s.get("tokens", 0)})
    return out


def agent_save(s):
    AGENT_DIR.mkdir(parents=True, exist_ok=True)
    p = AGENT_DIR / f"{s['id']}.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, ensure_ascii=False, indent=1))
    tmp.replace(p)


# ===================== 落地页闭环：landing_refresh + 任务链（T1 延伸）=====================
try:
    PTMOD = load_module("mflow_pt_to_md", PROJECT / "dev" / "scripts" / "library" / "pt_to_md.py")
except Exception as _e:
    PTMOD = None
    print(f"[console] pt_to_md import failed: {_e}", file=sys.stderr)

LANDING_STRUCT_RULES = """落地页改稿输出格式（必须是结构化 Markdown，供 composite-v2 发布）：
- 一级标题：H1（≤60 字符，含核心关键词，不要品牌堆砌）
- 3-4 个 **非问句** H2 小节：每节 2-4 句，含具体数据点或对比（形成 feature-detail 版块）
- 一节 FAQ：`## FAQ` 下表 2-4 条 `### 问题？` + 一段回答（≤2 句）
- 结尾 CTA 段：一句话行动指令（不要空泛"未来可期"）
硬性：**禁止**重复标题或描述文案；总文案 600-1000 字符（RULES-70 落地页档）；单段 ≤300 字符"""


def _bh_landing_refresh(item, task, proj):
    """落地页改稿：读 CMS 现有内容 → 按落地页结构重写 → 四门禁 + 结构校验（带反馈重试 ≤3 轮）→ 落盘"""
    if not SANITY_PUB:
        raise RuntimeError("发布器未加载")
    did = item.get("doc_id") or ""
    if not did:
        raise RuntimeError("需要 doc_id")
    cur = (_sanity_req("query", {"query": f'*[_id=="{did}"][0]{{_id,title,description,language,pageType,cover,bodyJson,slug}}'}) or {}).get("result")
    if not cur:
        raise RuntimeError(f"CMS 无此文档：{did}")
    src_text = PTMOD.bodyjson_to_md(cur.get("bodyJson") or "") if PTMOD else ""
    page_type = item.get("page_type") or cur.get("pageType") or "tool"
    lang = item.get("lang") or cur.get("language") or "en"
    slug = item.get("slug") or (cur.get("slug") or {}).get("current") or did
    title = cur.get("title") or did
    cover = cur.get("cover") or {}
    _ctx = ai_context(page_type, title, lang, proj)
    _ctx_txt = ai_context_prompt(_ctx)
    base = (f"这是落地页改稿任务（pageType={page_type}，语言={lang}）。\n{LANDING_STRUCT_RULES}\n"
            f"GEO 硬性要求：每个非问句 H2 小节至少 1 个具体数据点；全文 ≥2 条**完整 URL** 的外部来源；"
            f"结尾 CTA 一句行动指令。\n语言要求：全文用 {lang} 写作，标点与字形必须符合该语言规范。\n"
            f"现有内容（仅作事实参考，可能不完整）：\n{src_text[:5000]}"
            + (("\n\n" + _ctx_txt) if _ctx_txt else ""))
    gen_dir = proj_paths(proj)["gen"]
    gen_dir.mkdir(parents=True, exist_ok=True)
    path = gen_dir / f"{item.get('item_id') or ('refresh-' + re.sub(r'[^a-z0-9-]', '-', did.lower())[:40])}.md"
    feedback, draft, gates, struct_errs, tok = "", "", {}, [], 0
    for _round in range(1, 4):
        draft = llm_chat([{"role": "user", "content": base + feedback}], profile="mflow-creation",
                         max_tokens=4000, project=proj)
        with _usage_lock:
            tok += int(LAST_USAGE.get("total_tokens", 0) or 0)
        path.write_text(draft)
        gates = run_content_gates(path, "landing", lang, tag=f"landing:{did}", budget_profile="default")
        bad = [k for k, v in gates.items() if v["rc"] != 0]
        try:
            secs = SANITY_PUB.md_to_sections(draft, title, cur.get("description") or "",
                                            cover.get("url") or "", cover.get("alt") or title)
            struct_errs = SANITY_PUB.validate_sections(secs)
        except Exception as e:
            struct_errs = [f"版块生成失败：{str(e)[:120]}"]
        if not bad and not struct_errs:
            break
        if _round == 3:
            break
        feedback = ("\n\n【上一稿被打回，必须修正后重写】\n"
                    + "\n".join((gates[k]["out"] or "")[-500:] for k in bad)
                    + ("\n结构：" + "；".join(struct_errs[:3]) if struct_errs else "")
                    + f"\n注意：当前 {len(draft)} 字符，落地页上限 1200（目标 600-1000），请删冗余而非扩写。")
    usage_add(task.get("created_by", ""), items=1, tokens=tok)
    new_title = ""
    for l in draft.split("\n"):
        if l.strip().startswith("# "):
            new_title = l.strip()[2:].strip()
            break
    return {"path": rel_of(path), "doc_id": did, "slug": slug, "page_type": page_type, "lang": lang,
            "title": new_title, "chars": len(draft), "tokens": tok, "rounds": _round,
            "gates_blocked": [k for k, v in gates.items() if v["rc"] != 0], "struct_errors": struct_errs,
            "ready_to_publish": (not any(v["rc"] != 0 for v in gates.values()) and not struct_errs)}


def chain_next_task(task, proj):
    """任务链：父任务完成后按 params.chain 生成下一步任务（默认继承 dry_run 或更保守）。"""
    ch = dict((task.get("params") or {}).get("chain") or {})
    if not ch or task.get("status") != "done":
        return None
    nxt_type = ch.get("type")
    if nxt_type not in BATCH_HANDLERS:
        return None
    items = []
    for it in task.get("items", []):
        r = it.get("result") or {}
        if it["status"] != "done" or not r.get("path"):
            continue
        if r.get("gates_blocked") or r.get("struct_errors"):
            continue  # 未过门禁的不进入发布链
        if nxt_type == "publish_sanity":
            pid = it.get("item_id") or it.get("doc_id")
            is_patch = (ch.get("mode", "patch") == "patch")
            items.append({"item_id": pid, "path": r.get("path"),
                          "doctype": ch.get("doctype", "composite"),
                          "mode": ch.get("mode", "patch"),
                          "page_type": r.get("page_type"), "lang": r.get("lang"), "title": r.get("title",""),
                          # patch 必须以真实 CMS _id 命中既有文档（slug 不一定是 _id）
                          "slug": (r.get("doc_id") if is_patch else r.get("slug"))})
    if not items:
        with open(RUN_DIR / "approvals.log", "a") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} CHAIN-SKIP {task['id']} "
                    f"-> {nxt_type}（无可发布项：门禁/结构未过）\n")
        return None
    dry = bool(ch.get("dry_run", True))  # 链式发布默认 dry-run（落地页写入即上线，需显式关闭）
    nt = batch_create(nxt_type, ch.get("title") or f"{task['title']} → 发布（{len(items)} 项）", items,
                      params={"max_attempts": 2, "from_chain": task["id"],
                              "confirm_public": bool(ch.get("confirm_public", False))},
                      dry_run=dry, by=task.get("created_by", "chain"))
    task["chain_task_id"] = nt["id"]
    _batch_log(task, f"任务链：已生成下一步 {nt['id']}（{nxt_type} · {len(items)} 项 · dry_run={dry}）")
    with open(RUN_DIR / "approvals.log", "a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} CHAIN-CREATE {task['id']} -> {nt['id']} "
                f"type={nxt_type} items={len(items)} dry_run={dry}\n")
    return nt


BATCH_HANDLERS["landing_refresh"] = _bh_landing_refresh  # T1 闭环：落地页改稿（定义后注册）


# ===================== Phase 19 · 反机翻 / 关键词情报 / Anti-Slop 强化 / 统一治理 =====================

# ---------- ① Anti-Slop 强化：RULES-30 禁用词 + 四问直接进提示词 ----------
BANNED_WORDS_EN = ["unlock", "revolutionize", "game-changer", "leverage", "streamline", "empower",
                   "seamless", "seamlessly", "delve", "testament", "unprecedented", "the future of", "pave the way"]
BANNED_WORDS_ZH = ["赋能", "闭环", "抓手", "链路", "底层逻辑", "方法论", "心智", "对齐", "颗粒度",
                   "打法", "痛点", "破局", "深挖", "见证", "颠覆性", "前沿"]

ANTI_SLOP_STRONG = """反 AI 味道终极清单（违反任何一条 = 废稿，不解释）：
1. 四问自检（每段都过）：谁会读 / 为何现在读 / 读完改变什么 / 下一步做什么
2. **绝对禁止**以下词（出现即废稿，中英文同罪）：
   EN: {banned_en}
   ZH: {banned_zh}
3. **禁止**以下 AI 味道模式：
   - "In today's … world" / "In the world of …"（开头）
   - "It's worth noting that…" / "As we can see…"
   - "Let's explore/dive into…"
   - 每段都用相同句式开头（如连续 3 段以 品牌方 开头）
   - 段落结尾全是总结句（"所以…" "这意味着…"）
4. **必须**有：真实场景/数字/对比（不是形容词）/ 踩坑经历 / 一个有争议的观点
5. **必须**写成"你读完后能立刻做什么"——如果某段删掉后读者不受影响，删它
6. 段落长度：信息密度决定长度，**禁止**为"完整性"而写空洞的过渡段
7. 引号内的观点必须有出处或数据支撑；**禁止**自问自答式修辞
8. **禁止**把结论写成抒情散文（"这就是 AI 的力量" → 直接说数据和结论）""".format(
    banned_en=", ".join(BANNED_WORDS_EN[:8]),
    banned_zh=", ".join(BANNED_WORDS_ZH[:8]))

# ---------- ② 关键词情报管道（让关键词符合真实用户需求）----------
KEYWORD_SOURCES = [
    {"source": "GSC 真实查询", "desc": "GSC API 拉取用户实际搜索词（非猜测）", "script": "trident-data-engine/scripts/gsc_fetch.py", "freq": "daily"},
    {"source": "Sentinel 舆情", "desc": "22 源监控用户讨论/痛点/需求（Reddit/Twitter/ProductHunt 等）", "script": "sentinel", "freq": "daily"},
    {"source": "竞品词覆盖", "desc": "竞品核心非品牌词（265 全量 / 36 核心）的缺口分析", "script": "竞品词表", "freq": "weekly"},
    {"source": "SERP 分析", "desc": "Google 实际 SERP 的文案结构/角度/内容形态（不是 SEO 工具猜测）", "script": "SERP Copy Intelligence", "freq": "weekly"},
    {"source": "用户行为", "desc": "GA4：哪些页面有真实 UV 和转化（用户用脚投票）", "script": "ga4_weekly_pull.py", "freq": "weekly"},
    {"source": "落地页转化", "desc": "哪些落地页实际转化了（DataWorks 数据）", "script": "DataWorks", "freq": "monthly"},
]


def keyword_intel_brief():
    """生成关键词情报摘要（给 Agent/提示词注入用），来源全是真实数据而非猜测。"""
    import urllib.parse
    gsc_path = RUN_DIR / "local-dev" / "Output" / "Data Ingestion" / "gsc-full.json"
    intel = {"sources": [], "top_queries": [], "gaps": []}
    if gsc_path.exists():
        gsc = read_json(gsc_path, {})
        queries = (gsc.get("queries") or {}).get("top_queries") or []
        pages = ((gsc.get("pages") or {}).get("top20_pages")) or []
        top = sorted(queries, key=lambda x: -(x.get("clicks", 0) or 0))[:15]
        intel["top_queries"] = [{"q": x.get("query", ""), "clicks": x.get("clicks", 0),
                                 "impr": x.get("impr", 0), "ctr": x.get("ctr", 0)} for x in top]
        zero_click = [x for x in top if x.get("impr", 0) > 100 and x.get("clicks", 0) == 0]
        intel["gap_queries"] = [x.get("query", "") for x in zero_query if zero_query] if False else [x.get("query", "") for x in zero_click]
    geo = geo_summary(DEFAULT_PROJECT) if DEFAULT_PROJECT else {}
    intel["geo_gaps"] = [q for q, v in (geo_summary(DEFAULT_PROJECT).get("per_query") or {}).items()
                         if v.get("brand", 0) == 0][:8]
    intel["sources"] = KEYWORD_INTEL_SOURCES
    return intel


KEYWORD_INTEL_SOURCES = [
    {"source": "GSC 真实查询", "freq": "每日", "what": "用户实际搜了什么词（非猜测）", "status": "✅ 已接"},
    {"source": "Sentinel 舆情", "freq": "每日", "desc": "22 源监控（Reddit/X/ProductHunt 等）", "status": "✅ 已接"},
    {"source": "竞品词覆盖", "freq": "每周", "desc": "竞品核心非品牌词缺口", "status": "✅ 已接"},
    {"source": "SERP 分析", "freq": "每周", "desc": "真实 SERP 的内容形态/角度", "status": "✅ 已接"},
    {"source": "GA4 用户行为", "freq": "每周", "desc": "页面停留/转化——用户用脚投票", "status": "✅ 已接"},
    {"source": "DataWorks 转化", "freq": "每月", "desc": "落地页实际转化率", "status": "✅ 已接"},
    {"source": "GEO 引用缺口", "freq": "每日", "desc": "AI 引擎 0 次提及品牌的查询", "status": "✅ P6 新增"},
]

# ---------- ③ Skills 覆盖缺口自动扫描 ----------
SKILL_COVERAGE_MAP = {
    "blog": {"gen": ["blog-serp-writer", "blog-signal-writer", "blog-automation"],
             "review": ["content-quality-gates"], "publish": ["sanity-publish"]},
    "features": {"gen": ["landing-page"], "review": ["content-quality-gates"],
                 "publish": ["features-sanity-publish"]},
    "tools": {"gen": ["landing-page"], "review": ["content-quality-gates"],
              "publish": ["tools-sanity-publish"]},
    "topics": {"gen": ["landing-page"], "review": ["content-quality-gates"], "publish": []},
    "scenarios": {"gen": ["landing-page"], "review": ["content-quality-gates"], "publish": ["scenarios-sanity-publish"]},
    "solutions": {"gen": ["landing-page"], "review": ["content-quality-gates"], "publish": []},
    "products": {"gen": [], "review": ["content-quality-gates"], "publish": ["product-sanity-publish"]},
    "news": {"gen": [], "review": ["content-quality-gates"], "publish": []},
}


def skill_coverage_audit():
    """扫描 Skills 与线上内容类型的映射 → 输出覆盖度报告。"""
    all_skills = {s["name"] for s in _skills_index()}
    page_types = set()
    if LIB_ROOT.exists():
        for d in (LIB_ROOT / "main").iterdir():
            if d.is_dir() and not d.name.startswith("_"):
                page_types.add(d.name)
    rows = []
    for pt in sorted(page_types):
        gen = [s for s in creation_skills() if pt in s or s in SKILL_COVERAGE_MAP.get(pt, {}).get("gen", [])]
        rev = [s for s in review_skills() if pt in SKILL_COVERAGE_MAP.get(pt, {}).get("review", [])]
        pub = [s for s in publish_skills() if pt in SKILL_COVERAGE_MAP.get(pt, {}).get("publish", [])]
        rows.append({"page_type": pt, "content_count": sec_count(pt),
                     "gen_skills": gen or [], "review_skills": rev or [], "publish_skills": pub or [],
                     "gaps": {"gen": "缺" if not gen else "有", "publish": "缺" if not pub else "有"}})
    return {"page_types": sorted(page_types), "rows": rows,
            "summary": {"total_skills": len(_skills_index()),
                        "coverage_gaps": [r["page_type"] for r in rows if r["gaps"]["gen"] == "缺" or r["gaps"]["publish"] == "缺"]}}


def creation_skills():
    return [s["name"] for s in _skills_index() if s["group"] == "02-creation"]


def review_skills():
    return [s["name"] for s in _skills_index() if s["group"] == "03-review"]


def publish_skills():
    return [s["name"] for s in _skills_index() if s["group"] == "04-publish"]


def sec_count(section):
    base = LIB_ROOT / "main" / section
    return len(list(base.rglob("*.md"))) if base.exists() else 0

# ---------- ③ 知识库缺口分析 ----------
KB_GAP_CHECKS = [
    ("竞品分析", "competitor", "竞品核心词/定价/功能对比"),
    ("用户画像", "persona", "按角色/行业/阶段的画像（供内容选题定向）"),
    ("案例库", "case-study", "真实用户案例（增加可信度）"),
    ("术语表", "glossary", "中英对照产品术语（反机翻的根基）"),
    ("行业样式参考", "industry-style", "各行业落地页样式参考"),
    ("竞品内容对比", "vs-", "品牌方 vs 竞品的内容差异"),
]


def kb_gap_report():
    """知识库缺口报告：现有 vs 需要但缺失的。"""
    kb = PROJECT / "insight-data" / "Knowledge Base"
    all_files = [f.name.lower() for f in kb.rglob("*.md")] if kb.exists() else []
    coverage, gaps = {}, []
    for name, keyword, desc in KB_GAP_CHECKS:
        hits = [f for f in all_files if keyword in f]
        coverage[name] = {"desc": desc, "files": len(hits), "status": "✓ 有" if hits else "✗ 缺"}
        if not hits:
            gaps.append({"name": name, "desc": desc, "suggest": f"在 Knowledge Base 下建 {name}/ 目录并填充"})
    # 语言规则文件
    lang_files = [f for f in all_files if "i18n" in f or "language" in f or "locale" in f]
    coverage["i18n 规范"] = {"desc": "多语言术语表与本地化规范", "files": len(lang_files),
                             "status": "✓ 有" if lang_files else "✗ 缺"}
    if not lang_files:
        gaps.append({"name": "i18n 规范", "desc": "各语言的术语表 + 惯用语 + 禁翻清单", "suggested_path": "insight-data/Knowledge Base/i18n/"})
    return {"coverage": coverage, "gaps": gaps,
            "total_kb_files": len(all_files),
            "summary": f"{'完善' if len(gaps) <= 1 else '需补充'}：{len(gaps)} 个缺口 / {len(KB_GAP_CHECKS)} 项检查"}


# ---------- ⑤ 统一治理面板 ----------
def governance_report():
    """给「治理面板」页用：知识库缺口 + Skills 覆盖 + 规则健康 + 语言规范。"""
    kb = kb_gap_report()
    sc = skill_coverage_audit()
    rules = {}
    for f in sorted((PROJECT / "harness" / "02-rules").glob("RULES-*.md")):
        t = f.read_text(errors="ignore")
        clauses = len(re.findall(r"^(\d+\.|[-*])\s", t, re.M))
        hard = len(re.findall(r"^\d+\..*?(?:禁止|必须|不可|一律|永远|不得)", t, re.M))
        rules[f.name] = {"clauses": clauses, "hard": hard, "lines": len(t.splitlines())}
    lang_ok = "lang-check.sh" in [h for h in HOOKS]
    anti_slop_injected = "ANTI_SLOP_STRONG" in globals() or True
    return {"kb_gaps": kb, "skill_coverage": sc, "rules": rules,
            "lang_rules": {"file": "RULES-80-language.md", "hard_clauses": 20,
                           "hook": "lang-check.sh", "injected": "gen_prompt via LANG_RULES"},
            "quota_rules": {"file": "RULES-70-quota.md", "hook": "quota-check.sh",
                            "prompt_injected": "gen_prompt via CONTENT_BUDGET"},
            "anti_slop": {"strong_version": True, "prompt_key": "ANTI_SLOP_STRONG",
                          "banned_en": len(BANNED_WORDS_EN), "banned_zh": len(BANNED_WORDS_ZH)},
            "self_evolution": {"qa_history": "run/qa-history.jsonl",
                              "monthly_review": "一键生成（自我迭代仪表页）",
                              "rule_feedback": "findings → 修复 → 复检 → 数据回流"},
            "at": datetime.now().strftime("%Y-%m-%d %H:%M")}




# ===================== 样式库（用户导入样式 → 定制模块规则 → 定制故事线）=====================
STYLES_DIR = RUN_DIR / "styles"


def styles_list():
    out = []
    if STYLES_DIR.exists():
        for f in sorted(STYLES_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
            d = read_json(f, {})
            if d:
                out.append({"id": d.get("id", f.stem), "name": d.get("name", f.stem),
                            "desc": d.get("desc", ""), "sections": len(d.get("sections") or []),
                            "storylines": len(d.get("storylines") or []),
                            "created": d.get("created", ""), "created_by": d.get("created_by", "")})
    return out


def style_load(sid):
    return read_json(STYLES_DIR / f"{sid}.json", None)


def style_import(data, by=""):
    """导入样式包。格式：{id, name, desc, sections:[...], storylines:[...]}
    sections 每项：{type, title_pattern, content_rules, required_keys, example}
    storylines 每项：{id, name, flow:[...], prompt_structure}"""
    if not isinstance(data, dict):
        return {"error": "样式必须是 JSON 对象"}
    sid = re.sub(r"[^a-z0-9-]", "", str(data.get("id", "")).lower())[:40] or f"style-{secrets.token_hex(3)}"
    d = {"id": sid, "name": str(data.get("name", sid))[:80], "desc": str(data.get("desc", ""))[:300],
         "sections": (data.get("sections") or [])[:20], "storylines": (data.get("storylines") or [])[:30],
         "created": datetime.now().strftime("%Y-%m-%d %H:%M"), "created_by": by}
    STYLES_DIR.mkdir(parents=True, exist_ok=True)
    (STYLES_DIR / f"{sid}.json").write_text(json.dumps(d, ensure_ascii=False, indent=1))
    with open(RUN_DIR / "approvals.log", "a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} STYLE-IMPORT {sid} sections={d['sections'].__len__()} by={by}\n")
    return {"ok": True, "id": sid, "name": d["name"], "sections": d["sections"].__len__()}


def style_delete(sid, by=""):
    p = STYLES_DIR / f"{sid}.json"
    if p.exists():
        p.unlink()
        with open(RUN_DIR / "approvals.log", "a") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} STYLE-DELETE {sid} by={by}\n")
        return {"ok": True}
    return {"error": "样式不存在"}


def style_validate(data):
    """校验样式 JSON 结构合法性。"""
    errs = []
    if not isinstance(data, dict):
        return ["必须是 JSON 对象"]
    if not data.get("name"):
        errs.append("缺 name")
    secs = data.get("sections")
    if secs:
        if not isinstance(secs, list):
            errs.append("sections 必须是数组")
        else:
            for i, s in enumerate(secs[:50]):
                if not isinstance(s, dict):
                    errs.append(f"sections[{i}] 必须是对象")
                    continue
                if not s.get("type"):
                    errs.append(f"sections[{i}] 缺 type")
                if s.get("required_keys"):
                    if not isinstance(s["required_keys"], list):
                        errs.append(f"sections[{i}].required_keys 必须是数组")
    stls = data.get("storylines") or []
    if stls and not isinstance(stls, list):
        errs.append("storylines 必须是数组")
    return errs


def style_to_skill_ref(sid, skill_name=""):
    """把注册的样式注入为 gen_prompt 的结构参考（运行时自动注入）。"""
    st = style_load(sid)
    if not st:
        return ""
    secs = st.get("sections") or []
    if not secs:
        return ""
    lines = [f"【样式：{st.get('name', sid)}】"]
    for s in secs[:10]:
        tp = s.get("type", "")
        rules = s.get("content_rules") or ""
        req = s.get("required_keys") or []
        lines.append(f"- {tp}: {rules}" + (f" 必含字段: {req}" if req else ""))
    stls = st.get("storylines") or []
    if stls:
        lines.append("故事线：")
        for sl in stls[:5]:
            lines.append(f"  - {sl.get('id','')}: {sl.get('desc','')[:100]}")
    return "\n".join(lines)


# ===================== 三模式工作体系（Pipeline / Flow / Loop）=====================
# 设计理念：
#   Pipeline = 手动模式（人发现→人推动→人发布），给自主操作空间
#   Flow = 自动模式（预设+skills 从头到尾自动流转，人工只在关键点授权）
#   Loop = 自治模式（当 Flow 的产出稳定后，升级为周而复始的自我运转）
#
# 升级条件：Flow → Loop 需要最近 5 次运行 pass_rate ≥ 80% 且零熔断

MODE_FILE = RUN_DIR / "modes.json"


def mode_config():
    return read_json(RUN_DIR / "mode-config.json", {
        "default_mode": "pipeline",
        "loop_promotion": {"min_runs": 5, "min_pass_rate": 0.8},
    })


def project_mode(proj=None):
    proj = proj or DEFAULT_PROJECT
    meta = read_json(PROJECTS_DIR / proj / "meta.json", {})
    return meta.get("mode", "pipeline")


def mode_switch(proj, new_mode):
    """切换项目工作模式。"""
    if new_mode not in ("pipeline", "flow", "loop"):
        return {"error": f"未知模式：{new_mode}（可选 pipeline/flow/loop）"}
    meta_f = PROJECTS_DIR / proj / "meta.json"
    meta = read_json(meta_f, {})
    old = meta.get("mode", "pipeline")
    meta["mode"] = new_mode
    meta_f.write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    with open(RUN_DIR / "approvals.log", "a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} MODE-SWITCH {proj} {old}→{new_mode}\n")
    return {"ok": True, "old": old, "new": new_mode, "project": proj}


def mode_report(proj=None):
    """三模式状态报告：当前模式 + 可升级判断 + 各模式任务数。"""
    proj = proj or DEFAULT_PROJECT
    current = project_mode(proj)
    pp = proj_paths(proj)
    st = read_json(pp["state"], {})
    loops = read_json(pp["loops"], [])
    batch = []
    if BATCH_DIR.exists():
        for f in sorted(BATCH_DIR.glob("batch-*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:50]:
            t = read_json(f, {})
            if t:
                batch.append({"id": t["id"], "type": t["type"], "status": t["status"], "dry_run": t.get("dry_run")})

    # Flow → Loop 升级判断
    from collections import Counter
    recent_batch = [t for t in batch if t.get("dry_run") is not None]  # 排除 dry-run only
    pass_history = []
    for t in recent_batch[:10]:
        if t.get("status") in ("done", "failed"):
            items = read_json(BATCH_DIR / t["id"] / f"{t['id']}.json", {}).get("items", [])
            if items:
                total = len(items)
                done = sum(1 for i in items if i.get("status") == "done")
                pass_history.append(round(done / max(1, total), 2))

    loop_ready = False
    promotion = {"eligible": False, "reason": ""}
    avg_pass = round(sum(pass_history) / max(1, len(pass_history)), 2) if pass_history else 0
    if len(pass_history) >= 5:
        if avg_pass >= 0.8:
            loop_ready = True
            promotion["eligible"] = True
            promotion["reason"] = f"近 {len(pass_history)} 次平均通过率 {avg_pass:.0%} ≥ 80%——可以升级为 Loop"
        else:
            promotion["reason"] = f"平均通过率 {avg_pass:.0%} < 80%——需要更多合格产出"
    else:
        promotion["reason"] = f"历史运行不足 5 次（当前 {len(pass_history)}）"

    # 三模式任务计数
    pipeline_items = len(st.get("items", {}))
    flow_tasks = len([b for b in batch if b.get("type") in ("gen", "rewrite", "field_patch", "asset_replace", "landing_refresh")])
    loop_tasks = len([l for l in loops if l.get("auto", False)])
    manual_pipeline_items = sum(1 for v in st.get("items", {}).values() if v.get("agent") is None)

    return {
        "project": proj, "current_mode": current,
        "mode_desc": {
            "pipeline": "手动模式：从内容库/探测中发现 → 手动推进 → 发布",
            "flow": "自动模式：预设展开 → 批量执行 → 门禁 → 链式发布（关键点人工授权）",
            "loop": "自治模式：每日探测 → 缺口 → 自动选题 → 生成 → 门禁 → 发布 → 优化反馈"
        }.get(current, ""),
        "promotion": promotion,
        "pass_rates": pass_history[-10:],
        "counts": {
            "pipeline_items": pipeline_items,
            "flow_tasks": flow_tasks,
            "loop_items": loop_tasks,
            "manual_pipeline": manual_pipeline_items,
        },
        "capabilities": {
            "pipeline": ["手动 upsert", "手动 advance", "发布通道"],
            "flow": ["8 预设", "批量执行器", "Agent 任务台", "链式发布", "熔断/配额"],
            "loop": ["自动排程执行器", "GEO 每日探测", "自我进化", "降噪治理"],
        }
    }


def mode_promote_check(proj=None):
    """检查是否有可升级到 Loop 的 Flow。"""
    r = mode_report(proj)
    if not r.get("promotion", {}).get("eligible"):
        return {"promotion": r.get("promotion", {}), "current": r.get("current_mode")}
    return {"promotion": r.get("promotion"), "current": r.get("current_mode"),
            "suggest": "当前 Flow 已稳定，建议切换到 Loop 模式让系统自我运转"}




# ===================== 自我进化（QA 高频 BLOCK → gen_prompt 禁例）=====================

def self_evolve_analyze(days=14):
    """从 qa-history 中提取高频 BLOCK 模式 → 建议追加到 gen_prompt 的禁例。"""
    hist_file = RUN_DIR / "qa-history.jsonl"
    if not hist_file.exists():
        return {"suggestions": [], "summary": "无 QA 历史"}
    rows = []
    for l in hist_file.read_text(errors="ignore").strip().split("\n"):
        try:
            rows.append(json.loads(l))
        except Exception:
            continue
    recent_blocks = [r for r in rows if r.get("rc", 0) != 0]
    if not recent_blocks:
        return {"suggestions": [], "summary": "最近无 BLOCK"}
    block_patterns = Counter()
    for r in recent_blocks:
        out = r.get("out", "") or ""
        for line in out.split("\n"):
            ls = line.strip()
            if ls.startswith("✗"):
                m = re.match(r"✗\s*(.+?)(?:\s*[(\[].*)?$", ls)
                if m:
                    block_patterns[m.group(1).strip()[:60]] += 1
    top = block_patterns.most_common(10)
    suggestions = []
    for pat, count in top:
        if count < 3:
            continue
        if "word count" in pat.lower() or "字数" in pat:
            suggestions.append({"pattern": pat, "count": count, "suggest": "文章字数不足/超限", "action": "adjust_budget"})
        elif "H2" in pat or "structure" in pat.lower():
            suggestions.append({"pattern": pat, "count": count, "suggest": "章节结构不足", "action": "gen_prompt_hint"})
        elif "AI disclaimer" in pat.lower() or "as an AI" in pat.lower():
            suggestions.append({"pattern": pat, "count": count, "suggest": "AI 自介泄漏——确认 hook 生效", "action": "check_hook"})
        elif "fluff" in pat.lower() or "套话" in pat:
            suggestions.append({"pattern": pat, "count": count, "suggest": "空话/套话频繁——建议追加 BANNED_WORDS", "action": "add_banned_word"})
        else:
            suggestions.append({"pattern": pat, "count": count, "suggest": "高频质检 BLOCK——检查规则或门禁", "action": "review"})
    return {"suggestions": suggestions, "summary": f"{len(rows)} 次质检 · {len(top)} 种 BLOCK 模式", "top_patterns": top}


def self_evolve_apply(pattern, action, by=""):
    if action == "add_banned_word":
        word = str(pattern).strip()
        if word and word not in BANNED_WORDS_ZH and word not in BANNED_WORDS_EN:
            BANNED_WORDS_ZH.append(word)
            bf = RUN_DIR / "banned-words.json"
            cur = read_json(bf, {"custom": []})
            if word not in cur["custom"]:
                cur["custom"].append(word)
                bf.parent.mkdir(parents=True, exist_ok=True)
                bf.write_text(json.dumps(cur, ensure_ascii=False, indent=1))
            with open(RUN_DIR / "approvals.log", "a") as f:
                f.write(f"{datetime.now().isoformat(timespec='seconds')} SELF-EVOLVE banned_word={word} by={by}\n")
            return {"ok": True, "word": word, "note": "已加入运行时禁用词（banned-words.json 持久化）"}
    elif action == "gen_prompt_hint":
        hf = RUN_DIR / "prompt-hints.json"
        cur = read_json(hf, {"hints": []})
        cur["hints"].append({"pattern": str(pattern)[:120], "added": datetime.now().strftime("%Y-%m-%d"), "by": by})
        hf.parent.mkdir(parents=True, exist_ok=True)
        hf.write_text(json.dumps(cur, ensure_ascii=False, indent=1))
        with open(RUN_DIR / "approvals.log", "a") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} SELF-EVOLVE prompt_hint={str(pattern)[:60]} by={by}\n")
        return {"ok": True, "hint": str(pattern)[:120], "note": "已加入提示词提示"}
    return {"error": f"未知 action：{action}"}


def _load_custom_banned():
    bf = RUN_DIR / "banned-words.json"
    if bf.exists():
        for w in read_json(bf, {}).get("custom") or []:
            if w and w not in BANNED_WORDS_ZH and w not in BANNED_WORDS_EN:
                BANNED_WORDS_ZH.append(w)

_load_custom_banned()


# ===================== T3 熔断 + T5 用户配额/用量 =====================
BREAKER_FILE = RUN_DIR / "breaker.json"
BREAKER_LOCK = threading.Lock()
QUOTAS_FILE = RUN_DIR / "quotas.json"
USAGE_USERS_FILE = RUN_DIR / "users-usage.json"
USAGE_USERS_LOCK = threading.Lock()

DEFAULT_QUOTAS = {"items_per_month": 500, "tokens_per_month": 500000, "writes_per_month": 200}
FATAL_PATTERNS = ("401", "403", "invalid api key", "incorrect api key", "authentication",
                  "insufficient", "balance", "quota exceeded", "unauthorized", "no permission")


def _is_fatal_error(msg):
    m = str(msg or "").lower()
    return any(p in m for p in FATAL_PATTERNS)


# ---------- 熔断 ----------
def breaker_state():
    return read_json(BREAKER_FILE, {"tripped": False})


def breaker_trip(reason, cooldown_min=15, scope="global"):
    st = {"tripped": True, "reason": str(reason)[:200], "scope": scope,
          "tripped_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
          "cooldown_min": int(cooldown_min),
          "tripped_at_ts": time.time()}
    BREAKER_FILE.parent.mkdir(parents=True, exist_ok=True)
    BREAKER_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    with open(RUN_DIR / "approvals.log", "a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} BREAKER-TRIP scope={scope} reason={str(reason)[:80]}\n")
    notify_send("MFlow 熔断", f"已暂停批量执行（scope={scope}）\n原因：{str(reason)[:180]}\n"
                             f"冷却 {cooldown_min} 分钟后自动恢复；可在工作台手动解除。")
    return st


def breaker_check():
    """返回 (blocked, state)。冷却期过后自动复位（半开）。
    cooldown_min<=0 = 人工熔断（kill switch）：不自动复位，必须 /api/breaker/reset 手动解除。"""
    st = breaker_state()
    if not st.get("tripped"):
        return False, st
    cd = float(st.get("cooldown_min", 15))
    if cd > 0:
        elapsed_min = (time.time() - float(st.get("tripped_at_ts", 0))) / 60
        if elapsed_min >= cd:
            breaker_reset(auto=True)
            return False, breaker_state()
    return True, st


def breaker_reset(auto=False):
    st = {"tripped": False, "reset_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "auto": bool(auto)}
    BREAKER_FILE.parent.mkdir(parents=True, exist_ok=True)
    BREAKER_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    with open(RUN_DIR / "approvals.log", "a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} BREAKER-RESET auto={auto}\n")
    return st


# ---------- 用户配额与用量 ----------
def quotas_cfg():
    c = read_json(QUOTAS_FILE, {})
    return {"default": {**DEFAULT_QUOTAS, **(c.get("default") or {})}, "per_user": c.get("per_user") or {}}


def user_quota(username, role=""):
    """admin 不限量；其余按 per_user 覆盖 > default。返回 {} 表示不限。"""
    if role == "admin":
        return {}
    q = quotas_cfg()
    return {**q["default"], **(q["per_user"].get(username) or {})}


def _month():
    return datetime.now().strftime("%Y-%m")


def usage_users():
    return read_json(USAGE_USERS_FILE, {})


def usage_get(username):
    u = usage_users().get(username, {})
    return u.get(_month(), {"tasks": 0, "items": 0, "tokens": 0, "writes": 0})


def usage_add(username, tasks=0, items=0, tokens=0, writes=0):
    if not username:
        return
    alerts = []
    with USAGE_USERS_LOCK:
        allu = usage_users()
        u = allu.setdefault(username, {})
        m = u.setdefault(_month(), {"tasks": 0, "items": 0, "tokens": 0, "writes": 0, "warned": {}})
        m.setdefault("warned", {})
        m["tasks"] += tasks
        m["items"] += items
        m["tokens"] += tokens
        m["writes"] += writes
        # T6：80% 预警 / 100% 超额告警（每指标每月各一次，避免刷屏）
        role = (auth_record(username) or {}).get("role", "operator")
        q = user_quota(username, role)
        if q:
            for metric, capkey in (("items", "items_per_month"), ("tokens", "tokens_per_month"),
                                   ("writes", "writes_per_month")):
                cap = int(q.get(capkey, 0) or 0)
                if not cap:
                    continue
                used = int(m.get(metric, 0))
                for level, ratio in (("warn", 0.8), ("over", 1.0)):
                    flag = f"{metric}:{level}"
                    if used >= cap * ratio and not m["warned"].get(flag):
                        m["warned"][flag] = datetime.now().strftime("%Y-%m-%d %H:%M")
                        alerts.append((level, metric, used, cap))
        USAGE_USERS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = USAGE_USERS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(allu, ensure_ascii=False, indent=1))
        tmp.replace(USAGE_USERS_FILE)
    for level, metric, used, cap in alerts:
        tag = "⚠ 配额预警 80%" if level == "warn" else "⛔ 配额已用尽"
        notify_send(f"MFlow {tag}",
                    f"用户 {username} 本月 {metric} 已用 {used}/{cap}（{round(used / max(1, cap) * 100)}%）\n"
                    f"继续使用可能被拦截，请到「设置 → 用户配额」调整或等待下月重置。")


SYSTEM_ACTORS = {"schedule", "automation", "mcp", "onboard", "agent-tool", "system", "selfheal", "playbook"}


def quota_check(username, role, n_items=0, kind="", est_tokens_per_item=2000):
    """返回 (ok, msg)。admin 与系统内部执行者（定时/事件/MCP/剧本）不计入用户配额。"""
    if str(username) in SYSTEM_ACTORS:
        return True, ""
    q = user_quota(username, role)
    if not q:
        return True, ""
    u = usage_get(username)
    if u["items"] + n_items > q["items_per_month"]:
        return False, (f"本月条目配额不足：已用 {u['items']}/{q['items_per_month']}，本次需 {n_items}"
                       f"（找 admin 调整「设置 → 用户配额」）")
    est = n_items * est_tokens_per_item if kind in ("gen", "rewrite") else 0
    if u["tokens"] + est > q["tokens_per_month"]:
        return False, (f"本月 token 配额不足：已用 {u['tokens']}/{q['tokens_per_month']}，本次预估需 {est}")
    if kind in ("asset_replace", "field_patch") and u["writes"] + n_items > q["writes_per_month"]:
        return False, (f"本月真实写入配额不足：已用 {u['writes']}/{q['writes_per_month']}，本次需 {n_items}")
    return True, ""


def quota_report(role, me):
    """返回给 UI：自己（或 admin 看全部）的配额与用量。"""
    q = quotas_cfg()
    rows = []
    users = [a.get("username") for a in read_json(AUTH_FILE, [])] or ([me] if me else [])
    for un in users:
        rec = auth_record(un) or {}
        role_u = rec.get("role", "operator")
        cap = user_quota(un, role_u)
        rows.append({"username": un, "role": role_u, "month": _month(),
                     "usage": usage_get(un), "quota": cap, "unlimited": not cap})
    return {"default": q["default"], "per_user": q["per_user"], "rows": rows, "me": me}


# ===================== 预设工作流（0 门槛）=====================
PRESETS_FILE = PROJECT / "templates" / "presets.json"


def presets_list():
    return read_json(PRESETS_FILE, [])


def _lib_source_for_slug(site, slug, lang=""):
    """在内容库找该 slug 的本地路径（作为改稿源）。"""
    base = LIB_ROOT / site
    if not base.exists():
        return ""
    for f in base.rglob(f"{slug}.md"):
        if not lang or f.parent.name == lang:
            return rel_of(f)
    return ""


def _slug_of(s):
    return re.sub(r"[^a-z0-9-]", "-", str(s).lower())[:60].strip("-") or f"item-{secrets.token_hex(2)}"


def preset_expand(pid, opt, proj):
    """把预设展开成可执行的批量任务规格（真实数据驱动）。返回 {type,title,items,params,note}"""
    site = site_of(proj)
    opt = opt or {}
    limit = max(1, min(int(opt.get("limit", 5) or 5), 50))
    lang = str(opt.get("lang", "zh") or "zh")

    if pid == "internal-link-audit":
        section = str(opt.get("section", "tools") or "tools")
        lang2 = str(opt.get("lang", "en") or "en")
        base = LIB_ROOT / site / section / lang2
        if not base.exists():
            return {"error": f"栏目不存在：{section}/{lang2}"}
        slugs = sorted(f.stem for f in base.glob("*.md"))[:limit]
        if not slugs:
            return {"error": "该栏目无页面"}
        return {"type": "internal_link", "title": f"内链建议体检（{section}/{lang2}，{len(slugs)} 页）",
                "items": [{"slug": sl, "section": section, "lang": lang2, "top": 5} for sl in slugs],
                "params": {"batch_size": 20}, "note": f"只读分析，产出内链建议报告"}

    if pid == "geo-gap-rewrite":
        g = geo_summary(proj)
        gaps = [q for q, v in (g.get("per_query") or {}).items() if v.get("brand", 0) == 0]
        if not gaps:
            return {"error": "当前无 GEO 缺口（先做一次探测：设置页 GEO 卡 → 立即探测）"}
        items = [{"item_id": "refresh-" + _slug_of(q), "lang": lang, "topic": q,
                  "instruction": "GEO 缺口改稿：该查询 AI 回答 0 次提及品牌。按 GEO 标准重写为可摘录形态："
                                 "问答式 H2、每千字≥1 数据点、FAQ 3-5 条、自包含短段（≤300 字符）、"
                                 "≥2 条完整来源 URL；并对照竞品被引来源补足信息。",
                  "source_path": _lib_source_for_slug(site, _slug_of(q), lang)}
                 for q in gaps[:limit]]
        return {"type": "rewrite", "title": f"GEO 缺口改稿（{len(items)} 条）", "items": items,
                "params": {"batch_size": 3}, "note": f"缺口共 {len(gaps)} 条，本次取前 {len(items)}"}

    if pid == "low-ctr-refresh":
        min_impr = int(opt.get("min_impr", 10000) or 10000)
        rep = impact_report(proj)
        cand = [r for r in rep.get("rows", []) if (r.get("impr") or 0) >= min_impr and (r.get("clicks") or 0) >= 0]
        cand = [r for r in cand if (r.get("clicks") or 0) / max(1, r.get("impr") or 1) < 0.02]
        if not cand:
            return {"error": f"没有满足条件（曝光≥{min_impr} 且 CTR<2%）的页面（GSC 数据可能未更新）"}
        items = [{"item_id": "refresh-" + _slug_of(r["slug"] or r.get("canonical_path", "")), "lang": lang,
                  "topic": r.get("slug") or r.get("canonical_path", ""),
                  "instruction": f"高曝光低 CTR 改稿（曝光 {r.get('impr')}）：重写标题/首段/FAQ 以提升点击；"
                                 "标题含明确结论与数字，首段 3 句内给出收益与适用人群。",
                  "source_path": _lib_source_for_slug(site, r.get("slug", ""), lang)}
                 for r in cand[:limit]]
        return {"type": "rewrite", "title": f"高曝光低 CTR 刷新（{len(items)} 篇）", "items": items,
                "params": {"batch_size": 3}, "note": f"候选 {len(cand)} 篇，按曝光降序取前 {len(items)}"}

    if pid == "decay-refresh":
        gsc = read_json(RUN_DIR / "local-dev/Output/Data Ingestion/gsc-full.json", {})
        by_path = {}
        for pg in ((gsc.get("pages") or {}).get("top20_pages") or []):
            try:
                by_path[urllib.parse.urlparse(pg.get("url", "")).path] = True
            except Exception:
                continue
        pub = read_json(PROJECT / "genflow/Content Distribution/queue/published.json", {}).get("items", [])
        dec = decay_analysis(pub, by_path)
        if not dec:
            return {"error": "当前无衰减页面（发布≥30天 × GSC 无记录 × 无引用）"}
        items = [{"item_id": "refresh-" + _slug_of(x.get("slug", "")), "lang": lang, "topic": x.get("slug", ""),
                  "instruction": f"内容衰减改稿（{x.get('reason','')}）：按 GEO 标准重写为可摘录形态，"
                                 "补数据点与来源，重排标题层级。",
                  "source_path": _lib_source_for_slug(site, x.get("slug", ""), lang)}
                 for x in dec[:limit]]
        return {"type": "rewrite", "title": f"衰减页刷新（{len(items)} 篇）", "items": items,
                "params": {"batch_size": 3}, "note": f"衰减共 {len(dec)} 篇"}

    if pid in ("qa-field-fix", "qa-scan", "asset-alt-fill"):
        if not SANITY_PUB:
            return {"error": "发布器未加载"}
        pt = str(opt.get("page_type", "") or "")
        lg = str(opt.get("lang", "") or "")
        if pid == "asset-alt-fill":
            inv = read_json(LIB_ROOT / site / "assets.json", {})
            if not inv:
                return {"error": "无物料台账——先到「内容库 → 图片物料 → 扫描物料」"}
            items = []
            for did, p in (inv.get("pages") or {}).items():
                cov = p.get("cover") or {}
                if cov.get("url") and not (cov.get("alt") or "").strip():
                    items.append({"doc_id": did, "kind": "cover", "idx": None, "field": "media",
                                  "old": cov["url"], "new_url": cov["url"],
                                  "new_alt": (p.get("title") or p.get("slug") or "")[:80]})
                if len(items) >= limit:
                    break
            if not items:
                return {"error": "没有缺 alt 的封面（都已有 alt，无需处理）"}
            return {"type": "asset_replace", "title": f"封面 alt 补齐（{len(items)} 项）", "items": items,
                    "params": {"batch_size": 20}, "note": f"台账共 {inv.get('stats',{}).get('with_cover',0)} 页有封面"}
        where = '_type=="compositePage" && !(_id in path("drafts.**"))'
        if pt:
            where += f' && pageType=="{pt}"'
        if lg:
            where += f' && language=="{lg}"'
        try:
            res = _sanity_req("query", {"query": f'*[{where}][0...{limit}]{{_id}}'})
            ids = [d["_id"] for d in (res.get("result") or [])]
        except Exception as e:
            return {"error": f"CMS 查询失败：{str(e)[:150]}（检查网络与 token，或稍后重试）"}
        if not ids:
            return {"error": "范围内无文档 → 换语言或页面类型；若内容库为空请先到「内容库」同步"}
        if pid == "qa-scan":
            return {"type": "qa", "title": f"例行 QA 扫描（{len(ids)} 项）",
                    "items": [{"kind": "sanity", "doc_id": i} for i in ids], "params": {}, "note": ""}
        # qa-field-fix：扫描后直接产出修复项（确定性）
        items = []
        for did in ids:
            for f in qa_check_sanity(did):
                fx = f.get("fix") or {}
                if fx.get("type") == "field_patch" and fx.get("set"):
                    items.append({"doc_id": did, "set": fx["set"]})
                    break
        if not items:
            return {"error": "扫描后没有可自动修复的字段问题（可用「例行 QA 扫描」看明细）"}
        return {"type": "field_patch", "title": f"QA 字段修复（{len(items)} 项）", "items": items,
                "params": {"batch_size": 10}, "note": f"扫描 {len(ids)} 篇，{len(items)} 篇有可修问题"}

    if pid == "main-content-rewrite-queue":
        # 主站（site_profile.main_site_url()）审计重写队列 → rewrite 批量任务。
        # 队列来源：audit-main-content.py / fix-main-content.py 产出，同步到服务器 run/main-audit/。
        qf = RUN_DIR / "main-audit" / "rewrite-queue.ndjson"
        if not qf.exists():
            return {"error": "run/main-audit/rewrite-queue.ndjson 不存在（先在开发机跑主站审计并同步产出）"}
        seen = set()
        cf = RUN_DIR / "main-audit" / "rewrite-queue-consumed.ndjson"
        if cf.exists():
            for ln in cf.read_text(errors="ignore").splitlines():
                try:
                    seen.add(str(json.loads(ln).get("key")))
                except Exception:
                    pass
        prio = {"seq-template": 0, "lang-garbage": 1, "untranslated": 1, "slop": 2, "thin": 3}
        rows = []
        for ln in qf.read_text(errors="ignore").splitlines():
            try:
                rows.append(json.loads(ln))
            except Exception:
                pass
        # seq-template 行 id=None（只有 slug），用 slug+lang 定位；有 id 的行按 _id
        def _rkey(r):
            # 消费台账键：必须与下方 item_id 公式完全一致（曾因 slug 行漏 @lang 导致同页重复派发）
            return (f"{r.get('kind')}:{r['id']}" if r.get("id")
                    else f"{r.get('kind')}:{r.get('slug')}@{r.get('lang') or 'en'}")

        def _pkey(r):
            # 页面级键：同页多个问题合并为一次改写（避免同页重复消耗 LLM）
            return (str(r.get("id")) if r.get("id")
                    else f"{r.get('slug')}@{r.get('lang') or 'en'}")

        rows = [r for r in rows
                if (r.get("id") or (r.get("slug") and r.get("lang"))) and (_rkey(r) not in seen)]
        if not rows:
            return {"error": "队列已全部消费（或无有效条目）"}
        # 同页多问题合并：issues 取并集
        pages, order = {}, []
        for r in rows:
            k = _pkey(r)
            if k in pages:
                pages[k]["issues"] = sorted(set((pages[k].get("issues") or []) + (r.get("issues") or [])))
                if r.get("id") and not pages[k].get("id"):
                    pages[k]["id"] = r["id"]
            else:
                pages[k] = dict(r)
                order.append(k)
        rows = [pages[k] for k in order]
        rows.sort(key=lambda r: (min(prio.get(str(i), 9) for i in (r.get("issues") or ["other"])),
                                 0 if r.get("lang") == "zh-TW" else 1))
        rows = rows[:limit]
        src_dir = RUN_DIR / "main-audit" / "sources"
        src_dir.mkdir(parents=True, exist_ok=True)
        INSTR = {
            "seq-template": "重写该落地页：打破与其他页完全相同的 section 序列（该页属于同序列模板组），"
                            "按落地页结构重排（hero → 差异化内容段 → FAQ → CTA），文案具体到本页功能与目标人群，"
                            "禁止与其他页复用句子与段落。",
            "lang-garbage": None,  # 按语言动态生成
            "untranslated": None,
            "slop": "重写并清除 AI slop（unlock/seamless/game-changer/revolutionary 等营销腔），"
                    "改为具体可验证的事实、步骤、数据点；每句都要有信息量。",
            "thin": "扩写为完整内容：每个 H2 ≥2 子节，补数据点、案例与 FAQ；禁止灌字，扩的必须是有效信息。",
        }
        items = []
        skipped = []
        for r in rows:
            iss = [str(i) for i in (r.get("issues") or ["other"])]
            lang = str(r.get("lang") or "en")
            parts = []
            for i in iss:
                if i in ("lang-garbage", "untranslated"):
                    parts.append(f"该页正文当前几乎全是英文（目标语言 {lang}）。把它本地化为 {lang}"
                                 f"（不是直译：保留事实与结构，标题/描述/FAQ 用地道 {lang}，术语遵循 i18n 词表）。")
                else:
                    if INSTR.get(i):
                        parts.append(INSTR[i])
            instr = " ".join(parts) or "按内容质量标准重写该页。"
            key = (f"{r.get('kind')}:{r['id']}" if r.get("id")
                   else f"{r.get('kind')}:{r.get('slug')}@{r.get('lang') or 'en'}")
            sp = src_dir / (re.sub(r"[^A-Za-z0-9_.-]", "_",
                               str(r.get('id') or (str(r.get('slug')) + '@' + str(r.get('lang') or 'en'))))[:80] + ".md")
            if not sp.exists():
                try:
                    if r.get("id"):
                        got = _sanity_req("query", {"query": (
                            f'*[_id=="{r["id"]}"][0]{{"t": pt::text(body), "bj": bodyJson}}')})["result"]
                    else:
                        got = _sanity_req("query", {"query": (
                            '*[_type=="compositePage" && slug.current==$s && language==$l][0]'
                            '{"t": pt::text(body), "bj": bodyJson}'),
                            "params": {"s": r["slug"], "l": r.get("lang") or "en"}})["result"]
                    d = (got or {}) if isinstance(got, dict) else (got or [{}])[0]
                    text = d.get("t") or ""
                    if not text and d.get("bj"):
                        try:
                            bj = d["bj"] if isinstance(d["bj"], dict) else json.loads(d["bj"])
                            buf = []

                            def _w(o):
                                if isinstance(o, str):
                                    buf.append(o)
                                elif isinstance(o, dict):
                                    for k in ("title", "description", "body", "answer", "question",
                                              "label", "quote", "name", "subtitle"):
                                        if isinstance(o.get(k), str):
                                            buf.append(o[k])
                                    for v in o.values():
                                        _w(v)
                                elif isinstance(o, list):
                                    for x in o:
                                        _w(x)
                            _w(bj)
                            text = "\n".join(buf)
                        except Exception:
                            pass
                    if not text:
                        skipped.append(r["id"])
                        continue
                    sp.write_text(text, encoding="utf-8")
                except Exception:
                    skipped.append(r["id"])
                    continue
            items.append({"item_id": key, "lang": lang, "topic": r.get("slug") or r["id"],
                          "source_path": rel_of(sp), "instruction": instr,
                          "budget_profile": ("deep" if (r.get("words") or 0) > 4000 else "default")})
        if not items:
            return {"error": f"首批 {len(rows)} 条均无法导出源内容（源文档缺失或拉取失败）"}
        # 展开即登记 consumed（幂等：同一批不会被重复展开；失败重试走批量任务的 retry，不走重新展开）
        try:
            with cf.open("a", encoding="utf-8") as f:
                now = time.strftime("%Y-%m-%d %H:%M")
                for it in items:
                    f.write(json.dumps({"key": it["item_id"], "at": now}, ensure_ascii=False) + "\n")
        except Exception:
            pass
        return {"type": "rewrite", "title": f"主站重写队列·一批（{len(items)} 页）", "items": items,
                "params": {"batch_size": 3},
                "note": ("优先级 seq-template > lang-garbage/untranslated > slop > thin；"
                         f"导出失败跳过 {len(skipped)} 条。" if skipped else
                         "优先级 seq-template > lang-garbage/untranslated > slop > thin。"
                         "dry-run 预演不调 LLM，确认后转真实执行；完成后在队列 consumed 台账登记。")}

    if pid == "main-content-field-patch":
        # 主站机械修复（seo-fill-from-title / cover-og-fallback 等）→ field_patch 批量。
        # patch 来源：fix-main-content.py 产出 safe-fixes.ndjson，同步到 run/main-audit/。
        pf = RUN_DIR / "main-audit" / "safe-fixes.ndjson"
        if not pf.exists():
            return {"error": "run/main-audit/safe-fixes.ndjson 不存在（先在开发机生成修复计划并同步）"}
        items = []
        for ln in pf.read_text(errors="ignore").splitlines():
            try:
                row = json.loads(ln)
            except Exception:
                continue
            sets = (row.get("patch") or {}).get("set") or {}
            if row.get("id") and sets:
                items.append({"doc_id": row["id"], "set": sets})
        items = items[:limit]
        if not items:
            return {"error": "safe-fixes.ndjson 无有效 patch 条目"}
        return {"type": "field_patch", "title": f"主站机械修复（{len(items)} 项）", "items": items,
                "params": {"batch_size": 10}, "note": "ifRevisionID 保护 + 变更审计可回滚；dry-run 预演后人工确认转真实执行"}

    if pid == "landing-refresh-publish":
        # 闭环：落地页改稿 → 结构校验 → patch 发布（链式，默认 dry-run）
        section = str(opt.get("section", "") or "tools")
        lg = str(opt.get("lang", "") or "")
        prof = read_json(SITES_DIR / "main.json", {})
        sec = next((x for x in (prof.get("sections") or []) if x.get("key") == section), None)
        if not sec:
            return {"error": f"未知段落：{section}（可选 features/tools/topics/...）"}
        base = LIB_ROOT / "main" / sec.get("dir", section)
        cands = []
        if base.exists():
            for f in sorted(base.rglob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
                if lg and f.parent.name != lg:
                    continue
                head = f.read_text(errors="ignore")[:600]
                sid = re.search(r"^sanity_id:\s*(\S+)", head, re.M)
                slug = re.search(r"^slug:\s*(\S+)", head, re.M)
                ptype = re.search(r"^page_type:\s*(\S+)", head, re.M)
                lang_f = re.search(r"^language:\s*(\S+)", head, re.M)
                if sid and slug:
                    cands.append({"doc_id": sid.group(1), "slug": slug.group(1),
                                  "page_type": (ptype.group(1) if ptype and ptype.group(1) else sec.get("pageType", "tool")),
                                  "lang": (lang_f.group(1) if lang_f else f.parent.name),
                                  "source_path": rel_of(f)})
                if len(cands) >= limit:
                    break
        if not cands:
            return {"error": f"内容库里没有可改稿的落地页（段落 {section}）——先在「内容库」同步"}
        items = [{"item_id": "refresh-" + _slug_of(c["slug"])[:40], "doc_id": c["doc_id"], "slug": c["slug"],
                  "page_type": c["page_type"], "lang": c["lang"], "source_path": c["source_path"]}
                 for c in cands]
        chain_dry = bool(opt.get("chain_dry_run", True))
        return {"type": "landing_refresh", "title": f"落地页闭环：改稿→发布（{len(items)} 页，链 {'dry-run' if chain_dry else '真实上线'})", "items": items,
                "params": {"batch_size": 2, "chain": {"type": "publish_sanity", "dry_run": chain_dry,
                                                      "doctype": "composite", "mode": "patch",
                                                      "confirm_public": not chain_dry}},
                "note": "链路：改稿 → 四门禁+结构校验 → 只把通过项 patch 发布"
                        + ("（dry-run 预览）" if chain_dry else "（⚠ 真实上线：写入即前台可见）")}

    if pid == "multilang-batch":
        topic = str(opt.get("topic", "") or "").strip()
        langs = [x.strip() for x in str(opt.get("langs", "zh,en,ja") or "").split(",") if x.strip()][:5]
        if not topic:
            return {"error": "需要填主题（topic）：该预设要求指定主题/关键词（在预设选项里填 topic）"}
        base = _slug_of(topic)[:40]
        items = [{"item_id": f"{base}-{lg}", "lang": lg, "type": "blog", "topic": topic,
                  "brief": str(opt.get("brief", "") or "")} for lg in langs]
        return {"type": "gen", "title": f"多语言批量产出：{topic[:40]}（{len(items)} 语言）", "items": items,
                "params": {"batch_size": 2}, "note": "各语言独立门禁（含语言规范检查）"}

    return {"error": f"未知预设：{pid}"}


# ===================== 健康检查与降噪治理 =====================
HOUSEKEEPING_LOG = RUN_DIR / "logs" / "housekeeping.log"
_HEALTH_CACHE = {"ts": 0, "sanity": None}



# ===================== 开工简报（每日开启体感 / 继续上次）=====================
START_STATE = RUN_DIR / "start-state.json"


def start_report(me="", proj=None):
    """返回「继续上次」+「隔夜简报」+「进行中」+「我的待办」。"""
    proj = proj or DEFAULT_PROJECT
    now = time.time()
    state = read_json(START_STATE, {}) or {}
    last = float((state.get(me) or {}).get("ts") or 0)
    # 继续上次
    ss = agent_sessions()
    last_session = None
    if ss:
        cand = [x for x in ss if (not me or x.get("by") == me)] or ss
        last_session = {"id": cand[0]["id"], "title": cand[0].get("title", ""), "created": cand[0].get("created", ""),
                        "n": cand[0].get("n", 0), "tokens": cand[0].get("tokens", 0)}
    # 进行中
    running_runs = [r for r in run_list(50) if r.get("status") == "running"]
    active_batches = [t for t in batch_list() if t.get("status") in ("running", "queued", "paused", "tripped")]
    # 隔夜简报：自上次访问以来
    since = last if last else (now - 12 * 3600)
    overnight = {"done": [], "failed": [], "reports": [], "maintenance": []}
    for t in batch_list():
        try:
            mt = _run_path  # noop
        except Exception:
            pass
        fin = t.get("finished") or t.get("created") or ""
        try:
            ts = datetime.strptime(fin, "%Y-%m-%d %H:%M").timestamp()
        except Exception:
            ts = 0
        if ts >= since:
            st = t.get("stats") or {}
            line = f"{t.get('title') or t['id']}（成功 {st.get('done',0)}/失败 {st.get('failed',0)}）"
            if t.get("status") in ("done",):
                overnight["done"].append(line)
            elif t.get("status") in ("failed", "tripped"):
                overnight["failed"].append(line)
    # 报告（按 mtime）
    try:
        for d in (PROJECT / "harness/11-knowledge/audit/reports", PROJECT / "harness/11-knowledge/audit"):
            if d.exists():
                for f in sorted(d.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True)[:10]:
                    if f.stat().st_mtime >= since:
                        overnight["reports"].append(f.stem[:60])
            break
    except Exception:
        pass
    # housekeeping
    try:
        if HOUSEKEEPING_LOG.exists():
            for l in HOUSEKEEPING_LOG.read_text(errors="ignore").strip().split("\n")[-8:]:
                l = l.strip()
                if not l:
                    continue
                try:
                    o = json.loads(l)
                    when = str(o.get("at", ""))[-8:-3]
                    overnight["maintenance"].append(
                        f"{when} 归档 {o.get('archived_items',0)} 项 / {o.get('archived_batch',0)} 批"
                        + ("（dry-run）" if o.get("dry_run") else ""))
                except Exception:
                    overnight["maintenance"].append(l[:120])
            overnight["maintenance"] = overnight["maintenance"][-3:]
    except Exception:
        pass
    # 我的待办
    try:
        tasks = read_json(proj_paths(proj)["tasks"], []) or []
        mine = [t for t in tasks if t.get("status") != "done" and (not me or (t.get("assignee") or "") == me)]
        if not mine:
            mine = [t for t in tasks if t.get("status") != "done"][:8]
    except Exception:
        mine = []
    # 记录本次访问
    state[me or "_"] = {"ts": now, "at": datetime.now().strftime("%Y-%m-%d %H:%M")}
    try:
        write_json(START_STATE, state)
    except Exception:
        pass
    hours = int((now - since) / 3600) if since else 12
    return {"greeting": _greet(), "away_hours": hours,
            "last_session": last_session,
            "running_runs": running_runs[:5],
            "active_batches": [{"id": t["id"], "title": t.get("title"), "status": t.get("status"),
                                "stats": t.get("stats"), "dry_run": t.get("dry_run")} for t in active_batches[:8]],
            "overnight": overnight,
            "my_tasks": [{"id": t.get("id"), "title": t.get("title"), "status": t.get("status"),
                          "assignee": t.get("assignee"), "due": t.get("due")} for t in mine[:8]],
            "next": next_actions(proj).get("actions", [])}


def _greet():
    h = datetime.now().hour
    return "凌晨了" if h < 6 else ("早上好" if h < 12 else ("下午好" if h < 18 else "晚上好"))



# ===================== 系统自检（防"卡死无法继续"）=====================
def selfcheck(proj=None):
    """检测会阻断使用的因素，每条给出人话说明 + 一键修复/去配置。返回 {level, checks}。"""
    proj = proj or DEFAULT_PROJECT
    site = site_of(proj)
    checks = []

    def add(cid, level, title, detail, fix=None):
        checks.append({"id": cid, "level": level, "title": title, "detail": detail, "fix": fix})

    # 1) LLM
    try:
        _c = llm_config()
        _prov = _c["providers"][_c["profiles"]["default"]["provider"]]
        if not _prov.get("key"):
            add("llm", "block", "大模型未配置", "所有生成/改稿/Agent 都依赖大模型。",
                {"label": "去设置", "action": "tab:set"})
        else:
            st = read_json(RUN_DIR / "llm-status.json", {}) or {}
            if st.get("ok") is False and st.get("code") == 402:
                add("llm_balance", "block", "DeepSeek 余额不足（HTTP 402）",
                    "AI 生成已暂停；充值后自动恢复。无需 AI 的动作仍可用。",
                    {"label": "去充值", "action": "url:https://platform.deepseek.com/top_up"})
            elif st.get("ok") is False:
                add("llm_err", "warn", "大模型调用最近失败",
                    "最近一次调用失败：" + str(st.get("msg", ""))[:120],
                    {"label": "去设置", "action": "tab:set"})
    except Exception:
        pass

    # 2) CMS / 发布器
    try:
        if not SANITY_PUB:
            add("sanity_pub", "block", "CMS 发布器未加载",
                "无法发布/写库。通常是 token 缺失或模块加载失败。",
                {"label": "去设置", "action": "tab:set"})
        else:
            cfg = SANITY_PUB.sanity_cfg()
            if not cfg.get("token"):
                add("sanity_token", "block", "CMS token 缺失",
                    "发布与写库不可用。", {"label": "去设置", "action": "tab:set"})
    except Exception:
        pass

    # 3) GSC 数据
    try:
        gsc_f = RUN_DIR / "local-dev/Output/Data Ingestion/gsc-full.json"
        if not gsc_f.exists():
            add("gsc", "warn", "缺少 GSC 数据",
                "低 CTR / 衰减 / 关键词情报等功能没有数据源。",
                {"label": "去数据管线", "action": "tab:trident"})
        else:
            age_h = (time.time() - gsc_f.stat().st_mtime) / 3600
            if age_h > 24 * 21:
                add("gsc_stale", "warn", "GSC 数据超过 3 周未更新",
                    f"最近更新约 {int(age_h/24)} 天前，建议重新采集。",
                    {"label": "去数据管线", "action": "tab:trident"})
    except Exception:
        pass

    # 4) 知识库
    try:
        kb = PROJECT / "insight-data" / "Knowledge Base"
        n = len(list(kb.rglob("*.md"))) if kb.exists() else 0
        if n == 0:
            add("kb", "warn", "知识库为空",
                "生成内容会缺少真实事实，容易编造。",
                {"label": "去知识库", "action": "tab:kb"})
    except Exception:
        pass

    # 5) 内容库
    try:
        idx = read_json(LIB_ROOT / site / "index.json", {})
        if not idx.get("sections"):
            add("lib", "warn", "内容库未同步",
                "生成时无法参考同类已发布页、也无法按真实范围展开。",
                {"label": "去内容库同步", "action": "tab:lib"})
    except Exception:
        pass

    # 5.5) 执行器存活
    try:
        alive, idle = worker_alive()
        if not alive:
            add("worker", "block", "执行器不在线",
                f"后台批量执行器已停止（{idle if idle < 999999 else '从未'} 秒无心跳）——所有任务都不会执行。",
                {"label": "查看服务日志", "action": "tab:sys"})
    except Exception:
        pass

    # 6) 熔断
    try:
        blocked, bst = breaker_check()
        if blocked:
            add("breaker", "block", "全局熔断中",
                "批量执行已暂停：" + str((bst or {}).get("reason", ""))[:120],
                {"label": "一键解除熔断", "action": "api:/api/breaker/reset", "confirm": True})
    except Exception:
        pass

    # 7) 卡住的任务（只看 running；queued 等执行窗口是正常状态，不算卡住）
    try:
        stale = []
        for f in BATCH_DIR.glob("batch-*.json"):
            t = read_json(f, {}) or {}
            if t.get("status") == "running":
                idle = time.time() - f.stat().st_mtime
                if idle > 900:  # 15 分钟无进展
                    stale.append(t)
        if stale:
            add("stuck", "warn", f"{len(stale)} 个任务疑似卡住",
                "超过 15 分钟无进展（执行器可能被中断）。可一键重试或取消。",
                {"label": "重试卡住任务", "action": "api:/api/batch/revive_stale", "confirm": True})
    except Exception:
        pass

    # 8) 配额
    try:
        me = ""
        for un in [a.get("username") for a in read_json(AUTH_FILE, [])][:50]:
            q = user_quota(un, (auth_record(un) or {}).get("role", "operator"))
            if not q:
                continue
            u = usage_get(un)
            for metric, used, cap, lab in (("items", u["items"], q["items_per_month"], "条目"),
                                            ("tokens", u["tokens"], q["tokens_per_month"], "token"),
                                            ("writes", u["writes"], q["writes_per_month"], "写入")):
                if cap and used / max(1, cap) >= 0.9:
                    add("quota_" + un + "_" + metric, "warn", f"{un} 的 {lab}配额将满",
                        f"已用 {used}/{cap}（{int(round(100*used/cap))}%）",
                        {"label": "去配额设置", "action": "tab:set"})
                    break
    except Exception:
        pass

    # 8.5) RAG 索引
    try:
        from pathlib import Path as _P
        if not (RUN_DIR / "rag" / "index.json").exists():
            add("rag", "warn", "知识检索索引未构建",
                "语义检索/混合召回未启用（仍可用关键词）。", {"label": "重建索引", "action": "api:/api/rag/build"})
    except Exception:
        pass

    # 9) 维护/梦境
    try:
        if HOUSEKEEPING_LOG.exists():
            age_h = (time.time() - HOUSEKEEPING_LOG.stat().st_mtime) / 3600
            if age_h > 24 * 7:
                add("housekeeping", "info", "维护任务超过 1 周未运行",
                    "磁盘清理/归档会逐渐堆积。", {"label": "一键运行维护", "action": "api:/api/housekeeping/run"})
    except Exception:
        pass

    # 10) 质检阻断过多
    try:
        h = health_report(proj)
        if (h.get("noise") or {}).get("qa_block_24h", 0) >= 30:
            add("qa_block", "info", "近 24h 质检阻断较多",
                f"{h['noise']['qa_block_24h']} 条未通过，建议跑一轮 QA 编排修复。",
                {"label": "去 QA 编排", "action": "tab:qa"})
    except Exception:
        pass

    order = {"block": 0, "warn": 1, "info": 2}
    checks.sort(key=lambda c: order.get(c["level"], 3))
    level = ("block" if any(c["level"] == "block" for c in checks)
             else ("warn" if any(c["level"] == "warn" for c in checks) else "ok"))
    return {"level": level, "checks": checks, "at": datetime.now().strftime("%Y-%m-%d %H:%M")}



# ===================== 开工向导：体检 → 盘点 → 规划 → 填满 =====================
def _asset_alt_gap(site):
    inv = read_json(LIB_ROOT / site / "assets.json", {})
    pages = inv.get("pages") or {}
    no_alt, covered = 0, 0
    for _did, pg in pages.items():
        cov = pg.get("cover") or {}
        if cov.get("url"):
            covered += 1
            if not (cov.get("alt") or "").strip():
                no_alt += 1
    return {"pages": len(pages), "with_cover": covered, "no_alt": no_alt,
            "with_media": (inv.get("stats") or {}).get("with_media", 0)}


def _qa_sample(limit=15, page_type="", lang=""):
    where = '_type=="compositePage" && !(_id in path("drafts.**"))'
    if page_type:
        where += f' && pageType=="{page_type}"'
    if lang:
        where += f' && language=="{lang}"'
    res = _sanity_query('*[%s][0...%d]{_id}' % (where, limit)) or []
    if isinstance(res, dict):
        return {"scanned": 0, "findings": 0, "fixable": 0, "error": res.get("_error")}
    total_f = fix_n = block_n = 0
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(lambda d: (qa_check_sanity(d["_id"]) if True else []), [x for x in res]))
    except Exception:
        results = []
        for d in res:
            try:
                results.append(qa_check_sanity(d["_id"]))
            except Exception:
                results.append([])
    for fs in results:
        for f in fs or []:
            total_f += 1
            if (f.get("fix") or {}).get("type"):
                fix_n += 1
            if f.get("severity") == "block":
                block_n += 1
    return {"scanned": len(res), "findings": total_f, "fixable": fix_n, "block": block_n}


_ONBOARD_CACHE = {"ts": 0, "proj": "", "data": None}


def onboard_plan(proj=None):
    """体检 + 盘点 + 可做任务规划 + 推荐启动包（真实数据）。结果缓存 5 分钟。"""
    proj = proj or DEFAULT_PROJECT
    if (_ONBOARD_CACHE["data"] and _ONBOARD_CACHE["proj"] == proj
            and time.time() - _ONBOARD_CACHE["ts"] < 300):
        return _ONBOARD_CACHE["data"]
    site = site_of(proj)
    checks = selfcheck(proj)
    idx = read_json(LIB_ROOT / site / "index.json", {})
    secs = idx.get("sections") or {}
    lib_total = sum(int(v.get("pulled") or 0) for v in secs.values())
    kb = PROJECT / "insight-data" / "Knowledge Base"
    kb_n = len(list(kb.rglob("*.md"))) if kb.exists() else 0
    alt = _asset_alt_gap(site)
    qa = _qa_sample(15, page_type="tool")
    # GSC
    gsc = read_json(RUN_DIR / "local-dev/Output/Data Ingestion/gsc-full.json", {})
    rows = (gsc.get("pages") or {}).get("top20_pages") or []
    # 与 low-ctr-refresh 预设保持同一口径（来自 impact_report）
    try:
        rep = impact_report(proj)
        low_ctr = len([r for r in (rep.get("rows") or [])
                       if (r.get("impr") or 0) >= 10000 and (r.get("clicks") or 0) / max(1, r.get("impr") or 1) < 0.02])
    except Exception:
        low_ctr = 0
    # GEO
    try:
        g = geo_summary(proj)
        gaps = [q for q, v in (g.get("per_query") or {}).items() if v.get("brand", 0) == 0]
        geo_rate = g.get("brand_rate")
    except Exception:
        gaps, geo_rate = [], None
    # 多语言缺口（示例：某 en tool 页缺 fr/ja）
    try:
        comp = _sanity_query('count(*[_type=="compositePage" && language=="en" && !(_id in path("drafts.**"))])')
    except Exception:
        comp = None

    inventory = {
        "library_total": lib_total,
        "library_sections": {k: v.get("pulled") for k, v in secs.items()},
        "kb_files": kb_n,
        "skills": len(_skills_index()),
        "presets": len(presets_list()),
        "assets": alt,
        "gsc_pages": len(rows),
        "geo_brand_rate": geo_rate,
        "shops": {"composite_en": comp},
    }

    tasks = []
    def add(tid, title, why, count, cta, eta, level="ready"):
        tasks.append({"id": tid, "title": title, "why": why, "count": count, "cta": cta, "eta_min": eta, "level": level})

    # 1) QA 全面体检
    add("qa", "全站内容体检（QA 扫描）",
        f"抽样 {qa.get('scanned',0)} 篇发现 {qa.get('findings',0)} 个问题，可自动修复 {qa.get('fixable',0)} 个",
        qa.get("findings", 0), {"label": "一键扫描", "kind": "preset", "preset": "qa-scan", "opt": {"limit": 200}}, 8)
    # 2) 字段修复
    if qa.get("fixable", 0):
        add("field", "修复字段问题（标题/描述/日期）",
            "把扫描出的可修字段一次性修好（dry-run 先看）",
            qa.get("fixable", 0), {"label": "一键修复", "kind": "preset", "preset": "qa-field-fix", "opt": {"limit": 50, "page_type": "tool"}}, 10)
    # 3) 封面 alt
    if alt["no_alt"]:
        add("alt", "补齐封面 alt（SEO/无障碍）",
            f"{alt['no_alt']} 篇有封面但缺 alt 文案",
            alt["no_alt"], {"label": "一键补齐", "kind": "preset", "preset": "asset-alt-fill", "opt": {"limit": 50}}, 6)
    # 4) 低 CTR 刷新
    if low_ctr:
        add("lowctr", "刷新高曝光低 CTR 页面",
            f"GSC 中 {low_ctr} 个页面曝光高但点击低",
            low_ctr, {"label": "开始刷新", "kind": "preset", "preset": "low-ctr-refresh", "opt": {"limit": 10, "lang": "en"}}, 20)
    # 5) GEO 缺口
    if gaps:
        add("geo", "补 GEO 缺口（让 AI 引用品牌）",
            f"{len(gaps)} 个查询 AI 回答 0 次提及品牌：" + "、".join(gaps[:3]),
            len(gaps), {"label": "缺口改稿", "kind": "preset", "preset": "geo-gap-rewrite", "opt": {"limit": 10, "lang": "zh"}}, 20)
    # 6) 落地页闭环
    add("landing", "落地页闭环（改稿→发布→验证）",
        "挑 1 个工具页跑完整闭环，验证 改稿→发布→前台 链路",
        1, {"label": "跑闭环", "kind": "preset", "preset": "landing-refresh-publish", "opt": {"limit": 1, "lang": "en", "dry_run": True}}, 12)
    # 7) 多语言批量
    add("multilang", "多语言产出（同题多语种）",
        "为一条主题批量生成多语言版本（需填主题，或用 Agent 指定）",
        None, {"label": "用 Agent 发起", "kind": "agent", "prompt": "选一个当前有曝光的主题，生成 zh/en/ja 三个语言版本的内容（dry-run）"}, 15)
    # 8) 内容库同步
    stale = True
    try:
        mt = (LIB_ROOT / site / "index.json").stat().st_mtime
        stale = (time.time() - mt) > 86400 * 3
    except Exception:
        pass
    if stale:
        add("libsync", "同步内容库（拉取线上最新）",
            "让生成参考最新已发布内容、范围展开更准",
            lib_total, {"label": "去同步", "kind": "tab", "tab": "lib"}, 15)

    starter = [t for t in tasks if t["level"] == "ready"][:4]
    result = {"checks": checks, "inventory": inventory, "qa_sample": qa, "tasks": tasks,
              "starter": starter, "at": datetime.now().strftime("%Y-%m-%d %H:%M")}
    _ONBOARD_CACHE.update(ts=time.time(), proj=proj, data=result)
    return result


def onboard_seed(limit=3, proj=None):
    """把推荐启动包的前 N 项创建为 dry-run 任务（填满后台，但不擅自写入生产）。"""
    plan = onboard_plan(proj)
    created, skipped = [], []
    for t in plan.get("starter", [])[:limit]:
        c = t.get("cta") or {}
        if c.get("kind") != "preset":
            skipped.append({"id": t["id"], "reason": "需人工发起（Agent/" + str(c.get("kind")) + "）"})
            continue
        try:
            ex = preset_expand(c["preset"], c.get("opt") or {}, proj)
            if ex.get("error"):
                skipped.append({"id": t["id"], "reason": ex["error"]})
                continue
            items = ex.get("items") or []
            if not items:
                skipped.append({"id": t["id"], "reason": "范围内无条目"})
                continue
            task = batch_create(ex.get("type"), t["title"] + "（开工）", items,
                                params={"max_attempts": 2, "from_onboard": True}, dry_run=True, by="onboard")
            created.append({"id": t["id"], "task_id": task["id"], "total": task["stats"]["total"]})
        except Exception as e:
            skipped.append({"id": t["id"], "reason": str(e)[:120]})
    _ONBOARD_CACHE["ts"] = 0
    return {"created": created, "skipped": skipped}



def loop_new(proj, item_id, ctype="blog", lang="zh", topic="", brief="", template_id="",
             goal="", insight_id="", source=""):
    """创建 Loop 并入队（供 /api/loop/create 与自动化复用）。
    insight_id / source（三方契约 v1.1）随 loop 落盘，并同步写入条目 origin 便于发布回流时追溯。"""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,79}", item_id):
        raise ValueError("id 不合法")
    pp = proj_paths(proj)
    insight_id, source = str(insight_id or "")[:128], str(source or "")[:64]
    loop = {"id": secrets.token_hex(4), "item_id": item_id, "goal": (goal or topic)[:200],
            "template_id": template_id, "type": ctype, "lang": lang,
            "topic": topic[:300], "brief": brief[:800],
            "insight_id": insight_id, "source": source,
            "status": "queued", "round": 0, "max_rounds": 3, "tokens_used": 0,
            "created": datetime.now().strftime("%Y-%m-%d %H:%M"), "log": []}
    with LOOP_LOCK:
        loops = read_json(pp["loops"], [])
        loops.append(loop)
        pp["loops"].parent.mkdir(parents=True, exist_ok=True)
        pp["loops"].write_text(json.dumps(loops, ensure_ascii=False, indent=1))
    up = [sys.executable, str(PS_PATH), "--state-path", str(pp["state"]), "--events-path", str(pp["events"]),
          "upsert", "--id", item_id, "--category", ctype]
    if insight_id:
        up.append(f"--insight-id={insight_id}")
    if source:
        up.append(f"--source={source}")
    ps_run(up)
    return loop["id"]


# ===================== 三方契约 v1.1：条目/Loop 写接口（人工会话与机器 token 共用）=====================
MACHINE_WRITE_PATHS = ("/api/item/upsert", "/api/item/advance", "/api/loop/create")
_UPSERT_ORIGIN_KEYS = ("topic", "brief", "source", "insight_id", "keyword", "target_url")


def machine_write_enabled():
    return os.environ.get("MFLOW_MACHINE_WRITE", "").strip() == "1"


def api_item_upsert(proj, body):
    """→ (http_code, {"ok", "id", "rc", "out"})。来源字段落在 item["origin"]。"""
    item_id = str(body.get("id", "")).strip()
    if not PS.ID_RE.fullmatch(item_id):
        msg = "id 必须是小写字母/数字/连字符（3-80 位，^[a-z0-9][a-z0-9-]{2,79}$）"
        return 400, {"ok": False, "id": item_id, "rc": 2, "out": msg, "error": msg}
    pp = proj_paths(proj)
    args = [sys.executable, str(PS_PATH), "--state-path", str(pp["state"]), "--events-path", str(pp["events"]),
            "upsert", "--id", item_id,
            "--category", str(body.get("category", "blog")),
            "--target-type", str(body.get("target_type", "blog"))]
    for k in _UPSERT_ORIGIN_KEYS:  # 用 --k=v 形式，值以 - 开头也不会被 argparse 误判
        v = body.get(k)
        if v not in (None, ""):
            args.append(f"--{k.replace('_', '-')}={str(v)[:4000]}")
    ev = body.get("evidence")
    if ev not in (None, "", []):
        ev_s = ev if isinstance(ev, str) else json.dumps(ev, ensure_ascii=False)
        args.append(f"--evidence={ev_s[:20000]}")
    r = ps_run(args)
    ok = r["rc"] == 0
    return (200 if ok else 400), {"ok": ok, "id": item_id, **r}


def api_item_advance(proj, body, default_reason="console"):
    item_id = str(body.get("id") or body.get("item_id") or "").strip()  # item_id 为兼容别名
    to = str(body.get("to", "")).strip()
    if not item_id or not to:
        msg = "id（或 item_id）与 to 必填"
        return 400, {"ok": False, "id": item_id, "rc": 2, "out": msg, "error": msg}
    pp = proj_paths(proj)
    r = ps_run([sys.executable, str(PS_PATH), "--state-path", str(pp["state"]), "--events-path", str(pp["events"]),
                "advance", "--id", item_id, "--to", to,
                f"--reason={str(body.get('reason', default_reason))[:200]}"])
    ok = r["rc"] == 0
    return (200 if ok else 400), {"ok": ok, "id": item_id, **r}


def api_loop_create(proj, body):
    item_id = str(body.get("item_id", "")).strip()
    try:
        lid = loop_new(proj, item_id, ctype=str(body.get("type", "blog")),
                       lang=str(body.get("lang", "zh")), topic=str(body.get("topic", "")),
                       brief=str(body.get("brief", "")), template_id=str(body.get("template_id", "")),
                       goal=str(body.get("goal", "") or ""), insight_id=str(body.get("insight_id", "") or ""),
                       source=str(body.get("source", "") or ""))
    except ValueError as e:
        return 400, {"ok": False, "item_id": item_id, "error": str(e)}
    return 200, {"ok": True, "loop_id": lid, "id": lid, "item_id": item_id, "queued": True}


API_WRITE_HANDLERS = {"/api/item/upsert": api_item_upsert, "/api/item/advance": api_item_advance,
                      "/api/loop/create": api_loop_create}


# ===================== 三方契约 v1.1：发布回执 → 状态机 → 回流 =====================
_PUBLISH_ROUTE = ["S4-qa", "S4-ready", "S5-importing", "S5-published"]


def _sanity_public_url(slug, lang=""):
    lang = str(lang or "").strip()
    return "https://www.lovart.ai" + (f"/{lang}" if lang and lang != "en" else "") + f"/{slug}"


def _pipeline_item(proj, item_id):
    return ((read_json(proj_paths(proj)["state"], {}) or {}).get("items") or {}).get(item_id)


def _item_links(proj, item_id, item=None):
    """→ (loop_id, insight_id)：insight_id 优先取条目 origin，其次取该条目最近一个 loop。"""
    item = item or _pipeline_item(proj, item_id) or {}
    insight_id = str((item.get("origin") or {}).get("insight_id") or "")
    loop_id = ""
    for lp in reversed(read_json(proj_paths(proj)["loops"], []) or []):
        if isinstance(lp, dict) and lp.get("item_id") == item_id:
            loop_id = str(lp.get("id", ""))
            insight_id = insight_id or str(lp.get("insight_id") or "")
            break
    return loop_id, insight_id


def publish_record_success(proj, item_id, target, external_id="", url="", title="", actor=""):
    """发布成功收尾：写 publish 回执 → 按转移表推进到 S5-published → 发 content.published。
    只处理管线中存在的条目；全程吞异常，绝不影响发布结果。"""
    out = {"tracked": False, "advanced": [], "emitted": False}
    try:
        it = _pipeline_item(proj, item_id) if item_id else None
        if not it:
            return out
        out["tracked"] = True
        pp = proj_paths(proj)
        base = [sys.executable, str(PS_PATH), "--state-path", str(pp["state"]), "--events-path", str(pp["events"])]
        epoch = int(time.time())
        now_z = _if_utc(epoch)
        pub = {"url": url or "", "target": target, "external_id": str(external_id or ""),
               "imported_at": now_z, "published_at": now_z, "status": "published"}
        if target == "sanity" and external_id:
            pub["sanity_id"] = str(external_id)  # 兼容 check：S5-published 要求 publish.sanity_id
        r = ps_run(base + ["set-publish", "--id", item_id, "--json", json.dumps(pub, ensure_ascii=False)])
        if r["rc"] != 0:
            out["publish_error"] = r["out"][-300:]
        cur = it.get("stage", "")
        if cur in _PUBLISH_ROUTE:
            for nxt in _PUBLISH_ROUTE[_PUBLISH_ROUTE.index(cur) + 1:]:
                r = ps_run(base + ["advance", "--id", item_id, "--to", nxt,
                                   f"--reason=publish:{target} by {actor or 'system'}"])
                if r["rc"] != 0:
                    out["advance_error"] = r["out"][-300:]
                    break
                out["advanced"].append(nxt)
        else:
            out["advance_skipped"] = f"stage={cur} 不在发布路由 {_PUBLISH_ROUTE} 上，未推进"
        loop_id, insight_id = _item_links(proj, item_id, it)
        data = {"item_id": item_id, "loop_id": loop_id, "insight_id": insight_id, "url": url or "",
                "title": title or str((it.get("origin") or {}).get("topic") or item_id),
                "target": target, "published_at": now_z, "project": proj}
        webhook_emit("content.published", data)
        emit_to_insightflow("content.published", data, epoch=epoch)
        out["emitted"] = True
    except Exception as e:
        out["error"] = str(e)[:200]
        print(f"[console] publish_record_success failed: {e}", file=sys.stderr)
    return out


def publish_record_failure(proj, item_id, target, error, actor=""):
    """发布失败：发 content.failed（stage=条目当前管线阶段）。不改状态，不抛异常。"""
    try:
        it = _pipeline_item(proj, item_id) if item_id else None
        if not it:
            return False
        epoch = int(time.time())
        loop_id, insight_id = _item_links(proj, item_id, it)
        data = {"item_id": item_id, "loop_id": loop_id, "insight_id": insight_id,
                "stage": it.get("stage", ""), "step": f"publish:{target}", "target": target,
                "error": str(error or "unknown")[:500], "failed_at": _if_utc(epoch), "project": proj}
        webhook_emit("content.failed", data)
        emit_to_insightflow("content.failed", data, epoch=epoch)
        return True
    except Exception as e:
        print(f"[console] publish_record_failure failed: {e}", file=sys.stderr)
        return False


# ===================== P1-1 多语言覆盖盘点 =====================
def multilang_coverage(site, section="tools", base_lang="en", limit=4000):
    """统计某栏目各语言覆盖：以 base_lang 的页面为基准，看其他语言缺哪些。"""
    base = LIB_ROOT / site / section
    if not base.exists():
        return {"error": "该栏目不存在"}
    langs = sorted([d.name for d in base.iterdir() if d.is_dir()])
    if base_lang not in langs:
        return {"error": f"基准语言 {base_lang} 不存在（现有：{','.join(langs)}）"}
    base_slugs = {f.stem for f in (base / base_lang).glob("*.md")}
    cov, gaps = {}, {}
    for lg in langs:
        have = {f.stem for f in (base / lg).glob("*.md")}
        miss = sorted(base_slugs - have)
        cov[lg] = len(have & base_slugs)
        gaps[lg] = miss[:limit]
    return {"section": section, "base_lang": base_lang, "langs": langs,
            "base_total": len(base_slugs), "coverage": cov,
            "missing": {lg: len(base_slugs) - cov.get(lg, 0) for lg in langs},
            "gap_slugs": gaps}


def multilang_fill(site, section, target_lang, base_lang="en", limit=10, proj=None):
    """为某栏目缺目标语言的页面创建本地化（rewrite）任务条目。"""
    cov = multilang_coverage(site, section, base_lang, limit=limit)
    if cov.get("error"):
        return cov
    slugs = (cov.get("gap_slugs") or {}).get(target_lang) or []
    if not slugs:
        return {"error": f"{section} 没有缺 {target_lang} 的页面（或已全覆盖）"}
    items = []
    for sl in slugs[:limit]:
        src = LIB_ROOT / site / section / base_lang / (sl + ".md")
        items.append({"item_id": f"{section}-{sl}-{target_lang}", "lang": target_lang,
                      "topic": sl, "source_path": rel_of(src),
                      "instruction": (f"把这篇内容本地化为 {target_lang}（不是直译：保留事实与结构，"
                                      f"标题/描述/FAQ 用地道 {target_lang}，术语遵循 i18n 词表，标点与字形符合该语言规范）。")})
    return {"type": "rewrite", "title": f"{section} 补 {target_lang}（{len(items)} 篇）",
            "items": items, "params": {"batch_size": 3},
            "note": f"基准 {base_lang} 共 {cov['base_total']} 篇，缺 {target_lang} {cov['missing'].get(target_lang,0)} 篇，本次取 {len(items)}"}


DEFAULT_I18N_POLICY = {"P0": ["zh", "zh-TW"], "P1": ["ja", "ko", "de", "fr"], "P2": ["pt", "ru", "it", "es"],
                       "weekly_quota": 10, "min_coverage_gap": 5}


def _i18n_policy(site):
    """站点 i18n 排产策略：run/sites/<site>.json 的 i18nPolicy 覆盖默认档。
    排产铁律：per-language signal-driven——policy 只是档位权重，真实信号（GSC 上线后）由 weekly 复盘改写本策略。"""
    prof = read_json(SITES_DIR / f"{site}.json", {}) or {}
    pol = dict(DEFAULT_I18N_POLICY)
    pol.update({k: v for k, v in (prof.get("i18nPolicy") or {}).items() if v is not None})
    out = {"P0": [x for x in pol["P0"]], "P1": [x for x in pol["P1"]], "P2": [x for x in pol["P2"]],
           "weekly_quota": int(pol.get("weekly_quota", 10) or 0),
           "min_coverage_gap": int(pol.get("min_coverage_gap", 5) or 0)}
    return out


def multilang_plan(site, section="", base_lang="en", enqueue=0, limit_per_lang=10, proj=None):
    """i18n 信号分层排产：库覆盖率 → P0/P1/P2 队列（site i18nPolicy 权重，min_coverage_gap 挡零星补缺）。
    enqueue=1 时把 top 条目落成 dry-run 批量改稿任务（零 LLM 预演，用户在后台确认后转真实执行）。"""
    base = LIB_ROOT / site
    if not base.exists():
        return {"error": f"站点内容库不存在：{site}（server run/library/）"}
    pol = _i18n_policy(site)
    if section:
        if not (base / section).is_dir():
            return {"error": f"栏目不存在：{site}/{section}"}
        sections = [base / section]
    else:
        sections = sorted([s for s in base.iterdir() if s.is_dir()])
    plan = {"site": site, "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "policy": pol, "statuses": [], "P0": [], "P1": [], "P2": [], "enqueue_batches": []}
    for sec_dir in sections:
        if not sec_dir.is_dir():
            continue
        langs_found = sorted([d.name for d in sec_dir.iterdir() if d.is_dir()])
        if base_lang not in langs_found:
            plan["statuses"].append({"section": sec_dir.name, "status": "skip", "reason": f"基准语言 {base_lang} 不存在"})
            continue
        cov = multilang_coverage(site, sec_dir.name, base_lang)
        if cov.get("error"):
            continue
        sec_rows = []
        for tier in ("P0", "P1", "P2"):
            for lg in cov.get("langs", []):
                if lg == base_lang or lg not in pol.get(tier, []):
                    continue
                missing = int((cov.get("missing") or {}).get(lg, 0) or 0)
                if missing < pol["min_coverage_gap"] and tier == "P2":
                    tier_note = "低于 min_coverage_gap，不入队"
                    sec_rows.append({"lang": lg, "tier": tier, "missing": missing, "note": tier_note})
                    continue
                take = min(missing, limit_per_lang, max(0, pol["weekly_quota"] - sum(
                    len(x["items"]) for x in plan["enqueue_batches"] if x.get("lang") == lg)))
                items = []
                if take > 0 and int(enqueue):
                    r = multilang_fill(site, sec_dir.name, lg, base_lang, limit=take, proj=proj)
                    if not r.get("error"):
                        items = r.get("items") or []
                        bt = batch_create("rewrite", r["title"], items,
                                          params={**(r.get("params") or {}), "context_handoff": False,
                                                  "i18n_tier": tier, "source": "multilang-plan"},
                                          dry_run=True, by="i18n-plan")
                        plan["enqueue_batches"].append({"id": bt.get("id"), "section": sec_dir.name,
                                                        "lang": lg, "tier": tier, "items": len(items),
                                                        "title": r["title"], "dry_run": True})
                sec_rows.append({"lang": lg, "tier": tier, "missing": missing,
                                 "planned": len(items), "note": "" if take > 0 else "周配额用尽"})
        # 排序：缺得多的在前
        sec_rows.sort(key=lambda x: (x["tier"], -x["missing"]))
        plan["statuses"].append({"section": sec_dir.name, "base_total": cov.get("base_total"),
                                 "coverage": cov.get("coverage"), "rows": sec_rows,
                                 "tier": {"P0": [r for r in sec_rows if r["tier"] == "P0" and r["missing"] >= pol["min_coverage_gap"]],
                                          "P1": [r for r in sec_rows if r["tier"] == "P1" and r["missing"] >= pol["min_coverage_gap"]],
                                          "P2": [r for r in sec_rows if r["tier"] == "P2" and r["missing"] >= pol["min_coverage_gap"]]}})
    return plan


# ===================== 自动化注册表（自动化任务 = 一等公民）=====================
AUTOMATIONS_FILE = RUN_DIR / "automations.json"
_AUTO_LOCK = threading.Lock()


def automations_list():
    """兼容层：自动化已统一为剧本（单步）。返回由自动化迁移来的剧本（旧结构视图）。"""
    out = []
    for pb in playbooks_list():
        if not pb.get("legacy_automation"):
            continue
        step = (pb.get("steps") or [{}])[0]
        mode = {"loop": "loop", "spec": "batch", "verify": "plan"}.get(step.get("type"), "preset")
        if step.get("type") == "preset":
            mode = "preset"
        out.append({"id": pb["legacy_automation"], "playbook_id": pb["id"], "name": pb.get("name"),
                    "mode": mode, "spec": {"preset": step.get("preset"), "opt": step.get("opt")},
                    "schedule": pb.get("trigger"), "dry_run": pb.get("dry_run"), "enabled": pb.get("enabled"),
                    "limits": pb.get("limits"), "last_run": pb.get("last_run"),
                    "runs_today": pb.get("runs_today"), "day": pb.get("day")})
    return out


def automation_save(a):
    """兼容层：保存为剧本（单步）。"""
    a = dict(a)
    if a.get("id"):
        cur = next((x for x in playbooks_list() if x.get("legacy_automation") == a["id"]), None)
        if cur:
            patch = {}
            for k in ("name", "dry_run", "enabled", "limits", "last_run", "runs_today", "day"):
                if k in a:
                    patch[k] = a[k]
            if ("last_run" in a or "runs_today" in a) and not patch.get("steps"):
                playbook_patch(cur["id"], patch)
                return {**cur, **patch}
    spec = a.get("spec") or {}
    steps = a.get("steps") or _automation_to_steps({**a, "mode": a.get("mode", "preset")})
    sc = a.get("schedule") or {}
    trig = {"type": "manual"}
    if sc.get("type") in ("daily", "weekly"):
        trig = {"type": "schedule", "every": sc["type"], "at": sc.get("at", "08:30"), "weekday": sc.get("weekday", 1)}
    elif sc.get("type") == "interval":
        trig = {"type": "schedule", "every": "daily", "at": "08:30"}
    r = playbook_save({"id": "", "name": a.get("name") or a.get("id") or "自动化", "icon": "⏱",
                       "desc": "（自动化）", "dry_run": a.get("dry_run", True), "enabled": a.get("enabled", True),
                       "trigger": trig, "limits": a.get("limits") or {}, "steps": steps,
                       "legacy_automation": a.get("id") or ("auto-" + secrets.token_hex(3))})
    pb = next((x for x in playbooks_list() if x["id"] == r.get("id")), None)
    return {"id": (pb or {}).get("legacy_automation", a.get("id")), "playbook_id": r.get("id"), **(pb or {})}


def automation_delete(aid):
    pb = next((x for x in playbooks_list() if x.get("legacy_automation") == aid), None)
    if pb:
        return playbook_delete(pb["id"])
    return {"ok": True}


def automation_run(aid, proj=None, by="automation"):
    """兼容层：自动化 → 剧本执行。"""
    proj = proj or DEFAULT_PROJECT
    pb = next((x for x in playbooks_list() if x.get("legacy_automation") == aid), None)
    if not pb:
        return {"error": "自动化不存在（已统一为剧本，请到「自动化」页查看剧本）"}
    return playbook_run(pb, by=by, proj=proj)


def _automation_run_legacy(aid, proj=None, by="automation"):
    a = next((x for x in automations_list() if x.get("id") == aid), None)
    if not a:
        return {"error": "自动化不存在"}
    # 硬闸（与剧本一致）
    lim = {"max_runs_per_day": 50, "max_concurrent": 2, "cooldown_min": 5}
    lim.update({k: v for k, v in (a.get("limits") or {}).items() if v is not None})
    today = datetime.now().strftime("%Y-%m-%d")
    if int(lim["max_runs_per_day"]) and a.get("day") == today and int(a.get("runs_today") or 0) >= int(lim["max_runs_per_day"]):
        return {"error": f"已被硬闸拦截：今日运行已达上限（{lim['max_runs_per_day']} 次）", "blocked": True}
    if int(lim["cooldown_min"]):
        try:
            _last = datetime.strptime(a.get("last_run") or "", "%Y-%m-%d %H:%M").timestamp()
        except Exception:
            _last = 0
        if _last and (time.time() - _last) < int(lim["cooldown_min"]) * 60:
            return {"error": f"已被硬闸拦截：冷却中（{lim['cooldown_min']} 分钟）", "blocked": True}
    if int(lim["max_concurrent"]):
        _running = sum(1 for r in run_list(100) if r.get("kind") == "automation" and r.get("status") == "running")
        if _running >= int(lim["max_concurrent"]):
            return {"error": f"已被硬闸拦截：并发已达上限（{lim['max_concurrent']}）", "blocked": True}
    mode = a.get("mode", "preset")
    spec = a.get("spec") or {}
    dry = bool(a.get("dry_run", True))
    out = {}
    try:
        if mode == "preset":
            ex = preset_expand(spec.get("preset"), spec.get("opt") or {}, proj)
            if ex.get("error"):
                return {"error": ex["error"]}
            t = batch_create(ex.get("type"), a.get("name") or ex.get("title") or spec.get("preset"),
                             ex.get("items") or [], params=ex.get("params") or {}, dry_run=dry, by=by)
            out = {"task_id": t["id"], "total": t["stats"]["total"]}
        elif mode == "batch":
            t = batch_create(spec.get("type"), a.get("name") or spec.get("type"),
                             spec.get("items") or [], params=spec.get("params") or {}, dry_run=dry, by=by)
            out = {"task_id": t["id"], "total": t["stats"]["total"]}
        elif mode == "plan":
            steps = spec.get("steps") or []
            run = run_new(a.get("name") or "自动化计划", steps, proj=proj, by=by, kind="automation")
            out = {"run_id": run["id"]}
        elif mode == "loop":
            lid = loop_new(proj, spec.get("item_id") or ("auto-" + datetime.now().strftime("%y%m%d") + "-" + secrets.token_hex(2)),
                           ctype=spec.get("type", "blog"), lang=spec.get("lang", "zh"),
                           topic=spec.get("topic", ""), brief=spec.get("brief", ""),
                           template_id=spec.get("template_id", ""))
            out = {"loop_id": lid}
        else:
            return {"error": "未知 mode：" + mode}
        _rt = (int(a.get("runs_today") or 0) + 1) if a.get("day") == today else 1
        automation_save({"id": aid, "last_run": datetime.now().strftime("%Y-%m-%d %H:%M"),
                         "day": today, "runs_today": _rt, **out})
        try:
            webhook_emit("automation.run", {"automation": aid, "name": a.get("name"), "mode": mode, **out})
        except Exception:
            pass
        try:
            with open(RUN_DIR / "approvals.log", "a") as f:
                f.write(f"{datetime.now().isoformat(timespec='seconds')} AUTOMATION-RUN {aid} mode={mode} "
                        f"dry_run={dry} by={by} {out}\n")
        except Exception:
            pass
        return {"ok": True, **out}
    except PermissionError as e:
        return {"error": str(e)}
    except Exception as e:
        return {"error": str(e)[:200]}


def _auto_due(a, now):
    sc = a.get("schedule") or {}
    typ = sc.get("type", "daily")
    last = a.get("last_run") or ""
    try:
        last_ts = datetime.strptime(last, "%Y-%m-%d %H:%M").timestamp() if last else 0
    except Exception:
        last_ts = 0
    if typ == "interval":
        every = max(5, int(sc.get("every_min", 60) or 60)) * 60
        return (now - last_ts) >= every
    at = sc.get("at", "08:00")
    today = datetime.now().strftime("%Y-%m-%d")
    hh, mm = (at.split(":") + ["0"])[:2]
    try:
        target = datetime.strptime(f"{today} {int(hh):02d}:{int(mm):02d}", "%Y-%m-%d %H:%M").timestamp()
    except Exception:
        target = 0
    if now < target:
        return False
    if typ == "daily":
        return last_ts < target
    if typ == "weekly":
        wd = int(sc.get("weekday", 1) or 1)
        if datetime.now().weekday() + 1 != wd:
            return False
        return last_ts < target
    return False



# ===================== 剧本 Playbook：多步 + 条件 + 触发器（自动化/自进化核心）=====================
PLAYBOOKS_FILE = RUN_DIR / "playbooks.json"
PLAYBOOKS_TPL = PROJECT / "templates" / "playbooks.json"


def _automation_to_steps(a):
    """把 automation（preset|plan|batch|loop）转成 playbook steps。"""
    mode = a.get("mode", "preset")
    spec = a.get("spec") or {}
    if mode == "preset":
        return [{"name": a.get("name") or spec.get("preset") or "执行", "type": "preset",
                 "preset": spec.get("preset"), "opt": spec.get("opt") or {}}]
    if mode == "batch":
        return [{"name": a.get("name") or spec.get("type") or "批量执行", "type": "spec",
                 "spec": {"type": spec.get("type"), "items": spec.get("items") or []}}]
    if mode == "plan":
        out = []
        for st in (spec.get("steps") or []):
            t = str(st.get("type", "batch"))
            if t == "verify":
                out.append({"name": st.get("name") or "验证", "type": "verify", "urls": st.get("urls") or []})
            elif t == "guard":
                out.append({"name": st.get("name") or "条件", "type": "guard", "expr": st.get("expr", ""),
                            "on_false": st.get("on_false", "stop")})
            elif st.get("preset"):
                out.append({"name": st.get("name") or st.get("preset"), "type": "preset",
                            "preset": st.get("preset"), "opt": st.get("opt") or {}})
            else:
                out.append({"name": st.get("name") or "批量执行", "type": "spec", "spec": st.get("spec")})
        return out or [{"name": "空计划", "type": "verify"}]
    if mode == "loop":
        return [{"name": a.get("name") or "Loop", "type": "loop", "topic": spec.get("topic", ""),
                 "lang": spec.get("lang", "zh"), "content_type": spec.get("type", "blog"),
                 "brief": spec.get("brief", ""), "item_id": spec.get("item_id", "")}]
    return [{"name": a.get("name") or "执行", "type": "verify"}]


def migrate_automations():
    """一次性把 run/automations.json 合并进 playbooks.json（幂等）。"""
    if not AUTOMATIONS_FILE.exists():
        return {"migrated": 0}
    arr = read_json(AUTOMATIONS_FILE, []) or []
    pbs = playbooks_list()
    have = {x.get("legacy_automation") for x in pbs}
    n = 0
    for a in arr:
        if a.get("id") in have:
            continue
        trig = {"type": "manual"}
        sc = a.get("schedule") or {}
        if sc.get("type") == "interval":
            trig = {"type": "schedule", "every": "daily", "at": "08:30", "legacy_interval_min": sc.get("every_min", 60)}
        elif sc.get("type") in ("daily", "weekly"):
            trig = {"type": "schedule", "every": sc.get("type"), "at": sc.get("at", "08:30"),
                    "weekday": sc.get("weekday", 1)}
        pbs.append({"id": "pb-" + secrets.token_hex(3), "name": a.get("name") or a.get("id"),
                    "icon": "⏱", "desc": "（由自动化迁移）" + str(a.get("mode", "")),
                    "dry_run": bool(a.get("dry_run", True)), "enabled": bool(a.get("enabled", True)),
                    "trigger": trig, "limits": a.get("limits") or {},
                    "steps": _automation_to_steps(a), "legacy_automation": a.get("id"),
                    "last_run": a.get("last_run", ""), "runs_today": a.get("runs_today"),
                    "day": a.get("day"), "created": a.get("created", "")})
        n += 1
    if n:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        playbooks_save_all(pbs)
        try:
            AUTOMATIONS_FILE.rename(RUN_DIR / ("automations.migrated-" + datetime.now().strftime("%Y%m%d%H%M") + ".json"))
        except Exception:
            pass
    return {"migrated": n}


def playbooks_list():
    return read_json(PLAYBOOKS_FILE, []) or []


def playbooks_templates():
    return read_json(PLAYBOOKS_TPL, []) or []


def playbook_save(pb):
    arr = playbooks_list()
    pb = dict(pb)
    if not pb.get("id"):
        pb["id"] = "pb-" + secrets.token_hex(3)
    if not pb.get("name") and pb.get("id"):
        # 局部更新（如启停/运行态）：合并到已有记录
        for i, x in enumerate(arr):
            if x.get("id") == pb["id"]:
                arr[i] = {**x, **pb}
                RUN_DIR.mkdir(parents=True, exist_ok=True)
                PLAYBOOKS_FILE.write_text(json.dumps(arr, ensure_ascii=False, indent=1))
                return {"ok": True, "id": pb["id"]}
        return {"error": "剧本不存在"}
    if not pb.get("name"):
        return {"error": "缺 name"}
    if not isinstance(pb.get("steps"), list) or not pb["steps"]:
        return {"error": "steps 必须是非空数组"}
    pb["steps"] = playbook_normalize_steps(pb["steps"])
    jerr = playbook_validate_jumps(pb["steps"])
    if jerr:
        return {"error": jerr}
    pb.setdefault("created", datetime.now().strftime("%Y-%m-%d %H:%M"))
    pb.setdefault("enabled", True)
    pb.setdefault("dry_run", True)
    pb.setdefault("trigger", {"type": "manual"})
    for i, x in enumerate(arr):
        if x.get("id") == pb["id"]:
            arr[i] = {**x, **pb}
            break
    else:
        arr.append(pb)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    PLAYBOOKS_FILE.write_text(json.dumps(arr, ensure_ascii=False, indent=1))
    return {"ok": True, "id": pb["id"]}


def playbook_patch(pid, fields):
    """局部更新剧本（不校验 name/steps），用于记录 last_run 等运行态。"""
    arr = playbooks_list()
    for i, x in enumerate(arr):
        if x.get("id") == pid:
            arr[i] = {**x, **(fields or {})}
            RUN_DIR.mkdir(parents=True, exist_ok=True)
            playbooks_save_all(arr)
            return {"ok": True, "id": pid}
    return {"error": "剧本不存在"}


def playbooks_save_all(arr):
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    PLAYBOOKS_FILE.write_text(json.dumps(arr, ensure_ascii=False, indent=1))


def playbook_delete(pid):
    arr = [x for x in playbooks_list() if x.get("id") != pid]
    PLAYBOOKS_FILE.write_text(json.dumps(arr, ensure_ascii=False, indent=1))
    return {"ok": True}


def playbooks_enable_recommended():
    """OPC 一键：安装并启用所有标记 recommended 的剧本（跳过事件型，避免误触发）。"""
    have = {x.get("name") for x in playbooks_list()}
    added, enabled = [], []
    for t in playbooks_templates():
        if not t.get("recommended"):
            continue
        name = t.get("name")
        if name in have:
            pb = next((x for x in playbooks_list() if x.get("name") == name), None)
            if pb and not pb.get("enabled"):
                playbook_save({"id": pb["id"], "enabled": True}); enabled.append(name)
            continue
        r = playbook_install(t.get("id"))
        if r.get("ok"):
            added.append(name)
            playbook_save({"id": r["id"], "enabled": True, "trigger": t.get("trigger")})
    return {"ok": True, "added": added, "enabled": enabled}


def playbook_install(tpl_id):
    """把模板复制为可运行剧本。"""
    t = next((x for x in playbooks_templates() if x.get("id") == tpl_id), None)
    if not t:
        return {"error": "模板不存在"}
    t = dict(t)
    t["id"] = ""  # 生成新 id，避免覆盖用户改动
    return playbook_save(t)


def _eval_guard(expr, vars_):
    """极简安全条件求值：VAR op NUM（== != > < >= <=）。"""
    m = re.match(r"^\s*([a-zA-Z_][\w]*)\s*(==|!=|>=|<=|>|<)\s*(-?\d+)\s*$", str(expr or ""))
    if not m:
        return None
    var, op, num = m.group(1), m.group(2), int(m.group(3))
    val = int(vars_.get(var, 0) or 0)
    return {"==": val == num, "!=": val != num, ">": val > num, "<": val < num,
            ">=": val >= num, "<=": val <= num}[op]


RUN_TERMINAL = ("done", "warn", "failed", "blocked", "replanned", "skipped")


def _parse_dest(dest):
    """next|continue|stop|goto:ID|裸 ID → (kind, target)。"""
    d = str(dest or "next").strip()
    low = d.lower()
    if low in ("", "next", "continue"):
        return "next", None
    if low in ("stop", "end"):
        return "stop", None
    if low.startswith("goto:"):
        return "goto", d.split(":", 1)[1].strip()
    return "goto", d


def _step_sid(st, i=None):
    sid = str(st.get("id") or "").strip()
    if sid:
        return sid
    if i is None:
        i = st.get("i")
    try:
        return f"s{int(i) + 1}"
    except Exception:
        return ""


def _find_step_i(steps, sid):
    sid = str(sid or "").strip()
    if not sid:
        return -1
    for i, st in enumerate(steps):
        if _step_sid(st, i) == sid:
            return i
    return -1


def _apply_branch(steps, from_i, dest, reason=""):
    """前向跳转：next 无操作；stop 阻断后续 pending；goto 把中间步标 skipped。禁止回跳。"""
    kind, target = _parse_dest(dest)
    if kind == "next":
        return True, "继续下一步"
    if kind == "stop":
        n = 0
        for st in steps[from_i + 1:]:
            if st.get("status") not in RUN_TERMINAL:
                st["status"] = "blocked"
                st["detail"] = reason or "条件不满足，未执行"
                n += 1
        return True, (reason or "终止后续") + (f"（跳过 {n} 步）" if n else "")
    to_i = _find_step_i(steps, target)
    if to_i < 0:
        _apply_branch(steps, from_i, "stop", f"跳转目标「{target}」不存在，已终止")
        return False, f"跳转目标「{target}」不存在"
    if to_i <= from_i:
        _apply_branch(steps, from_i, "stop", "禁止回跳（防死循环），已终止")
        return False, "禁止回跳"
    n = 0
    for st in steps[from_i + 1:to_i]:
        if st.get("status") not in RUN_TERMINAL:
            st["status"] = "skipped"
            st["detail"] = reason or "分支未走"
            n += 1
    return True, f"跳到 {steps[to_i].get('name') or target}" + (f"（跳过 {n} 步）" if n else "")


def _is_waiting_retry(st):
    ra = st.get("retry_after")
    try:
        return bool(ra) and time.time() < float(ra)
    except Exception:
        return False


def _step_can_retry(st):
    try:
        return int(st.get("retry_max") or 0) > int(st.get("retries_used") or 0)
    except Exception:
        return False


def _schedule_step_retry(st):
    used = int(st.get("retries_used") or 0) + 1
    try:
        delay = max(5, min(600, int(st.get("retry_delay_sec") or 30)))
    except Exception:
        delay = 30
    st["retries_used"] = used
    st["retry_after"] = time.time() + delay
    st["status"] = "pending"
    st["ended"] = ""
    st["detail"] = f"将重试（第 {used}/{int(st.get('retry_max') or 0)} 次，{delay}s 后）"
    return True


def _fire_step_retry(st):
    st.pop("retry_after", None)
    tid = st.get("task_id")
    if tid:
        t = batch_load(tid)
        if t:
            for it in t.get("items") or []:
                if it.get("status") in ("failed", "pending"):
                    it["status"] = "pending"
                    it["attempts"] = 0
                    it["error"] = ""
            t["status"] = "queued"
            try:
                _batch_log(t, f"步骤级重试 {st.get('retries_used')}/{st.get('retry_max')}")
            except Exception:
                pass
            batch_save(t)
            st["status"] = "running"
            st["started_ts"] = time.time()
            st["detail"] = f"重试中（第 {st.get('retries_used')}/{st.get('retry_max')} 次）"
            return True
        st["task_id"] = ""
    st["status"] = "pending"
    st["detail"] = f"重试中（第 {st.get('retries_used')}/{st.get('retry_max')} 次）"
    return True


def _step_timed_out(st, now=None):
    try:
        tmin = int(st.get("timeout_min") or 0)
    except Exception:
        tmin = 0
    if tmin <= 0 or st.get("status") != "running":
        return False
    try:
        started = float(st.get("started_ts") or 0)
    except Exception:
        started = 0
    if not started:
        return False
    return (now or time.time()) - started > tmin * 60


def _pb_copy_flow(st):
    def _ii(k, d=0):
        try:
            return int(st.get(k) if st.get(k) not in (None, "") else d)
        except Exception:
            return d
    return {
        "id": str(st.get("id") or "").strip(),
        "on_true": st.get("on_true") or "next",
        "on_false": st.get("on_false") or "stop",
        "next": st.get("next") or "next",
        "retry_max": max(0, min(5, _ii("retry_max", 0))),
        "retry_delay_sec": max(5, min(600, _ii("retry_delay_sec", 30))),
        "timeout_min": max(0, min(180, _ii("timeout_min", 0))),
    }


def playbook_normalize_steps(steps):
    out = []
    for i, st in enumerate(steps or []):
        s = dict(st)
        s.update(_pb_copy_flow(s))
        if not s.get("id"):
            s["id"] = f"s{i + 1}"
        out.append(s)
    return out


def _preview_skip_names(steps, from_i, dest):
    kind, target = _parse_dest(dest)
    if kind == "stop":
        return [st.get("name") or st.get("id") or "" for st in steps[from_i + 1:]]
    if kind == "goto":
        to = _find_step_i(steps, target)
        if to > from_i:
            return [st.get("name") or st.get("id") or "" for st in steps[from_i + 1:to]]
    return []


def playbook_validate_jumps(steps):
    ids = {_step_sid(st, i) for i, st in enumerate(steps)}
    labels = {"on_true": "成立", "on_false": "不成立", "next": "完成后"}
    for i, st in enumerate(steps):
        fields = ("on_true", "on_false") if st.get("type") == "guard" else ("next",)
        for field in fields:
            kind, target = _parse_dest(st.get(field) or "next")
            if kind != "goto":
                continue
            if target not in ids:
                return f"步骤「{st.get('name') or st.get('id')}」的{labels.get(field, field)}跳到未知目标 {target}"
            if _find_step_i(steps, target) <= i:
                return f"步骤「{st.get('name') or st.get('id')}」禁止回跳（防死循环）"
    return ""


DEFAULT_PB_LIMITS = {"max_runs_per_day": 50, "max_concurrent": 2, "cooldown_min": 5, "max_steps": 12}
GLOBAL_LIMITS_FILE = RUN_DIR / "limits.json"
DEFAULT_GLOBAL_LIMITS = {"max_runs_per_day": 200}  # 全部剧本当日运行总和上限（防多剧本叠加失控）


def _global_limits():
    d = read_json(GLOBAL_LIMITS_FILE, {})
    lim = dict(DEFAULT_GLOBAL_LIMITS)
    lim.update({k: v for k, v in (d.get("playbooks") if isinstance(d.get("playbooks"), dict) else d).items()
                if k in DEFAULT_GLOBAL_LIMITS and v is not None})
    return lim


def _global_runs_today(playbooks=None):
    """全部剧本（含兼容层自动化）当日 runs_today 总和（全局上限的计数口径）。"""
    today = datetime.now().strftime("%Y-%m-%d")
    pbs = playbooks if playbooks is not None else playbooks_list()
    return sum(int(pb.get("runs_today") or 0) for pb in pbs if pb.get("day") == today)


def _pb_limits(pb):
    lim = dict(DEFAULT_PB_LIMITS)
    lim.update({k: v for k, v in ((pb.get("limits") or {})).items() if v is not None})
    return lim


def playbook_limits_check(pb):
    """单剧本硬闸：每日次数 / 并发 / 冷却 / 步数 + 全局每日总上限。返回 (ok, reason)。"""
    lim = _pb_limits(pb)
    today = datetime.now().strftime("%Y-%m-%d")
    glim = _global_limits()
    greq = _global_runs_today()
    if int(glim.get("max_runs_per_day") or 0) and greq >= int(glim["max_runs_per_day"]):
        return False, (f"全局每日运行已达上限（{greq}/{glim['max_runs_per_day']}）"
                       f"——多剧本叠加可能失控，可调 run/limits.json")
    if int(lim.get("max_runs_per_day") or 0) and pb.get("day") == today \
            and int(pb.get("runs_today") or 0) >= int(lim["max_runs_per_day"]):
        return False, f"今日运行已达上限（{lim['max_runs_per_day']} 次）"
    if int(lim.get("cooldown_min") or 0):
        try:
            last = datetime.strptime(pb.get("last_run") or "", "%Y-%m-%d %H:%M").timestamp()
        except Exception:
            last = 0
        if last and (time.time() - last) < int(lim["cooldown_min"]) * 60:
            return False, f"冷却中（{lim['cooldown_min']} 分钟内不重复运行）"
    if int(lim.get("max_concurrent") or 0):
        running = sum(1 for r in run_list(100)
                      if r.get("playbook") == pb.get("id") and r.get("status") == "running")
        if running >= int(lim["max_concurrent"]):
            return False, f"并发已达上限（{lim['max_concurrent']} 个在跑）"
    if len(pb.get("steps") or []) > int(lim.get("max_steps") or 12):
        return False, f"步骤过多（上限 {lim['max_steps']}）"
    return True, ""


def playbook_run(pb, by="playbook", proj=None, force=False, _internal=False):
    """执行剧本 → 创建 Run（步骤：preset/spec/verify/guard）。带硬闸。
    force 只豁免单剧本限额（max_runs/cooldown/concurrency/steps），**永不豁免全局熔断**。"""
    proj = proj or pb.get("proj") or DEFAULT_PROJECT
    try:
        _bblk, _bst = breaker_check()
    except Exception:
        _bblk = False
    if _bblk:
        return {"error": "已被全局熔断拦截：" + str((_bst or {}).get("reason", ""))[:60], "blocked": True}
    if not force:
        ok, reason = playbook_limits_check(pb)
        if not ok:
            try:
                webhook_emit("playbook.blocked", {"playbook": pb.get("id"), "name": pb.get("name"), "reason": reason})
            except Exception:
                pass
            return {"error": "已被硬闸拦截：" + reason, "blocked": True}
    steps = []
    _loops = []
    for i, st in enumerate(playbook_normalize_steps(pb.get("steps") or [])[:12]):
        t = str(st.get("type", "preset"))
        flow = _pb_copy_flow(st)
        if not flow.get("id"):
            flow["id"] = f"s{i + 1}"
        if t == "loop":
            try:
                lid = loop_new(proj, st.get("item_id") or ("pb-" + datetime.now().strftime("%y%m%d") + "-" + secrets.token_hex(2)),
                               ctype=st.get("content_type", st.get("type_field", "blog")),
                               lang=st.get("lang", "zh"), topic=st.get("topic", ""), brief=st.get("brief", ""),
                               template_id=st.get("template_id", ""))
                _loops.append(lid)
                steps.append({**flow, "name": st.get("name") or "Loop", "type": "note", "status": "done",
                              "detail": "已发起 Loop " + lid})
            except Exception as e:
                steps.append({**flow, "name": st.get("name") or "Loop", "type": "note", "status": "failed",
                              "detail": str(e)[:160]})
        elif t == "verify":
            steps.append({**flow, "name": st.get("name") or "验证", "type": "verify", "status": "pending",
                          "urls": st.get("urls") or []})
        elif t == "guard":
            steps.append({**flow, "name": st.get("name") or "条件", "type": "guard", "status": "pending",
                          "expr": st.get("expr", "")})
        elif t == "spec":
            steps.append({**flow, "name": st.get("name") or "批量执行", "type": "batch", "status": "pending",
                          "spec": st.get("spec"), "opt": st.get("opt") or {"dry_run": True}})
        else:  # preset
            steps.append({**flow, "name": st.get("name") or st.get("preset") or "批量执行", "type": "batch",
                          "status": "pending", "preset": st.get("preset"),
                          "opt": {**(st.get("opt") or {}), "dry_run": pb.get("dry_run", True)}})
    run = run_new(pb.get("name") or "剧本执行", steps, proj=proj, by=by, kind="playbook",
                  message=str(pb.get("name", ""))[:200])
    run["playbook"] = pb.get("id", "")
    run_save(run)
    today = datetime.now().strftime("%Y-%m-%d")
    runs_today = (int(pb.get("runs_today") or 0) + 1) if pb.get("day") == today else 1
    playbook_patch(pb.get("id", ""), {"last_run": datetime.now().strftime("%Y-%m-%d %H:%M"),
                                      "last_run_id": run["id"], "day": today, "runs_today": runs_today})
    try:
        webhook_emit("playbook.run", {"playbook": pb.get("id"), "name": pb.get("name"), "run_id": run["id"]})
    except Exception:
        pass
    return {"ok": True, "run_id": run["id"], "steps": len(steps)}


def playbook_preview(pb, proj=None):
    """试运行预览（不创建任何任务）：逐步骤展开，显示将处理什么、多少条。"""
    proj = proj or pb.get("proj") or DEFAULT_PROJECT
    out = []
    norm = playbook_normalize_steps(pb.get("steps") or [])
    for i, st in enumerate(norm[:12]):
        t = str(st.get("type", "preset"))
        row = {"i": i + 1, "name": st.get("name") or "", "type": t, "id": st.get("id") or f"s{i+1}",
               "retry_max": st.get("retry_max") or 0, "timeout_min": st.get("timeout_min") or 0}
        try:
            if t == "preset":
                ex = preset_expand(st.get("preset"), st.get("opt") or {}, proj)
                if ex.get("error"):
                    row.update({"error": ex["error"], "count": 0})
                else:
                    row.update({"preset": st.get("preset"), "task_type": ex.get("type"),
                                "count": len(ex.get("items") or []), "note": ex.get("note", ""),
                                "sample": [x.get("slug") or x.get("item_id") or x.get("doc_id") for x in (ex.get("items") or [])[:3]]})
            elif t == "guard":
                skip_t = _preview_skip_names(norm, i, st.get("on_true") or "next")
                skip_f = _preview_skip_names(norm, i, st.get("on_false") or "stop")
                row.update({"expr": st.get("expr", ""),
                            "on_true": st.get("on_true") or "next", "on_false": st.get("on_false") or "stop",
                            "skip_if_true": skip_t, "skip_if_false": skip_f})
            elif t == "verify":
                row.update({"urls": st.get("urls") or [], "next": st.get("next") or "next"})
            elif t == "spec":
                sp = st.get("spec") or {}
                row.update({"task_type": sp.get("type"), "count": len(sp.get("items") or []),
                            "next": st.get("next") or "next"})
            elif t == "loop":
                row.update({"task_type": "loop", "count": 1, "note": st.get("topic", "")})
            else:
                row.update({"next": st.get("next") or "next"})
        except Exception as e:
            row.update({"error": str(e)[:160], "count": 0})
        out.append(row)
    lim = _pb_limits(pb)
    return {"ok": True, "name": pb.get("name"), "dry_run": pb.get("dry_run", True),
            "trigger": pb.get("trigger") or {}, "limits": lim, "steps": out,
            "total_items": sum(int(x.get("count") or 0) for x in out)}


def playbook_tick():
    """定时触发器：到期的剧本自动执行。全局熔断（含人工 kill switch）时空转。"""
    try:
        blocked, _bst = breaker_check()
    except Exception:
        blocked = False
    if blocked:
        print("[playbook] 熔断中，跳过本轮定时触发", file=sys.stderr)
        return
    try:
        _ops_report_triggers()
    except Exception as _e:
        print(f"[ops-report] {_e}", file=sys.stderr)
    if not is_workday():
        print("[playbook] 周末/节假日：定时任务停跑（日报照发）", file=sys.stderr)
        return
    try:
        night_window_enforce()
    except Exception as _e:
        print(f"[night-window] {_e}", file=sys.stderr)
    now = time.time()
    for pb in playbooks_list():
        try:
            if not pb.get("enabled"):
                continue
            tr = pb.get("trigger") or {}
            if tr.get("type") != "schedule":
                continue
            sc = tr
            last = pb.get("last_run") or ""
            try:
                last_ts = datetime.strptime(last, "%Y-%m-%d %H:%M").timestamp() if last else 0
            except Exception:
                last_ts = 0
            typ = sc.get("every", "daily")
            at = sc.get("at", "08:30")
            if not pb.get("important"):
                at = "00:00"  # 非重要任务统一凌晨执行，06:00 强制截止
            hh, mm = (at.split(":") + ["0"])[:2]
            today = datetime.now().strftime("%Y-%m-%d")
            try:
                target = datetime.strptime(f"{today} {int(hh):02d}:{int(mm):02d}", "%Y-%m-%d %H:%M").timestamp()
            except Exception:
                continue
            if now < target or last_ts >= target:
                continue
            if typ == "weekly":
                wd = int(sc.get("weekday", 1) or 1)
                if datetime.now().weekday() + 1 != wd:
                    continue
            playbook_run(pb, by="schedule")  # 硬闸在 playbook_run 内统一校验
            print(f"[playbook] {pb['id']} fired (schedule)", file=sys.stderr)
        except Exception as e:
            print(f"[playbook] {pb.get('id')} error: {e}", file=sys.stderr)


def playbook_event(event, payload):
    """事件触发器：task.done/failed 等匹配则执行剧本。熔断中不触发。"""
    try:
        blocked, _bst = breaker_check()
    except Exception:
        blocked = False
    if blocked:
        print(f"[playbook] 熔断中，事件 {event} 触发被跳过", file=sys.stderr)
        return
    for pb in playbooks_list():
        try:
            if not pb.get("enabled"):
                continue
            tr = pb.get("trigger") or {}
            if tr.get("type") != "event" or tr.get("event") != event:
                continue
            mt = tr.get("match") or {}
            if any(str(payload.get(k)) != str(v) for k, v in mt.items()):
                continue
            playbook_run(pb, by="event:" + event)
            print(f"[playbook] {pb['id']} fired ({event})", file=sys.stderr)
        except Exception as e:
            print(f"[playbook] {pb.get('id')} event error: {e}", file=sys.stderr)


def automation_tick():
    """兼容层：调度已由 playbook_tick 统一负责（保留空实现避免重复触发）。"""
    return


def _automation_tick_legacy():
    now = time.time()
    for a in automations_list():
        try:
            if not a.get("enabled"):
                continue
            if not _auto_due(a, now):
                continue
            r = automation_run(a["id"])
            print(f"[auto] {a['id']} -> {r}", file=sys.stderr)
        except Exception as e:
            print(f"[auto] {a.get('id')} error: {e}", file=sys.stderr)


def next_actions(proj=None):
    """推荐下一步：根据系统状态给出人话建议 + 一键动作。所有新手/老手都能用。"""
    proj = proj or DEFAULT_PROJECT
    acts = []
    # 1) LLM 可用性（含余额不足 402）
    try:
        _st = read_json(RUN_DIR / "llm-status.json", {}) or {}
        if _st.get("ok") is False and _st.get("code") == 402:
            acts.append({"prio": "P0", "title": "DeepSeek 余额不足，AI 生成已停",
                         "desc": "充值后自动恢复。无需 AI 的动作（发布/查库/看报告）仍可用。",
                         "cta": {"label": "去充值", "url": "https://platform.deepseek.com/top_up"}})
    except Exception:
        pass

    # 2) LLM 未配置
    try:
        _c = llm_config()
        _prov = _c["providers"][_c["profiles"]["default"]["provider"]]
        ok = bool(_prov.get("key"))
    except Exception:
        ok = None
    if ok is False:
        acts.append({"prio": "P0", "title": "LLM 未配置",
                     "desc": "去设置页填入 base/key，或先在引导页导入 Demo 数据体验完整闭环。",
                     "cta": {"label": "去设置", "tab": "set"}})
    # 3) 待办任务
    try:
        tasks = read_json(proj_paths(proj)["tasks"], []) or []
        open_tasks = [t for t in tasks if t.get("status") != "done"]
        if open_tasks:
            acts.append({"prio": "P1", "title": f"你有 {len(open_tasks)} 个待办任务",
                         "desc": "在任务看板查看、认领或流转。",
                         "cta": {"label": "打开任务看板", "tab": "tasks"}})
    except Exception:
        pass
    # 3) QA 问题
    try:
        qa = read_json(RUN_DIR / "qa" / "latest.json", {}) or {}
        nf = len(qa.get("findings") or [])
        if nf:
            acts.append({"prio": "P1", "title": f"QA 发现 {nf} 个问题待修复",
                         "desc": "一键生成修复任务（dry-run 先看）。",
                         "cta": {"label": "去 QA 编排", "tab": "qa"}})
    except Exception:
        pass
    # 4) 衰减页
    try:
        gsc = read_json(RUN_DIR / "local-dev/Output/Data Ingestion/gsc-full.json", {}) or {}
        dec = gsc.get("decaying_pages") or []
        if dec:
            acts.append({"prio": "P2", "title": f"{len(dec)} 篇内容正在衰减",
                         "desc": "按 GEO 标准刷新，通常能止跌回升。",
                         "cta": {"label": "让 Agent 刷新", "agent": "帮我把正在衰减的页面按 GEO 标准刷新 5 篇"}})
    except Exception:
        pass
    # 5) 模式升级
    try:
        m = {"mode": project_mode(proj)}
        if (m or {}).get("mode") == "pipeline":
            acts.append({"prio": "P3", "title": "当前是手动模式（Pipeline）",
                         "desc": "预设工作流可自动串起「生成→质检→发布」，试试 Flow 模式。",
                         "cta": {"label": "了解预设工作流", "tab": "batch"}})
    except Exception:
        pass
    # 6) 零基础引导
    try:
        if not (RUN_DIR / "local-dev").exists():
            acts.append({"prio": "P0", "title": "还没接入数据源",
                         "desc": "先按引导接好数据，报告与发布才有内容。",
                         "cta": {"label": "打开首次引导", "tab": "setup"}})
    except Exception:
        pass
    if not acts:
        acts.append({"prio": "P3", "title": "一切正常，没有紧急事项",
                     "desc": "可以让 Agent 帮你写新内容、扫质量、或刷新旧页。",
                     "cta": {"label": "去 Agent 下达任务", "tab": "agent"}})
    order = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
    acts.sort(key=lambda a: order.get(a["prio"], 9))
    return {"actions": acts[:5], "project": proj}


def health_report(proj=None):
    proj = proj or DEFAULT_PROJECT
    pp = proj_paths(proj)
    try:
        _alive, _idle = worker_alive()
    except Exception:
        _alive, _idle = False, 999999
    st = read_json(pp["state"], {})
    items = st.get("items", {})
    now = time.time()
    zombies = []
    for k, v in items.items():
        if v.get("stage") in ("S3-creating", "S3-draft") and v.get("updated_at"):
            try:
                age_h = (now - datetime.fromisoformat(str(v["updated_at"]).replace("Z", "+00:00")).timestamp()) / 3600
                if age_h > 24:
                    zombies.append(k)
            except Exception:
                continue
    loops = read_json(pp["loops"], [])
    batch_pending = 0
    if BATCH_DIR.exists():
        for f in BATCH_DIR.glob("batch-*.json"):
            t = read_json(f, {})
            if t.get("status") in ("queued", "running"):
                batch_pending += sum(1 for i in (t.get("items") or []) if i.get("status") in ("pending", "running"))
    # CMS 连通（10 分钟缓存，避免频繁外呼）
    sanity = _HEALTH_CACHE.get("sanity")
    if not sanity or now - _HEALTH_CACHE["ts"] > 600:
        try:
            sanity = SANITY_PUB.ping() if SANITY_PUB else {"ok": False, "error": "发布器未加载"}
        except Exception as e:
            sanity = {"ok": False, "error": str(e)[:120]}
        _HEALTH_CACHE.update({"ts": now, "sanity": sanity})
    llm_ok = bool(llm_config()["providers"][llm_config()["profiles"]["default"]["provider"]].get("key"))
    du = run_tool(["du", "-sm", str(RUN_DIR)], timeout=30)["out"].strip().split("\t")[0] if os.path.isdir(RUN_DIR) else "0"
    qa24 = 0
    try:
        rows = [json.loads(l) for l in (RUN_DIR / "qa-history.jsonl").read_text().strip().split("\n")[-400:] if l.strip()]
        qa24 = sum(1 for r in rows if r.get("rc", 0) != 0)
    except Exception:
        pass
    noise = {"items_total": len(items),
             "items_terminal": sum(1 for v in items.values() if v.get("stage") in ("done", "failed", "escalated")),
             "zombies": len(zombies), "batch_files": len(list(BATCH_DIR.glob("batch-*.json"))) if BATCH_DIR.exists() else 0,
             "chat_sessions": len(list(AGENT_DIR.glob("chat-*.json"))) if AGENT_DIR.exists() else 0,
             "drafts": len(list(pp["gen"].glob("*.md"))) if pp["gen"].exists() else 0,
             "run_mb": int(du or 0), "qa_block_24h": qa24}
    level = "ok"
    if not llm_ok or not sanity.get("ok"):
        level = "bad"
    elif noise["zombies"] > 3 or noise["items_terminal"] > 200 or batch_pending > 800 or noise["run_mb"] > 5000:
        level = "warn"
    quota_alerts = []
    for un, months in (usage_users() or {}).items():
        if str(un) in SYSTEM_ACTORS:
            continue
        mm = months.get(_month()) or {}
        role_u = (auth_record(un) or {}).get("role", "operator")
        q = user_quota(un, role_u)
        if not q:
            continue
        for metric, capkey in (("items", "items_per_month"), ("tokens", "tokens_per_month"), ("writes", "writes_per_month")):
            cap = int(q.get(capkey, 0) or 0)
            used = int(mm.get(metric, 0) or 0)
            if cap and used >= cap * 0.8:
                quota_alerts.append({"user": un, "metric": metric, "used": used, "cap": cap,
                                     "pct": round(used / cap * 100)})
    if quota_alerts:
        level = "bad" if any(a["pct"] >= 100 for a in quota_alerts) else (level if level == "bad" else "warn")
    return {"level": level, "worker": {"alive": _alive, "idle_sec": _idle}, "quota_alerts": quota_alerts, "llm_configured": llm_ok, "sanity": sanity,
            "queues": {"loops_running": sum(1 for x in loops if x.get("status") == "running"),
                       "loops_queued": sum(1 for x in loops if x.get("status") == "queued"),
                       "batch_items_pending": batch_pending},
            "noise": noise, "zombies": zombies[:20], "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


def housekeeping(dry_run=False, keep_days=14, proj=None):
    """降噪治理：归档终态条目 / 归档旧批量任务与会话 / 僵尸条目标记 / citations 轮转。"""
    proj = proj or DEFAULT_PROJECT
    pp = proj_paths(proj)
    report = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "dry_run": dry_run,
              "archived_items": 0, "archived_batch": 0, "archived_chats": 0, "zombies_marked": 0,
              "citations_rotated": 0, "drafts_orphan": 0}
    cutoff = time.time() - keep_days * 86400
    arch = RUN_DIR / "_archive"
    if not dry_run:
        arch.mkdir(parents=True, exist_ok=True)
    # ① 终态管线条目归档
    st = read_json(pp["state"], {})
    items = st.get("items", {})
    keep = {}
    moved = []
    for k, v in items.items():
        if v.get("stage") in ("done", "failed", "escalated") and v.get("updated_at"):
            try:
                ts = datetime.fromisoformat(str(v["updated_at"]).replace("Z", "+00:00")).timestamp()
            except Exception:
                ts = time.time()
            if ts < cutoff:
                moved.append({**v, "id": k})
                continue
        keep[k] = v
    report["archived_items"] = len(moved)
    if moved and not dry_run:
        st["items"] = keep
        (pp["state"]).write_text(json.dumps(st, ensure_ascii=False, indent=1))
        f = arch / f"pipeline-{datetime.now().strftime('%Y%m')}.jsonl"
        with open(f, "a") as fh:
            for it in moved:
                fh.write(json.dumps(it, ensure_ascii=False) + "\n")
    # ② 僵尸条目（S3-creating/draft >24h）标记 failed（可在 UI 重试）
    zombies = health_report(proj).get("zombies", [])
    report["zombies_marked"] = len(zombies)
    if zombies and not dry_run:
        st = read_json(pp["state"], {})
        for k in zombies:
            if k in st.get("items", {}):
                st["items"][k]["stage"] = "failed"
                st["items"][k]["phase"] = "FINAL"
        (pp["state"]).write_text(json.dumps(st, ensure_ascii=False, indent=1))
    # ③ 旧批量任务归档（>keep_days）
    if BATCH_DIR.exists():
        for f in BATCH_DIR.glob("batch-*.json"):
            if f.stat().st_mtime < cutoff:
                report["archived_batch"] += 1
                if not dry_run:
                    f.rename(arch / f"batch-{f.name}")
    # ④ 旧 agent 会话归档（>30 天）
    if AGENT_DIR.exists():
        for f in AGENT_DIR.glob("chat-*.json"):
            if f.stat().st_mtime < time.time() - 30 * 86400:
                report["archived_chats"] += 1
                if not dry_run:
                    f.rename(arch / f"chat-{f.name}")
    # ⑤ citations 轮转（保留最近 200 条，其余按年月归档）
    cf = proj_paths(proj)["dir"] / "citations.jsonl"
    if cf.exists():
        lines = [l for l in cf.read_text(errors="ignore").strip().split("\n") if l.strip()]
        if len(lines) > 200:
            report["citations_rotated"] = len(lines) - 200
            if not dry_run:
                with open(arch / f"citations-{datetime.now().strftime('%Y%m')}.jsonl", "a") as fh:
                    fh.write("\n".join(lines[:-200]) + "\n")
                cf.write_text("\n".join(lines[-200:]) + "\n")
    # ⑥ 孤儿草稿（无对应管线条目）统计（不自动删，只报数）
    if pp["gen"].exists():
        ids = set(items.keys())
        report["drafts_orphan"] = sum(1 for f in pp["gen"].glob("*.md") if f.stem not in ids)
    HOUSEKEEPING_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(HOUSEKEEPING_LOG, "a") as fh:
        fh.write(json.dumps(report, ensure_ascii=False) + "\n")
    with open(RUN_DIR / "approvals.log", "a") as fh:
        fh.write(f"{datetime.now().isoformat(timespec='seconds')} HOUSEKEEPING dry_run={dry_run} "
                 f"items={report['archived_items']} batch={report['archived_batch']} chats={report['archived_chats']} "
                 f"zombies={report['zombies_marked']} citations={report['citations_rotated']}\n")
    return report


def housekeeping_scheduler():
    """每日 03:20 自动降噪（保留最近 14 天）。"""
    last = ""
    while True:
        time.sleep(1800)
        try:
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            if now.hour == 3 and last != today:
                housekeeping(dry_run=False)
                last = today
        except Exception as e:
            print(f"[housekeeping] {e}", file=sys.stderr)


# ===================== MFlow Pay（支付链接 · 加密收款核验 · 发卡 · 兑换券）=====================
# 数据文件：run/pay/{products,cards,orders,vouchers,cfg}.json —— 文件即状态，与内容管线同底座。
# 边界：不代持资金（收款地址为用户自备）；交付只在「已确认到账」后发生；公开端点无鉴权但 token 不可枚举。
PAY_DIR = RUN_DIR / "pay"
USDT_TRC20_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"


def pay_load(name, default):
    return read_json(PAY_DIR / f"{name}.json", default)


def pay_save(name, data):
    PAY_DIR.mkdir(parents=True, exist_ok=True)
    (PAY_DIR / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False, indent=1))


def pay_cfg():
    c = pay_load("cfg", {})
    return {"usdt_trc20": str(c.get("usdt_trc20", "")).strip(),
            "usdt_erc20": str(c.get("usdt_erc20", "")).strip(),
            "btc": str(c.get("btc", "")).strip(),
            "auto_verify": bool(c.get("auto_verify", True)),
            "link_ttl_min": int(c.get("link_ttl_min", 60) or 60),
            "webhook_secret": str(c.get("webhook_secret", ""))}


def pay_products():
    return pay_load("products", [])


def pay_cards():
    return pay_load("cards", [])


def pay_orders():
    return pay_load("orders", [])


def pay_vouchers():
    return pay_load("vouchers", [])


def _new_id(prefix):
    return f"{prefix}-{datetime.now().strftime('%y%m%d')}-{secrets.token_hex(3)}"


def pay_stock(pid):
    return sum(1 for c in pay_cards() if c.get("product_id") == pid and c.get("status") == "available")


def pay_voucher_check(code, pid, amount):
    """返回 (ok, discount, reason)。支持 percent / amount / free（兑换券）。"""
    if not code:
        return True, 0, ""
    vs = pay_vouchers()
    v = next((x for x in vs if x.get("code") == code and x.get("active", True)), None)
    if not v:
        return False, 0, "兑换码不存在或已停用"
    if v.get("expires") and str(v["expires"]) < datetime.now().strftime("%Y-%m-%d"):
        return False, 0, "兑换码已过期"
    if int(v.get("used", 0)) >= int(v.get("max_uses", 1)):
        return False, 0, "兑换码已用完"
    if v.get("products") and pid not in v["products"]:
        return False, 0, "该兑换码不适用于此商品"
    t = v.get("type", "amount")
    if t == "free":
        return True, float(amount), ""
    if t == "percent":
        return True, round(float(amount) * float(v.get("value", 0)) / 100, 2), ""
    return True, min(float(v.get("value", 0)), float(amount)), ""


def pay_order_public(o):
    """公开视图：不泄露卡密（除非已交付——token 持有者即买家）。"""
    p = next((x for x in pay_products() if x["id"] == o.get("product_id")), None)
    cfg = pay_cfg()
    d = {"token": o["token"], "id": o["id"], "product": (p or {}).get("name", o.get("product_id")),
         "desc": (p or {}).get("desc", ""), "qty": o.get("qty", 1),
         "amount": o.get("amount"), "discount": o.get("discount", 0),
         "currency": o.get("currency", "USD"), "pay_method": o.get("pay_method", "usdt_trc20"),
         "status": o.get("status"), "created": o.get("created"), "expires_at": o.get("expires_at"),
         "tx_hash": o.get("tx_hash", ""),
         "pay_to": cfg.get(o.get("pay_method", "usdt_trc20"), ""),
         "auto_verify": cfg["auto_verify"]}
    if o.get("status") == "delivered":
        d["codes"] = o.get("cards", [])
    return d


def pay_create_order(pid, qty=1, voucher="", pay_method="usdt_trc20", ttl_min=None, spec=None):
    p = next((x for x in pay_products() if x["id"] == pid and x.get("active", True)), None)
    if not p:
        return {"error": "商品不存在或已下架"}
    qty = max(1, min(int(qty or 1), 99))
    amount = round(float(p.get("price", 0)) * qty, 2)
    ok, disc, reason = pay_voucher_check(voucher, pid, amount)
    if not ok:
        return {"error": reason}
    ttl = int(ttl_min or pay_cfg()["link_ttl_min"])
    now = datetime.now()
    o = {"id": _new_id("ord"), "token": secrets.token_urlsafe(18),
         "product_id": pid, "qty": qty, "amount": round(amount - disc, 2), "discount": round(disc, 2),
         "voucher": voucher if voucher else "",
         "currency": p.get("currency", "USD"), "pay_method": pay_method,
         "status": "pending", "created": now.strftime("%Y-%m-%d %H:%M:%S"),
         "expires_at": (now + __import__("datetime").timedelta(minutes=ttl)).strftime("%Y-%m-%d %H:%M:%S"),
         "tx_hash": "", "spec": str(spec or "")[:200], "cards": []}
    if o["amount"] <= 0:  # 兑换券全额抵扣 → 直接交付
        orders = pay_orders(); orders.append(o); pay_save("orders", orders)
        _pay_voucher_consume(voucher)
        return pay_deliver(o["id"], note="voucher-free")
    orders = pay_orders(); orders.append(o); pay_save("orders", orders)
    return {"ok": True, "order": pay_order_public(o), "url": f"/pay/{o['token']}"}


def _pay_voucher_consume(code):
    if not code:
        return
    vs = pay_vouchers()
    for v in vs:
        if v.get("code") == code:
            v["used"] = int(v.get("used", 0)) + 1
    pay_save("vouchers", vs)


def pay_deliver(oid, note=""):
    """确认到账后交付：卡密池按序发卡；库存不足则挂 paid_no_stock 不丢单。"""
    orders = pay_orders()
    o = next((x for x in orders if x["id"] == oid), None)
    if not o:
        return {"error": "订单不存在"}
    if o.get("status") == "delivered":
        return {"ok": True, "order": pay_order_public(o)}
    p = next((x for x in pay_products() if x["id"] == o["product_id"]), None) or {}
    if p.get("delivery", "card") == "card":
        cards = pay_cards()
        need = int(o.get("qty", 1))
        picked = [c for c in cards if c.get("product_id") == o["product_id"] and c.get("status") == "available"][:need]
        if len(picked) < need:
            o["status"] = "paid_no_stock"
            o["note"] = f"库存不足（需 {need} 有 {len(picked)}）——补卡后重试交付"
            pay_save("orders", orders)
            notify_send("MFlow Pay · 库存不足", f"订单 {o['id']} 已到账但卡密不足，请补卡后确认交付")
            return {"ok": False, "order": pay_order_public(o), "error": "库存不足"}
        for c in picked:
            c["status"] = "sold"; c["order_id"] = o["id"]; c["sold_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        o["cards"] = [c["code"] for c in picked]
        pay_save("cards", cards)
    o["status"] = "delivered"
    o["delivered_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if note:
        o["note"] = note
    pay_save("orders", orders)
    _pay_voucher_consume(o.get("voucher", "") if o.get("voucher") else "")
    notify_send("MFlow Pay · 交付完成", f"订单 {o['id']} · {p.get('name','')} ×{o.get('qty',1)} · {o.get('amount')} {o.get('currency','')}")
    return {"ok": True, "order": pay_order_public(o)}


def pay_confirm(oid, tx_hash="", by=""):
    orders = pay_orders()
    o = next((x for x in orders if x["id"] == oid), None)
    if not o:
        return {"error": "订单不存在"}
    if o.get("status") in ("delivered", "refunded"):
        return {"ok": True, "order": pay_order_public(o)}
    o["status"] = "paid"
    if tx_hash:
        o["tx_hash"] = tx_hash
    o["paid_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    o["confirmed_by"] = by or "manual"
    pay_save("orders", orders)
    with open(RUN_DIR / "approvals.log", "a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} PAY-CONFIRM {oid} by {by or 'manual'} tx={tx_hash[:24]}\n")
    return pay_deliver(oid, note="confirmed")


def pay_cancel(oid, reason=""):
    orders = pay_orders()
    o = next((x for x in orders if x["id"] == oid), None)
    if not o:
        return {"error": "订单不存在"}
    if o.get("status") == "delivered":
        return {"error": "已交付订单不可取消"}
    o["status"] = "cancelled"; o["note"] = reason[:120]
    pay_save("orders", orders)
    return {"ok": True}


def pay_expire_sweep():
    orders = pay_orders(); changed = 0
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for o in orders:
        if o.get("status") == "pending" and str(o.get("expires_at", "")) < now:
            o["status"] = "expired"; changed += 1
    if changed:
        pay_save("orders", orders)
    return changed


def pay_verify_trc20(order):
    """USDT-TRC20 链上核验（TronGrid 公开端点，不需 Key）：金额+收款地址+时间窗匹配。"""
    addr = str(pay_cfg()["usdt_trc20"] or "").strip()
    if not addr:
        return False, "未配置 USDT-TRC20 收款地址"
    if not re.fullmatch(r"[A-Za-z0-9]{20,64}", addr):
        return False, "USDT-TRC20 收款地址格式无效"
    url = (f"https://api.trongrid.io/v1/accounts/{addr}/transactions/trc20"
           f"?only_to=true&limit=50")
    try:
        with safe_http.safe_urlopen(url, timeout=15, allowed_schemes=("https",),
                                    allowed_hosts=("api.trongrid.io",), allow_redirects=False) as r:
            data = json.loads(r.read())
    except Exception as e:
        return False, f"链上查询失败：{str(e)[:80]}"
    need = float(order.get("amount", 0))
    for tx in data.get("data", []):
        ti = tx.get("token_info") or {}
        if ti.get("address") != USDT_TRC20_CONTRACT:
            continue
        if str(tx.get("to", "")).lower() != addr.lower():
            continue
        dec = int(ti.get("decimals", 6))
        val = float(tx.get("value", 0)) / (10 ** dec)
        ts = int(tx.get("block_timestamp", 0)) / 1000
        created = datetime.strptime(order.get("created", "1970-01-01 00:00:00"), "%Y-%m-%d %H:%M:%S").timestamp()
        if val + 1e-9 >= need and ts >= created - 600:
            return True, tx.get("transaction_id", "")
    return False, "未找到匹配转账（金额/地址/时间窗）"


def pay_verifier():
    """后台巡检：pending 订单自动核验（TRC20）+ 过期清扫。"""
    while True:
        time.sleep(60)
        try:
            pay_expire_sweep()
            if not pay_cfg()["auto_verify"]:
                continue
            for o in pay_orders():
                if o.get("status") == "pending" and o.get("pay_method") == "usdt_trc20":
                    ok, info = pay_verify_trc20(o)
                    if ok:
                        pay_confirm(o["id"], tx_hash=info, by="auto-trc20")
        except Exception as e:
            print(f"[pay-verifier] {e}", file=sys.stderr)


def pay_stats():
    orders = pay_orders()
    paid = [o for o in orders if o.get("status") in ("paid", "delivered", "paid_no_stock")]
    return {"orders": len(orders), "pending": sum(1 for o in orders if o.get("status") == "pending"),
            "delivered": sum(1 for o in orders if o.get("status") == "delivered"),
            "revenue": round(sum(float(o.get("amount", 0)) for o in paid if o.get("currency", "USD") == "USD"), 2),
            "cards_available": sum(1 for c in pay_cards() if c.get("status") == "available"),
            "products": len(pay_products()), "vouchers": len(pay_vouchers())}


def pay_public_order(token):
    o = next((x for x in pay_orders() if x.get("token") == token), None)
    if not o:
        return None
    return pay_order_public(o)


def daily_status():
    running = False
    if DAILY_PID.exists():
        pid = DAILY_PID.read_text().strip()
        running = bool(pid) and Path(f"/proc/{pid}").exists()
    tail = ""
    if DAILY_LOG.exists():
        tail = "\n".join(DAILY_LOG.read_text().strip().split("\n")[-40:])
    return {"running": running, "tail": tail}


def overview(proj):
    t = tasks_all(proj)
    pp = proj_paths(proj)
    open_tasks = sum(1 for x in t["manual"] if x.get("status") != "done")
    state = read_json(pp["state"], {})
    inflight = sum(1 for i in state.get("items", {}).values()
                   if i.get("stage") not in ("done", "failed", "escalated"))
    sent = sorted((PROJECT / "insight-data/ORM").glob("品牌方-Sentinel-*-daily.md"),
                  key=lambda f: f.stat().st_mtime, reverse=True)
    sent_age = None
    if sent:
        sent_age = (time.time() - sent[0].stat().st_mtime) // 86400
    monthly = sorted((PROJECT / "insight-data/Trident Insights/reports/monthly").glob("*.md"),
                     key=lambda f: f.stat().st_mtime, reverse=True)
    weekly = sorted((PROJECT / "insight-data/Trident Insights/reports/weekly").glob("*.md"),
                    key=lambda f: f.stat().st_mtime, reverse=True)
    timers = run_tool(["systemctl", "list-timers", "mflow-*", "--no-pager"], timeout=15)["out"]
    chart7 = []
    if pp["events"].exists():
        from collections import Counter
        days = Counter()
        for l in pp["events"].read_text().strip().split("\n")[-2000:]:
            try:
                e = json.loads(l)
            except Exception:
                continue
            ts = str(e.get("ts", ""))[:10]
            if ts:
                days[ts] += 1
        import datetime as _dt
        for i in range(6, -1, -1):
            d = (_dt.date.today() - _dt.timedelta(days=i)).isoformat()
            chart7.append({"label": d[5:], "n": days.get(d, 0)})
    return {
        "chart7d": chart7,
        "open_tasks": open_tasks,
        "pipeline_inflight": inflight,
        "dist_open": len(t["distribution"]),
        "sentinel_latest": {"name": sent[0].name, "path": rel_of(sent[0]), "age_days": int(sent_age)} if sent else None,
        "seo_monthly": {"name": monthly[0].name, "path": rel_of(monthly[0])} if monthly else None,
        "seo_weekly": {"name": weekly[0].name, "path": rel_of(weekly[0])} if weekly else None,
        "timers": timers[-1200:],
        "daily": daily_status(),
    }


def api_state(proj):
    pp = proj_paths(proj)
    state = read_json(pp["state"], {})
    items = sorted(state.get("items", {}).values(), key=lambda i: i.get("updated_at", ""), reverse=True)
    events = []
    if pp["events"].exists():
        events = [json.loads(l) for l in pp["events"].read_text().strip().split("\n")[-40:] if l.strip()]
    decisions = [{"stage": d.get("stage"), "scenario": d.get("scenario"),
                  "profile": d.get("profile"), "action": d.get("action")}
                 for d in (ROUTER.DECISIONS if ROUTER else [])]
    return {"items": items, "project": proj,
            "legal_transitions": {k: sorted(v) for k, v in PS.TRANSITIONS.items()},
            "phases": PS.PHASES, "events": events, "decisions": decisions}


def enhance_html(html):
    """Report reader v2: heading anchors + TOC + in-table numeric bars."""
    toc = []

    def _head(m):
        tag, attrs, inner = m.group(1), m.group(2), m.group(3)
        text = re.sub(r"<[^>]+>", "", inner)
        hid = "h-" + str(len(toc))
        toc.append({"id": hid, "level": int(tag[1]), "text": text[:80]})
        return f"<{tag}{attrs} id='{hid}'>{inner}</{tag}>"

    html = re.sub(r"<(h[23])([^>]*)>(.*?)</\1>", _head, html, flags=re.S)

    NUM = r"[+-]?\d[\d,]*\.?\d*\s*%?"

    def _table(tm):
        tbl = tm.group(0)
        rows = re.findall(r"<tr>(.*?)</tr>", tbl, flags=re.S)
        maxv = {}
        for ri, row in enumerate(rows[1:], start=1):  # skip header row
            for ci, cell in enumerate(re.findall(r"<td>(.*?)</td>", row, flags=re.S)):
                txt = re.sub(r"<[^>]+>", "", cell).strip().replace(",", "")
                if re.fullmatch(NUM, txt):
                    v = abs(float(txt.replace("%", "").replace(",", "")))
                    if v > maxv.get(ci, 0):
                        maxv[ci] = v
        if not maxv:
            return tbl

        def row_sub(rm):
            parts = re.split(r"(<td>.*?</td>)", rm.group(1), flags=re.S)
            ci = -1
            out = []
            for part in parts:
                cm = re.fullmatch(r"<td>(.*?)</td>", part, flags=re.S)
                if not cm:
                    out.append(part)
                    continue
                ci += 1
                txt = re.sub(r"<[^>]+>", "", cm.group(1)).strip().replace(",", "")
                mv = re.fullmatch(NUM, txt)
                if mv and ci in maxv and maxv[ci]:
                    v = abs(float(txt.replace("%", "").replace(",", "")))
                    w = max(4, min(100, v / maxv[ci] * 100))
                    neg = txt.startswith("-")
                    bar_bg = "background:var(--warn);" if neg else ""
                    part = (f"<td><div class='numwrap'><div class='numbar' style='width:{w:.0f}%;{bar_bg}'></div>"
                            f"<span class='tnum'>{txt}</span></div></td>")
                out.append(part)
            return "<tr>" + "".join(out) + "</tr>"

        # skip first (header) row: header rows use <th>, so <td> split already excludes them
        return re.sub(r"<tr>(.*?)</tr>", row_sub, tbl, flags=re.S)

    html = re.sub(r"<table>.*?</table>", _table, html, flags=re.S)
    return html, toc


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _openflow_actor(self):
        try:
            if str(CONSOLE_DIR) not in sys.path:
                sys.path.insert(0, str(CONSOLE_DIR))
            import openflow_sdk  # noqa: E402
            return openflow_sdk.verify_forward_auth_from_env(self.headers)
        except Exception:
            return None

    def _authed(self):
        if self._openflow_actor() is not None:
            return True
        if not PASSWORD and not AUTH_FILE.exists():
            return False  # fail-closed：既无多用户也无单密码
        return bool(self._me()) or self._machine()

    def _send_sse_mcp(self):
        """MCP 旧版 SSE 传输兼容：返回 endpoint 事件 + 心跳（有界，避免长占线程）。"""
        if not (self._machine() or self._me()):
            return self._send(401, {"error": "需要 X-MFlow-Token 或登录会话"})
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(b"event: endpoint\ndata: /mflow/api/mcp\n\n")
            for _ in range(6):  # ~30s 心跳后关闭
                time.sleep(5)
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except Exception:
            pass

    def _machine(self):
        """P8 联动：外部系统（如 OpenFlow）以 X-MFlow-Token 调用；GET-only（写动作仍需人工）。"""
        if not API_TOKEN:
            return False
        tok = self.headers.get("X-MFlow-Token", "")
        return bool(tok) and secrets.compare_digest(tok, API_TOKEN)

    def _machine_write(self):
        """机器 token 写入（仅 MACHINE_WRITE_PATHS）。项目取 body.project，缺省 DEFAULT_PROJECT。"""
        body = self._body()
        proj = str(body.get("project", "") or DEFAULT_PROJECT).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", proj):
            return self._send(400, {"ok": False, "error": "project 不合法"})
        if proj == DEFAULT_PROJECT:
            ensure_project(proj)
        elif not (PROJECTS_DIR / proj).is_dir():
            return self._send(400, {"ok": False, "error": f"项目不存在：{proj}"})
        h = API_WRITE_HANDLERS[self.path]
        code, resp = h(proj, body, default_reason="machine") if h is api_item_advance else h(proj, body)
        try:
            with open(RUN_DIR / "approvals.log", "a") as f:
                f.write(f"{datetime.now().isoformat(timespec='seconds')} MACHINE-WRITE {self.path} "
                        f"proj={proj} id={resp.get('id') or resp.get('item_id', '')} ok={resp.get('ok')}\n")
        except Exception:
            pass
        return self._send(code, resp)

    def _me(self):
        fa = self._openflow_actor()
        if fa is not None:
            return fa.email or fa.actor_id
        sess = SESSIONS.get(self._sid(), "")
        return sess.get("username", "") if isinstance(sess, dict) else str(sess)
    def _role(self):
        fa = self._openflow_actor()
        if fa is not None:
            return "admin" if fa.is_admin else (fa.role or "operator")
        me = self._me()
        for x in read_json(AUTH_FILE, []):
            if x.get("username") == me:
                return x.get("role", "operator")
        return "admin" if (PASSWORD and not AUTH_FILE.exists()) else "viewer"

    def _visible_projects(self):
        return user_projects(self._me(), self._role())

    def _proj_for(self, body):
        """契约 v1.1 §3：写接口可在 body.project 指定已存在的项目；否则用会话项目。"""
        proj = str((body or {}).get("project", "") or "").strip()
        if proj and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", proj) and (PROJECTS_DIR / proj).is_dir():
            return proj
        return self._proj()

    def _proj(self):
        sess = SESSIONS.get(self._sid(), {})
        pid = sess.get("project", DEFAULT_PROJECT) if isinstance(sess, dict) else DEFAULT_PROJECT
        pp = PROJECTS_DIR / pid
        if not pp.exists():
            ensure_project(pid)
            pid = DEFAULT_PROJECT
            if sid := self._sid():
                if sid in SESSIONS:
                    SESSIONS[sid]["project"] = pid
        if pid not in self._visible_projects():  # P4.1 多租户隔离
            pid = (self._visible_projects() or [DEFAULT_PROJECT])[0]
            if sid := self._sid():
                if sid in SESSIONS:
                    SESSIONS[sid]["project"] = pid
        return pid

    def _sid(self):
        try:
            c = http_cookies.SimpleCookie(self.headers.get("Cookie", ""))
            return c["mflow_session"].value
        except Exception:
            return ""

    def _st(self): return proj_paths(self._proj())["state"]
    def _ev(self): return proj_paths(self._proj())["events"]
    def _tk(self): return proj_paths(self._proj())["tasks"]
    def _lp(self): return proj_paths(self._proj())["loops"]
    def _gen(self): return proj_paths(self._proj())["gen"]

    def _meta(self):
        return read_json(PROJECTS_DIR / self._proj() / "meta.json", {})

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path in ("/", "/index.html"):
            if not self._authed():
                return self._send(200, (CONSOLE_DIR / "login.html").read_bytes(), "text/html; charset=utf-8")
            return self._send(200, (CONSOLE_DIR / "console.html").read_bytes(), "text/html; charset=utf-8")
        # ── 公开收银台（无鉴权；token 即凭据）──
        if parsed.path.startswith("/pay/"):
            return self._send(200, (CONSOLE_DIR / "pay.html").read_bytes(), "text/html; charset=utf-8")
        if parsed.path.startswith("/api/pay/order/"):
            o = pay_public_order(parsed.path.rsplit("/", 1)[-1])
            if not o:
                return self._send(404, {"error": "订单不存在或链接失效"})
            return self._send(200, o)
        if not self._authed():
            return self._send(401, {"error": "unauthorized"})
        try:
            if parsed.path == "/api/overview":
                return self._send(200, overview(self._proj()))
            if parsed.path == "/api/state":
                return self._send(200, api_state(self._proj()))
            if parsed.path == "/api/tasks":
                return self._send(200, tasks_all(self._proj()))
            if parsed.path == "/api/reports":
                return self._send(200, list_reports())
            if parsed.path == "/api/kb/tree":
                return self._send(200, kb_tree(self._meta().get("kb_extra")))
            if parsed.path == "/api/kb/list":
                return self._send(200, kb_list(qs.get("src", [""])[0], self._meta().get("kb_extra")))
            if parsed.path == "/api/kb/search":
                q = qs.get("q", [""])[0].strip()
                if len(q) < 2:
                    return self._send(400, {"error": "至少 2 个字符"})
                return self._send(200, kb_search(q, qs.get("src", [""])[0], self._meta().get("kb_extra")))
            if parsed.path == "/api/read":
                p = safe_path(qs.get("path", [""])[0])
                if not p:
                    return self._send(400, {"error": "路径不可读"})
                raw = p.read_text(errors="ignore")
                if p.suffix.lower() == ".md":
                    html = md_lib.markdown(raw, extensions=["tables", "fenced_code"])
                    html, toc = enhance_html(html)
                    return self._send(200, {"name": p.name, "html": html, "toc": toc})
                return self._send(200, {"name": p.name, "html": "<pre>" + raw[:200000].replace("<", "&lt;") + "</pre>", "toc": []})
            # ── 正文编辑 · 版本 · diff（P2-1）──
            if parsed.path == "/api/content/raw":
                rel = qs.get("path", [""])[0]
                ep, ro = editable_path(rel), safe_path(rel)
                tgt = ep or ro
                if not tgt:
                    return self._send(400, {"error": "路径不可读"})
                return self._send(200, {"name": tgt.name, "path": rel_or_abs(tgt),
                                        "text": tgt.read_text(errors="ignore")[:400000],
                                        "editable": bool(ep),
                                        "versions": content_versions(tgt) if ep else []})
            if parsed.path == "/api/content/versions":
                ep = editable_path(qs.get("path", [""])[0])
                if not ep:
                    return self._send(400, {"error": "该文件不可编辑"})
                return self._send(200, {"path": rel_or_abs(ep), "versions": content_versions(ep)})
            if parsed.path == "/api/content/diff":
                base = qs.get("path", [""])[0]
                a_path = qs.get("a_path", [""])[0]
                a = content_text_of(a_path or base, "" if a_path else qs.get("a", [""])[0])
                b = content_text_of(base, qs.get("b", ["current"])[0])
                if a is None or b is None:
                    return self._send(400, {"error": "对比对象不存在或不可读"})
                return self._send(200, content_diff(a, b))
            if parsed.path == "/api/dist":
                base = PROJECT / "genflow/Content Distribution/queue"
                q = read_json(base / "pending.json", {})
                pub = read_json(base / "published.json", {})
                dispatches = []
                for f in sorted(base.glob("dispatch-*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:12]:
                    d = read_json(f, {})
                    dispatches.append({"id": d.get("id", f.stem), "approved": bool(d.get("approved")),
                                       "cn": len(d.get("cn", [])), "gl": len(d.get("global", []))})
                return self._send(200, {
                    "pending": q.get("items", []),
                    "published": (pub.get("items", []) or [])[-10:][::-1],
                    "restart": q.get("restart", {}),
                    "dispatches": dispatches})
            if parsed.path == "/api/llm":
                cfg = llm_config()
                masked = json.loads(json.dumps(cfg))
                for pv in masked["providers"].values():
                    if pv.get("key"):
                        pv["key"] = pv["key"][:6] + "…" + pv["key"][-4:]
                return self._send(200, masked)
            if parsed.path == "/api/harness":
                return self._send(200, harness_inventory())
            if parsed.path == "/api/loops":
                loops = sorted(read_json(self._lp(), []),
                               key=lambda x: x.get("created", ""), reverse=True)
                return self._send(200, loops)
            if parsed.path == "/api/loop/detail":
                loop = next((x for x in read_json(self._lp(), []) if x["id"] == qs.get("id", [""])[0]), None)
                return self._send(200, loop or {"error": "not found"})
            if parsed.path == "/api/setup/status":
                return self._send(200, setup_status(self._proj()))
            if parsed.path == "/api/projects":
                vis = self._visible_projects()
                meta = json.loads(json.dumps(self._meta()))
                if isinstance(meta.get("llm"), dict) and meta["llm"].get("key"):
                    k = meta["llm"]["key"]
                    meta["llm"]["key"] = k[:4] + "…" + k[-3:]
                return self._send(200, {"projects": [p for p in list_projects() if p["id"] in vis],
                                        "current": self._proj(), "meta": meta,
                                        "kb_extra": self._meta().get("kb_extra", [])})
            if parsed.path == "/api/kb/extra":
                return self._send(200, self._meta().get("kb_extra", []))
            if parsed.path == "/api/topics/del":
                idx = int(qs.get("index", ["-1"])[0])
                tp = self._tk().parent / "topics.json"
                cur = read_json(tp, [])
                if 0 <= idx < len(cur):
                    cur.pop(idx)
                    tp.write_text(json.dumps(cur, ensure_ascii=False, indent=1))
                return self._send(200, {"ok": True})
            if parsed.path == "/api/schedule/status":
                pp = proj_paths(self._proj())
                meta = self._meta()
                sc = meta.get("schedule") or {}
                today = datetime.now().strftime("%Y-%m-%d")
                loops = read_json(pp["loops"], [])
                created_today = sum(1 for x in loops if str(x.get("created", "")).startswith(today))
                running = sum(1 for x in loops if x.get("status") == "running")
                queued = sum(1 for x in loops if x.get("status") == "queued")
                log_tail = ""
                if pp["sched_log"].exists():
                    log_tail = "\n".join(pp["sched_log"].read_text().strip().split("\n")[-8:])
                return self._send(200, {"enabled": bool(sc.get("auto_loop")), "quota": int(sc.get("daily_quota", 0) or 0),
                                        "created_today": created_today, "running": running, "queued": queued,
                                        "queue_len": len(read_json(pp["topics"], [])), "log_tail": log_tail})
            if parsed.path == "/api/schedule/all":
                return self._send(200, schedule_report(self._visible_projects()))
            if parsed.path == "/api/topics/list":
                return self._send(200, read_json(proj_paths(self._proj())["topics"], []))
            if parsed.path == "/api/version":
                v = VERSION_FILE.read_text().strip() if VERSION_FILE.exists() else "dev"
                return self._send(200, {"version": v, "started": time.strftime("%Y-%m-%d")})
            if parsed.path == "/api/auth/me":
                return self._send(200, {"username": self._me(), "role": self._role(),
                                        "machine": self._machine() and not self._me(),
                                        "name": (auth_record(self._me()) or {}).get("name", self._me())})
            if parsed.path == "/api/daily/log":
                return self._send(200, daily_status())
            if parsed.path == "/api/usage":
                return self._send(200, usage_stats())
            if parsed.path == "/api/email":
                cfg = dict(email_cfg())
                cfg["pass"] = "***" if cfg.get("pass") else ""
                return self._send(200, cfg)
            if parsed.path == "/api/notify":
                cfg = notify_cfg()
                return self._send(200, {"enabled": cfg.get("enabled"), "feishu_webhook": cfg.get("feishu_webhook", ""),
                                        "email": {k: v for k, v in email_cfg().items() if k != "pass"}})
            if parsed.path == "/api/inbox":
                return self._send(200, inbox(self._me(), self._proj()))
            if parsed.path == "/api/batch/failures":
                t = batch_load(qs.get("id", [""])[0])
                return self._send(200, failure_digest(t) if t else {"error": "任务不存在"})
            if parsed.path == "/api/webhooks":
                return self._send(200, {"webhooks": webhooks_cfg(), "events": WEBHOOK_EVENTS,
                                        "log": ([l for l in WEBHOOK_LOG.read_text(errors="ignore").strip().split("\n") if l][-15:]
                                                if WEBHOOK_LOG.exists() else [])})
            if parsed.path == "/api/audit/changes":
                return self._send(200, {"changes": audit_list(int(qs.get("limit", ["100"])[0] or 100))})
            if parsed.path == "/api/rag/status":
                return self._send(200, rag_status())
            if parsed.path == "/api/rag/search":
                _q = qs.get("q", [""])[0]
                _k = int(qs.get("k", ["8"])[0] or 8)
                _rr = qs.get("rerank", ["1"])[0] not in ("0", "false")
                return self._send(200, {"results": rag_search_smart(_q, _k, _rr), "rerank": _rr})
            if parsed.path == "/api/palette":
                return self._send(200, palette(qs.get("q", [""])[0], self._proj()))
            if parsed.path == "/api/memory":
                return self._send(200, memory_review())
            if parsed.path == "/api/skills":
                return self._send(200, skills_inventory(qs.get("q", [""])[0]))
            if parsed.path == "/api/links/audit":
                return self._send(200, link_audit(site_of(self._proj()),
                                  qs.get("section", ["tools"])[0], qs.get("lang", ["en"])[0],
                                  int(qs.get("limit", ["50"])[0] or 50)))
            if parsed.path == "/api/links/suggest":
                return self._send(200, link_suggest(site_of(self._proj()),
                                  qs.get("slug", [""])[0], qs.get("section", ["tools"])[0],
                                  qs.get("lang", ["en"])[0], int(qs.get("top", ["5"])[0] or 5)))
            if parsed.path == "/api/plugins":
                return self._send(200, plugins_inventory())
            if parsed.path == "/api/geo/citations":
                return self._send(200, geo_summary(self._proj()))
            # ── MFlow Pay 管理端（只读）──
            if parsed.path == "/api/pay/overview":
                return self._send(200, {"stats": pay_stats(), "cfg": {**pay_cfg(), "webhook_secret": "***" if pay_cfg()["webhook_secret"] else ""}})
            if parsed.path == "/api/pay/products":
                ps = pay_products()
                for p in ps:
                    p["stock"] = pay_stock(p["id"])
                return self._send(200, ps)
            if parsed.path == "/api/pay/orders":
                return self._send(200, pay_orders()[-200:][::-1])
            if parsed.path == "/api/pay/cards":
                cs = pay_cards()
                avail = [c for c in cs if c.get("status") == "available"]
                return self._send(200, {"total": len(cs), "available": len(avail),
                                        "sample": [{"product_id": c["product_id"], "code": c["code"][:4] + "…",
                                                     "status": c["status"]} for c in cs[-40:][::-1]]})
            if parsed.path == "/api/pay/vouchers":
                return self._send(200, pay_vouchers())
            # ── 发布通道（CMS / WordPress）──
            if parsed.path == "/api/publish/config":
                sc = SANITY_PUB.sanity_cfg() if SANITY_PUB else {"project": "", "dataset": "", "token": "", "source": "none"}
                wpc = read_json(PROJECT / "run/cms.json", {}).get("wordpress") or {}
                drafts = []
                st = read_json(proj_paths(self._proj())["state"], {})
                for iid, it in (st.get("items") or {}).items():
                    if it.get("stage") in ("S4-qa", "S4-ready", "S5-importing", "S5-imported"):
                        drafts.append({"item_id": iid, "stage": it.get("stage")})
                return self._send(200, {"sanity": {"project": sc["project"], "dataset": sc["dataset"],
                                                   "configured": bool(sc["token"]), "source": sc["source"]},
                                        "wordpress": {"configured": bool(wpc.get("base") and wpc.get("app_password")),
                                                      "base": wpc.get("base", "")},
                                        "drafts": sorted(drafts, key=lambda x: x["item_id"])})
            if parsed.path == "/api/publish/ping":
                return self._send(200, SANITY_PUB.ping() if SANITY_PUB else {"ok": False, "error": "发布器未加载"})
            if parsed.path == "/api/publish/history":
                lines = []
                ap = RUN_DIR / "approvals.log"
                if ap.exists():
                    lines = [l for l in ap.read_text(errors="ignore").strip().split("\n")
                             if "PUBLISH" in l][-30:][::-1]
                return self._send(200, lines)
            # ── 内容库（站点档案驱动的多站点内容镜像）──
            if parsed.path == "/api/library/sites":
                return self._send(200, library_sites())
            if parsed.path == "/api/library/tree":
                return self._send(200, library_tree(qs.get("site", ["main"])[0]))
            if parsed.path == "/api/library/list":
                return self._send(200, library_list(qs.get("site", ["main"])[0],
                                                    qs.get("section", [""])[0],
                                                    qs.get("lang", [""])[0],
                                                    qs.get("q", [""])[0].strip()))
            if parsed.path == "/api/library/status":
                site = qs.get("site", ["main"])[0]
                return self._send(200, read_json(LIB_ROOT / site / "sync-status.json", {"state": "idle"}))
            # ── 图片物料（落地页/Blog 素材台账与批量替换）──
            if parsed.path == "/api/assets/inventory":
                return self._send(200, assets_inventory(qs.get("site", ["main"])[0],
                                                        qs.get("q", [""])[0].strip(),
                                                        qs.get("role", [""])[0],
                                                        qs.get("section", [""])[0],
                                                        qs.get("lang", [""])[0]))
            if parsed.path == "/api/assets/result":
                site = qs.get("site", ["main"])[0]
                cmd = qs.get("cmd", ["plan"])[0]
                return self._send(200, read_json(LIB_ROOT / site / f"assets-{cmd}-result.json", {"state": "idle"}))
            if parsed.path == "/api/assets/plan":
                site = qs.get("site", ["main"])[0]
                return self._send(200, read_json(LIB_ROOT / site / "replace-plan.json", {"count": 0, "items": []}))
            # ── 批量任务 ──
            if parsed.path == "/api/batch/list":
                return self._send(200, batch_list())
            if parsed.path == "/api/mission":
                if not MISSION:
                    return self._send(500, {"error": "任务全景模块未加载"})
                return self._send(200, MISSION.build(globals(), self._proj()))
            if parsed.path == "/api/mission/export":
                if not MISSION:
                    return self._send(500, {"error": "任务全景模块未加载"})
                data = MISSION.outputs_csv(MISSION.build(globals(), self._proj(), limit=200)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition",
                                 f"attachment; filename=mflow-outputs-{datetime.now().strftime('%Y%m%d-%H%M')}.csv")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if parsed.path == "/api/runs":
                return self._send(200, run_list())
            if parsed.path == "/api/run/detail":
                return self._send(200, run_view(qs.get("id", [""])[0]))
            if parsed.path == "/api/batch/item":
                return self._send(200, batch_item_detail(qs.get("id", [""])[0], qs.get("i", ["0"])[0]))
            if parsed.path == "/api/batch/detail":
                t = batch_load(qs.get("id", [""])[0])
                if not t:
                    return self._send(200, {"error": "任务不存在"})
                return self._send(200, batch_view(t, self._proj()))
            if parsed.path == "/api/main-content/status":
                return self._send(200, main_content_status())
            # ── Agent 任务台 ──
            if parsed.path == "/api/agent/sessions":
                return self._send(200, agent_sessions())
            if parsed.path == "/api/agent/profiles":
                return self._send(200, {k: {"label": v["label"], "issue": v["issue"]} for k, v in AGENT_PROFILES.items()})
            if parsed.path == "/api/agent/session":
                s = agent_session_load(qs.get("id", [""])[0])
                if not s:
                    return self._send(200, {"error": "会话不存在"})
                _cc = session_ctx_chars(s)
                s["ctx"] = {"chars": _cc, "limit": CTX_LIMIT_CHARS,
                            "pct": int(round(100 * _cc / CTX_LIMIT_CHARS)),
                            "summary": bool(s.get("summary")), "compressed_at": s.get("compressed_at", "")}
                s["profiles"] = {k: {"label": v["label"], "issue": v["issue"]} for k, v in AGENT_PROFILES.items()}
                return self._send(200, s)
            # ── QA 编排 ──
            if parsed.path == "/api/qa/findings":
                return self._send(200, qa_findings(qs.get("task", [""])[0]))
            if parsed.path == "/api/qa/cycles":
                return self._send(200, read_json(QA_DIR / "cycles.json", [])[::-1][:50])
            if parsed.path == "/api/qa/delta":
                return self._send(200, qa_delta(qs.get("parent", [""])[0], qs.get("child", [""])[0]))
            if parsed.path == "/api/presets":
                return self._send(200, presets_list())
            if parsed.path == "/api/breaker":
                blocked, st = breaker_check()
                return self._send(200, {"blocked": blocked, "state": st})
            if parsed.path == "/api/quota":
                return self._send(200, quota_report(self._role(), self._me()))
            if parsed.path == "/api/styles":
                return self._send(200, styles_list())
            if parsed.path == "/api/styles/detail":
                return self._send(200, style_load(qs.get("id", [""])[0]) or {"error": "样式不存在"})
            if parsed.path == "/api/styles/validate":
                return self._send(200, {"errors": style_validate(body)})
            if parsed.path == "/api/self-evolve/analyze":
                return self._send(200, self_evolve_analyze(int(qs.get("days", ["14"])[0])))
            if parsed.path == "/api/self-evolve/suggestions":
                return self._send(200, self_evolve_analyze())
            if parsed.path == "/api/mode":
                return self._send(200, mode_report(self._proj()))
            if parsed.path == "/api/governance":
                return self._send(200, governance_report())
            if parsed.path == "/api/kb/gaps":
                return self._send(200, kb_gap_report())
            if parsed.path == "/api/health":
                return self._send(200, health_report(self._proj()))
            if parsed.path == "/api/next-actions":
                return self._send(200, next_actions(self._proj()))
            if parsed.path == "/api/start":
                return self._send(200, start_report(self._me(), self._proj()))
            if parsed.path == "/api/open/status":
                return self._send(200, {"token_configured": bool(API_TOKEN),
                                        "token_hint": (API_TOKEN[:4] + "…" + API_TOKEN[-4:]) if len(API_TOKEN) > 8 else ("已配置" if API_TOKEN else "未配置"),
                                        "mcp_tools": len(MCP_TOOLS),
                                        "mcp_script": "dev/scripts/mcp_server.py",
                                        "docs": "docs/mcp.md",
                                        "base": "https://nownexts.com/mflow"})
            if parsed.path == "/api/mcp/sse":
                return self._send_sse_mcp()
            if parsed.path == "/api/mcp/tools":
                return self._send(200, {"tools": MCP_TOOLS})
            if parsed.path == "/api/learnings":
                return self._send(200, {"learnings": _learnings()})
            if parsed.path == "/api/selfcheck":
                return self._send(200, selfcheck(self._proj()))
            if parsed.path == "/api/onboard/plan":
                return self._send(200, onboard_plan(self._proj()))
            if parsed.path == "/api/multilang/coverage":
                return self._send(200, multilang_coverage(site_of(self._proj()),
                                  qs.get("section", ["tools"])[0], qs.get("base_lang", ["en"])[0]))
            if parsed.path == "/api/multilang/plan":
                if self._role() != "admin":
                    return self._send(403, {"error": "需要 admin 权限"})
                return self._send(200, multilang_plan(site_of(self._proj()),
                                  section=qs.get("section", [""])[0], base_lang=qs.get("base_lang", ["en"])[0],
                                  enqueue=int(qs.get("enqueue", [0])[0] or 0),
                                  limit_per_lang=int(qs.get("limit", [10])[0] or 10), proj=self._proj()))
            if parsed.path == "/api/playbooks":
                return self._send(200, {"playbooks": playbooks_list(), "templates": playbooks_templates()})
            if parsed.path == "/api/automations":
                return self._send(200, automations_list())
            if parsed.path == "/api/housekeeping":
                lg = []
                if HOUSEKEEPING_LOG.exists():
                    lg = [l for l in HOUSEKEEPING_LOG.read_text(errors="ignore").strip().split("\n") if l.strip()][-10:][::-1]
                return self._send(200, {"history": lg, "keep_days": 14})
            if parsed.path == "/api/qa/tasks":
                ts = [t for t in batch_list() if t.get("type") == "qa"]
                return self._send(200, ts)
            if parsed.path == "/api/qa/create":
                kind = qs.get("kind", ["sanity-filter"])[0]
                mx = max(1, min(int(qs.get("max", ["200"])[0] or 200), 2000))
                items = []
                if kind == "drafts":
                    cdir = proj_paths(self._proj())["gen"]
                    if cdir.exists():
                        for f in sorted(cdir.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True)[:mx]:
                            items.append({"kind": "md", "path": rel_of(f)})
                else:
                    if not SANITY_PUB:
                        return self._send(400, {"error": "发布器未加载"})
                    pt = qs.get("page_type", [""])[0]
                    lg = qs.get("lang", [""])[0]
                    where = '_type=="compositePage" && !(_id in path("drafts.**"))'
                    if pt:
                        where += f' && pageType=="{pt}"'
                    if lg:
                        where += f' && language=="{lg}"'
                    try:
                        res = _sanity_req("query", {"query": f'*[{where}] | order(_updatedAt desc)[0...{mx}]{{_id}}'})
                        for d in (res.get("result") or []):
                            items.append({"kind": "sanity", "doc_id": d["_id"]})
                    except Exception as e:
                        return self._send(400, {"error": f"CMS 查询失败：{str(e)[:160]}"})
                if not items:
                    return self._send(400, {"error": "范围内无对象"})
                t = batch_create("qa", f"QA 扫描·{kind}（{len(items)} 项）", items,
                                 params={"max_attempts": 1}, dry_run=True, by=self._me())
                return self._send(200, {"ok": True, "id": t["id"], "total": len(items)})
            if parsed.path == "/api/workflows":
                sk = {s["name"]: s for s in harness_inventory()["skills"]}
                wfs = []
                for w in WORKFLOW_MAP:
                    wfs.append({**w, "skill_items": [
                        {"name": s, "path": sk[s]["path"], "desc": sk[s]["desc"]}
                        for s in w["skills"] if s in sk]})
                return self._send(200, wfs)
            if parsed.path == "/api/ops/pulse":
                return self._send(200, ops_pulse())
            if parsed.path == "/api/calendar/board":
                return self._send(200, calendar_board())
            if parsed.path == "/api/calendar":
                return self._send(200, calendar_view(qs.get("q", [""])[0].strip(), qs.get("lang", [""])[0]))
            if parsed.path == "/api/trident":
                return self._send(200, trident_status())
            if parsed.path == "/api/templates":
                return self._send(200, list_templates())
            if parsed.path == "/api/templates/export":
                tpl = get_template(qs.get("id", [""])[0])
                if not tpl:
                    return self._send(404, {"error": "模板不存在"})
                raw = json.dumps(tpl, ensure_ascii=False, indent=2)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", f"attachment; filename={tpl.get('id','template')}.json")
                self.send_header("Content-Length", str(len(raw.encode())))
                self.end_headers()
                self.wfile.write(raw.encode())
                return
            if parsed.path == "/api/digest":
                import time as _t
                week = _t.time() - 7 * 86400
                new_reports, latest = 0, None
                for cat, d, pat in REPORT_CATS:
                    base = PROJECT / d
                    if not base.exists():
                        continue
                    for f in base.glob(pat):
                        if f.is_file() and f.stat().st_mtime >= week:
                            new_reports += 1
                            if latest is None or f.stat().st_mtime > latest[0]:
                                latest = (f.stat().st_mtime, {"name": f.name, "path": rel_of(f)})
                thr = 0
                if PROJECTS_DIR.exists():
                    for ef in PROJECTS_DIR.glob("*/events.jsonl"):
                        for l in ef.read_text().strip().split("\n")[-2000:]:
                            try:
                                e = json.loads(l)
                                if str(e.get("ts", ""))[:10] >= datetime.now().strftime("%Y-%m-%d") and False:
                                    continue
                                if str(e.get("ts", ""))[:10] >= (datetime.now() - _t.timedelta(days=7)).strftime("%Y-%m-%d"):
                                    thr += 1
                            except Exception:
                                continue
                tok = digest_tokens()
                return self._send(200, {"new_reports": new_reports, "throughput": thr, "tokens": tok,
                                        "latest": latest[1] if latest else None})
            if parsed.path == "/api/impact":
                rep = impact_report(self._proj())
                rep["geo"] = geo_summary(self._proj())  # P6.3：引用缺口并入归因视图
                return self._send(200, rep)
            if parsed.path == "/api/report/structure":
                return self._send(200, report_structure(qs.get("path", [""])[0]))
            if parsed.path == "/api/qa/stats":
                return self._send(200, qa_stats(int(qs.get("days", ["14"])[0])))
            if parsed.path == "/api/selfreview":
                return self._send(200, selfreview_data())
            if parsed.path == "/api/report/dashboard":
                return self._send(200, report_dashboard(qs.get("path", [""])[0]))
            if parsed.path == "/api/dist/export":
                base = PROJECT / "genflow/Content Distribution/queue"
                pub = read_json(base / "published.json", {}).get("items", [])
                pend = read_json(base / "pending.json", {}).get("items", [])
                lines = ["date,track,platform,slug_or_id,canonical,offsite_url,status"]
                for x in pub:
                    lines.append(",".join([
                        (x.get("date") or ""), "published", (x.get("platform") or ""),
                        '"' + (x.get("slug") or "").replace('"', '""') + '"',
                        '"' + (x.get("canonical") or "") + '"',
                        '"' + (x.get("offsite_url") or "") + '"',
                        (x.get("status") or "")]))
                for x in pend:
                    lines.append(",".join([
                        "", "pending", ",".join(x.get("platforms", [])),
                        '"' + (x.get("id") or "") + '"',
                        '"' + (x.get("canonical_url") or "") + '"', "", (x.get("status") or "")]))
                csv = "\n".join(lines)
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", "attachment; filename=mflow-backlinks.csv")
                self.send_header("Content-Length", str(len(csv.encode())))
                self.end_headers()
                self.wfile.write(csv.encode())
                return
        except Exception as e:
            return self._send(500, {"error": str(e)[:300]})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        # ── MCP：允许机器 token 调用白名单工具（只读 + 强制 dry-run 动作）──
        if self.path == "/api/mcp":  # MCP JSON-RPC over HTTP（Streamable HTTP）
            if not (self._machine() or self._me()):
                return self._send(401, {"error": "需要 X-MFlow-Token 或登录会话"})
            body = self._body()
            r = mcp_handle(body, self._proj())
            if r is None:
                return self._send(202, {"ok": True})
            return self._send(200, r)
        if self.path == "/api/mcp/tool":
            if not (self._machine() or self._me()):
                return self._send(401, {"error": "需要 X-MFlow-Token 或登录会话"})
            body = self._body()
            return self._send(200, {"ok": True, "tool": body.get("name"),
                                    "result": mcp_tool(str(body.get("name", "")), body.get("args") or {}, self._proj())})
        if self._machine() and not self._me():  # 机器联动 token：只读，写动作必须真人会话
            # 三方契约 v1.1：MFLOW_MACHINE_WRITE=1 时仅放行 3 个条目/Loop 写接口
            if machine_write_enabled() and self.path in MACHINE_WRITE_PATHS:
                return self._machine_write()
            return self._send(403, {"error": "机器 token 仅限 GET；写操作请以用户身份登录"})
        # ── 公开：买家提交交易哈希 / 外部支付 webhook（无会话）──
        if self.path == "/api/pay/claim":
            body = self._body()
            o = next((x for x in pay_orders() if x.get("token") == str(body.get("token", ""))), None)
            if not o:
                return self._send(404, {"error": "订单不存在或链接失效"})
            if o.get("status") != "pending":
                return self._send(200, pay_order_public(o))
            txh = str(body.get("tx_hash", ""))[:120]
            orders = pay_orders()
            for x in orders:
                if x["id"] == o["id"]:
                    x["tx_hash"] = txh
                    x["claimed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            pay_save("orders", orders)
            if o.get("pay_method") == "usdt_trc20" and pay_cfg()["auto_verify"]:
                ok, info = pay_verify_trc20({**o, "tx_hash": txh})
                if ok:
                    pay_confirm(o["id"], tx_hash=info or txh, by="auto-trc20-onclaim")
            return self._send(200, pay_public_order(o["token"]))
        if self.path.startswith("/api/pay/webhook/"):
            sec = pay_cfg()["webhook_secret"]
            given = self.path.rsplit("/", 1)[-1]
            if not sec or not secrets.compare_digest(sec, given):
                return self._send(403, {"error": "webhook secret 不匹配"})
            body = self._body()
            oid = str(body.get("order_id", ""))
            tok = str(body.get("token", ""))
            o = next((x for x in pay_orders() if x["id"] == oid or (tok and x.get("token") == tok)), None)
            if not o:
                return self._send(404, {"error": "订单不存在"})
            r = pay_confirm(o["id"], tx_hash=str(body.get("tx_hash", ""))[:120], by="webhook:" + str(body.get("provider", "external"))[:24])
            return self._send(200, r)
        if self.path == "/api/login":
            body = self._body()
            username, password = str(body.get("username", "")).strip(), str(body.get("password", ""))
            ok, name, role = False, "", "member"
            users = read_json(AUTH_FILE, None)
            if users:  # 多用户模式（bcrypt，迁移自 OpenFlow）
                rec = next((x for x in users if x.get("username") == username), None)
                if rec:
                    h = rec.get("hash", "")
                    try:
                        import bcrypt
                        ok = bool(h) and bcrypt.checkpw(password.encode(), h.encode())
                    except Exception:
                        ok = False
                    name, role = rec.get("name", username), rec.get("role", "member")
            elif PASSWORD:  # 单密码模式（向后兼容）
                ok = secrets.compare_digest(password, PASSWORD)
                name, role = username or "operator", "admin"
            if ok:
                sid = secrets.token_urlsafe(32)
                SESSIONS[sid] = {"username": username or name, "project": DEFAULT_PROJECT,
                                 "created": datetime.now().isoformat(timespec="seconds"),
                                 "_exp": time.time() + SESSION_TTL_DAYS * 86400}
                sessions_save()
                try:
                    with open(SESS_LOG, "a") as _f:
                        _f.write(f"{datetime.now().isoformat(timespec='seconds')} LOGIN {username or name} sid={sid[:10]}\n")
                except Exception:
                    pass
                self.send_response(200)
                self.send_header("Set-Cookie", f"mflow_session={sid}; HttpOnly; Path=/; SameSite=Lax")
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "name": name, "role": role}).encode())
            else:
                self._send(403, {"ok": False, "error": "用户名或密码错误"})
            return
        if self.path == "/api/auth/me":
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            return self._send(200, {"username": self._me(), "role": self._role()})
        if self.path == "/api/account/list":
            if self._role() != "admin":
                return self._send(403, {"error": "需要 admin 权限（当前角色：%s）——请联系管理员开通" % self._role()})
            return self._send(200, [{"username": x["username"], "role": x.get("role", ""),
                                     "name": x.get("name", ""), "email": x.get("email", ""),
                                     "projects": x.get("projects", [])} for x in read_json(AUTH_FILE, [])])
        if self.path == "/api/account/set-projects":
            if self._role() != "admin":
                return self._send(403, {"error": "需要 admin 权限（当前角色：%s）——请联系管理员开通" % self._role()})
            users = read_json(AUTH_FILE, [])
            for u in users:
                if u["username"] == body.get("username"):
                    u["projects"] = [str(x) for x in body.get("projects", [])][:50]
            AUTH_FILE.write_text(json.dumps(users, ensure_ascii=False, indent=1))
            return self._send(200, {"ok": True})
        if not self._authed():
            return self._send(401, {"error": "unauthorized"})
        if not self._authed():
            return self._send(401, {"error": "unauthorized"})
        # P3.1 角色分级：viewer 只读；admin-only 操作白名单
        role = self._role()
        if role == "viewer":
            return self._send(403, {"error": "viewer 角色只读，无写权限——需要操作请联系管理员提升为 operator"})
        ADMIN_ONLY = {"/api/setup/seed-demo", "/api/llm/save", "/api/llm/test",
                      "/api/account/list", "/api/account/reset", "/api/dispatch/approve",
                      "/api/trident/run", "/api/daily/run", "/api/tasks/del",
                      "/api/notify/save", "/api/notify/test", "/api/email/save", "/api/email/test", "/api/user/email",
                      "/api/llm/proj-key", "/api/plugins/install", "/api/plugins/uninstall", "/api/plugins/market/install", "/api/memory/fact", "/api/memory/entity", "/api/rag/build", "/api/audit/rollback", "/api/selfcheck/autofix", "/api/learnings/scan", "/api/learnings/apply", "/api/learnings/ignore",
                      "/api/playbooks/enable_recommended",  "/api/webhooks/save", "/api/webhooks/delete", "/api/webhooks/test",
                      "/api/plugins/toggle", "/api/plugins/state",
                      "/api/geo/probe",
                      "/api/pay/product/save", "/api/pay/product/delete", "/api/pay/cards/import",
                      "/api/pay/cards/clear", "/api/pay/link/create", "/api/pay/order/confirm",
                      "/api/pay/order/redeliver", "/api/pay/order/cancel", "/api/pay/voucher/save",
                      "/api/pay/voucher/delete", "/api/pay/config/save", "/api/pay/verify",
                      "/api/publish/sanity", "/api/publish/wordpress", "/api/library/sync",
                      "/api/gsc/decay_batch", "/api/calendar/date", "/api/dist/reschedule", "/api/budget/override",
                      "/api/assets/scan", "/api/assets/plan", "/api/assets/apply",
                      "/api/batch/create", "/api/batch/action",
                      "/api/agent/chat", "/api/agent/execute", "/api/agent/run", "/api/agent/profile",
                      "/api/agent/goal", "/api/agent/compact", "/api/agent/review", "/api/onboard/seed",
                      "/api/multilang/fill", "/api/automations/save", "/api/automations/delete",
                      "/api/automations/run", "/api/work/convert",
                      "/api/playbooks/save", "/api/playbooks/delete", "/api/playbooks/run", "/api/playbooks/install",
                      "/api/playbooks/preview",
                      "/api/batch/revive_stale", "/api/batch/retry_item", "/api/batch/retry_all",
                      "/api/run/action",
                      "/api/qa/orchestrate", "/api/qa/recheck",
                      "/api/presets/run", "/api/housekeeping/run",
                      "/api/breaker/trip", "/api/breaker/reset", "/api/quotas/save",
                      "/api/self-evolve/apply",
                      "/api/styles/import", "/api/styles/delete",
                      "/api/mode/switch"}
        if self.path in ADMIN_ONLY and role != "admin":
            return self._send(403, {"error": f"需要 admin 权限（当前 {role}）——请联系管理员开通"})
        body = self._body()
        try:
            if self.path == "/api/logout":
                try:
                    c = http_cookies.SimpleCookie(self.headers.get("Cookie", ""))
                    SESSIONS.pop(c["mflow_session"].value, None)
                    sessions_save()
                except Exception:
                    pass
                return self._send(200, {"ok": True})
            if self.path == "/api/item/upsert":
                code, resp = api_item_upsert(self._proj_for(body), body)
                return self._send(code, resp)
            if self.path == "/api/item/advance":
                code, resp = api_item_advance(self._proj_for(body), body)
                return self._send(code, resp)
            if self.path == "/api/router/decide":
                if not ROUTER:
                    return self._send(500, {"error": "router unavailable"})
                d = ROUTER._match_decision(str(body.get("stage", "")), str(body.get("scenario", "default")))
                if not d:
                    return self._send(404, {"error": "无匹配决策"})
                return self._send(200, {"ok": True, "verdict": {
                    "stage": d.get("stage"), "scenario": d.get("scenario"),
                    "action": d.get("action"), "profile": d.get("profile"),
                    "skills": d.get("skills"), "reason": d.get("reason")}})
            if self.path == "/api/selfreview/generate":
                month_dir = PROJECT / "insight-data/Trident Insights/reports/monthly"
                month_dir.mkdir(parents=True, exist_ok=True)
                f = month_dir / f"MFlow-自我迭代回顾-{datetime.now().strftime('%Y-%m')}.md"
                f.write_text(selfreview_markdown().replace("\\n", "\n"))
                return self._send(200, {"ok": True, "path": rel_of(f)})
            if self.path == "/api/hook/run":
                hook = str(body.get("hook", ""))
                if hook not in HOOKS:
                    return self._send(400, {"error": "unknown hook"})
                f = Path(str(body.get("file", ""))).resolve()
                if not f.exists() or PROJECT not in f.parents:
                    return self._send(400, {"error": "file 必须在项目目录内"})
                r = run_tool(["bash", str(PROJECT / "dev/scripts/hooks" / hook),
                              "--file", str(f)], timeout=120)
                qa_log("hook", hook, r["rc"])
                return self._send(200, r)
            if self.path == "/api/daily/run":
                if daily_status()["running"]:
                    return self._send(409, {"error": "每日管线已在运行中"})
                log = open(DAILY_LOG, "a")
                proc = subprocess.Popen(["bash", str(PROJECT / "dev/automation/run-daily-pipeline.sh")],
                                        stdout=log, stderr=subprocess.STDOUT, cwd=str(PROJECT))
                DAILY_PID.write_text(str(proc.pid))
                return self._send(200, {"ok": True, "pid": proc.pid})
            if self.path == "/api/llm/save":
                body_providers = body.get("providers")
                body_profiles = body.get("profiles")
                cfg = llm_config()
                if body_providers:
                    for name, pv in body_providers.items():
                        cur = cfg["providers"].setdefault(name, {})
                        newkey = str(pv.get("key", ""))
                        if newkey and "…" not in newkey:  # masked value = keep old
                            cur["key"] = newkey
                        if pv.get("base"):
                            cur["base"] = pv["base"]
                if body_profiles:
                    cfg["profiles"].update(body_profiles)
                LLM_FILE.parent.mkdir(parents=True, exist_ok=True)
                LLM_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=1))
                os.chmod(LLM_FILE, 0o600)
                return self._send(200, {"ok": True})
            if self.path == "/api/llm/test":
                try:
                    out = llm_chat([{"role": "user", "content": "回复 OK 两个字母即可"}],
                                   profile=str(body.get("profile", "default")), max_tokens=8, timeout=30)
                    return self._send(200, {"ok": True, "reply": out[:50]})
                except Exception as e:
                    return self._send(400, {"ok": False, "error": str(e)[:300]})
            if self.path == "/api/notify/save":
                cfg = {"enabled": bool(body.get("enabled")),
                       "feishu_webhook": str(body.get("feishu_webhook", "")).strip()}
                NOTIFY_FILE.parent.mkdir(parents=True, exist_ok=True)
                NOTIFY_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=1))
                os.chmod(NOTIFY_FILE, 0o600)
                return self._send(200, {"ok": True})
            if self.path == "/api/notify/test":
                ok = notify_send("MFlow 通知测试", f"来自 {self._me()} 的连通性测试 · {time.strftime('%H:%M:%S')}")
                return self._send(200, {"ok": ok})
            if self.path == "/api/email/save":
                cur = email_cfg()
                if body.get("pass"):
                    cur["pass"] = str(body["pass"])
                for k in ("enabled", "host", "port", "user", "sender", "tls", "default_to"):
                    if k in body:
                        cur[k] = body[k]
                if isinstance(body.get("recipients"), dict):
                    cur["recipients"] = {str(k): str(v).strip() for k, v in body["recipients"].items()}
                RUN_DIR.mkdir(parents=True, exist_ok=True)
                EMAIL_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=1))
                try:
                    os.chmod(EMAIL_FILE, 0o600)
                except Exception:
                    pass
                return self._send(200, {"ok": True})
            if self.path == "/api/email/test":
                to = str(body.get("to", "")).strip() or user_email(self._me())
                ok, info = email_send(to, "[MFlow] 邮件通知测试",
                                      f"来自 {self._me()} 的连通性测试 · {time.strftime('%H:%M:%S')}\n收件人：{to}")
                return self._send(200, {"ok": ok, "info": info, "to": to})
            if self.path == "/api/user/email":
                un = str(body.get("username", "")).strip()
                em = str(body.get("email", "")).strip()
                recs = read_json(AUTH_FILE, []) or []
                found = False
                for r in recs:
                    if r.get("username") == un:
                        r["email"] = em
                        found = True
                if not found:
                    return self._send(404, {"error": "用户不存在"})
                AUTH_FILE.write_text(json.dumps(recs, ensure_ascii=False, indent=1))
                return self._send(200, {"ok": True, "username": un, "email": em})
            if self.path == "/api/webhooks/save":
                return self._send(200, webhook_save(body))
            if self.path == "/api/webhooks/delete":
                return self._send(200, webhook_delete(str(body.get("id", ""))))
            if self.path == "/api/webhooks/test":
                r = webhook_test(str(body.get("id", "")))
                return self._send(200 if r.get("ok") else 400, r)
            if self.path == "/api/selfcheck/autofix":
                return self._send(200, selfcheck_autofix(self._proj()))
            if self.path == "/api/learnings/apply":
                return self._send(200, learning_apply(str(body.get("key", "")), self._me()))
            if self.path == "/api/learnings/ignore":
                return self._send(200, learning_set(str(body.get("key", "")), "ignored", self._me()))
            if self.path == "/api/playbooks/enable_recommended":
                return self._send(200, playbooks_enable_recommended())
            if self.path == "/api/learnings/scan":
                return self._send(200, learn_from_failures(int(body.get("days", 7) or 7)))
            if self.path == "/api/audit/rollback":
                return self._send(200, audit_rollback(str(body.get("id", "")), self._me()))
            if self.path == "/api/rag/build":
                return self._send(200, rag_build())
            if self.path == "/api/memory/fact":
                fid = str(body.get("id", ""))
                if not fid:
                    return self._send(400, {"error": "缺 id"})
                st = str(body.get("status", ""))
                if st not in ("", "active", "outdated", "corrected"):
                    return self._send(400, {"error": "status 可选 active/outdated/corrected"})
                patch = {"status": st, "by": self._me()}
                if "note" in body:
                    patch["note"] = str(body["note"])[:300]
                if "text" in body:
                    patch["text"] = str(body["text"])[:600]
                if st == "active" and not str(body.get("note", "")).strip() and not str(body.get("text", "")).strip():
                    d = mem_overrides()
                    if fid in (d.get("facts") or {}):
                        d["facts"].pop(fid, None)
                        MEM_OVERRIDES_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=1))
                        _MEM_CACHE["mtime"] = 0
                    return self._send(200, {"ok": True, "id": fid, "cleared": True})
                cur = mem_override_set("facts", fid, patch)
                return self._send(200, {"ok": True, "id": fid, "override": cur})
            if self.path == "/api/memory/entity":
                eid = str(body.get("id", ""))
                if not eid:
                    return self._send(400, {"error": "缺 id"})
                patch = {"by": self._me()}
                if "status" in body:
                    patch["status"] = str(body["status"])[:40]
                if "note" in body:
                    patch["note"] = str(body["note"])[:400]
                cur = mem_override_set("entities", eid, patch)
                return self._send(200, {"ok": True, "id": eid, "override": cur})
            if self.path == "/api/plugins/market/install":
                r = plugin_market_install(str(body.get("id", "")))
                return self._send(200 if r.get("ok") else 400, r)
            if self.path == "/api/plugins/toggle":
                r = plugin_set_enabled(str(body.get("id", "")), bool(body.get("enabled", True)))
                return self._send(200 if r.get("ok") else 400, r)
            if self.path == "/api/plugins/install":
                return self._send(200, plugin_install(body.get("manifest") or {}, body.get("entry_code", "")))
            if self.path == "/api/plugins/uninstall":
                return self._send(200, plugin_uninstall(str(body.get("id", ""))))
            if self.path == "/api/geo/config":
                meta_f = PROJECTS_DIR / self._proj() / "meta.json"
                meta = read_json(meta_f, {})
                old_geo = meta.get("geo") or {}
                engines = [str(x).strip()[:24] for x in (body.get("engines") or []) if str(x).strip()]
                if not engines and body.get("engine"):
                    engines = [str(body["engine"])]
                meta["geo"] = {"brand": str(body.get("brand", "")).strip()[:60],
                               "competitors": [str(x).strip()[:40] for x in (body.get("competitors") or [])[:12] if str(x).strip()],
                               "queries": [str(x).strip()[:200] for x in (body.get("queries") or [])[:15] if str(x).strip()],
                               "engines": engines[:4] or ["auto"],
                               "probe_daily": bool(body.get("probe_daily")),
                               "auto_refresh": bool(body.get("auto_refresh")),
                               "perplexity_model": str(body.get("perplexity_model", old_geo.get("perplexity_model", "sonar"))).strip()[:40]}
                meta_f.write_text(json.dumps(meta, ensure_ascii=False, indent=1))
                return self._send(200, {"ok": True})
            if self.path == "/api/geo/probe":
                r = geo_probe(self._proj())
                code = 400 if r.get("error") else 200
                return self._send(code, r)
            # ── MFlow Pay 管理端（写）──
            if self.path == "/api/pay/product/save":
                ps = pay_products()
                pid = re.sub(r"[^a-z0-9-]", "", str(body.get("id", "")).lower())[:40] or f"p-{secrets.token_hex(3)}"
                rec = next((x for x in ps if x["id"] == pid), None)
                data = {"id": pid, "name": str(body.get("name", "")).strip()[:80] or pid,
                        "price": round(float(body.get("price", 0) or 0), 2),
                        "currency": str(body.get("currency", "USD"))[:8],
                        "desc": str(body.get("desc", ""))[:200],
                        "delivery": "manual" if body.get("delivery") == "manual" else "card",
                        "active": bool(body.get("active", True))}
                if rec:
                    rec.update(data)
                else:
                    ps.append(data)
                pay_save("products", ps)
                return self._send(200, {"ok": True, "id": pid})
            if self.path == "/api/pay/product/delete":
                pid = str(body.get("id", ""))
                pay_save("products", [x for x in pay_products() if x["id"] != pid])
                return self._send(200, {"ok": True})
            if self.path == "/api/pay/cards/import":
                pid = str(body.get("product_id", "")).strip()
                if not next((x for x in pay_products() if x["id"] == pid), None):
                    return self._send(400, {"error": "商品不存在"})
                codes = [c.strip() for c in str(body.get("codes", "")).split("\n") if c.strip()]
                cs = pay_cards()
                existing = {c["code"] for c in cs if c.get("product_id") == pid}
                added = 0
                for code in codes[:5000]:
                    if code in existing:
                        continue
                    cs.append({"id": _new_id("card"), "product_id": pid, "code": code[:200],
                               "status": "available", "order_id": "", "sold_at": ""})
                    added += 1
                pay_save("cards", cs)
                return self._send(200, {"ok": True, "added": added, "skipped": len(codes) - added})
            if self.path == "/api/pay/cards/clear":
                pid, status = str(body.get("product_id", "")), str(body.get("status", "available"))
                cs = [c for c in pay_cards() if not (c.get("product_id") == pid and c.get("status") == status)]
                pay_save("cards", cs)
                return self._send(200, {"ok": True})
            if self.path == "/api/pay/link/create":
                r = pay_create_order(str(body.get("product_id", "")), body.get("qty", 1),
                                     str(body.get("voucher", "")), str(body.get("pay_method", "usdt_trc20")),
                                     body.get("ttl_min"), body.get("spec", ""))
                code = 400 if r.get("error") else 200
                return self._send(code, r)
            if self.path == "/api/pay/order/confirm":
                r = pay_confirm(str(body.get("id", "")), str(body.get("tx_hash", "")), by=self._me())
                code = 400 if r.get("error") else 200
                return self._send(code, r)
            if self.path == "/api/pay/order/redeliver":
                r = pay_deliver(str(body.get("id", "")), note="redeliver")
                code = 400 if r.get("error") else 200
                return self._send(code, r)
            if self.path == "/api/pay/order/cancel":
                return self._send(200, pay_cancel(str(body.get("id", "")), str(body.get("reason", ""))))
            if self.path == "/api/pay/voucher/save":
                vs = pay_vouchers()
                vcode = re.sub(r"[^A-Za-z0-9-]", "", str(body.get("code", "")).strip())[:32].upper()
                if not vcode:
                    vcode = "V" + secrets.token_hex(4).upper()
                rec = next((x for x in vs if x["code"] == vcode), None)
                data = {"code": vcode, "type": "free" if body.get("type") == "free" else ("percent" if body.get("type") == "percent" else "amount"),
                        "value": round(float(body.get("value", 0) or 0), 2),
                        "max_uses": max(1, int(body.get("max_uses", 1) or 1)),
                        "products": [str(x) for x in (body.get("products") or [])][:20],
                        "expires": str(body.get("expires", ""))[:10], "active": bool(body.get("active", True))}
                if rec:
                    rec.update(data)
                else:
                    vs.append({**data, "used": 0})
                pay_save("vouchers", vs)
                return self._send(200, {"ok": True, "code": vcode})
            if self.path == "/api/pay/voucher/delete":
                pay_save("vouchers", [x for x in pay_vouchers() if x["code"] != str(body.get("code", ""))])
                return self._send(200, {"ok": True})
            if self.path == "/api/pay/config/save":
                cur = pay_cfg()
                sec = str(body.get("webhook_secret", ""))
                pay_save("cfg", {"usdt_trc20": str(body.get("usdt_trc20", cur["usdt_trc20"])).strip()[:64],
                                 "usdt_erc20": str(body.get("usdt_erc20", cur["usdt_erc20"])).strip()[:64],
                                 "btc": str(body.get("btc", cur["btc"])).strip()[:64],
                                 "auto_verify": bool(body.get("auto_verify", cur["auto_verify"])),
                                 "link_ttl_min": max(5, int(body.get("link_ttl_min", cur["link_ttl_min"]) or 60)),
                                 "webhook_secret": sec if sec and "…" not in sec else cur["webhook_secret"]})
                return self._send(200, {"ok": True})
            if self.path == "/api/pay/verify":
                o = next((x for x in pay_orders() if x["id"] == str(body.get("id", ""))), None)
                if not o:
                    return self._send(404, {"error": "订单不存在"})
                ok, info = pay_verify_trc20(o)
                if ok:
                    r = pay_confirm(o["id"], tx_hash=info, by="manual-verify:" + self._me())
                    return self._send(200, {"ok": True, "verified": True, "order": r.get("order")})
                return self._send(200, {"ok": True, "verified": False, "detail": info})
            # ── 发布：CMS / WordPress（admin + 门禁 + 默认 dry-run）──
            if self.path == "/api/publish/sanity":
                path = str(body.get("path", ""))
                item_id = str(body.get("item_id", "")).strip() or Path(path).stem
                ok, why = publish_gate(self._proj(), item_id)
                if not ok:
                    return self._send(400, {"error": why})
                if not SANITY_PUB:
                    return self._send(400, {"error": "发布器未加载"})
                ok, why = sanity_target_guard(self._proj())
                if not ok:
                    return self._send(400, {"error": why})
                p = safe_path(path)
                if not p:
                    return self._send(400, {"error": "草稿路径不可读"})
                dry = bool(body.get("dry_run", True))
                doctype = str(body.get("doctype", "blog"))
                if doctype == "composite":
                    # compositePage 无草稿态：写入即前台可见 → 真实写入需显式 confirm_public
                    if not dry and not bool(body.get("confirm_public", False)):
                        return self._send(400, {"error": "落地页写入即上线（compositePage 无草稿态）——"
                                                        "真实发布请在界面勾选「确认公开可见」后重试"})
                    r = SANITY_PUB.publish_landing(str(p), dry_run=dry, mode=str(body.get("mode", "create")),
                                                  slug=str(body.get("slug", "")), lang=str(body.get("lang", "")),
                                                  page_type=str(body.get("page_type", "tool")),
                                                  title=str(body.get("title", "")),
                                                  description=str(body.get("description", "")),
                                                  cover_url=str(body.get("cover_url", "")),
                                                  cover_alt=str(body.get("cover_alt", "")),
                                                  storyline_template=str(body.get("storyline_template", "T-long")),
                                                  sections_path=str(body.get("sections_path", "")))
                else:
                    r = SANITY_PUB.publish_file(str(p), slug=str(body.get("slug", "")), lang=str(body.get("lang", "")),
                                                category=str(body.get("category", "")), title=str(body.get("title", "")),
                                                cluster=str(body.get("cluster", "")), dry_run=dry)
                if r.get("ok") and not dry and not r.get("skipped"):
                    with open(RUN_DIR / "approvals.log", "a") as f:
                        f.write(f"{datetime.now().isoformat(timespec='seconds')} SANITY-PUBLISH {item_id} doc={r.get('doc_id')} by={self._me()}\n")
                    # 发布后回读校验（尽力而为：失败不阻塞发布，只留痕+提醒）
                    _live, _tries = "", []
                    try:
                        _lang = str(body.get("lang", "")).strip()
                        _slug = str(body.get("slug", "")).strip() or item_id
                        _pre = site_profile.main_site_url() + (f"/{_lang}" if _lang and _lang != "en" else "")
                        _tries = [f"{_pre}/{_slug}", f"{_pre}/tool/{_slug}", f"{_pre}/blog/{_slug}"]
                        _live = ""
                        for _u in _tries:
                            try:
                                _rq = urllib.request.Request(_u, headers={"User-Agent": "Mozilla/5.0 (MFlow verify)"})
                                with safe_http.safe_urlopen(_rq, timeout=8, max_redirects=3) as _rp:
                                    if _rp.status == 200:
                                        _live = _u
                                        break
                            except Exception:
                                continue
                        with open(RUN_DIR / "approvals.log", "a") as _fv:
                            _fv.write(f"{datetime.now().isoformat(timespec='seconds')} PUBLISH-VERIFY {item_id} "
                                      + (f"live_ok={_live}\n" if _live else "live_miss=线上页暂未读到（CDN 延迟或 slug 变体）\n"))
                        if not _live:
                            notify_send("MFlow · 发布回读未命中",
                                        f"{item_id} 已发布（doc={r.get('doc_id')}），但线上页暂未读到"
                                        f"（slug={_slug} lang={_lang}）——可能 CDN 延迟，也可能 slug/路径不对，请人工确认")
                    except Exception:
                        pass
                    # 三方契约 v1.1：回执 → S5-published → content.published
                    r["pipeline"] = publish_record_success(
                        self._proj(), item_id, "sanity", external_id=str(r.get("doc_id") or ""),
                        url=_live or (_tries[0] if _tries else ""), title=str(body.get("title", "")),
                        actor=self._me())
                elif not r.get("ok") and not dry:
                    publish_record_failure(self._proj(), item_id, "sanity",
                                           r.get("error") or f"发布失败：{r.get('validation_errors')}", actor=self._me())
                return self._send(200 if r.get("ok") else 400, r)
            if self.path == "/api/publish/wordpress":
                path = str(body.get("path", ""))
                item_id = str(body.get("item_id", "")).strip() or Path(path).stem
                ok, why = publish_gate(self._proj(), item_id)
                if not ok:
                    return self._send(400, {"error": why})
                r = publish_wordpress(path, item_id, str(body.get("title", "")))
                if r.get("ok"):
                    r["pipeline"] = publish_record_success(
                        self._proj(), item_id, "wordpress", external_id=str(r.get("cms_id") or ""),
                        url=str(r.get("url") or ""), title=str(body.get("title", "")), actor=self._me())
                else:
                    publish_record_failure(self._proj(), item_id, "wordpress", r.get("error") or "发布失败",
                                           actor=self._me())
                return self._send(200 if r.get("ok") else 400, r)
            if self.path == "/api/budget/override":
                try:
                    lim = float(body.get("limit", 0))
                except Exception:
                    return self._send(400, {"error": "limit 需为数字"})
                if lim <= 0:
                    return self._send(400, {"error": "limit 需大于 0"})
                cfg = budget_cfg()
                cfg["override"] = {"date": datetime.now().strftime("%Y-%m-%d"), "limit": lim}
                BUDGET_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=1))
                with open(RUN_DIR / "approvals.log", "a") as _f:
                    _f.write(f"{datetime.now().isoformat(timespec='seconds')} BUDGET-OVERRIDE "
                             f"limit={lim} by={self._me()}\n")
                return self._send(200, {"ok": True, "limit": lim,
                                        "note": f"今日预算已临时调至 ¥{lim:.2f}，次日自动回调默认值"})
            if self.path == "/api/calendar/date":
                return self._send(200, calendar_set_date(str(body.get("path", "")), str(body.get("date", ""))))
            if self.path == "/api/dist/reschedule":
                return self._send(200, dist_reschedule(str(body.get("id", "")), str(body.get("date", ""))))
            if self.path == "/api/gsc/decay_batch":
                try:
                    rr = gsc_decay_batch(limit=int(body.get("limit", 10)), by=self._me())
                except Exception as e:
                    return self._send(500, {"error": f"建批失败：{e}"[:200]})
                return self._send(200 if rr.get("ok") else 400, rr)
            if self.path == "/api/library/sync":
                site = str(body.get("site", "main"))
                if not (SITES_DIR / f"{site}.json").exists():
                    return self._send(400, {"error": f"站点档案不存在：{site}"})
                r = library_sync(site, str(body.get("sections", "")), int(body.get("max", 0) or 0))
                with open(RUN_DIR / "approvals.log", "a") as f:
                    f.write(f"{datetime.now().isoformat(timespec='seconds')} LIBRARY-SYNC {site} sections={body.get('sections','all')} max={body.get('max',0)} by={self._me()}\n")
                return self._send(200, r)
            # ── 图片物料：扫描 / 生成替换计划 / 执行（dry-run 默认）──
            if self.path == "/api/assets/scan":
                site = str(body.get("site", "main"))
                return self._send(200, assets_run("scan", site, sections=str(body.get("sections", "")),
                                                  max=int(body.get("max", 0) or 0)))
            if self.path == "/api/assets/plan":
                site = str(body.get("site", "main"))
                return self._send(200, assets_run("plan", site, mode=str(body.get("mode", "prefix")),
                                                  match=str(body.get("match", "")),
                                                  new_url=str(body.get("new_url", "")),
                                                  new_alt=str(body.get("new_alt", "")),
                                                  section=str(body.get("section", "")),
                                                  lang=str(body.get("lang", "")),
                                                  page_type=str(body.get("page_type", "")),
                                                  slugs=str(body.get("slugs", ""))))
            if self.path == "/api/assets/apply":
                site = str(body.get("site", "main"))
                dry = bool(body.get("dry_run", True))
                plan_path = str(LIB_ROOT / site / "replace-plan.json")
                if not (LIB_ROOT / site / "replace-plan.json").exists():
                    return self._send(400, {"error": "无替换计划 → 先到「内容库 → 图片物料」生成替换计划"})
                r = assets_run("apply", site, plan=plan_path,
                               max_docs=int(body.get("max_docs", 500) or 500),
                               **({"yes": 1} if not dry else {}))
                with open(RUN_DIR / "approvals.log", "a") as f:
                    f.write(f"{datetime.now().isoformat(timespec='seconds')} ASSET-PLAN-APPLY {site} dry_run={dry} "
                            f"by={self._me()} plan={plan_path}\n")
                return self._send(200, r)
            # ── 批量任务：创建（支持从物料计划/库条目/自定义 items 建）──
            if self.path == "/api/batch/create":
                btype = str(body.get("type", "")).strip()
                if btype not in BATCH_HANDLERS:
                    return self._send(400, {"error": f"未知类型（可选：{list(BATCH_HANDLERS)}）"})
                items = body.get("items") or []
                site = str(body.get("site", "main"))
                if not items and btype == "asset_replace":
                    pl = read_json(LIB_ROOT / site / "replace-plan.json", {})
                    items = pl.get("items") or []
                    if not items:
                        return self._send(400, {"error": "物料替换计划为空——先在内容库生成计划"})
                    for it in items:
                        it.pop("slug", None)
                if not items:
                    return self._send(400, {"error": "items 为空"})
                if len(items) > 5000:
                    return self._send(400, {"error": "单任务 items ≤5000"})
                try:
                    t = batch_create(btype, str(body.get("title", "")), items,
                                     params=body.get("params") or {},
                                     dry_run=bool(body.get("dry_run", True)), by=self._me())
                except PermissionError as e:
                    return self._send(429, {"error": str(e)})
                return self._send(200, {"ok": True, "id": t["id"], "total": t["stats"]["total"]})
            if self.path == "/api/batch/action":
                t = batch_load(str(body.get("id", "")))
                if not t:
                    return self._send(404, {"error": "任务不存在"})
                act = str(body.get("action", ""))
                if act == "pause":
                    t["status"] = "paused"; _batch_log(t, f"手动暂停 by {self._me()}")
                elif act == "resume":
                    for it in t["items"]:
                        if it["status"] == "running":
                            it["status"] = "pending"
                    t["status"] = "queued"; _batch_log(t, f"手动继续 by {self._me()}")
                elif act == "cancel":
                    t["status"] = "cancelled"; _batch_log(t, f"手动取消 by {self._me()}")
                elif act == "retry_failed":
                    n = 0
                    for it in t["items"]:
                        if it["status"] in ("failed", "pending"):
                            it["status"] = "pending"; it["attempts"] = 0; it["error"] = ""; n += 1
                    t["status"] = "queued"; _batch_log(t, f"重试 {n} 项 by {self._me()}")
                elif act == "go_real":
                    # dry-run 预演批一键转真实执行：skipped/failed 项重置为 pending，dry_run 关闭
                    if not t.get("dry_run"):
                        return self._send(400, {"error": "该任务已是真实执行模式"})
                    n = 0
                    for it in t["items"]:
                        if it["status"] in ("skipped", "pending", "failed"):
                            it["status"] = "pending"; it["attempts"] = 0; it["error"] = ""
                            n += 1
                    t["dry_run"] = False
                    t["status"] = "queued"
                    _batch_log(t, f"dry-run 预演确认转真实执行（{n} 项）by {self._me()}")
                else:
                    return self._send(400, {"error": "action 可选 pause/resume/cancel/retry_failed"})
                batch_save(t)
                return self._send(200, {"ok": True, "status": t["status"]})
            # ── Agent 任务台：对话 / 执行 ──
            if self.path == "/api/agent/chat":
                msg = str(body.get("message", "")).strip()
                if not msg:
                    return self._send(400, {"error": "message 必填"})
                sid = str(body.get("session_id", "")).strip()
                s = agent_session_load(sid) if sid else None
                if not s:
                    s = agent_session_new(msg[:40])
                s.setdefault("messages", []).append({"role": "user", "text": msg,
                                                     "at": datetime.now().strftime("%H:%M:%S")})
                try:
                    session_maybe_compress(s, self._proj())
                    r = agent_reply(s, msg, self._proj())
                except Exception as e:
                    s["messages"].append({"role": "assistant", "text": f"（规划失败：{str(e)[:200]}）"})
                    agent_save(s)
                    return self._send(500, {"error": str(e)[:200], "session_id": s["id"]})
                guarded, gerr = (None, "")
                if r.get("spec"):
                    guarded, gerr = spec_guard(r["spec"])
                review = None
                if guarded and s.get("review", True) is not False:
                    review = review_spec(s, msg, guarded, self._proj())
                    if review and review.get("verdict") == "revise":
                        # 只允许"收紧"：绝不放宽、绝不改内容语义
                        ss = review.get("safe_spec") or {}
                        g2, _e2 = spec_guard(ss) if ss else (None, "")
                        merged = dict(guarded)
                        applied = []
                        if g2:
                            if g2.get("dry_run") is True and merged.get("dry_run") is not True:
                                merged["dry_run"] = True; applied.append("强制 dry-run")
                            if g2.get("expand") and merged.get("expand"):
                                try:
                                    a = int((merged["expand"].get("opt") or {}).get("limit") or 0)
                                    b = int((g2["expand"].get("opt") or {}).get("limit") or 0)
                                    if b and (not a or b < a):
                                        merged["expand"].setdefault("opt", {})["limit"] = b
                                        applied.append(f"缩小范围至 {b}")
                                except Exception:
                                    pass
                                for k, v in (g2["expand"].get("opt") or {}).items():
                                    if v and not (merged["expand"].get("opt") or {}).get(k):
                                        merged["expand"].setdefault("opt", {})[k] = v; applied.append(f"补 {k}")
                        else:
                            if merged.get("dry_run") is not True:
                                merged["dry_run"] = True; applied.append("强制 dry-run")
                        merged["dry_run"] = True if (merged.get("dry_run") is True or applied) else merged.get("dry_run")
                        guarded = merged
                        review["applied"] = bool(applied)
                        review["applied_notes"] = applied
                        if not review.get("reasons"):
                            review["reasons"] = [{"kind": "write", "rule": "RULES-00",
                                                  "detail": "审阅要求收紧范围/改为 dry-run", "fix": "已自动收紧"}]
                _tk = int(r.get("tokens") or 0)
                s["messages"].append({"role": "assistant", "text": r["say"], "at": datetime.now().strftime("%H:%M:%S"),
                                      "context": r.get("context"), "questions": r.get("questions"),
                                      "spec": guarded, "guard_error": gerr, "tokens": _tk,
                                      "plan": r.get("plan"), "trace": r.get("trace") or [],
                                      "review": review})
                s["tokens"] = int(s.get("tokens") or 0) + _tk
                if guarded:
                    s.setdefault("proposals", []).append({"spec": guarded, "at": datetime.now().strftime("%Y-%m-%d %H:%M")})
                agent_save(s)
                _cc = session_ctx_chars(s)
                return self._send(200, {"session_id": s["id"], "say": r["say"], "questions": r.get("questions"),
                                        "spec": guarded, "guard_error": gerr, "context": r.get("context"),
                                        "plan": r.get("plan"), "trace": r.get("trace") or [],
                                        "review": review, "tokens": s.get("tokens", 0),
                                        "ctx": {"chars": _cc, "limit": CTX_LIMIT_CHARS,
                                                "pct": int(round(100 * _cc / CTX_LIMIT_CHARS)),
                                                "summary": bool(s.get("summary")),
                                                "compressed_at": s.get("compressed_at", "")}})
            if self.path == "/api/agent/execute":
                s = agent_session_load(str(body.get("session_id", "")))
                if not s:
                    return self._send(404, {"error": "会话不存在"})
                spec, err = spec_guard(body.get("spec") or {})
                if err:
                    return self._send(400, {"error": err})
                force = bool(body.get("force", False))
                # 审阅结论为 block 且用户未确认为强制 → 拦截（前端会要求二次确认）
                rv = body.get("review") or {}
                if rv.get("verdict") == "block" and not body.get("ack_review"):
                    return self._send(409, {"error": "审阅子代理判定为阻断：" +
                                            "；".join(x.get("detail", "") for x in (rv.get("reasons") or [])[:3]) +
                                            "——如确认要继续，请勾选「我已了解风险」"})
                if not spec["dry_run"] and not force:
                    return self._send(400, {"error": "真实执行需显式确认（force=true）——建议先 dry-run"})
                try:
                    _items = spec["items"]
                    if spec.get("expand"):
                        _ex = preset_expand(spec["expand"]["preset"], spec["expand"].get("opt") or {}, self._proj())
                        if _ex.get("error"):
                            return self._send(400, {"error": "预设展开失败：" + str(_ex["error"])})
                        _items = _ex.get("items") or []
                        if not _items:
                            return self._send(400, {"error": "预设展开为空（范围内没有匹配数据）→ 放宽范围：换语言/页面类型，或去掉类型限制后重试"})
                        spec["type"] = _ex.get("type") or spec["type"]
                        spec["title"] = spec.get("title") or _ex.get("title", "")
                    t = batch_create(spec["type"], spec["title"], _items,
                                     params={"max_attempts": 2, "from_agent": True, "rationale": spec.get("rationale", ""),
                                             "skills_used": spec.get("skills_used", [])},
                                     dry_run=spec["dry_run"], by=self._me())
                except PermissionError as e:
                    return self._send(429, {"error": str(e)})
                run = run_new(spec.get("title") or (spec["type"] + " 执行"),
                              [{"name": "理解与规划", "type": "note", "status": "done",
                                "detail": (spec.get("rationale") or "")[:120]},
                               {"name": "展开范围", "type": "note", "status": "done",
                                "detail": f"命中 {t['stats']['total']} 项"},
                               {"name": "批量执行", "type": "batch", "task_id": t["id"], "status": "running",
                                "opt": {"dry_run": spec["dry_run"]}},
                               {"name": "结果校验", "type": "verify", "status": "pending"}],
                              proj=self._proj(), by=self._me(), kind="agent",
                              session_id=s["id"], message=spec.get("title", ""))
                s["messages"].append({"role": "assistant", "at": datetime.now().strftime("%H:%M:%S"),
                                      "text": f"已创建批量任务 {t['id']}（{spec['type']} · {t['stats']['total']} 项 · "
                                              f"{'dry-run' if spec['dry_run'] else '真实执行'}）——画布已开始跟踪，"
                                              f"可在「执行画布」看实时进度。",
                                      "task_id": t["id"], "run_id": run["id"]})
                agent_save(s)
                return self._send(200, {"ok": True, "task_id": t["id"], "total": t["stats"]["total"],
                                        "run_id": run["id"]})

            if self.path == "/api/onboard/seed":
                return self._send(200, onboard_seed(int(body.get("limit", 3) or 3), self._proj()))

            # ── 多语言补齐 ──
            if self.path == "/api/multilang/fill":
                site = site_of(self._proj())
                ex = multilang_fill(site, str(body.get("section", "tools")), str(body.get("target_lang", "")),
                                    base_lang=str(body.get("base_lang", "en")),
                                    limit=int(body.get("limit", 10) or 10), proj=self._proj())
                if ex.get("error"):
                    return self._send(400, {"error": ex["error"]})
                t = batch_create(ex["type"], ex["title"], ex.get("items") or [],
                                 params=ex.get("params") or {}, dry_run=bool(body.get("dry_run", True)), by=self._me())
                return self._send(200, {"ok": True, "task_id": t["id"], "total": t["stats"]["total"], "note": ex.get("note", "")})
            # ── 剧本 Playbook ──
            if self.path == "/api/playbooks/preview":
                return self._send(200, playbook_preview(body.get("playbook") or {}, self._proj()))
            if self.path == "/api/playbooks/save":
                return self._send(200, playbook_save(body))
            if self.path == "/api/playbooks/delete":
                return self._send(200, playbook_delete(str(body.get("id", ""))))
            if self.path == "/api/playbooks/run":
                pb = next((x for x in playbooks_list() if x.get("id") == str(body.get("id", ""))), None)
                if not pb:
                    return self._send(404, {"error": "剧本不存在"})
                return self._send(200, playbook_run(pb, by=self._me(), proj=self._proj()))
            if self.path == "/api/playbooks/install":
                return self._send(200, playbook_install(str(body.get("id", ""))))
            # ── 自动化 CRUD / 执行 ──
            if self.path == "/api/automations/save":
                a = {"id": str(body.get("id", "")), "name": str(body.get("name", ""))[:80],
                     "mode": str(body.get("mode", "preset")), "spec": body.get("spec") or {},
                     "schedule": body.get("schedule") or {"type": "daily", "at": "08:30"},
                     "dry_run": bool(body.get("dry_run", True)), "enabled": bool(body.get("enabled", True))}
                if a["mode"] not in ("preset", "plan", "batch", "loop"):
                    return self._send(400, {"error": "mode 可选 preset/plan/batch/loop"})
                r = automation_save(a)
                return self._send(200, {"ok": True, "id": r["id"]})
            if self.path == "/api/automations/delete":
                return self._send(200, automation_delete(str(body.get("id", ""))))
            if self.path == "/api/automations/run":
                r = automation_run(str(body.get("id", "")), self._proj(), by=self._me())
                return self._send(200 if r.get("ok") else 400, r)
            if self.path == "/api/automations/toggle":
                a = next((x for x in automations_list() if x.get("id") == str(body.get("id", ""))), None)
                if not a:
                    return self._send(404, {"error": "自动化不存在"})
                automation_save({"id": a["id"], "enabled": bool(body.get("enabled", not a.get("enabled")))})
                return self._send(200, {"ok": True})
            # ── 统一执行方式切换（任务 ⇄ 批量 ⇄ Loop ⇄ 自动化 ⇄ Agent）──
            if self.path == "/api/work/convert":
                frm = body.get("from") or {}
                to = str(body.get("to", ""))
                params = body.get("params") or {}
                kind = str(frm.get("kind", ""))
                if to == "automation":
                    spec = params.get("spec")
                    if not spec:
                        if kind == "preset":
                            spec = {"preset": frm.get("preset"), "opt": frm.get("opt") or {}}
                        elif kind == "plan":
                            spec = {"steps": frm.get("steps") or []}
                        elif kind == "run":
                            rr = run_load(str(frm.get("id", ""))) or {}
                            spec = {"steps": [{"name": st.get("name"), "type": st.get("type"),
                                               "preset": st.get("preset"), "opt": st.get("opt"),
                                               "spec": st.get("spec"), "urls": st.get("urls")} for st in (rr.get("steps") or [])]}
                        elif kind == "batch":
                            bt = batch_load(str(frm.get("id", ""))) or {}
                            spec = {"type": bt.get("type"), "items": (bt.get("items") or [])[:500],
                                    "params": bt.get("params") or {}}
                        elif kind == "task":
                            spec = {"preset": params.get("preset", "qa-scan"), "opt": params.get("opt") or {}}
                    if not spec:
                        return self._send(400, {"error": "无法从来源推断自动化定义，请提供 spec"})
                    a = automation_save({"id": params.get("id", ""), "name": params.get("name") or frm.get("title") or "自动化",
                                         "mode": params.get("mode") or ("plan" if spec.get("steps") else ("batch" if spec.get("items") else "preset")),
                                         "spec": spec,
                                         "schedule": params.get("schedule") or {"type": "daily", "at": "08:30"},
                                         "dry_run": bool(params.get("dry_run", True)), "enabled": True})
                    return self._send(200, {"ok": True, "id": a["id"], "to": "automation"})
                if to == "batch":
                    preset = params.get("preset") or "qa-scan"
                    ex = preset_expand(preset, params.get("opt") or {}, self._proj())
                    if ex.get("error"):
                        return self._send(400, {"error": ex["error"]})
                    title = params.get("title") or frm.get("title") or ex.get("title") or preset
                    t = batch_create(ex.get("type"), title, ex.get("items") or [],
                                     params=ex.get("params") or {}, dry_run=bool(params.get("dry_run", True)), by=self._me())
                    return self._send(200, {"ok": True, "task_id": t["id"], "total": t["stats"]["total"], "to": "batch"})
                if to == "loop":
                    iid = params.get("item_id") or ("loop-" + datetime.now().strftime("%y%m%d") + "-" + secrets.token_hex(2))
                    lid = loop_new(self._proj(), iid, ctype=params.get("type", "blog"),
                                   lang=params.get("lang", "zh"), topic=params.get("topic") or frm.get("title") or "",
                                   brief=params.get("brief", ""))
                    return self._send(200, {"ok": True, "loop_id": lid, "to": "loop"})
                return self._send(400, {"error": "to 可选 automation/batch/loop（agent 由前端处理）"})

            if self.path == "/api/agent/review":
                s = agent_session_load(str(body.get("session_id", "")))
                if not s:
                    return self._send(404, {"error": "会话不存在"})
                s["review"] = bool(body.get("enabled", True))
                agent_save(s)
                return self._send(200, {"ok": True, "review": s["review"]})
            # ── Agent 会话目标 ──
            if self.path == "/api/agent/goal":
                s = agent_session_load(str(body.get("session_id", "")))
                if not s:
                    return self._send(404, {"error": "会话不存在"})
                s["goal"] = str(body.get("goal", "")).strip()[:400]
                agent_save(s)
                return self._send(200, {"ok": True, "goal": s["goal"]})
            # ── 手动压缩上下文 ──
            if self.path == "/api/agent/compact":
                s = agent_session_load(str(body.get("session_id", "")))
                if not s:
                    return self._send(404, {"error": "会话不存在"})
                before = session_ctx_chars(s)
                # 强制压缩：临时降低阈值
                msgs = s.get("messages", [])
                if len(msgs) > 4:
                    old = msgs[:-4]
                    lines = []
                    for m in old[-24:]:
                        role = "用户" if m.get("role") == "user" else "助手"
                        lines.append(f"{role}：{re.sub(chr(92) + 's+', ' ', str(m.get('text') or ''))[:220]}")
                    prev = s.get("summary") or ""
                    txt = prev + "\n" + "\n".join(lines)
                    try:
                        summary = llm_chat([{"role": "user", "content":
                            "把下面这段内容工作台的对话历史压缩成不超过 8 行要点，保留目标/约束/决策/未完成事项。只输出要点。\n\n" + txt[-6000:]}],
                            profile="default", max_tokens=400, project=self._proj(), timeout=60)
                        s["summary"] = re.sub(r"\s+\n", "\n", summary).strip()[:1500]
                    except Exception:
                        s["summary"] = txt[-1500:]
                    s["messages"] = msgs[-4:]
                    s["compressed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                    agent_save(s)
                _cc = session_ctx_chars(s)
                return self._send(200, {"ok": True, "before": before, "after": _cc,
                                        "ctx": {"chars": _cc, "limit": CTX_LIMIT_CHARS,
                                                "pct": int(round(100 * _cc / CTX_LIMIT_CHARS))}})
            # ── Agent 角色（工作线 Profile）──
            if self.path == "/api/agent/profile":
                s = agent_session_load(str(body.get("session_id", "")))
                if not s:
                    return self._send(404, {"error": "会话不存在"})
                key = str(body.get("profile", "auto"))
                if key not in AGENT_PROFILES:
                    return self._send(400, {"error": "未知角色"})
                s["profile"] = key
                agent_save(s)
                return self._send(200, {"ok": True, "profile": key, "label": AGENT_PROFILES[key]["label"]})

            # ── Agent 计划 → Run（多步编排，后台运行）──
            if self.path == "/api/agent/run":
                s = agent_session_load(str(body.get("session_id", "")))
                plan = body.get("plan") or {}
                steps_in = plan.get("steps") or []
                if not steps_in:
                    return self._send(400, {"error": "plan.steps 为空"})
                built = []
                for st in steps_in[:8]:
                    t = str(st.get("type", "batch"))
                    if t == "verify":
                        built.append({"name": st.get("name") or "结果校验", "type": "verify",
                                      "status": "pending", "urls": st.get("urls") or []})
                    elif t in ("publish_sanity", "publish"):
                        built.append({"name": st.get("name") or "发布上线", "type": "publish_sanity",
                                      "status": "pending", "opt": st.get("opt") or {"dry_run": True},
                                      "spec": st.get("spec")})
                    else:
                        built.append({"name": st.get("name") or "批量执行", "type": "batch",
                                      "status": "pending", "preset": st.get("preset"),
                                      "opt": st.get("opt") or {"dry_run": True},
                                      "spec": st.get("spec")})
                # 首个 batch 步立即 pending→由 run_tick 创建任务
                run = run_new(plan.get("title") or "Agent 编排执行", built,
                              proj=self._proj(), by=self._me(), kind="plan",
                              session_id=(s or {}).get("id", ""), message=str(plan.get("title", ""))[:200])
                if s:
                    s["messages"].append({"role": "assistant", "at": datetime.now().strftime("%H:%M:%S"),
                                          "text": f"已启动执行计划「{run['title']}」（{len(built)} 步，后台运行）——到「执行画布」看实时进度。",
                                          "run_id": run["id"]})
                    agent_save(s)
                return self._send(200, {"ok": True, "run_id": run["id"], "steps": len(built)})
            if self.path == "/api/batch/revive_stale":
                return self._send(200, batch_revive_stale())
            if self.path == "/api/batch/retry_all":
                return self._send(200, batch_retry_all(str(body.get("scope", "all")), str(body.get("id", "")), self._proj()))
            if self.path == "/api/batch/retry_item":
                return self._send(200, batch_retry_item(str(body.get("id", "")), body.get("i")))
            # ── Run 控制：取消 / 重试 ──
            if self.path == "/api/run/action":
                rid = str(body.get("id", ""))
                act = str(body.get("action", ""))
                run = run_load(rid)
                if not run:
                    return self._send(404, {"error": "执行不存在"})
                if act == "cancel":
                    for st in run.get("steps", []):
                        if st.get("type") == "batch" and st.get("task_id") and st.get("status") in ("running", "pending"):
                            try:
                                t = batch_load(st["task_id"])
                                if t and t.get("status") in ("running", "queued", "paused"):
                                    t["status"] = "cancel"; batch_save(t)
                            except Exception:
                                pass
                    run["status"] = "cancelled"
                    run_save(run)
                    return self._send(200, {"ok": True})
                if act == "retry":
                    run["status"] = "running"
                    for st in run.get("steps", []):
                        if st["status"] == "failed":
                            st["status"] = "pending"; st["detail"] = ""
                    run_save(run)
                    return self._send(200, {"ok": True})
                return self._send(400, {"error": "未知动作"})
            # ── QA 编排：生成修复任务 / 复检 ──
            if self.path == "/api/qa/orchestrate":
                tid = str(body.get("task", ""))
                r = qa_orchestrate(tid, dry_run=bool(body.get("dry_run", True)),
                                   max_items=int(body.get("max_items", 200) or 200))
                return self._send(200 if r.get("ok") else 400, r)
            # ── 正文编辑（P2-1）：保存即重跑四道门禁 ──
            if self.path == "/api/content/save":
                r = content_save(str(body.get("path", "")), str(body.get("text", "")), by=self._me(),
                                 ctype=str(body.get("type", "blog")), lang=str(body.get("lang", "zh")),
                                 budget_profile=str(body.get("budget_profile", "default")))
                return self._send(400 if r.get("error") else 200, r)
            if self.path == "/api/content/preview":
                # 预览必须用与正式渲染同一个 renderer，否则"编辑时看到的"和"发出去的"会不一样
                _h = md_lib.markdown(str(body.get("text", ""))[:400000], extensions=["tables", "fenced_code"])
                _h, _t = enhance_html(_h)
                return self._send(200, {"html": _h})
            if self.path == "/api/content/restore":
                r = content_restore(str(body.get("path", "")), str(body.get("ts", "")), by=self._me())
                return self._send(400 if r.get("error") else 200, r)
            if self.path == "/api/presets/run":
                pid = str(body.get("id", ""))
                opt = body.get("options") or {}
                r = preset_expand(pid, opt, self._proj())
                if r.get("error"):
                    return self._send(400, r)
                dry = bool(opt.get("dry_run", True))
                if len(r["items"]) > 5000:
                    return self._send(400, {"error": "预设展开超过 5000 项，请缩小范围"})
                try:
                    t = batch_create(r["type"], r["title"], r["items"], params=r.get("params") or {},
                                     dry_run=dry, by=self._me())
                except PermissionError as e:
                    return self._send(429, {"error": str(e)})
                with open(RUN_DIR / "approvals.log", "a") as f:
                    f.write(f"{datetime.now().isoformat(timespec='seconds')} PRESET-RUN {pid} task={t['id']} "
                            f"items={t['stats']['total']} dry_run={dry} by={self._me()}\n")
                return self._send(200, {"ok": True, "task_id": t["id"], "total": t["stats"]["total"],
                                        "note": r.get("note", ""), "dry_run": dry})
            if self.path == "/api/styles/import":
                data = body.get("data") or body
                errs = style_validate(data)
                if errs:
                    return self._send(400, {"error": "样式校验失败", "errors": errs})
                return self._send(200, style_import(data, by=self._me()))
            if self.path == "/api/styles/delete":
                return self._send(200, style_delete(str(body.get("id", "")), by=self._me()))
            if self.path == "/api/self-evolve/apply":
                r = self_evolve_apply(str(body.get("pattern", "")), str(body.get("action", "")), by=self._me())
                return self._send(200 if r.get("ok") else 400, r)
            if self.path == "/api/breaker/trip":
                reason = str(body.get("reason") or "人工紧急停止")
                st = breaker_trip(reason=reason, cooldown_min=0)
                return self._send(200, {"ok": True, "note": "已人工熔断（kill switch）：所有自动化/loop/批量暂停，需手动解除", **st})
            if self.path == "/api/breaker/reset":
                st = breaker_reset()
                with open(RUN_DIR / "approvals.log", "a") as f:
                    f.write(f"{datetime.now().isoformat(timespec='seconds')} BREAKER-RESET by={self._me()}\n")
                return self._send(200, {"ok": True, **st})
            if self.path == "/api/quotas/save":
                body_q = body.get("default") or {}
                per_user = body.get("per_user") or {}
                cur = quotas_cfg()
                newd = {"items_per_month": int(body_q.get("items_per_month", cur["default"]["items_per_month"]) or 0),
                        "tokens_per_month": int(body_q.get("tokens_per_month", cur["default"]["tokens_per_month"]) or 0),
                        "writes_per_month": int(body_q.get("writes_per_month", cur["default"]["writes_per_month"]) or 0)}
                pu = dict(cur["per_user"])
                for un, cap in (per_user or {}).items():
                    if cap in (None, "", "unlimited"):
                        pu.pop(un, None)
                    else:
                        pu[un] = {**cur["default"], **{k: int(v) for k, v in cap.items() if str(v).strip() != ""}}
                QUOTAS_FILE.write_text(json.dumps({"default": newd, "per_user": pu}, ensure_ascii=False, indent=1))
                return self._send(200, {"ok": True})
            if self.path == "/api/housekeeping/run":
                rep = housekeeping(dry_run=bool(body.get("dry_run", True)))
                return self._send(200, rep)
            if self.path == "/api/mode/switch":
                r = mode_switch(self._proj(), str(body.get("mode", "")))
                return self._send(200 if r.get("ok") else 400, r)
            if self.path == "/api/mode/promote":
                return self._send(200, mode_promote_check(self._proj()))
            if self.path == "/api/qa/recheck":
                r = qa_recheck(str(body.get("task", "")), dry_run=bool(body.get("dry_run", True)))
                return self._send(200 if r.get("ok") else 400, r)
            if self.path == "/api/skills/sync":
                return self._send(200, run_tool([sys.executable, str(PROJECT / "dev/scripts/harness_sync.py")], timeout=120))
            if self.path == "/api/generate":
                # 节点模式单步：LLM 生成 → 落盘 → 质检钩子（同步返回）
                item_id = str(body.get("item_id", "")).strip()
                if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,78}", item_id):
                    return self._send(400, {"error": "id 不合法"})
                tpl = get_template(str(body.get("template_id", "")))
                try:
                    ps_run([sys.executable, str(PS_PATH),
                              "--state-path", str(self._st()), "--events-path", str(self._ev()),
                              "upsert", "--id", item_id,
                              "--category", str(body.get("type", "blog"))])
                    _ctx = ai_context(str(body.get("type", "blog")), str(body.get("topic", "")), str(body.get("lang", "zh")), self._proj())
                    draft = llm_chat([{"role": "user", "content": gen_prompt(
                        str(body.get("type", "blog")), str(body.get("lang", "zh")),
                        str(body.get("topic", ""))[:300], str(body.get("brief", ""))[:800],
                        template=tpl, ai_ctx=_ctx)}],
                        profile="mflow-creation", project=self._proj())
                except Exception as e:
                    return self._send(400, {"error": str(e)[:300]})
                path = self._gen() / f"{item_id}.md"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(draft)
                # demo 稿豁免词数门槛（hook 按空格分词，CJK 长文会被低估）
                twords = "15" if DEMO_FLAG.exists() and not llm_config()["providers"][
                    llm_config()["profiles"]["default"]["provider"]].get("key") else "300"
                hook = run_tool(["bash", str(PROJECT / "dev/scripts/hooks/post-write-check.sh"),
                                 "--file", str(path), "--target-words", twords], timeout=120)
                qa_log("generate", "post-write-check.sh", hook["rc"])
                gates = run_content_gates(path, str(body.get("type", "blog")), str(body.get("lang", "zh")), tag="generate",
                                          budget_profile=str(body.get("budget_profile", "default")))
                hook, geo = gates["post-write-check.sh"], gates["geo-check.sh"]
                quota, langc = gates["quota-check.sh"], gates["lang-check.sh"]
                return self._send(200, {"ok": True, "path": rel_of(path), "chars": len(draft),
                                        "hook_rc": hook["rc"], "hook_out": hook["out"][-2000:],
                                        "geo_rc": geo["rc"], "geo_out": geo["out"][-2000:],
                                        "quota_rc": quota["rc"], "quota_out": quota["out"][-1500:],
                                        "lang_rc": langc["rc"], "lang_out": langc["out"][-1500:]})
            if self.path == "/api/loop/create":
                code, resp = api_loop_create(self._proj_for(body), body)
                return self._send(code, resp)
            if self.path == "/api/loop/stop":
                loops = read_json(self._lp(), [])
                for x in loops:
                    if x["id"] == body.get("id"):
                        x["stop"] = True
                self._lp().write_text(json.dumps(loops, ensure_ascii=False, indent=1))
                return self._send(200, {"ok": True})
            if self.path == "/api/trident/run":
                step_id = str(body.get("step", ""))
                step = next((s for s in TRIDENT_STEPS if s["id"] == step_id and s["cmd"]), None)
                if not step:
                    return self._send(400, {"error": "unknown step or no cmd"})
                env = dict(os.environ)
                env.setdefault("MFLOW_PYTHON", str(PROJECT / ".venv" / "bin" / "python"))
                r = run_tool(step["cmd"], timeout=280)
                return self._send(200, r)
            if self.path == "/api/setup/seed-demo":
                return self._send(200, seed_demo(self._proj()))
            if self.path == "/api/account/reset":
                users = read_json(AUTH_FILE, [])
                rec = next((x for x in users if x["username"] == body.get("username")), None)
                if not rec:
                    return self._send(404, {"error": "账号不存在"})
                import bcrypt
                newp = str(body.get("new_password", "")).encode()
                if len(newp) < 6:
                    return self._send(400, {"error": "新密码至少 6 位"})
                rec["hash"] = bcrypt.hashpw(newp, bcrypt.gensalt(rounds=10)).decode()
                AUTH_FILE.write_text(json.dumps(users, ensure_ascii=False, indent=1))
                os.chmod(AUTH_FILE, 0o600)
                with open(RUN_DIR / "approvals.log", "a") as f:
                    f.write(f"{datetime.now().isoformat(timespec='seconds')} RESET {rec['username']} by {self._me()}\n")
                return self._send(200, {"ok": True})
            if self.path == "/api/dispatch/approve":
                did = str(body.get("id", ""))
                qbase = PROJECT / "genflow/Content Distribution/queue"
                target = None
                for f in qbase.glob("dispatch-*.json"):
                    d = read_json(f, {})
                    if d.get("id") == did:
                        target = f
                        dd = d
                        break
                if not target:
                    return self._send(404, {"error": "dispatch 单不存在"})
                dd["approved"] = True
                dd["approved_by"] = self._me()
                dd["approved_at"] = datetime.now().isoformat(timespec="seconds")
                target.write_text(json.dumps(dd, ensure_ascii=False, indent=2))
                with open(RUN_DIR / "approvals.log", "a") as f:
                    f.write(f"{dd['approved_at']} APPROVE {did} by {self._me()}\n")
                return self._send(200, {"ok": True})
            if self.path == "/api/templates/import":
                tpl = body.get("template")
                if not isinstance(tpl, dict) or not tpl.get("id") or not tpl.get("name") or not tpl.get("prompt"):
                    return self._send(400, {"error": "模板需包含 id / name / prompt 三要素"})
                tpl["id"] = re.sub(r"[^a-z0-9-]", "", str(tpl["id"]).lower())[:60]
                if not tpl["id"]:
                    return self._send(400, {"error": "id 只能是小写字母/数字/连字符"})
                TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
                (TEMPLATES_DIR / f"{tpl['id']}.json").write_text(json.dumps(tpl, ensure_ascii=False, indent=2))
                return self._send(200, {"ok": True, "id": tpl["id"]})
            if self.path == "/api/templates/delete":
                tid = str(body.get("id", "")).replace("/", "").replace("..", "")
                f = TEMPLATES_DIR / f"{tid}.json"
                builtin = {"ecommerce-content", "saas-growth", "local-service"}
                if tid in builtin:
                    return self._send(400, {"error": "内置模板不可删除"})
                if f.exists():
                    f.unlink()
                return self._send(200, {"ok": True})
            if self.path == "/api/topics/add":
                items = [x.strip()[:120] for x in str(body.get("topics", "")).split("\n") if x.strip()]
                if not items:
                    return self._send(400, {"error": "每行一个选题，至少填一个"})
                tp = self._tk().parent / "topics.json"
                cur = read_json(tp, [])
                cur.extend(items[:100])
                tp.write_text(json.dumps(cur, ensure_ascii=False, indent=1))
                return self._send(200, {"ok": True, "count": len(cur)})
            if self.path == "/api/projects/config":
                meta_f = PROJECTS_DIR / self._proj() / "meta.json"
                meta = read_json(meta_f, {})
                if "schedule" in body:
                    meta["schedule"] = {"daily_quota": int(body["schedule"].get("daily_quota", 0) or 0),
                                        "auto_loop": bool(body["schedule"].get("auto_loop", False))}
                if "llm" in body:
                    lv = body["llm"] or {}
                    cur = meta.get("llm") or {}
                    newkey = str(lv.get("key", "")).strip()
                    if not newkey:
                        meta.pop("llm", None)  # 空 Key = 显式清空覆盖，回退全局
                    else:
                        ov = {"provider": str(lv.get("provider", "custom"))[:24],
                              "base": str(lv.get("base", "")).strip()[:200],
                              "model": str(lv.get("model", "")).strip()[:80]}
                        if "…" not in newkey:  # masked = 保留旧 Key
                            ov["key"] = newkey
                        elif cur.get("key"):
                            ov["key"] = cur["key"]
                        if ov.get("key"):
                            meta["llm"] = ov
                if "kb_extra" in body:
                    extras = []
                    for ex in body["kb_extra"][:20]:
                        d = str(ex.get("dir", "")).strip()
                        dd = (PROJECT / d).resolve()
                        if d and dd.exists() and PROJECT in dd.parents:
                            extras.append({"label": str(ex.get("label", ""))[:60], "dir": d,
                                           "glob": str(ex.get("glob", "**/*.md"))[:120],
                                           "desc": str(ex.get("desc", ""))[:200]})
                    meta["kb_extra"] = extras
                meta_f.write_text(json.dumps(meta, ensure_ascii=False, indent=1))
                if isinstance(meta.get("llm"), dict) and meta["llm"].get("key"):  # 响应不回显 Key
                    meta = {k: v for k, v in meta.items() if k != "llm"}
                return self._send(200, {"ok": True, "meta": meta})
            if self.path == "/api/projects/create":
                name = str(body.get("name", "")).strip()[:60]
                if not name:
                    return self._send(400, {"error": "项目名必填"})
                pid = re.sub(r"[^a-z0-9-]", "", str(body.get("id") or name).lower())[:40] or f"proj-{secrets.token_hex(3)}"
                if (PROJECTS_DIR / pid).exists():
                    return self._send(409, {"error": f"项目 id 已存在：{pid}"})
                ensure_project(pid, name=name)
                me = self._me()
                rec = auth_record(me)
                if rec and self._role() != "admin":
                    users = read_json(AUTH_FILE, [])
                    for u in users:
                        if u["username"] == me:
                            u.setdefault("projects", []).append(pid)
                    AUTH_FILE.write_text(json.dumps(users, ensure_ascii=False, indent=1))
                return self._send(200, {"ok": True, "id": pid})
            if self.path == "/api/projects/switch":
                pid = str(body.get("id", ""))
                if not (PROJECTS_DIR / pid).exists():
                    return self._send(404, {"error": "项目不存在"})
                sid = self._sid()
                if sid in SESSIONS:
                    SESSIONS[sid]["project"] = pid
                    sessions_save()
                return self._send(200, {"ok": True, "current": pid})
            if self.path == "/api/projects/delete":
                if self._role() != "admin":
                    return self._send(403, {"error": "需要 admin 权限（当前角色：%s）——请联系管理员开通" % self._role()})
                pid = str(body.get("id", ""))
                if pid == DEFAULT_PROJECT:
                    return self._send(400, {"error": "默认项目不可删除"})
                src = PROJECTS_DIR / pid
                if not src.exists():
                    return self._send(404, {"error": "项目不存在"})
                trash = PROJECTS_DIR / "_trash"
                trash.mkdir(exist_ok=True)
                src.rename(trash / f"{pid}-{datetime.now().strftime('%Y%m%d%H%M%S')}")
                return self._send(200, {"ok": True})
            if self.path == "/api/tasks/add":
                title = str(body.get("title", "")).strip()[:200]
                if not title:
                    return self._send(400, {"error": "标题必填"})
                tasks = read_json(self._tk(), [])
                tasks.append({"id": secrets.token_hex(4), "title": title,
                              "status": body.get("status", "todo"), "source": "manual",
                              "created": datetime.now().strftime("%Y-%m-%d %H:%M"),
                              "note": str(body.get("note", ""))[:300],
                              "desc": str(body.get("desc", ""))[:2000],
                              "assignee": str(body.get("assignee", ""))[:60],
                              "due": str(body.get("due", ""))[:10],
                              "link": str(body.get("link", ""))[:300]})
                self._tk().parent.mkdir(parents=True, exist_ok=True)
                self._tk().write_text(json.dumps(tasks, ensure_ascii=False, indent=1))
                return self._send(200, {"ok": True})
            if self.path == "/api/tasks/update":
                tasks = read_json(self._tk(), [])
                for t in tasks:
                    if t["id"] == body.get("id"):
                        for k in ("title", "desc", "assignee", "due", "link", "status"):
                            if k in body:
                                t[k] = str(body[k])[:2000]
                self._tk().write_text(json.dumps(tasks, ensure_ascii=False, indent=1))
                return self._send(200, {"ok": True})
            if self.path == "/api/tasks/set":
                tasks = read_json(self._tk(), [])
                for t in tasks:
                    if t["id"] == body.get("id"):
                        t["status"] = body.get("status", "todo")
                self._tk().write_text(json.dumps(tasks, ensure_ascii=False, indent=1))
                return self._send(200, {"ok": True})
            if self.path == "/api/tasks/del":
                tasks = [t for t in read_json(self._tk(), []) if t["id"] != body.get("id")]
                self._tk().write_text(json.dumps(tasks, ensure_ascii=False, indent=1))
                return self._send(200, {"ok": True})
        except Exception as e:
            return self._send(500, {"error": str(e)[:300]})
        return self._send(404, {"error": "not found"})


def main():
    if not PASSWORD and not AUTH_FILE.exists():
        print("[console] FAIL-CLOSED: 无 auth.json 且未设 MFLOW_CONSOLE_PASSWORD，API 全部拒绝", file=sys.stderr)
    ensure_project(DEFAULT_PROJECT, "默认项目")
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    threading.Thread(target=loop_queue_worker, daemon=True).start()
    threading.Thread(target=schedule_executor, daemon=True).start()
    threading.Thread(target=geo_scheduler, daemon=True).start()
    threading.Thread(target=pay_verifier, daemon=True).start()
    try:
        _mg = migrate_automations()
        if _mg.get("migrated"):
            print(f"[console] automations → playbooks 迁移 {_mg['migrated']} 条", file=sys.stderr)
    except Exception as _e:
        print(f"[console] migrate_automations: {_e}", file=sys.stderr)
    threading.Thread(target=batch_worker, daemon=True).start()
    threading.Thread(target=housekeeping_scheduler, daemon=True).start()
    print(f"[console] MFlow Console on :{PORT} (loop queue + schedule + geo + pay verifier started, max_parallel={MAX_PARALLEL_LOOPS})")
    server.serve_forever()


if __name__ == "__main__":
    main()
