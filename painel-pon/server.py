#!/usr/bin/env python3
"""
UpDown NOC — Painel de alertas GPON (PON down / CTO down) para TV.

Lê o Zabbix próprio (API JSON-RPC com token) a cada POLL_SECONDS e expõe:
  GET /              -> tela da TV (static/index.html)
  GET /api/state     -> estado consolidado (JSON)
  GET /healthz       -> "ok"

Fontes no Zabbix:
  * Host "IXC - CTO" (template "UpDown - IXC - Sessões por CTO"):
      sessoesCTO[NNN], clientesCTO[NNN], causaCTO[NNN]  (tag cto: NNN)
      ixc.cto.quedas, ixc.cto.quedas.lista e o item mestre JSON
      problemas ativos com tag "cto" (queda parcial / queda total)
  * Grupo "GPON/ONUs": onu.olt, onu.porta, onu.estado (Template PPPoE ONU)
  * Grupo "OLTs UpDown": itens de status operacional das portas gpon-olt (se existirem)

Só usa a biblioteca padrão do Python 3.8+.
"""
import base64
import json
import os
import re
import ssl
import sys
import threading
import time
import traceback
import urllib.request
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

BASE = Path(__file__).resolve().parent


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ----------------------------------------------------------------- config ---
def load_env(path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = re.sub(r"\s+#.*$", "", v).strip().strip('"').strip("'")
        os.environ.setdefault(k.strip(), v)


load_env(BASE / "config.env")


def env(name, default=None, cast=str):
    v = os.environ.get(name)
    if v is None or str(v).strip() == "":
        v = default
    if v is None:
        return None
    try:
        return cast(v)
    except Exception:
        log(f"config: valor inválido em {name}={v!r}; usando {default!r}")
        return cast(default)


ZBX_URL = env("ZABBIX_URL", "http://127.0.0.1:19090").rstrip("/")
ZBX_TOKEN = env("ZABBIX_TOKEN", "")
ZBX_VERIFY_TLS = env("ZABBIX_VERIFY_TLS", "1") == "1"
CTO_HOST = env("CTO_HOST", "IXC - CTO")
ONU_GROUP = env("ONU_GROUP", "GPON/ONUs")
OLT_GROUP = env("OLT_GROUP", "OLTs UpDown")
POLL_SECONDS = env("POLL_SECONDS", "30", int)
LISTEN = env("LISTEN", "127.0.0.1")   # atrás do nginx; LISTEN=0.0.0.0 só de propósito
PORT = env("PORT", "8445", int)
# PON é considerada DOWN quando todas as ONUs monitoradas nela estão fora
# e há pelo menos PON_MIN_ONUS ONUs monitoradas.
PON_MIN_ONUS = env("PON_MIN_ONUS", "2", int)   # (não usado: amostra de ONUs não define PON down)
# PON também é DOWN quando TODAS as CTOs conhecidas dela estão down
# (com pelo menos PON_MIN_CTOS CTOs mapeadas).
PON_MIN_CTOS = env("PON_MIN_CTOS", "2", int)
SHOW_PARTIAL = env("SHOW_PARTIAL", "0") == "1"
# Quantos segundos uma alerta resolvida fica na faixa "Normalizadas".
RECOVERED_KEEP = env("RECOVERED_KEEP", "180", int)
# Quantas coletas seguidas a CTO precisa estar com 0 sessões para virar alerta.
CONFIRM_POLLS = env("CONFIRM_POLLS", "1", int)
MASSIVE_MIN = env("MASSIVE_MIN", "5", int)
# Idade máxima (min) da lista do IXC para valer "PON inteira fora": lista mais velha que isso
# (script parado ou com erro no Zabbix) não segura card de PON na tela.
LISTA_MAX_MIN = env("LISTA_MAX_MIN", "20", int)
# "CTOs" do IXC que não são caixa de verdade: ficam fora da tela (lista separada por vírgula)
CTO_IGNORAR = env("CTO_IGNORAR", "ERRO,CLIENTES FUSIONADOS,EQUIPAMENTO COM CLIENTE")
# Mesmo critério do WhatsApp: só entra o que as ações desta mídia enviariam
WPP_MEDIA = env("WPP_MEDIA", "Wpp PON")
# Login: por padrão usa os mesmos usuários do Painel das OLTs (painel-auth).
# LOGIN=0 desliga. BASIC_AUTH=usuario:senha[,usuario2:senha2] adiciona contas locais.
LOGIN = env("LOGIN", "1") == "1"
# Cookie com Secure: auto (= quando o nginx repassa X-Forwarded-Proto https) | 1 | 0
COOKIE_SECURE = env("COOKIE_SECURE", "auto").strip().lower()
# Login único pelo Portal NOC (portal.updown.com.br): o nginx confere a sessão no portal
# (auth_request) e repassa o usuário no cabeçalho X-Portal-User. PORTAL=1 liga — o
# vincular-portal.sh do repositório já deixa assim. Com ele, o usuário e as permissões
# vêm do portal e o login próprio desta tela deixa de ser usado.
PORTAL = env("PORTAL", "0") == "1"
USERS_FILE = Path(env("USERS_FILE", "/etc/painel-olt/users.json"))
BASIC_AUTH = env("BASIC_AUTH", "")
SESSION_HOURS = env("SESSION_HOURS", "12", int)          # sem "manter conectado"
SESSION_TV_DAYS = env("SESSION_TV_DAYS", "90", int)      # com "manter conectado nesta TV"
OLT_NAMES = {
    "casqueiro": "C300 Casqueiro",
    "vilanatal": "C350 Vila Natal",
}
for part in env("OLT_NAMES", "").split(","):
    if "=" in part:
        k, v = part.split("=", 1)
        OLT_NAMES[k.strip().lower()] = v.strip()

# Outros nomes da mesma OLT (IXC, Zabbix): apelido=chave
OLT_ALIASES = {"central": "vilanatal", "c350": "vilanatal", "c300": "casqueiro"}
for part in env("OLT_ALIASES", "").split(","):
    if "=" in part:
        k, v = part.split("=", 1)
        OLT_ALIASES[re.sub(r"[^a-z0-9]", "", k.lower())] = v.strip().lower()

# IXC: endereço das CTOs (cadastro da caixa FTTH). Mesmo token do script do Zabbix ({$IXC_TOKEN}).
IXC_URL = env("IXC_URL", "https://ixc.updown.com.br").rstrip("/")
IXC_TOKEN = env("IXC_TOKEN", "")
IXC_VERIFY_TLS = env("IXC_VERIFY_TLS", "1") == "1"
IXC_CACHE_MIN = env("IXC_CACHE_MIN", "60", int)

STATE_FILE = BASE / "state.json"
CTO_MAP_FILE = BASE / "cto_map.json"   # opcional: {"012": {"olt": "vilanatal", "pon": "1/10/13"}}

PON_RE = re.compile(r"(\d+/\d+/\d+)")
CTO_KEY_RE = re.compile(r"^(sessoes|clientes|causa)CTO\[(.+)\]$")


# ------------------------------------------------------------- zabbix api ---
class Zabbix:
    def __init__(self, url, token, verify=True):
        self.url = url + "/api_jsonrpc.php"
        self.token = token
        self.ctx = None if verify else ssl._create_unverified_context()
        self.legacy_auth = False
        self._id = 0

    def call(self, method, params):
        self._id += 1
        body = {"jsonrpc": "2.0", "method": method, "params": params, "id": self._id}
        headers = {"Content-Type": "application/json-rpc"}
        if self.legacy_auth:
            body["auth"] = self.token
        else:
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers=headers)
        with urllib.request.urlopen(req, timeout=60, context=self.ctx) as r:
            resp = json.loads(r.read().decode("utf-8"))
        if "error" in resp:
            err = resp["error"]
            msg = f"{err.get('message')} {err.get('data')}"
            # Zabbix < 6.4 não aceita header Bearer: tenta com "auth" no corpo
            if not self.legacy_auth and "authoriz" in msg.lower():
                self.legacy_auth = True
                return self.call(method, params)
            raise RuntimeError(f"Zabbix {method}: {msg}")
        return resp["result"]


