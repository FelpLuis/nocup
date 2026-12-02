#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Monitora uma porta de equipamento no Zabbix da UpDown e põe o card dela na
dashboard "Clientes ISP".

  python3 monitorar-porta-isp.py

Feito para a porta 9 do F1A BASE, que liga a UPDOWN CENTRO (BASE 9 DE ABRIL), mas
serve para qualquer porta/cliente:

  HOST=F1A PORTA=9 NOME="UPDOWN CENTRO" DASH="Clientes ISP" python3 monitorar-porta-isp.py
  IFACE="GigabitEthernet0/1/9.2028" python3 monitorar-porta-isp.py   # nome exato, pula a escolha

O que faz, em ordem:
  1. entra na API do Zabbix local (127.0.0.1:19090) com o token da API
     (ZBX_TOKEN=… ou digitado, não aparece na tela) ou com usuário e senha
  2. acha o host (nome contendo HOST, padrão "F1A"; prefere os que têm "BASE")
  3. lista as interfaces que terminam em /PORTA (lidas por SNMP e pelos itens já
     existentes) e você confirma qual é
  4. cria os itens da porta (tráfego, estado, velocidade, erros e descartes),
     com as mesmas chaves dos templates (o Monitoramento de Links reconhece),
     ou reaproveita/reativa os que a descoberta já criou
  5. cria o alarme de porta caída e o gráfico de tráfego da porta
  6. na dashboard DASH, copia o card de um cliente que já existe (você escolhe
     qual) e aponta a cópia para a porta nova, no primeiro espaço livre
     (antes guarda uma cópia da dashboard em /root/backup-dashboard-*.json)

