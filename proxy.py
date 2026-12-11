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
    # Atomic write: temp file + rename, so a crash mid-write can't corrupt config.json
    tmp = CONFIG_PATH.with_suffix(".tmp")
    with open(tmp,"w") as f: json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG_PATH)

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
    """Append a timestamped line to the proxy log. Rotates: >5MB → keep last 1MB."""
    try:
        ts = time.strftime('%Y-%m-%d %H:%M:%S')
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > 5*1024*1024:
            with open(LOG_PATH, "rb") as f:
                f.seek(-1024*1024, 2); tail = f.read()
            with open(LOG_PATH, "wb") as f:
                f.write(b"... (log rotated) ...\n" + tail)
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

def find_provider(path, body):
    """Returns (provider, resolved_model) or (None, None).
    resolved_model is the actual model to send (after mapping)."""
    cfg = load_config()
    provs = cfg.get("providers",[])
    enabled = [p for p in provs if p.get("enabled",True)]
    model = body.get("model","") if isinstance(body, dict) else None
    req_proto = "anthropic" if "/v1/messages" in path else "openai"

    def _types(p):
        """Return list of protocols this provider supports. Accepts str or list."""
        t = p.get("type", "openai")
        return t if isinstance(t, list) else [t]

    def _proto_match(p):
        return req_proto in _types(p)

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
            if proto_matches:
                return (proto_matches[0], model)
    # 2) Match by model mapping
    if model:
        for p in enabled:
            mappings = p.get("model_map",{})
            if model in mappings:
                return (p, mappings[model])
    # 3) Match by protocol type (before path prefix — a base_url ending in /v1
    #    would otherwise greedily capture every unmatched /v1/* request)
    for p in enabled:
        if "anthropic" in _types(p) and "/v1/messages" in path:
            return (p, _substitute(p, model))
        if "openai" in _types(p) and "/v1/" in path:
            return (p, _substitute(p, model))
    # 4) Match by base_url path prefix
    for p in enabled:
        parsed = urlparse(p.get("base_url",""))
        bp = parsed.path.rstrip("/") if parsed.path else ""
        if bp and path.startswith(bp):
            return (p, _substitute(p, model))
    # 5) Fallback
    if enabled:
        p = enabled[0]
        return (p, _substitute(p, model))
    return (None, None)