# --------------------------------------------------------------- helpers ---
def olt_key(text):
    """'OLT C350 VILA NATAL' / 'OLT C350 CENTRAL' / 'vilanatal' -> 'vilanatal'."""
    t = re.sub(r"[^a-z0-9]", "", (text or "").lower())
    for k in OLT_NAMES:
        if k in t:
            return k
    for a, k in OLT_ALIASES.items():
        if a and a in t:
            return k
    return t or "?"


LISTA_OLT_RE = re.compile(r"\bOLT\b", re.I)
LISTA_CTOS_RE = re.compile(r"\bCTOs?\b\s*[:#\-]?\s*(.+)$", re.I)


def parse_lista(text):
    """Lê as listas do script do IXC (ixc.cto.em_queda.lista / ixc.cto.quedas.lista):

        *OLT C300 CASQUEIRO*
        PON 1/16/12 · Queda de energia: CTOs 1216, 1217, 1219 e 1223 (PON inteira fora)
        *OLT C350 CENTRAL*
        PON 1/8/2 · Rompimento de fibra: CTO 893

    Devolve [{olt, pon, ctos[], inteira, causa}]."""
    out, olt = [], None
    for raw in re.split(r"[\n\r]+", text or ""):
        line = raw.replace("*", " ").strip()
        if not line:
            continue
        pon = pon_of(line)
        if LISTA_OLT_RE.search(line) and not pon:
            k = olt_key(line)
            olt = k if k in OLT_NAMES else olt
            continue
        line_olt = olt
        if LISTA_OLT_RE.search(line):
            k = olt_key(line)
            if k in OLT_NAMES:
                line_olt = k
        m = LISTA_CTOS_RE.search(line)
        ctos = []
        if m:
            seg = re.sub(r"\(.*?\)", " ", m.group(1))
            for tok in re.split(r"\s*(?:,|;|\s+e\s+|/\s)\s*", seg):
                tok = tok.strip().split(" ")[0].strip(".·:-") if tok.strip() else ""
                if tok and re.search(r"\d", tok) and not PON_RE.fullmatch(tok):
                    ctos.append(tok)
        causa = ""
        mc = re.search(r"·\s*([^:·]+):", line)
        if mc:
            causa = mc.group(1).strip()
        if ctos or pon:
            out.append({"olt": line_olt, "pon": pon, "ctos": ctos, "causa": causa,
                        "inteira": bool(re.search(r"inteira", line, re.I))})
    return out


def olt_name(key):
    return OLT_NAMES.get(key, key.upper())


def pon_of(porta):
    """'gpon-onu_1/10/13:2' -> '1/10/13'."""
    m = PON_RE.search(porta or "")
    return m.group(1) if m else None


def to_int(v, default=None):
    try:
        return int(float(v))
    except Exception:
        return default


def onu_online(estado):
    e = (estado or "").strip().lower()
    if not e:
        return None
    return e.startswith("funcion") or e in ("online", "working", "ok", "1", "up")


def find_cto_pon_pairs(obj, out):
    """Procura recursivamente no JSON mestre do IXC por pares CTO -> OLT/PON."""
    if isinstance(obj, dict):
        lower = {str(k).lower(): v for k, v in obj.items()}
        cto = None
        for k in ("cto", "id_cto", "cto_id", "caixa", "nome_cto", "nome"):
            if k in lower and isinstance(lower[k], (str, int)):
                cto = str(lower[k]).strip()
                break
        pon = None
        for k in ("pon", "porta_pon", "porta", "interface", "gpon", "pon_porta"):
            if k in lower and isinstance(lower[k], (str, int)):
                pon = pon_of(str(lower[k]))
                if pon:
                    break
        if cto and pon:
            olt = None
            for k in ("olt", "olt_nome", "nome_olt", "transmissor"):
                if k in lower and isinstance(lower[k], str):
                    olt = olt_key(lower[k])
                    break
            out[cto] = {"pon": pon, "olt": olt}
        for v in obj.values():
            find_cto_pon_pairs(v, out)
    elif isinstance(obj, list):
        for v in obj:
            find_cto_pon_pairs(v, out)
    # Chaves no formato {"012": {...}}
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, dict) and str(k) not in out:
                lower = {str(a).lower(): b for a, b in v.items()}
                for pk in ("pon", "porta_pon", "porta", "interface"):
                    p = pon_of(str(lower.get(pk, "")))
                    if p:
                        out[str(k)] = {"pon": p, "olt": olt_key(str(lower.get("olt", ""))) if lower.get("olt") else None}
                        break


def _norm_txt(t):
    import unicodedata
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[\s_\-]+", " ", t).strip().upper()


IGNORE_CTOS = [_norm_txt(x) for x in CTO_IGNORAR.split(",") if x.strip()]


def cto_ignored(*texts):
    """True se a CTO (ou o nome do problema) for uma das 'CTOs' que não são caixa."""
    for t in texts:
        n = _norm_txt(t)
        if n and any(ig == n or re.search(r"(^|\W)" + re.escape(ig) + r"($|\W)", n) for ig in IGNORE_CTOS):
            return True
    return False


def tipo_queda(*texts):
    """Classifica a causa da queda: "energia" (queda de energia / dying gasp) ou "fibra"
    (rompimento de fibra / LOS). Com as duas no mesmo texto, vence a que tem mais ONUs
    (empate = fibra, a mais grave). None se nenhuma aparece."""
    tot = {"energia": 0, "fibra": 0}
    seen = []
    for t in texts:
        for seg in map(_norm_txt, re.split(r"[·\n;|]+", str(t or ""))):
            ks = []
            if re.search(r"ENERGIA|DYING|GASP|POWER", seg):
                ks.append("energia")
            if re.search(r"FIBRA|ROMPIMENTO|\bLOS\b|\bLOSI\b|\bLOFI\b", seg):
                ks.append("fibra")   # "Rompimento de fibra + queda de energia": conta as duas
            n = [int(x) for x in re.findall(r"(\d+)\s*ONU", seg)]
            for k in ks:
                seen.append(k)
                tot[k] += sum(n) if n else 1
    if not seen:
        return None
    return "energia" if tot["energia"] > tot["fibra"] else "fibra"


def cto_has_onu_down(clientes, causa):
    """False se a CTO não tem cliente ou se a OLT não tem nenhuma ONU dela fora do ar."""
    if (clientes or 0) <= 0:
        return False
    t = _norm_txt(causa)
    if not t:
        return True                      # sem causa informada: confia no problema do Zabbix
    if re.search(r"NENHUMA ONU", t):
        return False
    n = [int(x) for x in re.findall(r"(\d+)\s*ONU", t)]
    return not n or sum(n) > 0


def norm_cto(c, known):
    """Casa '12', 'CTO 012', '012' com a chave usada no Zabbix."""
    c = str(c).strip()
    if c in known:
        return c
    m = re.search(r"(\d+)", c)
    if m:
        n = m.group(1)
        for cand in (n, n.zfill(3), n.lstrip("0") or "0"):
            if cand in known:
                return cand
    return c