Pode rodar de novo: o que já existe é reaproveitado, nada é duplicado.
Só testar, sem gravar nada:  SIMULAR=1 python3 monitorar-porta-isp.py
"""
import getpass
import json
import os
import random
import re
import shutil
import string
import subprocess
import sys
import time
import urllib.error
import urllib.request

ZBX_URL = os.environ.get("ZBX_URL", "http://127.0.0.1:19090/api_jsonrpc.php")
FILTRO_HOST = os.environ.get("HOST", "F1A")
PORTA = os.environ.get("PORTA", "9")
IFACE = os.environ.get("IFACE", "")          # nome exato da interface, pula a escolha
NOME = os.environ.get("NOME", "")
DASH = os.environ.get("DASH", "Clientes ISP")
SIMULAR = os.environ.get("SIMULAR", "") not in ("", "0", "nao", "não")
ZBX_V = (0, 0)

IF_NAME = "1.3.6.1.2.1.31.1.1.1.1"
IF_ALIAS = "1.3.6.1.2.1.31.1.1.1.18"
IF_OPER = "1.3.6.1.2.1.2.2.1.8"

PREP_CHANGE = {"type": 10, "params": "", "error_handler": 0, "error_handler_params": ""}
PREP_HEARTBEAT = {"type": 20, "params": "1h", "error_handler": 0, "error_handler_params": ""}


def prep_mult(n):
    return {"type": 1, "params": str(n), "error_handler": 0, "error_handler_params": ""}


# tipo -> (chave, OID base, nome, unidade, intervalo, pré-processamento)
ITENS = [
    ("in", "net.if.in[ifHCInOctets.%s]", "1.3.6.1.2.1.31.1.1.1.6", "Bits received", "bps", "1m",
     [PREP_CHANGE, prep_mult(8)]),
    ("out", "net.if.out[ifHCOutOctets.%s]", "1.3.6.1.2.1.31.1.1.1.10", "Bits sent", "bps", "1m",
     [PREP_CHANGE, prep_mult(8)]),
    ("status", "net.if.status[ifOperStatus.%s]", IF_OPER, "Operational status", "", "1m",
     [PREP_HEARTBEAT]),
    ("speed", "net.if.speed[ifHighSpeed.%s]", "1.3.6.1.2.1.31.1.1.1.15", "Speed", "bps", "5m",
     [prep_mult(1000000), PREP_HEARTBEAT]),
    ("errIn", "net.if.in.errors[ifInErrors.%s]", "1.3.6.1.2.1.2.2.1.14", "Inbound packets with errors", "", "3m",
     [PREP_CHANGE]),
    ("errOut", "net.if.out.errors[ifOutErrors.%s]", "1.3.6.1.2.1.2.2.1.20", "Outbound packets with errors", "", "3m",
     [PREP_CHANGE]),
    ("discIn", "net.if.in.discards[ifInDiscards.%s]", "1.3.6.1.2.1.2.2.1.13", "Inbound packets discarded", "", "3m",
     [PREP_CHANGE]),
    ("discOut", "net.if.out.discards[ifOutDiscards.%s]", "1.3.6.1.2.1.2.2.1.19", "Outbound packets discarded", "", "3m",
     [PREP_CHANGE]),
]
# o que cada chave mede, para trocar os itens do card copiado pelos da porta nova
TIPO_DA_CHAVE = [
    ("in", r"^net\.if\.in\[(ifHCInOctets|ifInOctets)\."),
    ("out", r"^net\.if\.out\[(ifHCOutOctets|ifOutOctets)\."),
    ("status", r"^net\.if\.status\["),
    ("speed", r"^net\.if\.speed\["),
    ("errIn", r"^net\.if\.in\.errors\["),
    ("errOut", r"^net\.if\.out\.errors\["),
    ("discIn", r"^net\.if\.in\.discards\["),
    ("discOut", r"^net\.if\.out\.discards\["),
]
RX_IFACE = re.compile(r"((?:\d+GE|XGigabitEthernet|GigabitEthernet|MultiGE|GE|Eth-Trunk|Ethernet|xgei|gei|smartgroup)"
                      r"[\d/.:-]*\d(?:\(\d+G\))?)", re.I)
# nome da interface num item: "Interface GE0/1/9(10G)(descrição): Bits received"
# o "(10G)" da Huawei faz parte do nome (ifName); a descrição vem depois, entre parênteses
RX_NOME_ITEM = re.compile(r"^Interface\s+([^\s(:]+(?:\(\d+G\))?)(?:\((.*)\))?:\s")


def sem_sufixo(n):
    """GE0/1/9.2028(10G) -> GE0/1/9.2028 (para achar a porta pelo número)"""
    return re.sub(r"\(\d+G\)$", "", n.strip())


def ok(m):    print("\033[32m✔\033[0m " + m, flush=True)
def info(m):  print("\033[36m•\033[0m " + m, flush=True)
def aviso(m): print("\033[33m!\033[0m " + m, flush=True)
def falha(m):
    print("\033[31m✘ " + m + "\033[0m", file=sys.stderr, flush=True)
    sys.exit(1)


def pergunta(texto, padrao="n"):
    try:
        r = input(texto + (" [S/n] " if padrao == "s" else " [s/N] ")).strip().lower()
    except EOFError:
        r = ""
    return (r or padrao) in ("s", "sim", "y", "yes")


def escolher(titulo, opcoes, padrao=0, multiplo=False):
    """opcoes: lista de textos. Devolve o índice (ou a lista de índices)."""
    print("\n" + titulo)
    for i, t in enumerate(opcoes):
        print("  %2d) %s" % (i + 1, t))
    while True:
        try:
            r = input("Número%s [%d]: " % (" (vários: 1,3)" if multiplo else "", padrao + 1)).strip()
        except EOFError:
            r = ""
        if not r:
            return [padrao] if multiplo else padrao
        try:
            nums = [int(x) - 1 for x in re.split(r"[,\s]+", r) if x]
        except ValueError:
            nums = []
        if nums and all(0 <= n < len(opcoes) for n in nums) and (multiplo or len(nums) == 1):
            return nums if multiplo else nums[0]
        print("  Opção inválida.")


class ZbxError(Exception):
    pass


class Api:
    def __init__(self, url):
        self.url, self.token, self.falsos = url, None, 0

    def call(self, method, params=None, auth=True):
        body = {"jsonrpc": "2.0", "method": method, "params": {} if params is None else params, "id": 1}
        headers = {"Content-Type": "application/json-rpc", "User-Agent": "curl/7.81.0"}
        if auth and self.token:
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(self.url, json.dumps(body).encode("utf-8"), headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as e:
            raise ZbxError("%s: HTTP %s" % (method, e.code))
        except urllib.error.URLError as e:
            raise ZbxError("%s: sem conexão (%s)" % (method, e.reason))
        except ValueError:
            raise ZbxError("%s: resposta que não é JSON (confira a URL da API)" % method)
        if "error" in data:
            err = data["error"]
            raise ZbxError("%s: %s %s" % (method, err.get("message", ""), err.get("data", "")))
        return data.get("result")

    def grava(self, method, params, idfield=None):
        """create/update; no modo SIMULAR só mostra e devolve ids de mentira."""
        if not SIMULAR:
            return self.call(method, params)
        info("[simulação] %s %s" % (method, json.dumps(params, ensure_ascii=False)[:300]))
        if not idfield:
            return {}
        self.falsos += 1
        return {idfield + "s": ["simulado-%d" % self.falsos]}


def versao(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:2])


# ---------------------------------------------------------------- SNMP

def snmpwalk(com, ver, ip, porta, oid):
    cmd = "snmpbulkwalk" if ver != "1" and shutil.which("snmpbulkwalk") else "snmpwalk"
    if not shutil.which(cmd):
        return ""
    args = [cmd, "-v" + ("1" if ver == "1" else "2c"), "-c", com, "-On", "-t", "5", "-r", "1"]
    try:
        r = subprocess.run(args + ["%s:%s" % (ip, porta), oid], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, universal_newlines=True, timeout=90)
    except subprocess.TimeoutExpired:
        return ""
    return r.stdout


def tabela(saida, base):
    out = {}
    pref = "." + base + "."
    for linha in saida.splitlines():
        m = re.match(r"^(\.[\d.]+)\s*=\s*[\w\- ]+:\s*(.*)$", linha)
        if m and m.group(1).startswith(pref):
            out[m.group(1)[len(pref):]] = m.group(2).strip().strip('"')
    return out


# ---------------------------------------------------------------- passos

def achar_host(api):
    hosts = api.call("host.get", {"output": ["hostid", "host", "name", "status"],
                                  "search": {"name": FILTRO_HOST}, "selectInterfaces": "extend",
                                  "selectParentTemplates": ["templateid", "name"]})
    if not hosts:
        falha('Nenhum host com "%s" no nome. Rode com HOST="parte do nome".' % FILTRO_HOST)
    hosts.sort(key=lambda h: ("BASE" not in h["name"].upper(), h["name"]))
    i = 0
    if len(hosts) > 1:
        i = escolher('Hosts com "%s" no nome — qual é o F1A BASE da porta %s?' % (FILTRO_HOST, PORTA),
                     [h["name"] for h in hosts])
    h = hosts[i]
    ok("Host: %s" % h["name"])
    return h


def resolver_macro(api, host, texto):
    m = re.match(r"^\{\$[A-Z0-9_.]+(:.*)?\}$", texto or "")
    if not m:
        return texto
    fontes = [{"hostids": host["hostid"]}]
    tids = [t["templateid"] for t in host.get("parentTemplates", [])]
    if tids:
        fontes.append({"templateids": tids})
    fontes.append({"globalmacro": True})
    for f in fontes:
        p = dict(f, output="extend", filter={"macro": texto})
        for mac in api.call("usermacro.get", p) or []:
            if str(mac.get("type", "0")) == "0" and mac.get("value") is not None:
                return mac["value"]
    return None


def tabela_de_interfaces(texto):
    nomes = tabela(texto, IF_NAME)
    alias = tabela(texto, IF_ALIAS)
    oper = tabela(texto, IF_OPER)
    return {n: {"idx": idx, "alias": alias.get(idx, ""), "up": oper.get(idx, "")} for idx, n in nomes.items()}


def walk_pelo_zabbix(api, host, itf, oids, o_que="as interfaces"):
    """Lê OIDs pelo próprio Zabbix (que conhece a comunidade, mesmo secreta):
    item temporário walk[], coleta na hora, devolve o texto e apaga o item."""
    if ZBX_V < (6, 4):
        return ""
    chave = "nocup.walk.temporario"
    info("Pedindo ao Zabbix %s de %s (item temporário, apagado em seguida)…" % (o_que, host["name"]))
    velho = api.call("item.get", {"output": ["itemid"], "hostids": host["hostid"],
                                  "filter": {"key_": [chave, "nocup.interfaces.walk"]}})
    if velho:
        api.call("item.delete", [v["itemid"] for v in velho])
    itemid = api.call("item.create", {
        "hostid": host["hostid"], "interfaceid": itf["interfaceid"], "name": "nocup: leitura temporária",
        "key_": chave, "type": 20, "snmp_oid": "walk[%s]" % ",".join(oids),
        "value_type": 4, "delay": "1h", "history": "1d", "trends": "0"})["itemids"][0]
    try:
        inicio, pediu, texto = time.time(), 0, ""
        while time.time() - inicio < 240:
            if time.time() - pediu > 30:      # o servidor só conhece o item novo após recarregar a configuração
                try:
                    api.call("task.create", [{"type": 6, "request": {"itemid": itemid}}])
                except ZbxError:
                    pass
                pediu = time.time()
            time.sleep(5)
            it = api.call("item.get", {"output": ["lastvalue", "lastclock", "state", "error"], "itemids": [itemid]})
            if it and str(it[0].get("lastclock", "0")) != "0" and it[0].get("lastvalue"):
                texto = it[0]["lastvalue"]
                break
            if it and str(it[0].get("state")) == "1" and it[0].get("error"):
                aviso("O Zabbix não conseguiu ler: " + it[0]["error"])
                break
            sys.stdout.write("."); sys.stdout.flush()
        print()
        if not texto:
            aviso("O Zabbix não trouxe a leitura a tempo.")
            return ""
        # lastvalue pode vir cortado; o histórico tem o valor inteiro
        hist = api.call("history.get", {"output": "extend", "history": 4, "itemids": [itemid],
                                        "sortfield": "clock", "sortorder": "DESC", "limit": 1})
        if hist and len(hist[0].get("value", "")) > len(texto):
            texto = hist[0]["value"]
        return texto
    finally:
        try:
            api.call("item.delete", [itemid])
        except ZbxError:
            aviso("Não consegui apagar o item temporário \"%s\"; apague à mão." % chave)


def interfaces_pelo_zabbix(api, host, itf):
    ifs = tabela_de_interfaces(walk_pelo_zabbix(api, host, itf, [IF_NAME, IF_ALIAS, IF_OPER], "a lista de interfaces"))
    if ifs:
        ok("O Zabbix leu %d interfaces do equipamento." % len(ifs))
    return ifs


def interfaces_por_snmp(api, host):
    snmps = [i for i in host.get("interfaces", []) if str(i.get("type")) == "2"]
    if not snmps:
        aviso("O host não tem interface SNMP no Zabbix.")
        return None, {}
    itf = sorted(snmps, key=lambda i: str(i.get("main")) != "1")[0]
    det = itf.get("details") or {}
    ver = str(det.get("version", "2"))
    ip = itf["ip"] if str(itf.get("useip")) == "1" else itf["dns"]
    porta = resolver_macro(api, host, str(itf.get("port") or "161")) or "161"
    com = resolver_macro(api, host, det.get("community", "")) if ver != "3" else None
    tem_snmp = bool(shutil.which("snmpbulkwalk") or shutil.which("snmpwalk"))
    if com and tem_snmp:
        info("Lendo as interfaces de %s:%s por SNMP…" % (ip, porta))
        texto = "\n".join(snmpwalk(com, ver, ip, porta, o) for o in (IF_NAME, IF_ALIAS, IF_OPER))
        ifs = tabela_de_interfaces(texto)
        if ifs:
            return itf, ifs
        aviso("O equipamento não respondeu por SNMP com a comunidade do Zabbix.")
    # comunidade secreta, SNMPv3 ou sem o pacote snmp: o Zabbix lê por nós
    ifs = interfaces_pelo_zabbix(api, host, itf)
    if ifs or ver == "3" or not tem_snmp:
        return itf, ifs
    for tentativa in range(3):
        com = getpass.getpass("Comunidade SNMP de %s (%s:%s; não aparece na tela, Enter pula): "
                              % (host["name"], ip, porta)).strip()
        if not com:
            return itf, {}
        info("Lendo as interfaces de %s:%s por SNMP…" % (ip, porta))
        ifs = tabela_de_interfaces("\n".join(snmpwalk(com, ver, ip, porta, o) for o in (IF_NAME, IF_ALIAS, IF_OPER)))
        if ifs:
            return itf, ifs
        aviso("O equipamento não respondeu por SNMP com essa comunidade.")
    return itf, {}


def interfaces_pelos_itens(api, host):
    out = {}
    for it in api.call("item.get", {"output": ["name", "key_"], "hostids": host["hostid"],
                                    "search": {"key_": "net.if."}}) or []:
        m = RX_NOME_ITEM.match(it["name"])
        k = re.search(r"\[[A-Za-z]+\.(\d+)\]$", it["key_"])
        if m and k:
            out.setdefault(m.group(1).strip(), {"idx": k.group(1), "alias": (m.group(2) or "").strip(), "up": ""})
    return out


def achar_porta(api, host):
    itf, por_snmp = interfaces_por_snmp(api, host)
    if itf is None:
        falha("Cadastre a interface SNMP do host antes.")
    ifs = interfaces_pelos_itens(api, host)
    ifs.update(por_snmp)       # o SNMP manda: índice atual de verdade
    if IFACE:
        # aceita como o "display interface brief" mostra: GigabitEthernet0/1/9.2028(10G) ou GE0/1/9.2028(10G)
        alvo = [sem_sufixo(IFACE).lower(), sem_sufixo(IFACE).lower().replace("gigabitethernet", "ge", 1)]
        cand = [n for n in ifs if sem_sufixo(n).lower() in alvo]
        if not cand:
            aviso("A interface %s não apareceu entre as %d interfaces lidas de %s." % (IFACE, len(ifs), host["name"]))
            arq = "/root/interfaces-%s.txt" % host["hostid"]
            try:
                with open(arq, "w") as f:
                    f.write("".join("%s\t%s\t%s\n" % (d["idx"], n, d["alias"])
                                    for n, d in sorted(ifs.items(), key=lambda x: x[0])))
                info("Lista completa (ifIndex, nome, descrição) em " + arq)
            except OSError:
                pass
            raiz = sem_sufixo(IFACE).split(".")[0].lower()
            raiz_curta = raiz.replace("gigabitethernet", "ge", 1)
            parecidas = sorted(n for n in ifs if raiz in n.lower() or raiz_curta in n.lower())
            if parecidas:
                info("Parecidas neste host: " + ", ".join(parecidas))
            info("Se a porta é de outro equipamento, cancele (Enter) e rode de novo escolhendo o outro host.")
            info("Para achar o ifIndex: snmpwalk -v2c -c <comunidade> <ip> 1.3.6.1.2.1.31.1.1.1.1 | grep '%s'"
                 % sem_sufixo(IFACE).split("/")[-1])
            idx = input("ifIndex SNMP de %s (Enter cancela): " % sem_sufixo(IFACE)).strip()
            if not idx.isdigit():
                falha("Sem o ifIndex não dá para criar os itens.")
            ifs[sem_sufixo(IFACE)] = {"idx": idx, "alias": "", "up": ""}
            cand = [sem_sufixo(IFACE)]
    else:
        # porta 9 e as subinterfaces dela (…0/1/9, …0/1/9.2028)
        cand = sorted(n for n in ifs if re.search(r"(^|[/:\D])%s(\.\d+)?$" % re.escape(PORTA), sem_sufixo(n))
                      and not re.match(r"^(Vlanif|LoopBack|NULL|InLoopBack|Virtual|Tunnel)", n, re.I))
    if not cand:
        aviso("Nenhuma interface terminando em %s foi encontrada." % PORTA)
        nome = input("Nome exato da interface (ex. GigabitEthernet0/1/9.2028): ").strip()
        idx = ifs.get(nome, {}).get("idx") or input("ifIndex SNMP dela: ").strip()
        if not nome or not idx.isdigit():
            falha("Sem interface, nada a fazer.")
        ifs[nome] = {"idx": idx, "alias": "", "up": ""}
        cand = [nome]

    def rot(n):
        d = ifs[n]
        st = {"1": "up", "2": "DOWN"}.get(str(d["up"]).split("(")[-1].rstrip(")"), str(d["up"]))
        return "%s%s%s  (ifIndex %s)" % (n, "  — " + d["alias"] if d["alias"] else "", "  [%s]" % st if st else "", d["idx"])

    # a que já tem descrição de UpDown/Abril/base vem marcada como padrão
    padrao = next((k for k, n in enumerate(cand) if re.search(r"updown|abril|base", ifs[n]["alias"], re.I)), 0)
    i = 0 if len(cand) == 1 else escolher("Interfaces terminando em %s — qual é a que liga a base?" % PORTA,
                                          [rot(n) for n in cand], padrao)
    nome = cand[i]
    if len(cand) == 1 and not IFACE and not pergunta("Porta: %s. É essa?" % rot(nome), "s"):
        falha("Rode com IFACE=\"nome exato da interface\".")
    ok("Porta: %s" % rot(nome))
    return itf, nome, ifs[nome]


def garantir_itens(api, host, itf, ifname, d, nome_card):
    idx = d["idx"]
    alias = d["alias"] or nome_card
    existentes = {it["key_"]: it for it in api.call("item.get", {
        "output": ["itemid", "key_", "name", "status", "flags"], "hostids": host["hostid"],
        "filter": {"key_": [k % idx for _, k, *_ in ITENS]}}) or []}
    ids, nomes = {}, {}
    for tipo, chave, oid, rotulo, unid, delay, prep in ITENS:
        k = chave % idx
        it = existentes.get(k)
        if it:
            ids[tipo], nomes[tipo] = it["itemid"], it["name"]
            if str(it["status"]) == "1":
                api.grava("item.update", {"itemid": it["itemid"], "status": 0})
                ok("Item reativado: %s" % it["name"])
            continue
        nome = "Interface %s(%s): %s" % (ifname, alias, rotulo)
        p = {"hostid": host["hostid"], "interfaceid": itf["interfaceid"], "name": nome, "key_": k,
             "type": 20, "snmp_oid": "%s.%s" % (oid, idx), "value_type": 3, "delay": delay,
             "units": unid, "preprocessing": prep,
             "tags": [{"tag": "component", "value": "network"}, {"tag": "interface", "value": ifname},
                      {"tag": "cliente", "value": nome_card}]}
        ids[tipo] = api.grava("item.create", p, "itemid")["itemids"][0]
        nomes[tipo] = nome
        ok("Item criado: %s" % nome)
    if len(existentes) == len(ITENS):
        ok("A porta já tinha todos os itens (descoberta do template); reaproveitados.")
    return ids, nomes


def garantir_alarme(api, host, ifname, idx, ids, nome_card):
    key = "net.if.status[ifOperStatus.%s]" % idx
    existentes = [] if SIMULAR else api.call("trigger.get", {"output": ["triggerid", "description"],
                                                             "itemids": [ids["status"]]})
    if existentes:
        ok("Alarme de porta caída já existe: %s" % existentes[0]["description"])
        return
    desc = "%s: porta %s caiu (%s)" % (nome_card, ifname, host["name"])
    api.grava("trigger.create", {
        "description": desc, "priority": 4, "manual_close": 0,
        "expression": "last(/%s/%s)=2" % (host["host"], key),
        "comments": "Porta que liga %s. Volta sozinho quando a porta subir." % nome_card,
        "tags": [{"tag": "cliente", "value": nome_card}, {"tag": "interface", "value": ifname}]}, "triggerid")
    ok("Alarme criado: %s" % desc)


def garantir_grafico(api, host, ifname, ids, nome_card):
    nome = "Interface %s(%s): Tráfego" % (ifname, nome_card)
    g = api.call("graph.get", {"output": ["graphid"], "hostids": host["hostid"], "filter": {"name": nome}})
    if g:
        return g[0]["graphid"]
    r = api.grava("graph.create", {"name": nome, "width": 900, "height": 200, "gitems": [
        {"itemid": ids["in"], "color": "199C0D", "drawtype": 5, "sortorder": 0},
        {"itemid": ids["out"], "color": "F63100", "drawtype": 2, "sortorder": 1}]}, "graphid")
    ok("Gráfico criado: %s" % nome)
    return r["graphids"][0]


def tipo_do_item(chave):
    for t, rx in TIPO_DA_CHAVE:
        if re.match(rx, chave or ""):
            return t
    return None


def nova_referencia(usadas):
    while True:
        r = "".join(random.choice(string.ascii_uppercase) for _ in range(5))
        if r not in usadas:
            usadas.add(r)
            return r


def copiar_widgets(api, modelos, host, ifname, ids, nomes, graphid, nome_card, refs):
    # itens e hosts do card modelo
    itemids = [f["value"] for w in modelos for f in w.get("fields", []) if str(f["type"]) == "4"]
    orig = {it["itemid"]: it for it in (api.call("item.get", {"output": ["itemid", "key_", "name", "hostid"],
                                                              "itemids": itemids}) if itemids else [])}
    hostids = set(it["hostid"] for it in orig.values())
    hostids |= set(f["value"] for w in modelos for f in w.get("fields", []) if str(f["type"]) == "3")
    nomes_host = [h["name"] for h in (api.call("host.get", {"output": ["name"], "hostids": list(hostids)})
                                      if hostids else [])]
    ifs_orig = set()
    for it in orig.values():
        m = RX_NOME_ITEM.match(it["name"])
        if m:
            ifs_orig.add(m.group(1).strip())
    nome_modelo = modelos[0].get("name") or ""
    avisos = []

    def troca_texto(nome_campo, v):
        if re.match(r"^ds\.\d+\.items\.\d+$", nome_campo) or nome_campo.startswith("items."):
            if re.search(r"receiv|entrada|\bin\b", v, re.I):
                return nomes["in"]
            if re.search(r"sent|sa[ií]da|\bout\b", v, re.I):
                return nomes["out"]
        if re.match(r"^(ds\.\d+\.)?hosts\.\d+$", nome_campo) or v in nomes_host:
            return host["name"]
        for i in sorted(ifs_orig, key=len, reverse=True):
            v = v.replace(i, ifname)
        if not ifs_orig:
            v = RX_IFACE.sub(ifname, v)
        if nome_modelo and len(nome_modelo) > 2:
            v = re.sub(re.escape(nome_modelo), nome_card, v, flags=re.I)
        return v

    novos = []
    for w in modelos:
        n = {k: w[k] for k in ("type", "name", "x", "y", "width", "height", "view_mode") if k in w}
        n["name"] = re.sub(re.escape(nome_modelo), nome_card, w.get("name") or "", flags=re.I) \
            if nome_modelo and len(modelos) > 1 else nome_card
        campos = []
        for f in w.get("fields", []):
            t, nm, v = str(f["type"]), f["name"], f["value"]
            if nm == "reference":
                v = nova_referencia(refs)
            elif t == "1":
                v = troca_texto(nm, str(v))
            elif t == "3":
                v = host["hostid"]
            elif t == "4":
                tp = tipo_do_item(orig.get(v, {}).get("key_"))
                if tp in ids:
                    v = ids[tp]
                else:
                    avisos.append("campo %s do widget \"%s\": item %s não tem par na porta nova (mantido)"
                                  % (nm, w.get("name"), orig.get(v, {}).get("name", v)))
            elif t == "6":
                v = graphid
            elif t in ("5", "7"):
                avisos.append("campo %s do widget \"%s\" usa protótipo da descoberta; troque à mão" % (nm, w.get("name")))
            campos.append({"type": int(t), "name": nm, "value": v})
        n["fields"] = campos
        novos.append(n)
    for a in avisos:
        aviso(a)
    return novos


def lugar_livre(widgets, novos, largura):
    x0 = min(w["x"] for w in novos)
    y0 = min(w["y"] for w in novos)
    rel = [(int(w["x"]) - int(x0), int(w["y"]) - int(y0), int(w["width"]), int(w["height"])) for w in novos]
    bw = max(x + wd for x, _, wd, _ in rel)
    ocup = [(int(w["x"]), int(w["y"]), int(w["width"]), int(w["height"])) for w in widgets]

    def colide(a, b):
        return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]

    fundo = max([y + h for _, y, _, h in ocup] or [0])
    for y in range(0, fundo + 1):
        for x in range(0, max(1, largura - bw + 1)):
            if all(not colide((x + rx, y + ry, rw, rh), o) for rx, ry, rw, rh in rel for o in ocup):
                for w, (rx, ry, _, _) in zip(novos, rel):
                    w["x"], w["y"] = x + rx, y + ry
                return x, y
    return None


def card_na_dashboard(api, v7, host, ifname, ids, nomes, graphid, nome_card):
    dashes = api.call("dashboard.get", {"output": "extend", "selectPages": "extend",
                                        "search": {"name": DASH}}) or []
    if not dashes:
        aviso('Nenhuma dashboard com "%s" no nome; o card não foi criado (rode com DASH="nome").' % DASH)
        return
    d = dashes[0] if len(dashes) == 1 else dashes[escolher("Dashboards:", [x["name"] for x in dashes])]
    paginas = d.get("pages") or []
    if not paginas:
        aviso("A dashboard %s não tem páginas." % d["name"])
        return
    pi = 0 if len(paginas) == 1 else escolher("Páginas da dashboard %s:" % d["name"],
                                             ["%s (%d widgets)" % (p.get("name") or "Página %d" % (i + 1),
                                                                   len(p.get("widgets", [])))
                                              for i, p in enumerate(paginas)])
    pagina = paginas[pi]
    widgets = pagina.get("widgets", [])
    refs = set(f["value"] for p in paginas for w in p.get("widgets", []) for f in w.get("fields", [])
               if f["name"] == "reference")
    ja = [w for w in widgets if (w.get("name") or "").strip().lower() == nome_card.lower()]
    if ja and not pergunta('Já existe o card "%s" nesta página. Substituir?' % nome_card):
        ok("Card mantido como está.")
        return
    widgets = [w for w in widgets if w not in ja]
    if not widgets:
        aviso("A página está vazia; não há card de cliente para copiar.")
        return
    ordem = sorted(widgets, key=lambda w: (int(w["y"]), int(w["x"])))
    rot = ["%s  [%s, %sx%s em %s,%s]" % (w.get("name") or "(sem nome)", w["type"], w["width"], w["height"],
                                        w["x"], w["y"]) for w in ordem]
    graf = next((i for i, w in enumerate(ordem) if w["type"] in ("svggraph", "graph")), 0)
    sel = escolher("Widgets da página — qual card de cliente copiar? (se o card de um cliente são vários "
                   "widgets, escolha todos eles)", rot, graf, multiplo=True)
    modelos = [ordem[i] for i in sel]
    novos = copiar_widgets(api, modelos, host, ifname, ids, nomes, graphid, nome_card, refs)
    pos = lugar_livre(widgets, novos, 72 if v7 else 24)
    if pos is None:
        falha("Não achei espaço livre na página para o card.")
    info("Card vai em x=%d, y=%d." % pos)

    arquivo = "/root/backup-dashboard-%s-%s.json" % (d["dashboardid"], time.strftime("%Y%m%d-%H%M%S"))
    try:
        with open(arquivo, "w") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        ok("Cópia da dashboard guardada em " + arquivo)
    except OSError as e:
        aviso("Não guardei a cópia da dashboard (%s)." % e)

    novas = []
    for i, p in enumerate(paginas):
        pg = {k: p[k] for k in ("dashboard_pageid", "name", "display_period") if k in p}
        lista = [{k: w[k] for k in ("widgetid", "type", "name", "x", "y", "width", "height", "view_mode", "fields")
                  if k in w} for w in p.get("widgets", []) if not (i == pi and w in ja)]
        if i == pi:
            lista += novos
        pg["widgets"] = lista
        novas.append(pg)
    api.grava("dashboard.update", {"dashboardid": d["dashboardid"], "pages": novas})
    ok('Card "%s" posto na dashboard %s.' % (nome_card, d["name"]))


def main():
    print("\nPorta de cliente no Zabbix da UpDown + card na dashboard %s\n" % DASH)
    if SIMULAR:
        aviso("Modo SIMULAR: nada será gravado no Zabbix (só o item temporário que lê as interfaces, apagado em seguida).")
    api = Api(ZBX_URL)
    try:
        v = api.call("apiinfo.version", auth=False)
    except ZbxError as e:
        falha("A API do Zabbix não respondeu em %s (%s). Rode com ZBX_URL=http://…/api_jsonrpc.php" % (ZBX_URL, e))
    ok("Zabbix %s em %s" % (v, ZBX_URL))
    global ZBX_V
    ZBX_V = versao(v)
    if versao(v) < (6, 0):
        falha("Precisa do Zabbix 6.0 ou mais novo.")
    token = os.environ.get("ZBX_TOKEN", "").strip()
    if not token:
        token = getpass.getpass("Token da API do Zabbix (não aparece na tela; Enter para usar usuário e senha): ").strip()
    sessao = not token
    if token:
        api.token = token
        try:
            api.call("host.get", {"output": ["hostid"], "limit": 1})
        except ZbxError as e:
            falha("O token não foi aceito: " + str(e))
        ok("Entrou com o token da API")
    else:
        usuario = input("Usuário administrador do Zabbix [Admin]: ").strip() or "Admin"
        senha = getpass.getpass("Senha de %s (não aparece na tela): " % usuario)
        try:
            api.token = api.call("user.login", {"username": usuario, "password": senha}, auth=False)
        except ZbxError as e:
            falha("Não entrou no Zabbix: " + str(e))
        senha = None
        ok("Entrou como " + usuario)
    try:
        host = achar_host(api)
        itf, ifname, d = achar_porta(api, host)
        nome_card = NOME or input("Nome do card / cliente [UPDOWN CENTRO]: ").strip() or "UPDOWN CENTRO"
        ids, nomes = garantir_itens(api, host, itf, ifname, d, nome_card)
        garantir_alarme(api, host, ifname, d["idx"], ids, nome_card)
        graphid = garantir_grafico(api, host, ifname, ids, nome_card)
        card_na_dashboard(api, versao(v) >= (7, 0), host, ifname, ids, nomes, graphid, nome_card)
        print()
        ok("Pronto. Os primeiros números aparecem em 1–2 minutos (o tráfego precisa de duas coletas).")
        info("Para o card também no Monitoramento de Links, acrescente em /etc/painel-links/links.json, "
             "seção \"isp\": {\"id\": \"%s\", \"nome\": \"%s\", \"trafego\": [[\"<EQUIPAMENTO>\", \"%s\"]]}"
             % (re.sub(r"[^a-z0-9]+", "-", nome_card.lower()).strip("-"), nome_card, sem_sufixo(ifname)))
    except ZbxError as e:
        falha(str(e))
    finally:
        if sessao:      # token de API não se desloga (logout o invalidaria)
            try:
                api.call("user.logout", [])
            except ZbxError:
                pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
        falha("Interrompido.")
