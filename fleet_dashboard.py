#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Claude Fleet Dashboard  ·  Claude 项目车队仪表盘
================================================
A tiny, zero-dependency local dashboard to watch many Claude Code projects at
once. It reads Claude Code's own session transcripts under ~/.claude/projects
and, for the folders you choose to watch, shows each project's live status:

    running  (green)  -- the agent is actively working
    waiting  (amber)  -- the model finished its turn; it's your move
    idle     (gray)   -- untouched for a while

Optionally, when you click "Refresh", it uses any OpenAI-compatible chat API
(DeepSeek, OpenAI, OpenRouter, a local Ollama, ...) to summarize each project's
latest model message into a few short bullets.

Everything is configured from the in-app Settings panel (gear icon) or in
fleet_config.json -- nothing is hard-coded. Runs only on 127.0.0.1 (local).

Run:    python fleet_dashboard.py
Stop:   press Ctrl+C in this window
"""

import os
import re
import sys
import json
import time
import threading
import subprocess
import webbrowser
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# ------------------------------------------------------------------ paths / config
HOME = os.path.expanduser("~")
CLAUDE_PROJECTS = os.path.join(HOME, ".claude", "projects")
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "fleet_config.json")

DEFAULT_CONFIG = {
    "roots": [],                 # folders to watch (each contains project subfolders)
    "focus": [],                 # starred / pinned project names
    "port": 8770,
    "running_seconds": 40,       # transcript touched within N seconds -> "running"
    "stale_days": 2,             # untouched for N days -> "idle"
    "summary_language": "zh",    # zh / en (UI can switch live)
    "api_enabled": True,
    "api_base_url": "https://api.deepseek.com",   # any OpenAI-compatible endpoint
    "api_key": "",
    "api_model": "deepseek-chat",
}

STATE = {"cfg": dict(DEFAULT_CONFIG), "last_api_error": ""}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    raw = {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        raw = {}
    if isinstance(raw, dict):
        cfg.update(raw)
        # migrate legacy deepseek_* keys -> generic api_* keys
        if not cfg.get("api_key") and raw.get("deepseek_api_key"):
            cfg["api_key"] = raw["deepseek_api_key"]
        if raw.get("deepseek_base_url") and not raw.get("api_base_url"):
            cfg["api_base_url"] = raw["deepseek_base_url"]
        if raw.get("deepseek_model") and not raw.get("api_model"):
            cfg["api_model"] = raw["deepseek_model"]
    for legacy in ("deepseek_api_key", "deepseek_base_url", "deepseek_model"):
        cfg.pop(legacy, None)
    for k, v in DEFAULT_CONFIG.items():
        cfg.setdefault(k, v)
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("Failed to save config:", e)


def open_folder(path):
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ caches
_cwd_cache = {}
_parse_cache = {}
_summary_cache = {}


def norm(p):
    if not p:
        return ""
    return os.path.normcase(os.path.normpath(p))


def read_first_cwd(path):
    if path in _cwd_cache:
        return _cwd_cache[path]
    cwd = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for _ in range(8):
                line = f.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("cwd"):
                    cwd = obj["cwd"]
                    break
    except Exception:
        pass
    _cwd_cache[path] = cwd
    return cwd


def tail_text(path, nbytes=65536):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - nbytes))
            data = f.read()
        return data.decode("utf-8", errors="replace")
    except Exception:
        return ""


def analyze_tail(text):
    lines = [l for l in text.splitlines() if l.strip()]
    assistant_text = None
    tool_name = None
    last_kind = None
    branch = None
    for line in reversed(lines):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if branch is None and isinstance(obj, dict) and obj.get("gitBranch"):
            branch = obj.get("gitBranch")
        t = obj.get("type")
        msg = obj.get("message") or {}
        role = msg.get("role")
        if last_kind is None:
            if t == "assistant" or role == "assistant":
                sr = msg.get("stop_reason")
                last_kind = "assistant_tool" if sr == "tool_use" else "assistant_end"
            elif t == "user" or role == "user":
                content = msg.get("content")
                is_tr = False
                if isinstance(content, list):
                    for b in content:
                        if isinstance(b, dict) and b.get("type") == "tool_result":
                            is_tr = True
                            break
                last_kind = "tool_result" if is_tr else "user"
        if (t == "assistant" or role == "assistant") and assistant_text is None:
            content = msg.get("content")
            if isinstance(content, str):
                assistant_text = content.strip()
            elif isinstance(content, list):
                parts = []
                for b in content:
                    if isinstance(b, dict):
                        if b.get("type") == "text" and b.get("text"):
                            parts.append(b["text"])
                        elif b.get("type") == "tool_use" and not tool_name:
                            tool_name = b.get("name")
                if parts:
                    assistant_text = "\n".join(parts).strip()
        if last_kind is not None and assistant_text is not None and branch is not None:
            break
    if not assistant_text:
        assistant_text = ("(using tool %s ...)" % tool_name) if tool_name else "(no model message yet)"
    full = " ".join(assistant_text.split())
    snippet = full[:180] + ("..." if len(full) > 180 else "")
    return {"full": full[:2000], "snippet": snippet,
            "last_kind": last_kind or "other", "branch": branch or ""}


def ago(seconds, lang="zh"):
    s = int(seconds)
    if lang == "en":
        if s < 15:
            return "just now"
        if s < 60:
            return "%ds ago" % s
        m = s // 60
        if m < 60:
            return "%dm ago" % m
        h = m // 60
        if h < 24:
            return "%dh ago" % h
        return "%dd ago" % (h // 24)
    if s < 15:
        return "刚刚"
    if s < 60:
        return "%d秒前" % s
    m = s // 60
    if m < 60:
        return "%d分钟前" % m
    h = m // 60
    if h < 24:
        return "%d小时前" % h
    return "%d天前" % (h // 24)


def build_project(name, folder, sessions, cfg, now, lang):
    focused = name in cfg.get("focus", [])
    if not sessions:
        return {"name": name, "folder": folder, "state": "none", "ago": "-",
                "snippet": "", "full": "", "sessions": 0, "running": 0,
                "mtime": 0, "branch": "", "focused": focused}
    latest = max(sessions, key=lambda s: s["mtime"])
    age = now - latest["mtime"]
    running_ct = sum(1 for s in sessions if now - s["mtime"] < cfg["running_seconds"])
    cached = _parse_cache.get(latest["path"])
    if cached and cached[0] == latest["mtime"]:
        info = cached[1]
    else:
        info = analyze_tail(tail_text(latest["path"]))
        _parse_cache[latest["path"]] = (latest["mtime"], info)
    is_end = info["last_kind"] == "assistant_end"
    if age >= cfg["stale_days"] * 86400:
        state = "idle"
    elif age < cfg["running_seconds"]:
        state = "waiting" if is_end else "running"
    else:
        state = "waiting"
    return {"name": name, "folder": folder, "state": state, "ago": ago(age, lang),
            "snippet": info["snippet"], "full": info["full"], "sessions": len(sessions),
            "running": running_ct, "mtime": latest["mtime"], "branch": info["branch"],
            "focused": focused}


def scan(lang="zh"):
    cfg = STATE["cfg"]
    now = time.time()
    by_cwd = {}
    if os.path.isdir(CLAUDE_PROJECTS):
        try:
            dirs = os.listdir(CLAUDE_PROJECTS)
        except OSError:
            dirs = []
        for d in dirs:
            dp = os.path.join(CLAUDE_PROJECTS, d)
            if not os.path.isdir(dp):
                continue
            try:
                files = os.listdir(dp)
            except OSError:
                continue
            for fn in files:
                if not fn.endswith(".jsonl"):
                    continue
                path = os.path.join(dp, fn)
                try:
                    mtime = os.path.getmtime(path)
                except OSError:
                    continue
                cwd = read_first_cwd(path)
                if not cwd:
                    continue
                by_cwd.setdefault(norm(cwd), []).append({"path": path, "mtime": mtime})

    projects = []
    for root in cfg.get("roots", []):
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            continue
        for nm in entries:
            if nm.startswith("_") or nm.startswith("."):
                continue
            folder = os.path.join(root, nm)
            if not os.path.isdir(folder):
                continue
            fkey = norm(folder)
            sess = []
            for k, v in by_cwd.items():
                if k == fkey or k.startswith(fkey + os.sep):
                    sess.extend(v)
            projects.append(build_project(nm, folder, sess, cfg, now, lang))

    order = {"waiting": 0, "running": 1, "idle": 2, "none": 3}
    projects.sort(key=lambda p: (0 if p["focused"] else 1,
                                 order.get(p["state"], 9), -p["mtime"]))
    return projects


# ------------------------------------------------------------------ LLM summary (OpenAI-compatible)
def llm_summarize(text, lang, cfg):
    if not cfg.get("api_enabled", True):
        return None
    key = (cfg.get("api_key") or "").strip()
    if not key or not text or text.startswith("("):
        return None
    base = (cfg.get("api_base_url") or "https://api.deepseek.com").rstrip("/")
    model = cfg.get("api_model") or "deepseek-chat"
    if lang == "en":
        sysmsg = ("You compress an AI assistant's latest message in a coding/research project into "
                  "2-4 ultra-short English bullets (each <= 8 words) capturing the current progress and "
                  "the next step. Output ONLY the bullets, one per line, each starting with '- '. "
                  "No preamble, no headings, no code.")
    else:
        sysmsg = ("你把某个项目里 AI 的最后一条消息浓缩成 2-4 条极简中文要点,每条不超过 15 个字,"
                  "概括当前进展和下一步。只输出要点,每行一条,以 '- ' 开头,不要任何多余文字。")
    payload = {"model": model,
               "messages": [{"role": "system", "content": sysmsg},
                            {"role": "user", "content": text[:2000]}],
               "temperature": 0.2, "max_tokens": 220, "stream": False}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    url = base + "/chat/completions"
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            j = json.loads(resp.read().decode("utf-8"))
        content = (j.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()
        bullets = []
        for line in content.splitlines():
            s = re.sub(r"^\s*(?:[-•*·]+|\d+[.)、])\s*", "", line).strip()
            if s:
                bullets.append(s)
        return bullets[:4] if bullets else None
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            body = ""
        STATE["last_api_error"] = "HTTP %s %s" % (e.code, body)
        return None
    except Exception as e:
        STATE["last_api_error"] = str(e)
        return None


def attach_cached(projects, lang):
    for p in projects:
        c = _summary_cache.get(norm(p["folder"]))
        p["summary"] = c["bullets"] if (c and c.get("lang") == lang) else None


def refresh_summaries(projects, lang, cfg):
    STATE["last_api_error"] = ""
    if not cfg.get("api_enabled", True) or not (cfg.get("api_key") or "").strip():
        for p in projects:
            attach_cached([p], lang)
        return 0
    todo = []
    for p in projects:
        if p["state"] == "none":
            p["summary"] = None
            continue
        c = _summary_cache.get(norm(p["folder"]))
        if c and c.get("lang") == lang and c.get("mtime") == p.get("mtime"):
            p["summary"] = c["bullets"]
        else:
            p["summary"] = None
            todo.append(p)

    def work(p):
        bl = llm_summarize(p.get("full") or p.get("snippet"), lang, cfg)
        if bl:
            _summary_cache[norm(p["folder"])] = {"mtime": p.get("mtime"), "lang": lang, "bullets": bl}
            p["summary"] = bl
        return p

    if todo:
        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(work, todo))
    return len(todo)


def make_payload(projects, extra=None):
    cfg = STATE["cfg"]
    counts = {"running": 0, "waiting": 0, "idle": 0, "none": 0, "total": len(projects)}
    for p in projects:
        counts[p["state"]] = counts.get(p["state"], 0) + 1
    out = {"generatedAt": time.time(), "counts": counts, "projects": projects,
           "hasRoots": bool(cfg.get("roots")),
           "apiConfigured": bool(cfg.get("api_enabled", True) and (cfg.get("api_key") or "").strip())}
    if extra:
        out.update(extra)
    return out


def set_focus(name, focused):
    cfg = STATE["cfg"]
    f = set(cfg.get("focus", []))
    if focused:
        f.add(name)
    else:
        f.discard(name)
    cfg["focus"] = sorted(f)
    save_config(cfg)


def apply_settings(body):
    cfg = STATE["cfg"]
    for k in ("summary_language", "api_base_url", "api_key", "api_model"):
        if isinstance(body.get(k), str):
            cfg[k] = body[k].strip()
    if isinstance(body.get("api_enabled"), bool):
        cfg["api_enabled"] = body["api_enabled"]
    if isinstance(body.get("roots"), list):
        cfg["roots"] = [str(r).strip() for r in body["roots"] if str(r).strip()]
    for k in ("running_seconds", "stale_days", "port"):
        if k in body:
            try:
                cfg[k] = int(body[k])
            except Exception:
                pass
    save_config(cfg)
    return [{"path": r, "exists": os.path.isdir(r)} for r in cfg.get("roots", [])]


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False), code and "application/json; charset=utf-8")

    def _body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        lang = (q.get("lang") or ["zh"])[0]
        cfg = STATE["cfg"]
        if u.path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif u.path == "/api/status":
            try:
                projects = scan(lang)
                attach_cached(projects, lang)
                self._json(make_payload(projects))
            except Exception as e:
                self._json({"error": str(e)}, 500)
        elif u.path == "/api/refresh":
            try:
                projects = scan(lang)
                n = refresh_summaries(projects, lang, cfg)
                self._json(make_payload(projects, {"summarized": n,
                                                   "apiError": STATE.get("last_api_error") or ""}))
            except Exception as e:
                self._json({"error": str(e)}, 500)
        elif u.path == "/api/config":
            self._json({"roots": cfg.get("roots", []),
                        "folders": [{"path": r, "exists": os.path.isdir(r)} for r in cfg.get("roots", [])],
                        "api_base_url": cfg.get("api_base_url", ""),
                        "api_key": cfg.get("api_key", ""),
                        "api_model": cfg.get("api_model", ""),
                        "api_enabled": cfg.get("api_enabled", True),
                        "summary_language": cfg.get("summary_language", "zh"),
                        "running_seconds": cfg.get("running_seconds", 40),
                        "stale_days": cfg.get("stale_days", 2)})
        elif u.path == "/api/open":
            path = (q.get("path") or [""])[0]
            self._json({"ok": bool(path and os.path.isdir(path) and open_folder(path))})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        lang = (q.get("lang") or ["zh"])[0]
        body = self._body()
        cfg = STATE["cfg"]
        if u.path == "/api/focus":
            if body.get("name"):
                set_focus(body["name"], bool(body.get("focused")))
            self._json({"ok": True})
        elif u.path == "/api/settings":
            folders = apply_settings(body)
            self._json({"ok": True, "folders": folders})
        elif u.path == "/api/test":
            testcfg = {"api_enabled": True,
                       "api_base_url": body.get("api_base_url") or cfg.get("api_base_url"),
                       "api_key": body.get("api_key") or cfg.get("api_key"),
                       "api_model": body.get("api_model") or cfg.get("api_model")}
            STATE["last_api_error"] = ""
            sample = "数据清洗已完成,下一步开始建模。" if lang == "zh" else "Data cleaning done; next step is modeling."
            bl = llm_summarize(sample, lang, testcfg)
            self._json({"ok": bool(bl), "bullets": bl or [], "error": STATE.get("last_api_error") or ""})
        else:
            self._json({"error": "not found"}, 404)


# ------------------------------------------------------------------ page
PAGE = r"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Claude Fleet Dashboard</title>
<style>
  :root{--bg:#0f1216;--panel:#171b22;--panel2:#1d222b;--line:#262c37;--txt:#e6e9ee;
        --dim:#8a94a6;--run:#39d98a;--wait:#ffcf4d;--idle:#5b6472}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--txt);
       font-family:"Segoe UI","Microsoft YaHei",system-ui,sans-serif;font-size:14px}
  header{position:sticky;top:0;background:#12161c;border-bottom:1px solid var(--line);padding:12px 20px;z-index:5}
  .top{display:flex;align-items:center;gap:14px;flex-wrap:wrap}
  h1{font-size:15px;margin:0;font-weight:650;letter-spacing:.5px;white-space:nowrap}
  .summary{display:flex;gap:8px;flex-wrap:wrap}
  .pill{padding:3px 10px;border-radius:999px;background:var(--panel2);border:1px solid var(--line);font-size:12.5px;white-space:nowrap}
  .pill.run{color:var(--run)}.pill.wait{color:var(--wait)}.pill.idle{color:var(--dim)}
  .spacer{flex:1}
  .ctrl{display:flex;align-items:center;gap:12px;color:var(--dim);font-size:12.5px;flex-wrap:wrap}
  .ctrl label{display:flex;align-items:center;gap:6px;cursor:pointer;user-select:none}
  .seg{background:var(--panel2);color:var(--dim);border:1px solid var(--line);padding:3px 9px;cursor:pointer;font-size:12px}
  .seg:first-child{border-radius:7px 0 0 7px}.seg:last-child{border-radius:0 7px 7px 0;border-left:none}
  .seg.on{background:#2a3340;color:var(--txt)}
  button.mini{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:7px;padding:5px 11px;cursor:pointer;font-size:12.5px}
  button.mini:hover{border-color:#3a4657}
  button.mini.primary{background:#233042;border-color:#38506b;color:#cfe3ff}
  button.mini:disabled{opacity:.55;cursor:default}
  .iconbtn{background:none;border:none;color:var(--dim);cursor:pointer;font-size:16px;padding:2px 4px}
  .iconbtn:hover{color:var(--txt)}
  #updated{color:var(--dim);font-size:12px;white-space:nowrap}
  #err{color:#ff7a7a;font-size:12.5px}
  main{padding:14px 20px 60px}
  #list{display:flex;flex-direction:column;gap:8px}
  .card{border:1px solid var(--line);border-radius:10px;background:var(--panel);padding:9px 14px 11px}
  .card:hover{border-color:#39424f}
  .card.focused{border-color:#2e5b3a;background:#141a15}
  .head{display:flex;align-items:center;gap:9px}
  .d{width:10px;height:10px;border-radius:50%;flex:0 0 auto}
  .d.running{background:var(--run);box-shadow:0 0 7px var(--run);animation:pulse 1.4s infinite}
  .d.waiting{background:var(--wait);box-shadow:0 0 7px var(--wait)}
  .d.idle{background:var(--idle)}.d.none{background:#3a414d}
  @keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
  .pname{font-weight:600;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:280px}
  .slabel{font-size:11px;padding:1px 8px;border-radius:999px;border:1px solid var(--line);white-space:nowrap}
  .slabel.running{color:var(--run);border-color:#1f5b40}.slabel.waiting{color:var(--wait);border-color:#5b4d18}
  .slabel.idle,.slabel.none{color:var(--dim)}
  .branch{color:var(--dim);font-size:11px}
  .head .sp{flex:1}
  .time{color:var(--dim);font-size:12px;white-space:nowrap}
  .star{cursor:pointer;color:#4a5361;font-size:15px;line-height:1}
  .card.focused .star{color:var(--wait)}
  .open{cursor:pointer;opacity:.5;font-size:14px}.open:hover{opacity:1}
  .body{margin:6px 0 0 19px}
  .bullets{margin:0;padding-left:16px}
  .bullets li{font-size:13.5px;color:#e2e7ef;line-height:1.75;margin:1px 0}
  .raw{font-size:12.5px;color:#9aa3b2;line-height:1.6}
  .hint{font-size:11.5px;color:#6b7482;margin-top:3px}
  .empty{color:var(--dim);padding:48px 20px;text-align:center}
  .empty p{margin:0 0 14px;font-size:14px}
  .modal{position:fixed;inset:0;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;z-index:50}
  .sheet{width:540px;max-width:94vw;max-height:88vh;overflow:auto;background:var(--panel);border:1px solid var(--line);border-radius:12px}
  .sheet-h{display:flex;justify-content:space-between;align-items:center;padding:14px 18px;border-bottom:1px solid var(--line);font-weight:600}
  .sheet-h .x{cursor:pointer;color:var(--dim);font-size:16px}
  .sheet-b{padding:4px 18px}
  .grp{padding:14px 0;border-bottom:1px solid var(--line)}.grp:last-child{border-bottom:none}
  .grp-t{font-size:12.5px;color:var(--dim);margin-bottom:9px;font-weight:600}
  .sheet .row{display:flex;align-items:center;gap:8px;margin:7px 0}
  .sheet .row>span{width:118px;color:var(--dim);font-size:12.5px;flex:0 0 auto}
  .sheet input,.sheet select{flex:1;background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:6px;padding:6px 8px;font-size:13px;min-width:0}
  .sheet input[type=number]{max-width:130px}
  .folderRow{display:flex;align-items:center;gap:8px;margin:5px 0;font-size:13px}
  .folderRow .fx{cursor:pointer;color:#c86;flex:0 0 auto}
  .folderRow .fp{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .folderRow .fs.ok{color:var(--run)}.folderRow .fs.bad{color:#e06}.folderRow .fs.unk{color:var(--dim)}
  .sheet-f{display:flex;justify-content:flex-end;gap:8px;padding:12px 18px;border-top:1px solid var(--line)}
  .note{font-size:11.5px;color:var(--dim)}
</style>
</head>
<body>
<header>
  <div class="top">
    <h1 id="title">Claude Fleet</h1>
    <div class="summary" id="summary"></div>
    <span id="err"></span>
    <div class="spacer"></div>
    <div class="ctrl">
      <div><button class="seg" id="langZh">中</button><button class="seg" id="langEn">EN</button></div>
      <label><input type="checkbox" id="hideNone" checked> <span id="lblHideNone"></span></label>
      <label><input type="checkbox" id="focusOnly"> <span id="lblFocusOnly"></span></label>
      <button class="mini" id="notifyBtn"></button>
      <button class="mini primary" id="refreshBtn"></button>
      <button class="iconbtn" id="settingsBtn" title="Settings">⚙</button>
      <span id="updated"></span>
    </div>
  </div>
</header>
<main>
  <div id="list"></div>
  <div class="empty" id="empty" style="display:none"></div>
</main>

<div id="settings" class="modal" style="display:none">
  <div class="sheet">
    <div class="sheet-h"><span id="setTitle">设置</span><span class="x" id="setClose">✕</span></div>
    <div class="sheet-b">
      <div class="grp">
        <div class="grp-t" id="setFoldersT"></div>
        <div id="folderList"></div>
        <div class="row"><input id="folderInput" placeholder=""><button class="mini" id="addFolder"></button></div>
        <div class="note" id="folderNote"></div>
      </div>
      <div class="grp">
        <div class="grp-t" id="setApiT"></div>
        <div class="row"><span id="lApiBase"></span><input id="apiBase" placeholder="https://api.deepseek.com"></div>
        <div class="row"><span id="lApiKey"></span><input id="apiKey" type="password" placeholder="sk-..."></div>
        <div class="row"><span id="lApiModel"></span><input id="apiModel" placeholder="deepseek-chat"></div>
        <div class="row"><span></span><button class="mini" id="testApi"></button><span id="testOut" class="note"></span></div>
        <div class="note" id="apiNote"></div>
      </div>
      <div class="grp">
        <div class="grp-t" id="setMiscT"></div>
        <div class="row"><span id="lLang"></span>
          <select id="setLang"><option value="zh">中文</option><option value="en">English</option></select></div>
        <div class="row"><span id="lRun"></span><input id="setRun" type="number" min="5"></div>
        <div class="row"><span id="lStale"></span><input id="setStale" type="number" min="1"></div>
      </div>
    </div>
    <div class="sheet-f"><button class="mini" id="setCancel"></button><button class="mini primary" id="setSave"></button></div>
  </div>
</div>

<script>
const T={
 zh:{title:'🚁 项目车队',running:'在跑',waiting:'等你',idle:'闲置',none:'无会话',focusOnly:'只看关注',hideNone:'隐藏无会话',
     notify:'开启桌面通知',notifyOn:'通知已开启',notifyNo:'通知被拒绝',refresh:'🔄 刷新+总结',refreshing:'总结中…',
     updated:'更新于',hint:'点「刷新+总结」生成要点',total:'共',noProj:'没有匹配的项目',
     setupBody:'还没有设置要监控的文件夹。点下面添加(比如你放项目的父目录)。',openSettings:'打开设置 ⚙',
     settings:'设置',folders:'监控的文件夹',add:'添加',folderPh:'例如 D:\\coding 或 /home/me/projects',
     folderNote:'填放着多个项目的父目录;仪表盘会显示它下面每个子文件夹。',
     api:'AI 总结接口(任意 OpenAI 兼容)',apiBase:'接口地址',apiKey:'API Key',apiModel:'模型',test:'测试',testing:'测试中…',
     testOk:'✓ 成功:',testFail:'✗ 失败:',apiNote:'留空则不做 AI 总结,只显示模型原话。数据仅在点刷新时发往你填的接口。',
     misc:'其他',defLang:'默认语言',runTh:'“在跑”阈值(秒)',staleTh:'“闲置”阈值(天)',save:'保存',cancel:'取消',
     noFolders:'(还没有文件夹)',waitNotify:'等你拍板'},
 en:{title:'🚁 Fleet',running:'Running',waiting:'Your turn',idle:'Idle',none:'No session',focusOnly:'Focused',hideNone:'Hide empty',
     notify:'Enable notifications',notifyOn:'Notifications on',notifyNo:'Blocked',refresh:'🔄 Refresh + summarize',refreshing:'Summarizing…',
     updated:'Updated',hint:'Click “Refresh + summarize” to generate',total:'total',noProj:'No matching projects',
     setupBody:'No watched folders yet. Add the parent folder that holds your projects.',openSettings:'Open settings ⚙',
     settings:'Settings',folders:'Watched folders',add:'Add',folderPh:'e.g. D:\\code or /home/me/projects',
     folderNote:'Point at a parent folder that contains project subfolders; each subfolder becomes a row.',
     api:'Summary API (any OpenAI-compatible)',apiBase:'Base URL',apiKey:'API key',apiModel:'Model',test:'Test',testing:'Testing…',
     testOk:'✓ OK:',testFail:'✗ Failed:',apiNote:'Leave key empty to skip AI summaries. Text is sent to your endpoint only when you click Refresh.',
     misc:'Other',defLang:'Default language',runTh:'“Running” within (s)',staleTh:'“Idle” after (days)',save:'Save',cancel:'Cancel',
     noFolders:'(no folders yet)',waitNotify:'is waiting for you'}
};
let lang=localStorage.getItem('fleet_lang')||(((navigator.language||'').toLowerCase().indexOf('zh')===0)?'zh':'en');
let focusOnly=localStorage.getItem('fleet_focusOnly')==='1';
let hideNone=localStorage.getItem('fleet_hideNone')!=='0';
let refreshing=false,notifyState='',lastData=null,prev={},first=true,setFolders=[];
function d(){return T[lang]}
function esc(s){const x=document.createElement('div');x.textContent=(s==null?'':s);return x.innerHTML}
function val(id){return document.getElementById(id).value}
function setVal(id,v){document.getElementById(id).value=(v==null?'':v)}

function applyStatic(){
  document.getElementById('title').textContent=d().title;
  document.getElementById('lblHideNone').textContent=d().hideNone;
  document.getElementById('lblFocusOnly').textContent=d().focusOnly;
  document.getElementById('notifyBtn').textContent=notifyState||d().notify;
  document.getElementById('refreshBtn').textContent=refreshing?d().refreshing:d().refresh;
  document.getElementById('refreshBtn').disabled=refreshing;
  document.getElementById('langZh').classList.toggle('on',lang==='zh');
  document.getElementById('langEn').classList.toggle('on',lang==='en');
  document.getElementById('hideNone').checked=hideNone;
  document.getElementById('focusOnly').checked=focusOnly;
}
function stateLabel(p){
  if(p.state==='running')return p.running>1?d().running+' · '+p.running:d().running;
  if(p.state==='waiting')return d().waiting;
  if(p.state==='idle')return d().idle;return d().none;
}
function bodyHtml(p){
  if(p.summary&&p.summary.length)return '<ul class="bullets">'+p.summary.map(b=>'<li>'+esc(b)+'</li>').join('')+'</ul>';
  let h='<div class="raw">'+esc(p.snippet||'')+'</div>';
  if(p.state!=='none'&&lastData&&lastData.apiConfigured)h+='<div class="hint">'+d().hint+'</div>';
  return h;
}
function render(){
  if(!lastData)return;
  const c=lastData.counts;
  document.getElementById('summary').innerHTML=
    '<span class="pill run">🟢 '+c.running+' '+d().running+'</span>'+
    '<span class="pill wait">🟡 '+c.waiting+' '+d().waiting+'</span>'+
    '<span class="pill idle">⚪ '+c.idle+' '+d().idle+'</span>'+
    '<span class="pill idle">· '+c.none+' '+d().none+' / '+d().total+' '+c.total+'</span>';
  document.getElementById('updated').textContent=d().updated+' '+new Date(lastData.generatedAt*1000).toLocaleTimeString();
  document.getElementById('err').textContent=lastData.apiError?('API: '+lastData.apiError.slice(0,80)):'';
  let list=(lastData.projects||[]).slice();
  if(hideNone)list=list.filter(p=>p.state!=='none');
  if(focusOnly)list=list.filter(p=>p.focused);
  const box=document.getElementById('list'),emp=document.getElementById('empty');
  if(list.length===0){
    box.innerHTML='';emp.style.display='block';
    if(lastData.hasRoots===false){
      emp.innerHTML='<p>'+d().setupBody+'</p><button class="mini primary" id="emptySet">'+d().openSettings+'</button>';
      const b=document.getElementById('emptySet');if(b)b.onclick=openSettings;
    }else emp.textContent=d().noProj;
  }else{
    emp.style.display='none';
    box.innerHTML=list.map(p=>{
      if(!first&&p.state==='waiting'&&prev[p.name]&&prev[p.name]!=='waiting')notify(p);
      return '<div class="card '+p.state+(p.focused?' focused':'')+'">'+
        '<div class="head">'+
          '<span class="d '+p.state+'"></span>'+
          '<span class="pname">'+esc(p.name)+'</span>'+
          '<span class="slabel '+p.state+'">'+esc(stateLabel(p))+'</span>'+
          ((p.branch&&p.branch!=='HEAD')?'<span class="branch">⎇ '+esc(p.branch)+'</span>':'')+
          '<span class="sp"></span>'+
          '<span class="time">'+esc(p.ago)+'</span>'+
          '<span class="star" data-act="star" data-name="'+esc(p.name)+'" data-focused="'+(p.focused?'1':'0')+'">'+(p.focused?'★':'☆')+'</span>'+
          '<span class="open" data-act="open" data-path="'+esc(p.folder)+'">📂</span>'+
        '</div><div class="body">'+bodyHtml(p)+'</div></div>';
    }).join('');
  }
  prev={};for(const p of (lastData.projects||[]))prev[p.name]=p.state;first=false;
}
function setData(data){if(data&&!data.error){lastData=Object.assign(lastData||{},data);render()}}
async function fetchStatus(){
  try{const r=await fetch('/api/status?lang='+lang,{cache:'no-store'});setData(await r.json())}
  catch(e){document.getElementById('err').textContent='· backend offline'}
}
async function doRefresh(){
  if(refreshing)return;refreshing=true;applyStatic();
  try{const r=await fetch('/api/refresh?lang='+lang,{cache:'no-store'});setData(await r.json())}
  catch(e){document.getElementById('err').textContent='· refresh failed'}
  refreshing=false;applyStatic();
}
function notify(p){
  if(window.Notification&&Notification.permission==='granted'){
    try{new Notification('🟡 '+p.name,{body:(p.summary&&p.summary[0])||p.snippet||d().waitNotify})}catch(e){}
  }
}
async function toggleFocus(name,cur){
  await fetch('/api/focus',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,focused:!cur})});
  fetchStatus();
}
/* ---- settings ---- */
function applySetLabels(){
  const x=d();
  document.getElementById('setTitle').textContent=x.settings;
  document.getElementById('setFoldersT').textContent=x.folders;
  document.getElementById('addFolder').textContent=x.add;
  document.getElementById('folderInput').placeholder=x.folderPh;
  document.getElementById('folderNote').textContent=x.folderNote;
  document.getElementById('setApiT').textContent=x.api;
  document.getElementById('lApiBase').textContent=x.apiBase;
  document.getElementById('lApiKey').textContent=x.apiKey;
  document.getElementById('lApiModel').textContent=x.apiModel;
  document.getElementById('testApi').textContent=x.test;
  document.getElementById('apiNote').textContent=x.apiNote;
  document.getElementById('setMiscT').textContent=x.misc;
  document.getElementById('lLang').textContent=x.defLang;
  document.getElementById('lRun').textContent=x.runTh;
  document.getElementById('lStale').textContent=x.staleTh;
  document.getElementById('setSave').textContent=x.save;
  document.getElementById('setCancel').textContent=x.cancel;
}
function renderFolders(){
  const box=document.getElementById('folderList');
  if(!setFolders.length){box.innerHTML='<div class="note">'+d().noFolders+'</div>';return}
  box.innerHTML=setFolders.map((f,i)=>{
    const cls=f.exists===true?'ok':(f.exists===false?'bad':'unk');
    const mark=f.exists===true?'✓':(f.exists===false?'✗':'?');
    return '<div class="folderRow"><span class="fx" data-i="'+i+'">✕</span><span class="fp">'+esc(f.path)+'</span><span class="fs '+cls+'">'+mark+'</span></div>';
  }).join('');
}
async function openSettings(){
  const r=await fetch('/api/config');const c=await r.json();
  setFolders=(c.folders||[]).map(f=>({path:f.path,exists:f.exists}));
  renderFolders();
  setVal('apiBase',c.api_base_url);setVal('apiKey',c.api_key);setVal('apiModel',c.api_model);
  setVal('setLang',c.summary_language);setVal('setRun',c.running_seconds);setVal('setStale',c.stale_days);
  document.getElementById('testOut').textContent='';
  applySetLabels();
  document.getElementById('settings').style.display='flex';
}
function closeSettings(){document.getElementById('settings').style.display='none'}
async function saveSettings(){
  const payload={roots:setFolders.map(f=>f.path),api_base_url:val('apiBase'),api_key:val('apiKey'),
    api_model:val('apiModel'),summary_language:val('setLang'),
    running_seconds:parseInt(val('setRun'))||40,stale_days:parseInt(val('setStale'))||2};
  await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  closeSettings();fetchStatus();
}
async function testApi(){
  document.getElementById('testOut').textContent=d().testing;
  try{
    const r=await fetch('/api/test?lang='+lang,{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({api_base_url:val('apiBase'),api_key:val('apiKey'),api_model:val('apiModel')})});
    const j=await r.json();
    document.getElementById('testOut').textContent=j.ok?(d().testOk+' '+(j.bullets[0]||'')):(d().testFail+' '+(j.error||'').slice(0,70));
  }catch(e){document.getElementById('testOut').textContent=d().testFail}
}
/* ---- events ---- */
document.getElementById('list').addEventListener('click',e=>{
  const el=e.target.closest('[data-act]');if(!el)return;
  if(el.dataset.act==='star')toggleFocus(el.dataset.name,el.dataset.focused==='1');
  else if(el.dataset.act==='open')fetch('/api/open?path='+encodeURIComponent(el.dataset.path));
});
document.getElementById('folderList').addEventListener('click',e=>{
  const x=e.target.closest('.fx');if(!x)return;setFolders.splice(+x.dataset.i,1);renderFolders();
});
document.getElementById('addFolder').onclick=()=>{
  const v=document.getElementById('folderInput').value.trim();if(!v)return;
  setFolders.push({path:v,exists:null});document.getElementById('folderInput').value='';renderFolders();
};
function setLang(l){lang=l;localStorage.setItem('fleet_lang',l);applyStatic();render();
  if(document.getElementById('settings').style.display==='flex')applySetLabels();}
document.getElementById('langZh').onclick=()=>setLang('zh');
document.getElementById('langEn').onclick=()=>setLang('en');
document.getElementById('hideNone').onchange=e=>{hideNone=e.target.checked;localStorage.setItem('fleet_hideNone',hideNone?'1':'0');render()};
document.getElementById('focusOnly').onchange=e=>{focusOnly=e.target.checked;localStorage.setItem('fleet_focusOnly',focusOnly?'1':'0');render()};
document.getElementById('refreshBtn').onclick=doRefresh;
document.getElementById('settingsBtn').onclick=openSettings;
document.getElementById('setClose').onclick=closeSettings;
document.getElementById('setCancel').onclick=closeSettings;
document.getElementById('setSave').onclick=saveSettings;
document.getElementById('testApi').onclick=testApi;
document.getElementById('settings').addEventListener('click',e=>{if(e.target.id==='settings')closeSettings()});
document.getElementById('notifyBtn').onclick=()=>{
  if(window.Notification)Notification.requestPermission().then(x=>{notifyState=(x==='granted')?d().notifyOn:(x==='denied'?d().notifyNo:'');applyStatic()});
};
applyStatic();fetchStatus();setInterval(fetchStatus,5000);
</script>
</body>
</html>
"""


def main():
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    STATE["cfg"] = load_config()
    cfg = STATE["cfg"]
    port = cfg.get("port", 8770)
    if "--port" in sys.argv:
        try:
            port = int(sys.argv[sys.argv.index("--port") + 1])
        except Exception:
            pass

    httpd = None
    for p in range(port, port + 15):
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            port = p
            break
        except OSError:
            continue
    if httpd is None:
        print("No free port in range %d-%d" % (port, port + 15))
        return

    url = "http://localhost:%d" % port
    print("=" * 56)
    print("  Claude Fleet Dashboard is running")
    print("  Open:   " + url)
    print("  Stop:   press Ctrl+C here")
    if not cfg.get("roots"):
        print("  Note:   no folders watched yet -- open the page and click the gear to add one")
    print("=" * 56)
    if "--no-open" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