# ------------------------------------------------- critério da mídia Wpp ---
CTO_NAME_RE = re.compile(r"\bCTO\s*[:#\-]?\s*([0-9][\w\-.]*|[A-Z][\w\-.]*\d[\w\-.]*)", re.I)


def _cmp_text(op, have, want):
    have, want = (have or "").lower(), (want or "").lower()
    return {0: have == want, 1: have != want, 2: want in have, 3: want not in have}.get(op, True)


def _cmp_num(op, have, want):
    return {0: have == want, 1: have != want, 5: have >= want, 6: have <= want}.get(op, True)


def condition_ok(c, prob, ctx):
    """Avalia uma condição de ação do Zabbix (eventsource 0 = triggers) para um problema."""
    t, op, val = int(c["conditiontype"]), int(c["operator"]), c.get("value", "")
    tags = prob.get("tags", [])
    if t == 3:                                    # nome do evento / trigger
        return _cmp_text(op, prob["name"], val)
    if t == 4:                                    # severidade
        return _cmp_num(op, int(prob["severity"]), int(val))
    if t == 2:                                    # trigger
        return (prob["objectid"] == val) == (op == 0)
    if t == 25:                                   # nome da tag
        hit = any(_cmp_text(0 if op in (0, 1) else 2, x["tag"], val) for x in tags)
        return hit if op in (0, 2) else not hit
    if t == 26:                                   # valor da tag (value2 = nome da tag)
        vals = [x["value"] for x in tags if x["tag"] == c.get("value2", "")]
        hit = any(_cmp_text(0 if op in (0, 1) else 2, v, val) for v in vals)
        return hit if op in (0, 2) else not hit
    if t == 16:                                   # problema suprimido
        sup = str(prob.get("suppressed", "0")) == "1"
        return sup if op == 10 else not sup
    if t in (0, 1, 13):                           # grupo, host, template
        h = ctx.get(prob["objectid"], {})
        pool = {0: h.get("groups", set()), 1: h.get("hosts", set()), 13: h.get("templates", set())}[t]
        return (val in pool) == (op == 0)
    return True                                   # janela de tempo etc.: não restringe


def filter_ok(flt, prob, ctx):
    conds = flt.get("conditions", []) or []
    if not conds:
        return True
    res = {c.get("formulaid") or str(i): condition_ok(c, prob, ctx) for i, c in enumerate(conds)}
    ev = int(flt.get("evaltype", 0))
    if ev == 1:
        return all(res.values())
    if ev == 2:
        return any(res.values())
    if ev == 3 and flt.get("formula"):
        expr = re.sub(r"\b([A-Z]{1,3})\b", lambda m: str(res.get(m.group(1), True)), flt["formula"])
        expr = expr.replace("and", " and ").replace("or", " or ").replace("not", " not ")
        if re.fullmatch(r"[\sTrueFalsandotr()]*", expr):
            try:
                return bool(eval(expr, {"__builtins__": {}}, {}))
            except Exception:
                pass
        return all(res.values())
    by_type = {}                                  # 0 = e/ou: mesmo tipo OU, tipos diferentes E
    for i, c in enumerate(conds):
        by_type.setdefault(c["conditiontype"], []).append(res[c.get("formulaid") or str(i)])
    return all(any(v) for v in by_type.values())


# -------------------------------------------------------------------- ixc ---
ADDR_KEYS = [("bairro",), ("referencia", "ponto_referencia")]


class IxcCtos:
    """Cadastro das caixas FTTH (rad_caixa_ftth) do IXC, recarregado a cada IXC_CACHE_MIN minutos
    numa thread própria (não atrasa a tela). Usado só para o endereço da CTO."""

    def __init__(self):
        self.lock = threading.Lock()
        self.addr, self.t, self.err, self.keys, self.loading = {}, 0, None, [], False
        self.ctx = None if IXC_VERIFY_TLS else ssl._create_unverified_context()

    def _page(self, pg):
        body = {"qtype": "rad_caixa_ftth.id", "query": "0", "oper": ">", "page": str(pg), "rp": "1000",
                "sortname": "rad_caixa_ftth.id", "sortorder": "asc"}
        req = urllib.request.Request(IXC_URL + "/webservice/v1/rad_caixa_ftth", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "ixcsoft": "listar",
                                              "Authorization": "Basic " + base64.b64encode(IXC_TOKEN.encode()).decode()})
        with urllib.request.urlopen(req, timeout=60, context=self.ctx) as r:
            j = json.loads(r.read().decode("utf-8"))
        if j.get("type") == "error":
            raise RuntimeError(j.get("message"))
        return j

    @staticmethod
    def _addr(c):
        parts = []
        for keys in ADDR_KEYS:
            for k in keys:
                v = str(c.get(k) or "").strip()
                if v and v not in ("0", "null", "None"):
                    parts.append(v)
                    break
        if not parts:
            return ""
        txt = parts[0] + (", " + parts[1] if len(parts) > 1 and parts[1].isdigit() else "")
        rest = [x for x in parts[1:] if not (x.isdigit() and x == parts[1])]
        return " · ".join([txt] + rest) if rest else txt

    def _load(self):
        try:
            addr, pg, got, keys = {}, 1, 0, []
            while True:
                j = self._page(pg)
                regs = j.get("registros") or []
                if regs and not keys:
                    keys = sorted(regs[0].keys())
                for c in regs:
                    nome = str(c.get("descricao") or "").strip()
                    a = self._addr(c)
                    if nome and a:
                        addr[nome] = a
                got += len(regs)
                if len(regs) < 1000 or got >= int(j.get("total") or 0) or pg > 50:
                    break
                pg += 1
            with self.lock:
                self.addr, self.err, self.keys = addr, None, keys
            log(f"IXC: {got} caixas lidas, {len(addr)} com endereço")
        except Exception as e:
            with self.lock:
                self.err = str(e)
            log("IXC: não consegui ler as caixas FTTH:", e)
        finally:
            with self.lock:
                self.t, self.loading = time.time(), False

    def refresh(self):
        if not IXC_TOKEN:
            return
        with self.lock:
            if self.loading or time.time() - self.t < IXC_CACHE_MIN * 60:
                return
            self.loading = True
        threading.Thread(target=self._load, daemon=True).start()

    def endereco(self, cto):
        with self.lock:
            a = self.addr
        if not a:
            return None
        for cand in (str(cto), str(cto).lstrip("0"), str(cto).zfill(3)):
            if cand in a:
                return a[cand]
        return None


IXC_CTOS = IxcCtos()


