#!/usr/bin/env python3
"""时雨LLM API Proxy v4"""
import json, sqlite3, time, sys, os, subprocess, tempfile
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import urlparse, parse_qs
from pathlib import Path

DATA_DIR = Path(__file__).parent / "data"
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "usage.db"
CONFIG_PATH = Path(__file__).parent / "config.json"
LOG_PATH = DATA_DIR / "proxy.log"
PORT = int(os.environ.get("PORT", 8899))

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        time TEXT DEFAULT (datetime('now','localtime')),
        provider TEXT, model TEXT, endpoint TEXT,
        prompt_tokens INTEGER DEFAULT 0,
        completion_tokens INTEGER DEFAULT 0,
        total_tokens INTEGER DEFAULT 0,
        status INTEGER, cost REAL DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value REAL DEFAULT 0)""")
    for c in ("total_requests","total_tokens","total_cost"):
        conn.execute("INSERT OR IGNORE INTO counters(name,value) VALUES(?,0)", (c,))
    conn.commit(); conn.close()
init_db()

DEFAULT_CONFIG = {"providers": [], "pricing": {
    "DeepSeek": {"deepseek-v4-pro":{"input":0.55,"output":2.19},"deepseek-v4-flash":{"input":0.27,"output":1.1},"default":{"input":0.55,"output":2.19}},
    "DeepSeek-Anthropic": {"deepseek-v4-pro":{"input":0.55,"output":2.19},"deepseek-v4-flash":{"input":0.27,"output":1.1},"default":{"input":0.55,"output":2.19}},
    "openai": {"default":{"input":2.5,"output":10}},
    "anthropic": {"default":{"input":3,"output":15}}
}}

def load_config():
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH) as f: return json.load(f)
        except: pass
    return json.loads(json.dumps(DEFAULT_CONFIG))

def save_config(cfg):
    with open(CONFIG_PATH,"w") as f: json.dump(cfg, f, indent=2, ensure_ascii=False)

def log_request(pname, model, ep, pt, ct, status):
    conn = sqlite3.connect(DB_PATH)
    total = pt + ct
    cfg = load_config()
    pr = cfg.get("pricing",{}).get(pname,{})
    mp = pr.get(model, pr.get("default",{"input":0,"output":0}))
    cost = (pt/1e6)*mp["input"] + (ct/1e6)*mp["output"]
    conn.execute("INSERT INTO requests(provider,model,endpoint,prompt_tokens,completion_tokens,total_tokens,status,cost) VALUES(?,?,?,?,?,?,?,?)",
                 (pname,model,ep,pt,ct,total,status,round(cost,6)))
    conn.execute("UPDATE counters SET value = value + 1 WHERE name = 'total_requests'")
    conn.execute("UPDATE counters SET value = value + ? WHERE name = 'total_tokens'", (total,))
    conn.execute("UPDATE counters SET value = value + ? WHERE name = 'total_cost'", (round(cost,6),))
    conn.commit(); conn.close()

def write_log(msg):
    """Append a timestamped line to the proxy log."""
    try:
        ts = time.strftime('%Y-%m-%d %H:%M:%S')
        with open(LOG_PATH, "a") as f:
            f.write(f"[{ts}] {msg}\n")
    except:
        pass

def build_curl_cmd(url, headers, max_time=900):
    """Build a curl command that uses a -K config file for headers/url.
    Avoids macOS ARG_MAX (≈256KB) when api_key + headers are long.
    The request body is streamed via stdin ('@-')."""
    cfg = tempfile.NamedTemporaryFile('w', delete=False, suffix='.curl')
    try:
        cfg.write(f'url = "{url}"\n')
        cfg.write('request = "POST"\n')
        for k, v in headers.items():
            # Escape backslashes and double quotes per curl config syntax
            v_esc = v.replace('\\', '\\\\').replace('"', '\\"')
            cfg.write(f'header = "{k}: {v_esc}"\n')
        cfg.write('data-binary = "@-"\n')
        cfg.close()
        return ["curl", "-s", "-N", "--max-time", str(max_time), "-K", cfg.name], cfg.name
    except Exception:
        try: os.unlink(cfg.name)
        except: pass
        raise


def strip_cache_control(obj):
    """Recursively remove cache_control from dicts. Destructive to input."""
    if isinstance(obj, dict):
        obj.pop("cache_control", None)
        for v in obj.values():
            strip_cache_control(v)
    elif isinstance(obj, list):
        for v in obj:
            strip_cache_control(v)

def extract_anth_tokens(data_str):
    """Extract tokens from Anthropic SSE stream.
    Handles: message_start/message_delta/message_stop, OpenAI flat usage,
    and unusual delta.usage placements seen on some upstreams."""
    tokens = {"input": 0, "output": 0}
    for line in data_str.split("\n"):
        if not line.startswith("data: "): continue
        payload = line[6:]
        if payload == "[DONE]": continue
        try:
            d = json.loads(payload)
        except: continue
        # Locate usage in any of the common positions
        usage = (
            d.get("usage")
            or d.get("message", {}).get("usage")
            or d.get("delta", {}).get("usage")
        )
        if not usage: continue
        if not tokens["input"]:
            tokens["input"] = usage.get("prompt_tokens") or usage.get("input_tokens", 0)
        # output_tokens can arrive in message_delta OR message_stop (final)
        if d.get("type") in ("message_delta", "message_stop") or usage.get("completion_tokens") or usage.get("output_tokens"):
            tokens["output"] = usage.get("completion_tokens") or usage.get("output_tokens", 0)
    return tokens

def find_provider(path, body):
    """Returns (provider, resolved_model) or (None, None).
    resolved_model is the actual model to send (after mapping)."""
    cfg = load_config()
    provs = cfg.get("providers",[])
    enabled = [p for p in provs if p.get("enabled",True)]
    model = body.get("model","") if isinstance(body, dict) else None

    def _proto_match(p):
        pt = p.get("type","openai")
        is_anth_path = "/v1/messages" in path
        if pt == "anthropic" and is_anth_path: return True
        if pt == "openai" and not is_anth_path: return True
        return False

    def _provider_supports(p, m):
        """Check if provider supports the requested model (exact, wildcard, or model_map key)."""
        if not m: return False
        for pat in p.get("models", []):
            if pat == m: return True
            if pat.endswith("*") and m.startswith(pat[:-1]): return True
        if m in (p.get("model_map", {}) or {}): return True
        return False

    def _provider_unsupported(p, m):
        """True if m is non-empty and provider doesn't support it (used to reject unmappable fallback)."""
        return bool(m) and not _provider_supports(p, m)

    def _substitute(p, m):
        """Pick a default model from the provider's config (used when requested model is unsupported).
        Returns None if provider has no concrete model to substitute with (only wildcards, no model_map)."""
        if m and _provider_supports(p, m):
            return m
        # Prefer first model_map value (the actual upstream model name)
        mappings = p.get("model_map", {}) or {}
        if mappings:
            return next(iter(mappings.values()))
        # Else first concrete model from patterns (skip wildcards)
        patterns = p.get("models", []) or []
        concrete = next((x for x in patterns if x and "*" not in x), None)
        return concrete  # ← 如果没有具体模型，返回 None 让调用方决定

    # 1) Match by model pattern (collect all, prefer protocol match)
    if model:
        matches = []
        for p in enabled:
            patterns = p.get("models",[])
            for pat in patterns:
                if pat == model:
                    matches.append(p); break
                elif pat.endswith("*") and model.startswith(pat[:-1]):
                    matches.append(p); break
        if matches:
            proto_matches = [p for p in matches if _proto_match(p)]
            p = proto_matches[0] if proto_matches else matches[0]
            return (p, model)
    # 2) Match by model mapping
    if model:
        for p in enabled:
            mappings = p.get("model_map",{})
            if model in mappings:
                return (p, mappings[model])
    # 3) Match by base_url path prefix
    for p in enabled:
        parsed = urlparse(p.get("base_url",""))
        bp = parsed.path.rstrip("/") if parsed.path else ""
        if bp and path.startswith(bp):
            return (p, _substitute(p, model))
    # 4) Match by protocol type
    for p in enabled:
        if p.get("type")=="anthropic" and "/v1/messages" in path:
            return (p, _substitute(p, model))
        if p.get("type")=="openai" and "/v1/" in path:
            return (p, _substitute(p, model))
    # 5) Fallback
    if enabled:
        p = enabled[0]
        return (p, _substitute(p, model))
    return (None, None)