class Handler(BaseHTTPRequestHandler):
    def log_message(self,f,*a): pass
    def _resolve_proto(self, p, path):
        """Determine effective protocol + base_url for this request.
        Honors provider's 'protocol_urls' override for the incoming protocol."""
        req_proto = "anthropic" if "/v1/messages" in path else "openai"
        types = p.get("type")
        if isinstance(types, list):
            ptype = req_proto if req_proto in types else (types[0] if types else "openai")
        else:
            ptype = types or "openai"
        # Allow per-protocol base_url override
        pu = p.get("protocol_urls", {}) or {}
        base = (pu.get(req_proto) or p.get("base_url") or "").rstrip("/")
        return ptype, base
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

    def _balance_get(self, url, headers):
        resp = urlopen(Request(url, headers=headers), timeout=15)
        raw = resp.read().decode()
        return json.loads(raw)

    def _query_balance(self, p):
        """Try to query a provider's balance using its known upstream API.
        Returns a dict {balance, currency, ...} or None if unsupported."""
        base = (p.get("base_url") or "").rstrip("/")
        key = p.get("api_key","")
        host = urlparse(base).netloc.lower()
        auth = {"Authorization": "Bearer " + key}
        # DeepSeek 官方
        if "deepseek.com" in host:
            d = self._balance_get(base + "/user/balance", auth)
            infos = d.get("balance_infos") or []
            if infos:
                b = infos[0]
                return {"balance": b.get("total_balance"), "currency": b.get("currency","CNY"),
                        "granted": b.get("granted_balance"), "topped_up": b.get("topped_up_balance")}
            return None
        # Kimi / Moonshot 官方
        if "moonshot.cn" in host:
            d = self._balance_get(base + "/v1/users/me/balance", auth)
            data = d.get("data") or {}
            return {"balance": data.get("available_balance"), "currency": "CNY",
                    "cash": data.get("cash_balance"), "voucher": data.get("voucher_balance")}
        # MiniMax 目前无公开余额接口
        if "minimax" in host:
            return None
        # OpenAI 式中转站：尝试 credit_grants
        try:
            d = self._balance_get(base + "/dashboard/billing/credit_grants", auth)
            return {"balance": d.get("total_available"), "currency": "USD",
                    "granted": d.get("total_granted"), "used": d.get("total_used")}
        except Exception:
            return None

    def _api_balance(self):
        cfg = load_config()
        results = []
        for p in cfg.get("providers", []):
            r = {"name": p.get("name",""), "ok": False}
            try:
                bal = self._query_balance(p)
                if bal is not None:
                    r.update(bal)
                    r["ok"] = True
                else:
                    r["error"] = "该 provider 无可用余额接口"
            except Exception as e:
                r["error"] = str(e)
            results.append(r)
        self._json({"results": results})

    def _api_save(self, body):
        if not isinstance(body,dict): return self._err(400,"Invalid JSON")
        provs = body.get("providers")
        if not isinstance(provs,list): return self._err(400,"providers must be array")
        clean = []
        for p in provs:
            if not p.get("name"): return self._err(400,"Need name")
            if not p.get("api_key"): return self._err(400,f"{p.get('name')} needs api_key")
            if not p.get("base_url"): return self._err(400,f"{p.get('name')} needs base_url")
            t = p.get("type","openai")
            # Normalize type to list
            if isinstance(t, str):
                t = [t]
            elif not isinstance(t, list):
                t = ["openai"]
            p["type"] = t
            p.setdefault("enabled",True)
            # Filter protocol_urls to only keep valid entries
            pu = p.get("protocol_urls") or {}
            if not isinstance(pu, dict):
                pu = {}
            clean_pu = {k:v for k,v in pu.items() if k in ("openai","anthropic") and v}
            clean_p = {k:v for k,v in p.items() if k in ("name","type","base_url","api_key","enabled","models","model_map","protocol_urls","last_test","strip_cache")}
            if clean_pu:
                clean_p["protocol_urls"] = clean_pu
            clean.append(clean_p)
        cfg = load_config()
        cfg["providers"] = clean
        save_config(cfg)
        self._json({"ok":True,"count":len(clean)})

    def _api_test(self, body):
        if not isinstance(body,dict): return self._err(400,"Invalid JSON")
        name = body.get("name",""); key = body.get("api_key","")
        base_raw = body.get("base_url","").rstrip("/")
        pt_raw = body.get("type","openai")
        # Accept str or list (multi-protocol provider).
        if isinstance(pt_raw, list):
            protocols = pt_raw if pt_raw else ["openai"]
        else:
            protocols = [pt_raw]

        # Honor protocol_urls override
        pu = body.get("protocol_urls") or {}
        results = {}
        any_ok = False
        for proto in protocols:
            test_base = (pu.get(proto) or base_raw).rstrip("/")
            try:
                if proto == "openai":
                    resp = urlopen(Request(f"{test_base}/models", headers={"Authorization":f"Bearer {key}"}), timeout=15)
                    results[proto] = {"ok":True,"status":resp.status}
                    any_ok = True
                elif proto == "anthropic":
                    # Prefer the provider's own configured models; fall back to well-known ones
                    test_models = []
                    bm = body.get("models")
                    if isinstance(bm, list):
                        test_models = [m for m in bm if isinstance(m, str) and m and "*" not in m]
                    test_models += ["deepseek-v4-flash", "claude-3-haiku-20240307"]
                    anth_ok = False; anth_err = None
                    for tm in test_models:
                        try:
                            resp = urlopen(Request(f"{test_base}/v1/messages",
                                data=json.dumps({"model":tm,"max_tokens":1,"messages":[{"role":"user","content":"hi"}]}).encode(),
                                headers={"x-api-key":key,"anthropic-version":"2023-06-01","Content-Type":"application/json"}), timeout=15)
                            results[proto] = {"ok":True,"status":resp.status,"tested_model":tm}
                            anth_ok = True
                            any_ok = True
                            break
                        except HTTPError as e:
                            try:
                                eb = e.read().decode()[:300]
                                if eb.lstrip().startswith("<"): eb = f"HTML response (status {e.code})"
                            except: eb = ""
                            anth_err = {"status":e.code,"error":eb}
                        except Exception as e:
                            anth_err = {"status":0,"error":str(e)}
                    if not anth_ok:
                        results[proto] = {"ok":False, **(anth_err or {"status":0,"error":"unknown"})}
                else:
                    results[proto] = {"ok":False,"status":0,"error":f"Unknown protocol: {proto}"}
            except HTTPError as e:
                try:
                    eb = e.read().decode()[:300]
                    if eb.lstrip().startswith("<"): eb = f"HTML response (status {e.code})"
                except: eb = ""
                results[proto] = {"ok":False,"status":e.code,"error":eb}
            except Exception as e:
                results[proto] = {"ok":False,"status":0,"error":str(e)}

        # Backwards-compat: single-protocol providers keep the old response shape
        if len(protocols) == 1:
            r = results[protocols[0]]
            response = {"ok":True,"status":r.get("status",200),"name":name} if r.get("ok") else {"ok":False,"status":r.get("status",0),"error":r.get("error",""),"name":name}
        else:
            # Multi-protocol: per-protocol results
            err_summary = "; ".join([f"{k}:{'✓' if v.get('ok') else '✗ ' + str(v.get('error',''))[:80]}" for k,v in results.items()])
            response = {"ok":any_ok,"status":200 if any_ok else 0,"name":name,"protocols":results,"summary":err_summary}

        # Persist last_test to config.json so status dot survives page refresh
        self._save_last_test(name, response.get("ok", False), response.get("summary") or response.get("error") or "")
        self._json(response)

    def _save_last_test(self, name, ok, summary):
        try:
            cfg = load_config()
            for p in cfg.get("providers", []):
                if p.get("name") == name:
                    p["last_test"] = {"ok": ok, "summary": summary[:200], "at": int(time.time())}
                    break
            save_config(cfg)
        except Exception as e:
            write_log(f"save_last_test failed: {e}")

    def _api_discover_all(self, body):
        """Discover models + reference pricing for all (or specified) enabled providers.
        POST body (optional): {names: ["DeepSeek", "Kimi"]} — if absent, all enabled."""
        cfg = load_config()
        providers = [p for p in cfg.get("providers", []) if p.get("enabled", True)]
        if isinstance(body, dict) and isinstance(body.get("names"), list) and body["names"]:
            wanted = set(body["names"])
            providers = [p for p in providers if p.get("name") in wanted]

        from concurrent.futures import ThreadPoolExecutor, as_completed
        results = []
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {}
            for p in providers:
                futs[ex.submit(self._discover_inner, p)] = p
            for fut in as_completed(futs):
                results.append(fut.result())

        # Sort by provider name for stable UI
        results.sort(key=lambda r: (r.get("provider") or "").lower())
        return self._json({"ok": True, "count": len(results), "results": results})

    def _discover_inner(self, p):
        """Helper for _api_discover_all — discover models for one provider without writing to wire."""
        # Normalize protocol: type can be a list (multi-protocol provider) — use the first one
        t = p.get("type", "openai")
        pt = t[0] if isinstance(t, list) and t else (t if isinstance(t, str) else "openai")
        key = p.get("api_key") or ""
        # Honor per-protocol base_url override
        pu = p.get("protocol_urls", {}) or {}
        base = (pu.get(pt) or p.get("base_url") or "").rstrip("/")
        if not base:
            return {"provider": p.get("name"), "ok": False, "error": "no base_url", "models": []}
        if pt == "openai":
            candidates = ["/models", "/v1/models"]
        else:
            candidates = ["/v1/models", "/models"]
        if pt == "anthropic":
            hdrs = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        else:
            hdrs = {"Authorization": f"Bearer {key}"} if key else {}
        ids = []
        err = None
        for ep in candidates:
            try:
                req = Request(base + ep, headers=hdrs)
                resp = urlopen(req, timeout=10)
                raw = resp.read()
                data = json.loads(raw)
                if isinstance(data, dict):
                    arr = data.get("data") or data.get("models") or []
                elif isinstance(data, list):
                    arr = data
                else:
                    arr = []
                for it in arr if isinstance(arr, list) else []:
                    if isinstance(it, dict):
                        mid = it.get("id") or it.get("name") or it.get("model")
                        if mid: ids.append(str(mid))
                    elif isinstance(it, str):
                        ids.append(it)
                if ids:
                    seen = set(); uniq = []
                    for x in ids:
                        if x not in seen: seen.add(x); uniq.append(x)
                    ids = sorted(uniq)
                    err = None
                    break
            except HTTPError as e:
                err = f"{ep} → HTTP {e.code}"
            except Exception as e:
                err = f"{ep} → {type(e).__name__}"
        pricing_ref = self._ref_pricing_lookup(p.get("name"))
        return {
            "provider": p.get("name"),
            "type": pt,
            "base_url": p.get("base_url"),
            "ok": bool(ids),
            "error": err if not ids else None,
            "models": ids,
            "pricing_ref_provider": pricing_ref.get("name") if pricing_ref else None,
            "pricing_models": pricing_ref.get("models", {}) if pricing_ref else {},
        }

    def _ref_pricing_lookup(self, name):
        if not name: return None
        ref_path = DATA_DIR / "pricing_reference.json"
        if not ref_path.exists(): return None
        try:
            with open(ref_path) as f: ref = json.load(f)
        except: return None
        refs = ref.get("providers", {})
        if name in refs:
            return {"name": name, "models": {k:v for k,v in refs[name].items() if not k.startswith("_")}}
        low = name.lower()
        for k in refs:
            if k.lower() == low:
                return {"name": k, "models": {kk:vv for kk,vv in refs[k].items() if not kk.startswith("_")}}
        for k in refs:
            if low in k.lower():
                return {"name": k, "models": {kk:vv for kk,vv in refs[k].items() if not kk.startswith("_")}}
        return None

    def _api_discover(self, body):
        """Fetch upstream model list. POST {base_url, api_key, type}.
        Supports openai (/models) and anthropic-compatible (/v1/models or /models) endpoints."""
        if not isinstance(body, dict): return self._err(400, "Invalid JSON")
        base = (body.get("base_url") or "").rstrip("/")
        key = body.get("api_key") or ""
        pt = body.get("type", "openai")
        if not base: return self._err(400, "Missing base_url")

        # Frontend marker for reusing a saved provider's key by name
        if key.startswith("__USE_SAVED__:"):
            target = key.split(":", 1)[1]
            cfg = load_config()
            for sp in cfg.get("providers", []):
                if sp.get("name") == target:
                    key = sp.get("api_key", "")
                    break
            if not key:
                return self._json({"ok": False, "error": f"No saved key for provider '{target}'"})

        # Try endpoint variants in order
        candidates = []
        if pt == "openai":
            candidates = ["/models", "/v1/models"]
        else:
            # anthropic-compatible: most vendors expose /v1/models (OpenAI compat layer)
            candidates = ["/v1/models", "/models"]

        # Build headers
        if pt == "anthropic":
            hdrs = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        else:
            hdrs = {"Authorization": f"Bearer {key}"} if key else {}

        last_err = None
        for ep in candidates:
            url = base + ep
            try:
                req = Request(url, headers=hdrs)
                resp = urlopen(req, timeout=12)
                raw = resp.read()
                try: data = json.loads(raw)
                except Exception:
                    last_err = f"{url} → non-JSON response"
                    continue
                # Extract model IDs from common shapes
                ids = []
                if isinstance(data, dict):
                    arr = data.get("data") or data.get("models") or []
                    if isinstance(arr, list):
                        for it in arr:
                            if isinstance(it, dict):
                                mid = it.get("id") or it.get("name") or it.get("model")
                                if mid: ids.append(str(mid))
                            elif isinstance(it, str):
                                ids.append(it)
                    # Some APIs return {"models": ["a", "b"]} flat
                    if not ids and isinstance(arr, list) and arr and isinstance(arr[0], str):
                        ids = arr
                elif isinstance(data, list):
                    for it in data:
                        if isinstance(it, dict):
                            mid = it.get("id") or it.get("name") or it.get("model")
                            if mid: ids.append(str(mid))
                        elif isinstance(it, str):
                            ids.append(it)
                if ids:
                    # Dedup, sort
                    seen = set(); uniq = []
                    for x in ids:
                        if x not in seen:
                            seen.add(x); uniq.append(x)
                    uniq.sort()
                    return self._json({"ok": True, "endpoint": ep, "endpoint_url": url, "count": len(uniq), "models": uniq})
                last_err = f"{url} → empty model list"
            except HTTPError as e:
                try: eb = e.read().decode()[:200]
                except: eb = ""
                last_err = f"{url} → HTTP {e.code}: {eb}"
            except Exception as e:
                last_err = f"{url} → {type(e).__name__}: {e}"

        return self._json({"ok": False, "error": last_err or "All endpoints failed"})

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

    def _api_pricing_fetch(self, body):
        """Return reference pricing for a provider from data/pricing_reference.json.
        POST {provider_name, model_id?} — optional model_id filter.
        Falls back to fuzzy match if exact provider name not found."""
        if not isinstance(body, dict): return self._err(400, "Invalid JSON")
        target = (body.get("provider_name") or "").strip()
        model_filter = (body.get("model_id") or "").strip()
        if not target: return self._err(400, "Missing provider_name")

        ref_path = DATA_DIR / "pricing_reference.json"
        if not ref_path.exists():
            return self._json({"ok": False, "error": "pricing_reference.json missing"})
        try:
            with open(ref_path) as f: ref = json.load(f)
        except Exception as e:
            return self._json({"ok": False, "error": f"Failed to read reference: {e}"})

        providers = ref.get("providers", {})
        meta = ref.get("_meta", {})

        # Exact → case-insensitive → fuzzy
        chosen = None
        if target in providers:
            chosen = target
        else:
            low = target.lower()
            for k in providers:
                if k.lower() == low:
                    chosen = k
                    break
        if chosen is None:
            # Substring match
            low = target.lower()
            for k in providers:
                if low in k.lower():
                    chosen = k
                    break
        if chosen is None:
            return self._json({
                "ok": False,
                "error": f"No reference pricing for '{target}'. Available: {', '.join(list(providers.keys())[:12])}"
            })

        models = providers[chosen] or {}
        if model_filter:
            # Filter to one (or matching) model(s)
            items = {}
            for mid, v in models.items():
                if mid == "_placeholder": continue
                if mid == model_filter or model_filter.lower() in mid.lower():
                    items[mid] = v
            models = items

        # Strip internal keys
        clean = {k: v for k, v in models.items() if not k.startswith("_")}

        return self._json({
            "ok": True,
            "source": "static",
            "provider": chosen,
            "currency": meta.get("currency", "USD"),
            "unit": meta.get("unit", "1M tokens"),
            "count": len(clean),
            "models": clean
        })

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

    def _api_logs_clear(self):
        try:
            if LOG_PATH.exists():
                with open(LOG_PATH, "w") as f:
                    f.write("")
            self._json({"ok": True, "message": "日志已清空"})
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, 500)

    def _proxy_stream(self, p, path, body_str):
        ptype, base = self._resolve_proto(p, path); url = self._build_url(base, path)
        api_key = p.get("api_key", "")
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
                # Keep only the tail — usage info arrives at stream end; avoids unbounded memory
                if len(all_data) > 262144: all_data = all_data[-131072:]
                try: self.wfile.write(chunk); self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    client_disconnected = True
                    break
            # Client gone: kill curl immediately, otherwise it keeps streaming
            # (and billing upstream) until --max-time while this thread hangs on stderr.read()
            if client_disconnected:
                try: proc.kill()
                except: pass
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
        ptype, base = self._resolve_proto(p, path); url = self._build_url(base, path)
        api_key = p.get("api_key","")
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
        if path == "/api/providers/discover": return self._api_discover(body)
        if path == "/api/providers/discover_all": return self._api_discover_all(body)
        if path == "/api/providers/toggle": return self._api_toggle(body)
        if path == "/api/records/clear": return self._api_clear(body)
        if path == "/api/logs/clear": return self._api_logs_clear()
        if path == "/api/pricing/save": return self._api_pricing_save(body)
        if path == "/api/pricing/fetch": return self._api_pricing_fetch(body)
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
        # Strip cache_control unless provider opts out (supports prompt caching, e.g. official Anthropic)
        if isinstance(body, dict) and p.get("strip_cache", True):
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
        if path == "/api/providers/balance": return self._api_balance()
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