# ----------------------------------------------------------------- engine ---
class Engine:
    def __init__(self):
        self.zbx = Zabbix(ZBX_URL, ZBX_TOKEN, ZBX_VERIFY_TLS)
        self.lock = threading.Lock()
        self.state = {"updated": None, "ok": False, "error": "Aguardando primeira coleta…",
                      "summary": {}, "alerts": [], "recovered": [], "olts": []}
        self.persist = {"first_seen": {}, "down_streak": {}, "recovered": [], "cto_pon": {}}
        self.ids = {}
        self.wpp, self.wpp_t = None, 0
        self.debug = {}
        try:
            self.persist.update(json.loads(STATE_FILE.read_text()))
        except Exception:
            pass

    # ---- ids (cacheados) ----
    def resolve_ids(self):
        if self.ids:
            return self.ids
        h = self.zbx.call("host.get", {"output": ["hostid", "name"], "filter": {"host": [CTO_HOST]}})
        if not h:
            h = self.zbx.call("host.get", {"output": ["hostid", "name"], "filter": {"name": [CTO_HOST]}})
        groups = self.zbx.call("hostgroup.get", {"output": ["groupid", "name"],
                                                 "filter": {"name": [ONU_GROUP, OLT_GROUP]}})
        g = {x["name"]: x["groupid"] for x in groups}
        self.ids = {
            "cto_host": h[0]["hostid"] if h else None,
            "onu_group": g.get(ONU_GROUP),
            "olt_group": g.get(OLT_GROUP),
        }
        log("ids:", self.ids)
        return self.ids

    # ---- ações do Zabbix que mandam para a mídia Wpp PON (cache de 10 min) ----
    def wpp_rules(self):
        if self.wpp is not None and time.time() - self.wpp_t < 600:
            return self.wpp
        z = self.zbx
        r = {"ok": False, "actions": [], "err": None}
        try:
            mts = z.call("mediatype.get", {"output": ["mediatypeid", "name"]})
            mt = [m for m in mts if m["name"].strip().lower() == WPP_MEDIA.strip().lower()]
            if not mt:
                raise RuntimeError(f"mídia '{WPP_MEDIA}' não encontrada (ou o token não pode ler mídias)")
            mid = mt[0]["mediatypeid"]
            acts = z.call("action.get", {
                "output": ["actionid", "name", "status", "eventsource"],
                "filter": {"eventsource": 0, "status": 0},
                "selectFilter": "extend", "selectOperations": "extend",
            })
            for a in acts:
                if any(str((op.get("opmessage") or {}).get("mediatypeid")) == str(mid)
                       for op in a.get("operations", [])):
                    r["actions"].append({"name": a["name"], "filter": a.get("filter") or {}})
            r["ok"] = bool(r["actions"])
            if not r["ok"]:
                r["err"] = f"nenhuma ação ativa envia para a mídia '{WPP_MEDIA}' (ou o token não pode ler ações)"
        except Exception as e:
            r["err"] = str(e)
        if r["ok"]:
            log("critério Wpp PON: " + ", ".join(a["name"] for a in r["actions"]))
        else:
            log("critério Wpp PON indisponível (" + str(r["err"]) + ") — usando os problemas do host " + CTO_HOST)
        self.wpp, self.wpp_t = r, time.time()
        return r

    def host_ctx(self, problems, need):
        """triggerid -> {hosts, groups, templates} só se alguma condição usa host/grupo/template."""
        if not need or not problems:
            return {}
        z = self.zbx
        trg = z.call("trigger.get", {"triggerids": list({p["objectid"] for p in problems}),
                                     "output": ["triggerid"], "selectHosts": ["hostid"]})
        hostids = list({h["hostid"] for t in trg for h in t["hosts"]})
        try:
            hosts = z.call("host.get", {"hostids": hostids, "output": ["hostid"],
                                        "selectHostGroups": ["groupid"], "selectParentTemplates": ["templateid"]})
        except Exception:
            hosts = z.call("host.get", {"hostids": hostids, "output": ["hostid"],
                                        "selectGroups": ["groupid"], "selectParentTemplates": ["templateid"]})
        hinfo = {h["hostid"]: h for h in hosts}
        ctx = {}
        for t in trg:
            c = ctx.setdefault(t["triggerid"], {"hosts": set(), "groups": set(), "templates": set()})
            for h in t["hosts"]:
                c["hosts"].add(h["hostid"])
                hi = hinfo.get(h["hostid"], {})
                c["groups"].update(g["groupid"] for g in hi.get("hostgroups", hi.get("groups", [])))
                c["templates"].update(x["templateid"] for x in hi.get("parentTemplates", []))
        return ctx

    # ---- coleta ----
    def collect(self):
        IXC_CTOS.refresh()
        ids = self.resolve_ids()
        self.debug.pop("pon_inteira_ignorada", None)
        z = self.zbx
        now = int(time.time())

        # 1) CTOs ------------------------------------------------------------
        ctos = {}
        global_items = {}
        cto_map = {}
        pon_inteira = set()   # (olt, pon) que o script do IXC marcou como "PON inteira fora"
        lista_clock = 0       # quando a lista do IXC foi atualizada no Zabbix
        pon_causa = {}        # (olt, pon) -> causa da lista do IXC ("Queda de energia", "Rompimento de fibra")
        cto_causa_lista = {}  # cto -> causa da lista do IXC
        problems = []
        criterio = ""
        if ids["cto_host"]:
            items = z.call("item.get", {
                "hostids": ids["cto_host"],
                "output": ["key_", "lastvalue", "lastclock", "value_type"],
                "search": {"key_": "CTO["}, "monitored": True,
            })
            for it in items:
                m = CTO_KEY_RE.match(it["key_"])
                if not m:
                    continue
                kind, cto = m.group(1), m.group(2)
                if cto_ignored(cto):
                    continue
                c = ctos.setdefault(cto, {"cto": cto})
                c[kind] = it["lastvalue"]
                c["clock"] = max(c.get("clock", 0), to_int(it["lastclock"], 0))

            gitems = z.call("item.get", {
                "hostids": ids["cto_host"], "output": ["key_", "name", "lastvalue", "lastclock", "value_type"],
                "search": {"key_": "ixc."}, "monitored": True,
            })
            gclock = {}
            for it in gitems:
                global_items[it["key_"]] = it["lastvalue"]
                gclock[it["key_"]] = to_int(it.get("lastclock"), 0) or 0
                if it["value_type"] == "4" and it["lastvalue"][:1] in "[{":
                    try:
                        find_cto_pon_pairs(json.loads(it["lastvalue"]), cto_map)
                    except Exception:
                        pass
            lista = global_items.get("ixc.cto.quedas.lista", "") or ""
            em_queda = global_items.get("ixc.cto.em_queda.lista", "") or ""
            # cada lista vale para "PON inteira fora" só se estiver atualizada: uma lista parada
            # (item sem dado novo) não pode segurar a PON, mesmo que a outra esteja em dia
            fresh = {k: now - gclock.get(k, 0) <= LISTA_MAX_MIN * 60
                     for k in ("ixc.cto.em_queda.lista", "ixc.cto.quedas.lista")}
            lista_clock = max([gclock.get(k, 0) for k, f in fresh.items() if f] or [0])
            self.debug["lista_idade_min"] = {k: round((now - gclock[k]) / 60, 1) if gclock.get(k) else None
                                             for k in fresh}
            learned = self.persist.setdefault("cto_pon", {})
            entradas = [(e, fresh["ixc.cto.em_queda.lista"]) for e in parse_lista(em_queda)] + \
                       [(e, fresh["ixc.cto.quedas.lista"]) for e in parse_lista(lista)]
            for entry, lista_fresca in entradas:
                if entry["pon"]:
                    # lembra a PON de cada CTO: quando ela volta, sai da lista, mas continua
                    # sendo preciso saber que é da mesma PON (para ver que a PON não está inteira fora)
                    for c in entry["ctos"]:
                        if not cto_ignored(c):
                            learned[c] = {"olt": entry["olt"], "pon": entry["pon"], "t": now}
                    if entry["inteira"] and lista_fresca:
                        pon_inteira.add((entry["olt"], entry["pon"]))
                    if entry["causa"]:
                        pon_causa.setdefault((entry["olt"], entry["pon"]), entry["causa"])
                        for c in entry["ctos"]:
                            cto_causa_lista.setdefault(c, entry["causa"])
                    for c in entry["ctos"]:
                        if not cto_ignored(c):
                            cto_map.setdefault(c, {"pon": entry["pon"], "olt": entry["olt"]})
            for c in [c for c, v in learned.items() if now - v.get("t", 0) > 30 * 86400]:
                learned.pop(c, None)
            for c, v in learned.items():
                cto_map.setdefault(c, {"pon": v["pon"], "olt": v["olt"]})
            self.debug["lista"] = lista[:3000]
            self.debug["em_queda"] = em_queda[:3000]
            self.debug["itens_ixc"] = {k: (v[:1500] if isinstance(v, str) else v) for k, v in global_items.items()}

        # Problemas ativos no Zabbix: o que a mídia Wpp PON enviaria
        rules = self.wpp_rules()
        if rules["ok"]:
            problems = z.call("problem.get", {
                "output": ["eventid", "objectid", "name", "clock", "severity", "suppressed"],
                "selectTags": "extend", "recent": False,
            })
            need = any(int(c["conditiontype"]) in (0, 1, 13)
                       for a in rules["actions"] for c in a["filter"].get("conditions", []))
            ctx = self.host_ctx(problems, need)
            problems = [p for p in problems if any(filter_ok(a["filter"], p, ctx) for a in rules["actions"])]
            criterio = "Ações da mídia " + WPP_MEDIA + ": " + ", ".join(a["name"] for a in rules["actions"])
        elif ids["cto_host"]:
            problems = z.call("problem.get", {
                "hostids": ids["cto_host"], "output": ["eventid", "objectid", "name", "clock", "severity"],
                "selectTags": "extend", "recent": False,
            })
            criterio = f"Problemas ativos do host {CTO_HOST} (sem acesso às ações da mídia {WPP_MEDIA})"
        self.debug["criterio"] = criterio
        self.debug["wpp"] = {"ok": rules["ok"], "erro": rules["err"],
                             "acoes": [{"nome": a["name"], "filtro": a["filter"]} for a in rules["actions"]]}
        self.debug["problemas_no_criterio"] = [{"nome": p["name"], "desde": p["clock"],
                                                "tags": p.get("tags", [])} for p in problems[:80]]

        # mapa manual tem prioridade
        if CTO_MAP_FILE.exists():
            try:
                for k, v in json.loads(CTO_MAP_FILE.read_text()).items():
                    cto_map[k] = {"pon": pon_of(v.get("pon", "")), "olt": olt_key(v.get("olt", "")) if v.get("olt") else None}
            except Exception as e:
                log("cto_map.json inválido:", e)
        cto_map = {norm_cto(k, ctos): v for k, v in cto_map.items()}
        cto_causa_lista = {norm_cto(k, ctos): v for k, v in cto_causa_lista.items()}

        prob_by_cto = {}       # cto -> problemas de CTO fora do ar
        parcial_by_cto = {}    # cto -> problemas de queda parcial
        massive = []
        for p in problems:
            tags = {t["tag"]: t["value"] for t in p.get("tags", [])}
            name = p["name"]
            if re.search(r"massiva", name, re.I):
                massive.append(p)
                continue
            cto = tags.get("cto")
            if not cto:
                m = CTO_NAME_RE.search(name)
                cto = m.group(1) if m else None
            if not cto or cto_ignored(cto, name):
                continue
            cto = norm_cto(cto, ctos)
            dest = parcial_by_cto if re.search(r"parcial", name, re.I) else prob_by_cto
            dest.setdefault(cto, []).append(p)
        # Na queda massiva o Zabbix manda uma mensagem só com a lista: as CTOs dela também entram
        if massive:
            mclock = min(to_int(p["clock"], now) for p in massive)
            for entry in parse_lista(global_items.get("ixc.cto.quedas.lista", "") or ""):
                for c in entry["ctos"]:
                    if not cto_ignored(c):
                        prob_by_cto.setdefault(norm_cto(c, ctos), [{"clock": str(mclock), "name": "Queda massiva"}])

        # 2) ONUs -> PONs ----------------------------------------------------
        pons = {}   # (olt, pon) -> {"onus": n, "online": n}
        if ids["onu_group"]:
            items = z.call("item.get", {
                "groupids": ids["onu_group"], "output": ["hostid", "key_", "lastvalue"],
                "filter": {"key_": ["onu.olt", "onu.porta", "onu.estado", "pppoe.status", "onu.motivo_desconexao"]},
                "monitored": True,
            })
            per_host = {}
            for it in items:
                per_host.setdefault(it["hostid"], {})[it["key_"]] = it["lastvalue"]
            for hv in per_host.values():
                pon = pon_of(hv.get("onu.porta"))
                if not pon:
                    continue
                key = (olt_key(hv.get("onu.olt")), pon)
                if "onu.motivo_desconexao" in hv:
                    # igual ao trigger "Cliente {HOST.NAME} desconectado": motivo preenchido = desconectado
                    st = len((hv.get("onu.motivo_desconexao") or "").strip()) == 0
                else:
                    st = onu_online(hv.get("onu.estado"))
                if st is None:
                    ps = hv.get("pppoe.status")
                    st = None if ps in (None, "") else ps == "1"
                if st is None:
                    continue
                p = pons.setdefault(key, {"onus": 0, "online": 0, "oper": None})
                p["onus"] += 1
                p["online"] += 1 if st else 0

        # 3) Status operacional das PONs nas OLTs (se o template coletar) ---
        if ids["olt_group"]:
            items = {}
            for pattern in ({"key_": "net.if.status"}, {"key_": "OperStatus"}, {"name": "Operational status"}):
                for it in z.call("item.get", {
                    "groupids": ids["olt_group"], "output": ["itemid", "key_", "name", "lastvalue"],
                    "selectHosts": ["name"], "monitored": True, "search": pattern,
                }):
                    items[it["itemid"]] = it
            for it in items.values():
                txt = it["name"] + " " + it["key_"]
                if not re.search(r"gpon|pon", txt, re.I) or not re.search(r"oper", txt, re.I):
                    continue
                pon = pon_of(txt)
                if not pon:
                    continue
                key = (olt_key(it["hosts"][0]["name"]), pon)
                v = to_int(it["lastvalue"])
                p = pons.setdefault(key, {"onus": 0, "online": 0, "oper": None})
                p["oper"] = v   # 1 up, 2 down, 7 lowerLayerDown

        # 4) Monta alertas --------------------------------------------------
        fs = self.persist["first_seen"]
        streak = self.persist["down_streak"]
        alerts = {}
        cto_down = {}
        clientes_afetados = 0

        def since_for(aid, plist):
            if plist:
                t = min(to_int(p["clock"], now) for p in plist)
                fs[aid] = min(fs.get(aid, t), t)
            return fs.setdefault(aid, now)

        for cto in sorted(set(prob_by_cto) | set(parcial_by_cto)):
            c = ctos.get(cto, {})
            cli = to_int(c.get("clientes"), 0) or 0
            ses = to_int(c.get("sessoes"), 0) or 0
            # Só alerta CTO que tem cliente e tem ONU fora do ar na OLT
            if not cto_has_onu_down(cli, c.get("causa")):
                continue
            loc = cto_map.get(cto, {})
            base = {"cto": cto, "title": f"CTO {cto}", "olt": loc.get("olt"),
                    "olt_name": olt_name(loc["olt"]) if loc.get("olt") else None,
                    "pon": loc.get("pon"), "clientes": cli, "causa": (c.get("causa") or "").strip(),
                    "endereco": IXC_CTOS.endereco(cto)}
            base["queda"] = tipo_queda(base["causa"]) or tipo_queda(cto_causa_lista.get(cto))
            if cto in prob_by_cto:
                aid = f"cto:{cto}"
                alerts[aid] = {**base, "id": aid, "kind": "cto", "sessoes": ses,
                               "since": since_for(aid, prob_by_cto[cto]), "problema": prob_by_cto[cto][0]["name"]}
                cto_down[cto] = alerts[aid]
                clientes_afetados += max(cli - ses, 0)
            elif SHOW_PARTIAL:
                aid = f"parcial:{cto}"
                alerts[aid] = {**base, "id": aid, "kind": "parcial", "sessoes": ses,
                               "since": since_for(aid, parcial_by_cto[cto]), "problema": parcial_by_cto[cto][0]["name"]}

        # CTO mapeada sem OLT: se só uma OLT tem essa PON, assume ela
        olts_by_pon = {}
        for (o, p) in pons:
            olts_by_pon.setdefault(p, set()).add(o)
        for loc in cto_map.values():
            if loc.get("pon") and not loc.get("olt") and len(olts_by_pon.get(loc["pon"], ())) == 1:
                loc["olt"] = next(iter(olts_by_pon[loc["pon"]]))
        for a in alerts.values():
            loc = cto_map.get(a.get("cto"), {})
            if loc.get("olt") and not a.get("olt"):
                a["olt"], a["olt_name"] = loc["olt"], olt_name(loc["olt"])

        # CTOs por PON (pelo mapa)
        ctos_by_pon = {}
        for cto, loc in cto_map.items():
            if loc.get("pon") and cto in ctos:
                ctos_by_pon.setdefault((loc.get("olt"), loc["pon"]), []).append(cto)
        for (o, p) in pon_inteira:
            if o:
                pons.setdefault((o, p), {"onus": 0, "online": 0, "oper": None})
        # garante que PONs com CTO mapeada apareçam no grid
        for (o, p) in ctos_by_pon:
            if o:
                pons.setdefault((o, p), {"onus": 0, "online": 0, "oper": None})

        pon_alerts = {}
        for (o, p), info in pons.items():
            # Só PON INTEIRA fora: o script do IXC marcou "(PON inteira fora)" (ele lê todas as
            # ONUs da PON na OLT) ou a OLT diz que a porta caiu e a PON tem cliente.
            # Algumas ONUs monitoradas desconectadas NÃO bastam (são só uma amostra dos clientes).
            pcs = sorted(x for x in set(ctos_by_pon.get((o, p), []))
                         if (to_int(ctos.get(x, {}).get("clientes"), 0) or 0) > 0)
            cli_pon = sum(to_int(ctos.get(x, {}).get("clientes"), 0) or 0 for x in pcs)
            has_clients = cli_pon > 0 or info["onus"] > 0
            reasons = []
            if (o, p) in pon_inteira:
                # A lista diz "PON inteira fora", mas se outra CTO da mesma PON já tem cliente
                # online (leitura igual ou mais nova que a lista), a PON não está inteira fora:
                # as CTOs ainda caídas viram cards próprios.
                vivas = sorted(x for x in set(ctos_by_pon.get((o, p), [])) | set(ctos_by_pon.get((None, p), []))
                               if (to_int(ctos.get(x, {}).get("sessoes"), 0) or 0) > 0
                               and ctos.get(x, {}).get("clock", 0) >= lista_clock - 120)
                if vivas:
                    self.debug.setdefault("pon_inteira_ignorada", {})[f"{o}:{p}"] = vivas[:20]
                else:
                    reasons.append("Todas as ONUs da PON fora (leitura da OLT)")
            if info["oper"] in (2, 7) and has_clients:
                reasons.append("Porta PON DOWN na OLT")
            # (Não usamos "todas as CTOs conhecidas da PON fora": a lista do IXC só traz as CTOs
            #  caídas, então isso daria PON down sempre que 2 CTOs da mesma PON caíssem.)
            if reasons and info["onus"]:
                reasons.append(f"{info['onus'] - info['online']}/{info['onus']} clientes monitorados desconectados")
            info["ctos"] = pcs
            info["clientes"] = cli_pon or info["onus"]
            if reasons:
                aid = f"pon:{o}:{p}"
                affected = [x for x in pcs if x in cto_down]
                lc = pon_causa.get((o, p)) or next((v for (ko, kp), v in pon_causa.items()
                                                    if kp == p and not ko), "")
                if lc:
                    reasons.insert(0, lc)
                queda = (tipo_queda(lc) or tipo_queda(*(cto_down[x].get("causa") for x in affected))
                         or tipo_queda(*(cto_causa_lista.get(x) for x in pcs)))
                pon_alerts[aid] = {
                    "id": aid, "kind": "pon", "title": f"PON {p}", "olt": o, "olt_name": olt_name(o),
                    "pon": p, "ctos": affected,
                    "clientes": cli_pon or None, "clientes_monitorados": info["onus"],
                    "onus": info["onus"], "onus_online": info["online"],
                    "causa": " · ".join(reasons), "queda": queda, "since": since_for(aid, []),
                }
                # As CTOs da PON down ficam agrupadas no card da PON
                for x in affected:
                    alerts.pop(f"cto:{x}", None)
                    since = cto_down[x]["since"]
                    pon_alerts[aid]["since"] = min(pon_alerts[aid]["since"], since)
        alerts.update(pon_alerts)

        # 5) Normalizadas (saíram do painel) --------------------------------
        prev = {a["id"]: a for a in self.state.get("alerts", [])}
        rec = [r for r in self.persist.get("recovered", []) if now - r["until"] < RECOVERED_KEEP]
        still_down = set()
        for a in alerts.values():
            if a.get("cto"):
                still_down.add(a["cto"])
            still_down.update(a.get("ctos") or [])
        for aid, a in prev.items():
            if aid not in alerts:
                rec.insert(0, {**a, "until": now})
                fs.pop(aid, None)
            if a["kind"] == "pon" and a.get("ctos"):
                # CTOs que estavam no card da PON e voltaram: sem isso elas sumiam do card
                # sem aparecer em "Normalizadas" (o card da PON continua por causa de outra CTO).
                voltaram = [x for x in a["ctos"] if x not in still_down]
                if voltaram and len(voltaram) < len(a["ctos"]):
                    nomes = ", ".join(voltaram[:4]) + (f" +{len(voltaram) - 4}" if len(voltaram) > 4 else "")
                    rec.insert(0, {"id": f"ctos:{a['olt']}:{a['pon']}:{now}", "kind": "cto",
                                   "title": ("CTOs " if len(voltaram) > 1 else "CTO ") + nomes,
                                   "olt": a.get("olt"), "olt_name": a.get("olt_name"), "pon": a.get("pon"),
                                   "ctos": voltaram, "since": a["since"], "until": now})
        for aid in list(fs):
            if aid not in alerts:
                fs.pop(aid, None)
        self.persist["recovered"] = rec[:12]

        # 6) Grid de PONs por OLT --------------------------------------------
        olts = {}
        partial_pons = {(a["olt"], a["pon"]) for a in alerts.values() if a["kind"] == "parcial" and a.get("pon")}
        cto_down_pons = {(a["olt"], a["pon"]) for a in alerts.values() if a["kind"] == "cto" and a.get("pon")}
        down_pons = {(a["olt"], a["pon"]) for a in pon_alerts.values()}
        for (o, p), info in pons.items():
            st = "ok"
            if (o, p) in down_pons:
                st = "down"
            elif (o, p) in cto_down_pons:
                st = "cto"
            elif (o, p) in partial_pons:
                st = "parcial"
            elif not info.get("clientes"):
                st = "vaga"  # sem cliente: nunca é alerta
            olts.setdefault(o, []).append({
                "pon": p, "status": st, "onus": info["onus"], "online": info["online"],
                "ctos": len(info.get("ctos", [])),
            })

        def pon_sort(x):
            return [int(n) for n in x["pon"].split("/")]

        olt_list = [{"key": k, "name": olt_name(k), "pons": sorted(v, key=pon_sort)}
                    for k, v in sorted(olts.items()) if k and k != "?"]

        order = {"pon": 0, "cto": 1, "parcial": 2}
        def pon_num(p):
            try:
                return [int(n) for n in str(p).split("/")]
            except ValueError:
                return [999999]

        # Agrupa por PON (OLT + PON, em ordem numérica); sem PON vai pro fim.
        # Dentro da mesma PON: PON down > CTO down > parcial, depois o mais antigo.
        alert_list = sorted(alerts.values(), key=lambda a: (
            not a.get("pon"), str(a.get("olt_name") or a.get("olt") or ""),
            pon_num(a.get("pon")) if a.get("pon") else [], order[a["kind"]], a["since"]))
        quedas = to_int(global_items.get("ixc.cto.quedas"), None)
        ncto_down = sum(1 for a in alerts.values() if a["kind"] == "cto") + \
            sum(len(a["ctos"]) for a in pon_alerts.values())

        state = {
            "updated": now, "ok": True, "error": None,
            "summary": {
                "ctos_total": len(ctos),
                "ctos_down": ncto_down,
                "ctos_parcial": sum(1 for a in alerts.values() if a["kind"] == "parcial"),
                "clientes_afetados": clientes_afetados,
                "pons_total": sum(1 for v in pons.values() if v.get("clientes")),
                "pons_down": len(pon_alerts),
                "onus_monitoradas": sum(p["onus"] for p in pons.values()),
                "massiva": bool(massive),
                "massiva_nome": massive[0]["name"] if massive else None,
                "criterio": criterio,
                "quedas_ixc": quedas,
                "cto_map": len(cto_map),
            },
            "alerts": alert_list,
            "recovered": self.persist["recovered"],
            "olts": olt_list,
            "poll_seconds": POLL_SECONDS,
        }
        with self.lock:
            self.state = state
        try:
            STATE_FILE.write_text(json.dumps(self.persist))
        except Exception:
            pass

    def loop(self):
        while True:
            t0 = time.time()
            try:
                self.collect()
                s = self.state["summary"]
                log(f"ok: {s['ctos_down']} CTO down, {s['pons_down']} PON down, "
                    f"{s['ctos_parcial']} parcial ({time.time() - t0:.1f}s)")
            except Exception as e:
                traceback.print_exc()
                self.ids = {} if "hostid" in str(e) else self.ids
                with self.lock:
                    self.state = {**self.state, "ok": False,
                                  "error": f"Falha ao consultar o Zabbix: {e}"}
            time.sleep(max(5, POLL_SECONDS - (time.time() - t0)))


