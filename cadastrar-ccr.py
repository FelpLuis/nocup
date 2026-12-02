#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cadastra a MikroTik CCR2004 da UPDOWN CENTRO (BASE 9 DE ABRIL) no Zabbix (a outra ponta do link
que sai da GigabitEthernet0/1/9.2028 do NE8000 F1A PPPOE BASE).

  python3 cadastrar-ccr.py

O que faz, em ordem:
  1. entra na API do Zabbix local (token ou usuário e senha)
  2. pede IP, porta e comunidade SNMP da CCR e testa daqui antes de cadastrar
  3. acha o template MikroTik do modelo (pelo sysDescr que a CCR responde)
  4. cria/atualiza o host, com a comunidade como macro secreta do host
  5. pede ao Zabbix a lista de interfaces da CCR e você escolhe a que recebe o link;
     se for SFP, cria o RX/TX óptico dela (o template MikroTik não coleta)
  6. manda o Zabbix descobrir as interfaces agora (sem esperar 1 h)
  7. mostra o comando que liga essa porta como "outra ponta" do card UpDown
     no Monitoramento de Links (adicionar-cliente-isp.py)

Pode rodar de novo: o host existente é atualizado, nada é duplicado.
Variáveis: CCR_IP, CCR_PORTA (161), CCR_NOME, CCR_GRUPO, ZBX_TOKEN, ZBX_URL.
"""
import getpass
import importlib.util
import os
import re
import shutil
import subprocess
import sys

AQUI = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("base_isp", os.path.join(AQUI, "monitorar-porta-isp.py"))
b = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(b)
ok, info, aviso, falha, pergunta, escolher = b.ok, b.info, b.aviso, b.falha, b.pergunta, b.escolher
ZbxError = b.ZbxError

CCR_IP = os.environ.get("CCR_IP", "190.111.108.146")
CCR_PORTA = os.environ.get("CCR_PORTA", "161")
CCR_NOME = os.environ.get("CCR_NOME", "CCR2004 UPDOWN CENTRO")
CCR_GRUPO = os.environ.get("CCR_GRUPO", "UpDown Bases")
# a CCR entra também nos grupos deste host, para quem já lê o F1A (o painel de links) ler a CCR
VIZINHO = os.environ.get("VIZINHO", "NE8000 F1A PPPOE BASE")
SYSDESCR = "1.3.6.1.2.1.1.1.0"
# MIKROTIK-MIB mtxrOpticalTable (SFP): índice = ifIndex; 2 nome, 9 TX e 10 RX em milésimos de dBm
MTXR_OPT = "1.3.6.1.4.1.14988.1.1.19.1.1"


def snmpget(com, ip, porta, oid):
    if not shutil.which("snmpget"):
        return None
    try:
        r = subprocess.run(["snmpget", "-v2c", "-c", com, "-Oqv", "-t", "4", "-r", "1", "%s:%s" % (ip, porta), oid],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=30)
    except subprocess.TimeoutExpired:
        return ""
    return r.stdout.strip().strip('"') if r.returncode == 0 else ""


def entrar(api):
    try:
        v = api.call("apiinfo.version", auth=False)
    except ZbxError as e:
        falha("A API do Zabbix não respondeu em %s (%s)." % (api.url, e))
    ok("Zabbix %s em %s" % (v, api.url))
    b.ZBX_V = b.versao(v)
    token = os.environ.get("ZBX_TOKEN", "").strip() or \
        getpass.getpass("Token da API do Zabbix (não aparece na tela; Enter para usar usuário e senha): ").strip()
    if token:
        api.token = token
        try:
            api.call("host.get", {"output": ["hostid"], "limit": 1})
        except ZbxError as e:
            falha("O token não foi aceito: " + str(e))
        ok("Entrou com o token da API")
        return False
    usuario = input("Usuário administrador do Zabbix [Admin]: ").strip() or "Admin"
    senha = getpass.getpass("Senha de %s (não aparece na tela): " % usuario)
    try:
        api.token = api.call("user.login", {"username": usuario, "password": senha}, auth=False)
    except ZbxError as e:
        falha("Não entrou no Zabbix: " + str(e))
    ok("Entrou como " + usuario)
    return True


def dados_snmp():
    ip = input("IP da CCR para o Zabbix ler por SNMP [%s]: " % CCR_IP).strip() or CCR_IP
    porta = input("Porta SNMP [%s]: " % CCR_PORTA).strip() or CCR_PORTA
    for tentativa in range(3):
        com = getpass.getpass("Comunidade SNMP da CCR (não aparece na tela): ").strip()
        if not com:
            continue
        descr = snmpget(com, ip, porta, SYSDESCR)
        if descr is None:
            aviso("Sem o comando snmpget aqui (apt install -y snmp); vou cadastrar sem testar.")
            return ip, porta, com, ""
        if descr:
            ok("A CCR respondeu: %s" % descr)
            return ip, porta, com, descr
        aviso("A CCR não respondeu em %s:%s com essa comunidade." % (ip, porta))
        info("Confira na CCR (Winbox → IP → SNMP): SNMP ligado, a comunidade e o campo Addresses liberando o "
             "IP do Zabbix; e se algum firewall bloqueia UDP %s." % porta)
        if pergunta("Cadastrar assim mesmo (o Zabbix tenta sozinho depois)?"):
            return ip, porta, com, ""
    falha("Sem comunidade SNMP válida.")


def escolher_template(api, descr):
    ts = api.call("template.get", {"output": ["templateid", "name"], "search": {"name": "ikrotik"}}) or []
    if not ts:
        falha('Nenhum template MikroTik no Zabbix. Importe o "Mikrotik CCR2004-… by SNMP" (vem com o Zabbix 7.0).')
    ts.sort(key=lambda t: t["name"])
    modelo = ""
    m = re.search(r"(CCR\d{4}[-\w+]*)", descr or "")
    if m:
        modelo = m.group(1).upper()
    padrao = next((i for i, t in enumerate(ts) if modelo and modelo in t["name"].upper()), None)
    if padrao is None:
        padrao = next((i for i, t in enumerate(ts) if "CCR2004" in t["name"].upper()), 0)
    if modelo and modelo in ts[padrao]["name"].upper():
        ok("Template: %s" % ts[padrao]["name"])
        return ts[padrao]
    i = escolher("Templates MikroTik — qual é o da sua CCR2004%s?" % (" (%s)" % modelo if modelo else ""),
                 [t["name"] for t in ts], padrao)
    return ts[i]


def grupo(api):
    g = api.call("hostgroup.get", {"output": ["groupid"], "filter": {"name": CCR_GRUPO}})
    if g:
        return g[0]["groupid"]
    return api.grava("hostgroup.create", {"name": CCR_GRUPO}, "groupid")["groupids"][0]


def grupos_do_vizinho(api):
    if not VIZINHO:
        return []
    h = api.call("host.get", {"output": ["hostid"], "filter": {"name": VIZINHO},
                              "selectHostGroups": ["groupid", "name"], "selectGroups": ["groupid", "name"]}) or []
    if not h:
        aviso("Não achei o host %s para copiar os grupos." % VIZINHO)
        return []
    gs = h[0].get("hostgroups") or h[0].get("groups") or []
    if gs:
        info("A CCR entra também nos grupos do %s: %s" % (VIZINHO, ", ".join(g["name"] for g in gs)))
    return [g["groupid"] for g in gs]


def cadastrar(api, ip, porta, com, tpl):
    nome = input("Nome do host no Zabbix [%s]: " % CCR_NOME).strip() or CCR_NOME
    tecnico = re.sub(r"[^A-Za-z0-9._ -]", "", nome).strip()[:128] or "ccr2004-updown"
    itf = {"type": 2, "main": 1, "useip": 1, "ip": ip, "dns": "", "port": porta,
           "details": {"version": 2, "bulk": 1, "community": "{$SNMP_COMMUNITY}"}}
    macro = {"macro": "{$SNMP_COMMUNITY}", "value": com, "type": 1,
             "description": "Comunidade SNMP da CCR (cadastrar-ccr.py)"}
    gids = [grupo(api)] + grupos_do_vizinho(api)
    sel = {"output": ["hostid", "host", "name"], "selectInterfaces": "extend", "selectParentTemplates": ["templateid"],
           "selectMacros": ["hostmacroid", "macro"], "selectHostGroups": ["groupid"], "selectGroups": ["groupid"]}
    h = api.call("host.get", dict(sel, filter={"host": tecnico}))
    if not h:
        h = api.call("host.get", dict(sel, filter={"name": nome}))
    if h:
        h = h[0]
        snmp = [i for i in h.get("interfaces", []) if str(i["type"]) == "2"]
        if snmp:
            api.grava("hostinterface.update", dict(itf, interfaceid=snmp[0]["interfaceid"],
                                                   main=snmp[0]["main"]))
        else:
            api.grava("hostinterface.create", dict(itf, hostid=h["hostid"]), "interfaceid")
        tids = set(t["templateid"] for t in h.get("parentTemplates", [])) | {tpl["templateid"]}
        macros = [m for m in h.get("macros", []) if m["macro"] != "{$SNMP_COMMUNITY}"]
        atuais = [g["groupid"] for g in (h.get("hostgroups") or h.get("groups") or [])]
        todos = list(dict.fromkeys(atuais + gids))
        api.grava("host.update", {"hostid": h["hostid"], "templates": [{"templateid": t} for t in tids],
                                  "groups": [{"groupid": g} for g in todos],
                                  "macros": [{"hostmacroid": m["hostmacroid"]} for m in macros] + [macro]})
        ok("Host atualizado: %s" % h["name"])
        hostid = h["hostid"]
    else:
        hostid = api.grava("host.create", {
            "host": tecnico, "name": nome, "groups": [{"groupid": g} for g in dict.fromkeys(gids)], "interfaces": [itf],
            "templates": [{"templateid": tpl["templateid"]}], "macros": [macro],
            "tags": [{"tag": "cliente", "value": "UpDown"}, {"tag": "local", "value": "base"}]}, "hostid")["hostids"][0]
        ok("Host criado: %s (grupo %s, template %s)" % (nome, CCR_GRUPO, tpl["name"]))
    if b.SIMULAR:
        return {"hostid": hostid, "host": tecnico, "name": nome,
                "interfaces": [dict(itf, interfaceid="simulado")], "parentTemplates": []}
    return api.call("host.get", {"output": ["hostid", "host", "name"], "hostids": [hostid],
                                 "selectInterfaces": "extend",
                                 "selectParentTemplates": ["templateid", "name"]})[0]


def dbm_txt(v):
    return ("%+.2f dBm" % v).replace(".", ",")


def garantir_optica(api, host, itf, porta, alias):
    """O template MikroTik não coleta o sinal dos SFP: cria RX e TX da porta do link
    (chaves mtxrOptical*, que o Monitoramento de Links reconhece)."""
    texto = b.walk_pelo_zabbix(api, host, itf, [MTXR_OPT + ".2", MTXR_OPT + ".9", MTXR_OPT + ".10"],
                               "o sinal óptico dos SFP")
    nomes = b.tabela(texto, MTXR_OPT + ".2")
    tx, rx = b.tabela(texto, MTXR_OPT + ".9"), b.tabela(texto, MTXR_OPT + ".10")
    idx = next((i for i, n in nomes.items() if n == porta), None)
    if not idx:
        aviso("A CCR não informou leitura óptica da %s (SFPs com leitura: %s)."
              % (porta, ", ".join(sorted(nomes.values())) or "nenhum"))
        return
    try:
        v_rx, v_tx = float(rx.get(idx)) / 1000, float(tx.get(idx)) / 1000
        ok("Sinal agora na %s: RX %s · TX %s" % (porta, dbm_txt(v_rx), dbm_txt(v_tx)))
    except (TypeError, ValueError):
        aviso("A %s está na tabela óptica, mas sem valor de RX/TX agora." % porta)
    rot = "Interface %s(%s)" % (porta, alias) if alias else "Interface %s" % porta
    for col, chave, nome in ((".10", "mtxrOpticalRxPower[%s]", "Optical RX power"),
                             (".9", "mtxrOpticalTxPower[%s]", "Optical TX power")):
        k = chave % idx
        p = {"name": "%s: %s" % (rot, nome), "type": 20, "snmp_oid": MTXR_OPT + col + "." + idx,
             "value_type": 0, "units": "dBm", "delay": "1m", "history": "30d",
             "preprocessing": [b.prep_mult("0.001")],
             "tags": [{"tag": "component", "value": "optical"}, {"tag": "interface", "value": porta}]}
        existe = api.call("item.get", {"output": ["itemid"], "hostids": host["hostid"], "filter": {"key_": k}})
        if existe:
            api.grava("item.update", dict(p, itemid=existe[0]["itemid"]))
            ok("Item atualizado: %s" % p["name"])
        else:
            api.grava("item.create", dict(p, hostid=host["hostid"], interfaceid=itf["interfaceid"], key_=k), "itemid")
            ok("Item criado: %s" % p["name"])


def descobrir_agora(api, host):
    regras = api.call("discoveryrule.get", {"output": ["itemid", "name"], "hostids": host["hostid"]}) or []
    if not regras:
        return
    try:
        api.call("task.create", [{"type": 6, "request": {"itemid": r["itemid"]}} for r in regras])
        ok("Pedi ao Zabbix para descobrir agora: " + ", ".join(r["name"] for r in regras))
    except ZbxError as e:
        aviso("Não consegui pedir a descoberta agora (%s); ela roda sozinha em até 1 h." % e)


def main():
    print("\nMikroTik CCR2004 da base UpDown no Zabbix\n")
    if b.SIMULAR:
        aviso("Modo SIMULAR: nada será gravado no Zabbix.")
    api = b.Api(b.ZBX_URL)
    sessao = entrar(api)
    try:
        ip, porta, com, descr = dados_snmp()
        tpl = escolher_template(api, descr)
        host = cadastrar(api, ip, porta, com, tpl)
        com = None
        porta_link = ""
        if not b.SIMULAR:
            itf = [i for i in host["interfaces"] if str(i["type"]) == "2"][0]
            ifs = b.interfaces_pelo_zabbix(api, host, itf)
            if ifs:
                nomes = sorted(n for n in ifs if not re.match(r"^(lo|bridge-?local)$", n))
                padrao = next((k for k, n in enumerate(nomes) if re.search(r"f1a|ne8000", ifs[n]["alias"], re.I)),
                              next((k for k, n in enumerate(nomes)
                                    if re.search(r"2028|updown|abril|uplink", n + " " + ifs[n]["alias"], re.I)), 0))
                rot = ["%s%s%s" % (n, "  — " + ifs[n]["alias"] if ifs[n]["alias"] else "",
                                   "  [%s]" % ("up" if str(ifs[n]["up"]).endswith("1") else "down")
                                   if ifs[n]["up"] else "") for n in nomes]
                porta_link = nomes[escolher("Interfaces da CCR — qual recebe o link do F1A (a VLAN 2028 "
                                            "ou a SFP onde ela chega)?", rot, padrao)]
                ok("Porta do link na CCR: " + porta_link)
                if porta_link.lower().startswith(("sfp", "qsfp")):
                    garantir_optica(api, host, itf, porta_link, ifs[porta_link]["alias"])
            else:
                aviso("O Zabbix ainda não conseguiu ler a CCR por SNMP; confira IP, comunidade e o Addresses do SNMP na CCR.")
            descobrir_agora(api, host)
        print()
        ok("Pronto. Os itens das interfaces aparecem quando a descoberta terminar (alguns minutos).")
        if porta_link:
            info("Para a CCR aparecer como outra ponta do card UpDown (9443 e /tv-isp):")
            print('\n  OUTRA_HOST="%s" OUTRA_IFACE="%s" sudo -E python3 adicionar-cliente-isp.py\n'
                  % (host["name"], porta_link))
    except ZbxError as e:
        falha(str(e))
    finally:
        if sessao:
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