class Handler(BaseHTTPRequestHandler):
    def log_message(self,f,*a): pass
    def _build_url(self, base, path):
        """Smart URL join: avoid double /v1 prefix."""
        bp = urlparse(base)
        base_path = bp.path.rstrip('/')
        if base_path and path.startswith(base_path):
            path = path[len(base_path):]
        return f"{base}{path}"
    def _rb(self):
        cl = int(self.headers.get('Content-Length',0))
        if cl>0:
            raw = self.rfile.read(cl)
            try: return json.loads(raw)
            except: return raw
        return None
    def _json(self,data,status=200):
        self.send_response(status)
        self.send_header("Content-Type","application/json")
        self.send_header("Access-Control-Allow-Origin","*")
        self.end_headers()
        self.wfile.write(json.dumps(data,ensure_ascii=False).encode())
    def _err(self,s,m): self._json({"error":m},s)

    def _api_list(self):
        cfg = load_config()
        safe = []
        for p in cfg.get("providers",[]):
            sp = dict(p)
            k = sp.get("api_key","")
            sp["api_key_masked"] = (k[:4]+"****"+k[-4:]) if k and len(k)>8 else k
            sp.setdefault("enabled",True)
            safe.append(sp)
        self._json(safe)

    def _api_save(self, body):
        if not isinstance(body,dict): return self._err(400,"Invalid JSON")
        provs = body.get("providers")
        if not isinstance(provs,list): return self._err(400,"providers must be array")
        clean = []
        for p in provs:
            if not p.get("name"): return self._err(400,"Need name")
            if not p.get("api_key"): return self._err(400,f"{p.get('name')} needs api_key")
            if not p.get("base_url"): return self._err(400,f"{p.get('name')} needs base_url")
            p.setdefault("type","openai")
            p.setdefault("enabled",True)
            clean.append({k:v for k,v in p.items() if k in ("name","type","base_url","api_key","enabled","models","model_map")})
        cfg = load_config()
        cfg["providers"] = clean
        save_config(cfg)
        self._json({"ok":True,"count":len(clean)})

    def _api_test(self, body):
        if not isinstance(body,dict): return self._err(400,"Invalid JSON")
        name = body.get("name",""); key = body.get("api_key","")
        base = body.get("base_url","").rstrip("/"); pt = body.get("type","openai")
        if pt == "openai":
            try:
                resp = urlopen(Request(f"{base}/models", headers={"Authorization":f"Bearer {key}"}), timeout=15)
                self._json({"ok":True,"status":resp.status,"name":name})
            except HTTPError as e:
                try: eb = e.read().decode()[:300]
                except: eb = ""
                self._json({"ok":False,"status":e.code,"error":eb})
            except Exception as e: self._json({"ok":False,"status":0,"error":str(e)})
        elif pt == "anthropic":
            test_models = ["deepseek-v4-flash", "claude-3-haiku-20240307"]
            last_err = None
            for tm in test_models:
                try:
                    resp = urlopen(Request(f"{base}/v1/messages",
                        data=json.dumps({"model":tm,"max_tokens":1,"messages":[{"role":"user","content":"hi"}]}).encode(),
                        headers={"x-api-key":key,"anthropic-version":"2023-06-01","Content-Type":"application/json"}), timeout=15)
                    self._json({"ok":True,"status":resp.status,"name":name,"tested_model":tm})
                    return
                except HTTPError as e: last_err = e
                except Exception as e: last_err = e
            if last_err:
                if isinstance(last_err, HTTPError):
                    try: eb = last_err.read().decode()[:300]
                    except: eb = ""
                    self._json({"ok":False,"status":last_err.code,"error":eb})
                else: self._json({"ok":False,"status":0,"error":str(last_err)})
        else: return self._err(400,f"Unknown type: {pt}")

    def _api_toggle(self, body):
        if not isinstance(body,dict): return self._err(400,"Invalid JSON")
        name = body.get("name","")
        if not name: return self._err(400,"Need provider name")
        cfg = load_config()
        for p in cfg.get("providers",[]):
            if p.get("name") == name:
                p["enabled"] = not p.get("enabled",True)
                save_config(cfg)
                self._json({"ok":True,"name":name,"enabled":p["enabled"]})
                return
        self._err(404,f"Provider '{name}' not found")

    def _api_clear(self, body):
        mode = body.get("mode", "all") if isinstance(body, dict) else "all"
        conn = sqlite3.connect(DB_PATH)
        if mode == "old":
            conn.execute("DELETE FROM requests WHERE date(time) < date('now','localtime')")
            deleted = conn.total_changes
            msg = f"Removed {deleted} records before today"
        else:
            conn.execute("DELETE FROM requests")
            deleted = conn.total_changes
            msg = f"Removed all {deleted} records"
        conn.commit(); conn.close()
        self._json({"ok": True, "deleted": deleted, "message": msg})

    def _api_pricing_get(self):
        cfg = load_config()
        self._json(cfg.get("pricing",{}))

    def _api_pricing_save(self, body):
        if not isinstance(body,dict): return self._err(400,"Invalid JSON")
        cfg = load_config()
        cfg["pricing"] = body
        save_config(cfg)
        self._json({"ok":True})

    def _api_logs(self):
        parsed = urlparse(self.path); qs = parse_qs(parsed.query)
        limit = min(int(qs.get('limit', [200])[0]), 500)
        if not LOG_PATH.exists():
            self._json({"lines": [], "count": 0})
            return
        with open(LOG_PATH, "rb") as f:
            f.seek(0, 2); size = f.tell()
            buf = b""; pos = size
            while pos > 0 and buf.count(10) <= limit:
                step = min(4096, pos); pos -= step
                f.seek(pos); buf = f.read(step) + buf
            lines = buf.decode("utf-8", errors="replace").strip().split("\n")
            lines = lines[-limit:] if len(lines) > limit else lines
            lines = [l.strip("\r") for l in lines if l.strip()]
        self._json({"lines": lines, "count": len(lines)})

    def _proxy_stream(self, p, path, body_str):
        base = p["base_url"].rstrip("/"); url = self._build_url(base, path)
        ptype = p.get("type", "openai"); api_key = p.get("api_key", "")
        if ptype == "anthropic":
            headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"}
        else:
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        try:
            cmd, cfg_path = build_curl_cmd(url, headers, max_time=900)
        except Exception as e:
            write_log(f"POST {path} → {p['name']} | STREAM SETUP ERROR: {e}")
            self._err(500, f"curl setup failed: {e}")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        client_disconnected = False
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            proc.stdin.write(body_str.encode())
            proc.stdin.close()
            all_data = b""
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk: break
                all_data += chunk
                try: self.wfile.write(chunk); self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    client_disconnected = True
                    break
            # Drain stderr (best-effort) so we can surface upstream error messages
            try:
                serr = proc.stderr.read().decode("utf-8", errors="replace").strip()
            except: serr = ""
            try: proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            model = json.loads(body_str).get("model","unknown")
            if ptype == "anthropic":
                tokens = extract_anth_tokens(all_data.decode("utf-8", errors="replace"))
            else:
                # OpenAI-style stream parser (also covers Anthropic-style nested usage)
                pt = 0; ct = 0
                for line in all_data.decode("utf-8", errors="replace").split("\n"):
                    if not line.startswith("data: "): continue
                    payload = line[6:]
                    if payload == "[DONE]": continue
                    try: chunk = json.loads(payload)
                    except: continue
                    usage = chunk.get("usage") or chunk.get("message", {}).get("usage") or chunk.get("delta", {}).get("usage")
                    if not usage: continue
                    pt = usage.get("prompt_tokens") or usage.get("input_tokens", pt or 0)
                    ct = usage.get("completion_tokens") or usage.get("output_tokens", ct or 0)
                tokens = {"input": pt, "output": ct}
            # Status: 499 if client disconnected AND no output produced; 200 otherwise
            if client_disconnected and tokens["input"] == 0 and tokens["output"] == 0:
                log_request(p["name"], model, path, 0, 0, 499)
                write_log(f"POST {path} → {p['name']} | model={model} | 499 (client disconnected) | in=0 out=0")
            else:
                status = 200 if not client_disconnected else 499
                log_request(p["name"], model, path, tokens["input"], tokens["output"], status)
                tag = "" if not client_disconnected else " (client disconnected mid-stream)"
                write_log(f"POST {path} → {p['name']} | model={model} | {status}{tag} | in={tokens['input']} out={tokens['output']}")
        except Exception as e:
            write_log(f"POST {path} → {p['name']} | STREAM ERROR: {e}")
        finally:
            try: os.unlink(cfg_path)
            except: pass

    def _proxy_nonstream(self, p, path, body):
        base = p["base_url"].rstrip("/"); url = self._build_url(base, path)
        ptype = p.get("type","openai"); api_key = p.get("api_key","")
        data = json.dumps(body).encode() if isinstance(body,dict) else (body if isinstance(body,bytes) else str(body).encode())
        if ptype == "anthropic":
            headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"}
        else:
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        try:
            req = Request(url, data=data, headers=headers)
            resp = urlopen(req, timeout=600)
            raw = resp.read()
            result = json.loads(raw)
            st = resp.status
            # Anthropic count_tokens 返回 {"input_tokens": N} (顶层), 不在 usage 内
            pt_direct = result.get("input_tokens") if isinstance(result, dict) else 0
            u = result.get("usage",{})
            model = result.get("model", body.get("model","unknown") if isinstance(body,dict) else "unknown")
            # 兼容 OpenAI 和 Anthropic 两种 usage 字段名
            pt = pt_direct or u.get("prompt_tokens") or u.get("input_tokens", 0)
            ct = u.get("completion_tokens") or u.get("output_tokens", 0)
            log_request(p["name"],model,path,pt,ct,st)
            write_log(f"POST {path} → {p['name']} | model={model} | {st} | in={pt} out={ct}")
            self.send_response(st)
            self.send_header("Content-Type","application/json")
            self.send_header("Access-Control-Allow-Origin","*")
            self.end_headers()
            self.wfile.write(raw)
        except HTTPError as e:
            err = e.read()
            model = body.get("model","unknown") if isinstance(body,dict) else "unknown"
            log_request(p["name"],model,path,0,0,e.code)
            write_log(f"POST {path} → {p['name']} | model={model} | ERR {e.code}")
            self.send_response(e.code)
            self.send_header("Content-Type","application/json")
            self.send_header("Access-Control-Allow-Origin","*")
            self.end_headers()
            self.wfile.write(err)
        except Exception as e:
            write_log(f"POST {path} → {p['name']} | ERROR: {e}")
            self._err(502, str(e))

    def do_POST(self):
        path = self.path; body = self._rb()
        if path == "/api/providers/save": return self._api_save(body)
        if path == "/api/providers/test": return self._api_test(body)
        if path == "/api/providers/toggle": return self._api_toggle(body)
        if path == "/api/records/clear": return self._api_clear(body)
        if path == "/api/pricing/save": return self._api_pricing_save(body)
        # count_tokens is not supported by upstream; return 501 explicitly
        if "/v1/messages/count_tokens" in path:
            self._json({"type":"error","error":{"type":"not_supported","message":"count_tokens is not supported by this proxy"}}, 501)
            return
        p, remap_model = find_provider(path, body)
        if p is None:
            write_log(f"POST {path} | ERR 502 | No provider configured")
            return self._err(502,"No provider configured")
        # If find_provider returned a model, the provider asked for a substitution
        # — apply it. If remap_model is None, the original model is fine (exact/wildcard match).
        if isinstance(body, dict) and remap_model:
            body["model"] = remap_model
        elif isinstance(body, dict) and remap_model is None and _provider_unsupported(p, body.get("model","")):
            write_log(f"POST {path} → {p['name']} | ERR 502 | Model '{body.get('model')}' not supported by provider")
            return self._err(502, f"Model '{body.get('model')}' not supported by provider '{p['name']}'. Add it to models/model_map.")
        # Strip cache_control for providers that don't support it (e.g. DeepSeek-Anthropic)
        if isinstance(body, dict):
            strip_cache_control(body)
        if isinstance(body, dict) and body.get("stream"):
            self._proxy_stream(p, path, json.dumps(body))
        else:
            self._proxy_nonstream(p, path, body)

    def do_GET(self):
        path = self.path
        if path in ("/","/dashboard"): return self._dashboard()
        if path == "/api/stats": return self._stats()
        if path.startswith("/api/recent"): return self._recent()
        if path == "/api/summary": return self._summary()
        if path == "/api/providers/list": return self._api_list()
        if path == "/api/pricing/get": return self._api_pricing_get()
        if path.startswith("/api/logs"): return self._api_logs()
        if path == "/icon.jpg":
            ip = Path(__file__).parent / "icon.jpg"
            if ip.exists():
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "max-age=3600")
                self.end_headers()
                with open(ip, "rb") as f: self.wfile.write(f.read())
                return
        self.send_error(404)

    def do_OPTIONS(self):
        self.send_response(200); self.send_header("Access-Control-Allow-Origin","*")
        self.send_header("Access-Control-Allow-Methods","GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers","*"); self.end_headers()

    def _stats(self):
        conn = sqlite3.connect(DB_PATH)
        rows = conn.execute("SELECT provider,model,COUNT(*),SUM(total_tokens),SUM(cost) FROM requests GROUP BY provider,model ORDER BY COUNT(*) DESC").fetchall()
        conn.close()
        self._json([{"provider":r[0],"model":r[1],"count":r[2],"tokens":r[3],"cost":round(r[4] or 0,6)} for r in rows])

    def _recent(self):
        parsed = urlparse(self.path); qs = parse_qs(parsed.query)
        page = int(qs.get('page', [1])[0]); size = int(qs.get('size', [20])[0])
        offset = (page - 1) * size
        conn = sqlite3.connect(DB_PATH)
        total = conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        rows = conn.execute("SELECT time,provider,model,endpoint,prompt_tokens,completion_tokens,total_tokens,status,cost FROM requests ORDER BY id DESC LIMIT ? OFFSET ?", (size, offset)).fetchall()
        conn.close()
        data = [{"time":r[0],"provider":r[1],"model":r[2],"endpoint":r[3],"prompt_tokens":r[4],"completion_tokens":r[5],"total_tokens":r[6],"status":r[7],"cost":r[8]} for r in rows]
        self._json({"data": data, "total": total, "page": page, "size": size})

    def _summary(self):
        conn = sqlite3.connect(DB_PATH)
        c = conn.execute("SELECT name,value FROM counters").fetchall()
        cd = {r[0]: r[1] for r in c}
        today = conn.execute("SELECT COUNT(*),SUM(total_tokens),SUM(cost) FROM requests WHERE date(time)=date('now','localtime')").fetchone()
        conn.close()
        self._json({"total_requests":int(cd.get("total_requests",0)),"total_tokens":int(cd.get("total_tokens",0)),"total_cost":round(cd.get("total_cost",0),6),
                    "today_requests":today[0] or 0,"today_tokens":today[1] or 0,"today_cost":round(today[2] or 0,6)})

    def _dashboard(self):
        self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8"); self.end_headers()
        with open(Path(__file__).parent / "dashboard.html", "rb") as f:
            html = f.read().decode().replace("{{PORT}}", str(PORT)).replace("{{DATA_DIR}}", str(DATA_DIR))
        self.wfile.write(html.encode())

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

if __name__=="__main__":
    print(f"\n  时雨LLM API Proxy v4\n  http://localhost:{PORT}/dashboard\n")
    server = ThreadedHTTPServer(("0.0.0.0",PORT), Handler)
    try: server.serve_forever()
    except KeyboardInterrupt: print("\nStopped"); server.shutdown()