ENGINE = None


# ------------------------------------------------------------------ login ---
import base64
import hashlib
import hmac
import secrets
from urllib.parse import parse_qs, urlparse, quote

COOKIE = "painel_pon"
SECRET_FILE = BASE / "secret.key"


def _secret():
    try:
        return SECRET_FILE.read_bytes()
    except FileNotFoundError:
        k = secrets.token_bytes(32)
        SECRET_FILE.write_bytes(k)
        os.chmod(SECRET_FILE, 0o600)
        return k


def _b64e(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(t):
    return base64.urlsafe_b64decode(t + "=" * (-len(t) % 4))


def _check_pbkdf2(pw, stored):
    try:
        algo, it, salt, dk = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), _b64d(salt), int(it))
        return hmac.compare_digest(calc, _b64d(dk))
    except Exception:
        return False


_DUMMY = "pbkdf2_sha256$200000$" + _b64e(b"x" * 16) + "$" + _b64e(b"y" * 32)


class Users:
    """Usuários do painel-auth (users.json, recarrega quando muda) + contas do BASIC_AUTH."""

    def __init__(self):
        self.mtime, self.data = None, {}
        self.local = {}
        for part in BASIC_AUTH.split(","):
            if ":" in part:
                u, pw = part.split(":", 1)
                self.local[u.strip().lower()] = pw

    def get(self):
        try:
            m = USERS_FILE.stat().st_mtime_ns
            if m != self.mtime:
                self.data, self.mtime = json.loads(USERS_FILE.read_text(encoding="utf-8")), m
        except FileNotFoundError:
            self.data, self.mtime = {}, None
        except (OSError, ValueError) as e:
            log(f"login: não consegui ler {USERS_FILE}: {e}")
        return self.data

    def any(self):
        return bool(self.get() or self.local)

    def check(self, user, pw):
        user = (user or "").strip().lower()
        if user in self.local:
            return hmac.compare_digest(self.local[user].encode(), (pw or "").encode())
        info = self.get().get(user)
        ok = _check_pbkdf2(pw or "", info["hash"] if info else _DUMMY)
        return ok and bool(info)

    def sv(self, user):
        if user in self.local:
            return 0
        info = self.get().get(user)
        return None if info is None else int(info.get("sv", 0))


USERS = Users()


class Limiter:
    """5 senhas erradas em 15 min bloqueiam o IP e o usuário por 15 min."""

    def __init__(self):
        self.lock = threading.Lock()
        self.fails = {}

    def wait(self, *keys):
        now = time.time()
        with self.lock:
            w = 0
            for k in keys:
                lst = [t for t in self.fails.get(k, []) if now - t < 900]
                self.fails[k] = lst
                if len(lst) >= 5:
                    w = max(w, int(900 - (now - lst[0])))
            return w

    def fail(self, *keys):
        with self.lock:
            for k in keys:
                self.fails.setdefault(k, []).append(time.time())

    def clear(self, *keys):
        with self.lock:
            for k in keys:
                self.fails.pop(k, None)


LIMIT = Limiter()


def make_session(user, keep):
    exp = int(time.time()) + (SESSION_TV_DAYS * 86400 if keep else SESSION_HOURS * 3600)
    body = f"{user}|{exp}|{USERS.sv(user) or 0}|{1 if keep else 0}"
    sig = hmac.new(_secret(), body.encode(), hashlib.sha256).digest()
    return _b64e(body.encode()) + "." + _b64e(sig), exp, keep


def read_session(cookie_header):
    for part in (cookie_header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name != COOKIE or "." not in value:
            continue
        try:
            b, sig = value.split(".", 1)
            body = _b64d(b)
            if not hmac.compare_digest(hmac.new(_secret(), body, hashlib.sha256).digest(), _b64d(sig)):
                return None
            user, exp, sv, keep = body.decode().split("|")
            if int(exp) < time.time():
                return None
            cur = USERS.sv(user)
            if cur is None or cur != int(sv):   # usuário removido ou senha trocada
                return None
            return {"user": user, "exp": int(exp), "keep": keep == "1"}
        except Exception:
            return None
    return None


def safe_next(n):
    n = n or "/"
    return n if n.startswith("/") and not n.startswith("//") and not n.startswith("/login") else "/"


# ------------------------------------------------------------------- http ---
PUBLIC = {"/login", "/login.html", "/logo-updown.png", "/monograma.svg", "/healthz"}


class Handler(SimpleHTTPRequestHandler):
    # Sem timeout, quem anuncia Content-Length e não manda o corpo prende a thread
    # para sempre (slowloris). 30 s cobre qualquer cliente legítimo.
    timeout = 30

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(BASE / "static"), **kw)

    def log_message(self, fmt, *args):
        pass

    def end_headers(self):
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        # A página (HTML) nunca vem do cache: a TV pega a versão nova logo após atualizar
        if b"Cache-Control" not in b"".join(getattr(self, "_headers_buffer", None) or []):
            p = urlparse(self.path).path
            if p == "/" or p.endswith(".html"):
                self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    # ---- util ----
    def from_proxy(self):
        # Cabeçalhos X-Real-IP/X-Forwarded-Proto só valem vindos do nginx desta máquina.
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def ip(self):
        if self.from_proxy():
            return self.headers.get("X-Real-IP") or self.client_address[0]
        return self.client_address[0]

    def secure(self):
        if COOKIE_SECURE in ("1", "true", "sim"):
            return True
        if COOKIE_SECURE in ("0", "false", "nao", "não"):
            return False
        return self.from_proxy() and self.headers.get("X-Forwarded-Proto", "") == "https"

    def send_json(self, code, obj, headers=()):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, to, headers=()):
        self.send_response(303)
        self.send_header("Location", to)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()

    def sem_conta(self):
        """LOGIN=1 sem nenhuma conta (nem portal): configuração incompleta. Falha FECHADA."""
        return LOGIN and not self.login_on()

    def recusar_sem_conta(self):
        self.send_json(503, {"error": "Login ligado (LOGIN=1) mas nenhuma conta configurada. "
                                      "Configure a senha (python3 server.py senha), o PORTAL=1 ou, se o site "
                                      "deve mesmo ser aberto, LOGIN=0 no config.env."})

    def login_on(self):
        return PORTAL or (LOGIN and USERS.any())

    def session(self):
        if PORTAL:
            # Só confia no cabeçalho quando vem do nginx desta máquina.
            u = (self.headers.get("X-Portal-User") or "").strip()
            if u and self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                return {"user": u, "portal": True}
            return None
        return read_session(self.headers.get("Cookie")) if self.login_on() else {"user": None}

    # ---- GET ----
    def do_GET(self):
        url = urlparse(self.path)
        path = url.path
        if path == "/healthz":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if self.sem_conta():
            return self.recusar_sem_conta()
        if path == "/logout":
            return self.redirect("/login", [("Set-Cookie", f"{COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
                                             + ("; Secure" if self.secure() else ""))])
        sess = self.session()
        if path in ("/login", "/login.html"):
            if not self.login_on() or sess:
                return self.redirect(safe_next(parse_qs(url.query).get("next", ["/"])[0]))
            self.path = "/login.html"
            return super().do_GET()
        if path not in PUBLIC and not sess:
            if path.startswith("/api/"):
                return self.send_json(401, {"error": "login"})
            return self.redirect("/login?next=" + quote(self.path, safe="/?=&"))
        if path == "/api/state":
            with ENGINE.lock:
                st = dict(ENGINE.state)
            st["user"] = sess.get("user")
            st["login"] = self.login_on()
            st["now"] = int(time.time())   # a TV acerta o relógio dela por aqui
            return self.send_json(200, st)
        if path == "/api/debug":
            with ENGINE.lock:
                d = {"criterio": ENGINE.debug.get("criterio"), "wpp": ENGINE.debug.get("wpp"),
                     "problemas_no_criterio": ENGINE.debug.get("problemas_no_criterio"),
                     "lista_queda_massiva": ENGINE.debug.get("lista"),
                     "lista_em_queda": ENGINE.debug.get("em_queda"),
                     "lista_idade_min": ENGINE.debug.get("lista_idade_min"),
                     "pon_inteira_ignorada": ENGINE.debug.get("pon_inteira_ignorada"),
                     "ixc_caixas": {"token": bool(IXC_TOKEN), "erro": IXC_CTOS.err,
                                    "com_endereco": len(IXC_CTOS.addr), "campos": IXC_CTOS.keys,
                                    "exemplo": dict(list(IXC_CTOS.addr.items())[:5])},
                     "itens_ixc": ENGINE.debug.get("itens_ixc"),
                     "resumo": ENGINE.state.get("summary")}
            return self.send_json(200, d)
        if path == "/api/me":
            return self.send_json(200, {"user": sess.get("user"), "login": self.login_on()})
        return super().do_GET()

    # ---- POST /login ----
    def do_POST(self):
        if self.sem_conta():
            return self.recusar_sem_conta()
        if urlparse(self.path).path != "/login":
            return self.send_json(404, {"error": "não encontrado"})
        n = int(self.headers.get("Content-Length") or 0)
        if n > 4096:
            return self.send_json(413, {"error": "requisição grande demais"})
        raw = self.rfile.read(n).decode("utf-8", "replace")
        if "json" in (self.headers.get("Content-Type") or ""):
            try:
                f = json.loads(raw or "{}")
            except ValueError:
                f = {}
        else:
            f = {k: v[0] for k, v in parse_qs(raw).items()}
        user = str(f.get("usuario", "")).strip().lower()
        pw = str(f.get("senha", ""))
        keep = str(f.get("manter", "")).lower() in ("1", "true", "on", "sim")
        nxt = safe_next(str(f.get("next", "/")))
        keys = ("ip:" + self.ip(), "u:" + user)
        wait = LIMIT.wait(*keys)
        if wait:
            return self.send_json(429, {"error": f"Muitas tentativas. Tente de novo em {max(1, wait // 60)} min.",
                                        "wait": wait})
        if not user or not pw:
            return self.send_json(400, {"error": "Informe usuário e senha.", "field": "usuario" if not user else "senha"})
        if not USERS.check(user, pw):
            LIMIT.fail(*keys)
            left = 5 - max(len(LIMIT.fails.get(k, [])) for k in keys)
            if left <= 0:
                return self.send_json(429, {"error": "Senha incorreta 5 vezes. Acesso bloqueado por 15 min.",
                                            "wait": 900})
            msg = "Usuário ou senha incorretos."
            if 0 < left <= 2:
                msg += f" Mais {left} tentativa{'s' if left > 1 else ''} antes de bloquear por 15 min."
            log(f"login: falhou para '{user}' de {self.ip()}")
            return self.send_json(401, {"error": msg, "field": "senha"})
        LIMIT.clear(*keys)
        token, exp, keep = make_session(user, keep)
        cookie = f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax" + ("; Secure" if self.secure() else "")
        if keep:
            cookie += f"; Max-Age={exp - int(time.time())}"
        log(f"login: '{user}' entrou de {self.ip()}{' (manter conectado)' if keep else ''}")
        return self.send_json(200, {"ok": True, "user": user, "next": nxt}, [("Set-Cookie", cookie)])


def main():
    global ENGINE
    if not ZBX_TOKEN:
        print("Defina ZABBIX_TOKEN no config.env", file=sys.stderr)
        sys.exit(1)
    ENGINE = Engine()
    if LOGIN and not USERS.any():
        log(f"login: nenhum usuário em {USERS_FILE} nem em BASIC_AUTH — tela FECHADA (503) até configurar usuários, PORTAL=1 ou LOGIN=0")
    elif LOGIN:
        log(f"login: usando usuários de {USERS_FILE}" + (" + BASIC_AUTH" if USERS.local else ""))
    threading.Thread(target=ENGINE.loop, daemon=True).start()
    srv = ThreadingHTTPServer((LISTEN, PORT), Handler)
    log(f"Painel PON/CTO em http://{LISTEN}:{PORT}  (Zabbix {ZBX_URL})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
