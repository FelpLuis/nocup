#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Copia os monitoramentos do Zabbix da LV (zbx7.lv.network) para o Zabbix da UpDown (19090).

  sudo python3 copiar-zabbix-lv.py

  1. lê no LV todos os hosts que o token enxerga, com os templates deles
  2. mostra o que vai copiar e pergunta antes de mexer em qualquer coisa
  3. importa no 19090: grupos, templates que faltam e os hosts (um por vez; um erro não para os outros)
     - o que já existe no 19090 não é alterado (mesmo nome, ou mesmo IP, ex.: as OLTs do provisionar-zabbix.py)
     - proxy do LV é tirado: aqui quem coleta é o próprio servidor
  4. lista os hosts com macro secreta (ex.: comunidade SNMP): o Zabbix não exporta o valor, preencha à mão

Token do LV: pedido na tela (ou LV_TOKEN=...). No 19090 entra com o usuário administrador.
Outros endereços: LV_URL=... ZBX_URL=... ; só alguns hosts: FILTRO="C350,BORDA"
"""
import getpass
import importlib.util
import json
import os
import sys

AQUI = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("prov", os.path.join(AQUI, "provisionar-zabbix.py"))
prov = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prov)
Api, ZbxError, ok, info, aviso, falha, versao = prov.Api, prov.ZbxError, prov.ok, prov.info, prov.aviso, prov.falha, prov.versao

LV_URL = os.environ.get("LV_URL", "https://zbx7.lv.network/api_jsonrpc.php")
LOCAL_URL = os.environ.get("ZBX_URL", "http://127.0.0.1:19090/api_jsonrpc.php")
FILTRO = [f.strip().lower() for f in os.environ.get("FILTRO", "").split(",") if f.strip()]


def regras(v):
    so_criar = {"createMissing": True, "updateExisting": False}
    r = {k: dict(so_criar) for k in ("hosts", "templates", "valueMaps", "templateDashboards", "items",
                                     "discoveryRules", "triggers", "graphs", "httptests")}
    r["templateLinkage"] = {"createMissing": True}
    if versao(v) >= (6, 2):
        r["host_groups"] = r["template_groups"] = {"createMissing": True}
    else:
        r["groups"] = {"createMissing": True}
    return r


def templates_com_pais(lv, ids):
    """Templates dos hosts + os que eles herdam (o import precisa dos pais antes)."""
    todos, falta = {}, set(ids)
    while falta:
        ts = lv.call("template.get", {"templateids": list(falta), "output": ["host"], "selectParentTemplates": ["templateid"]})
        falta = set()
        for t in ts:
            todos[t["templateid"]] = t["host"]
            falta |= {p["templateid"] for p in t.get("parentTemplates", [])} - set(todos)
    return todos


def sem_proxy(exp):
    for h in exp.get("zabbix_export", {}).get("hosts", []):
        for k in ("proxy", "proxy_group", "monitored_by"):
            h.pop(k, None)
    return exp


def macros_secretas(exp):
    return [m["macro"] for h in exp.get("zabbix_export", {}).get("hosts", []) for m in h.get("macros", [])
            if m.get("type") == "SECRET_TEXT"]


def main():
    if os.geteuid() != 0:
        falha("Rode como root.")
    tok = os.environ.get("LV_TOKEN") or getpass.getpass("Token da API do LV (não aparece na tela): ").strip()
    lv = Api(LV_URL, tok)
    try:
        vlv = lv.call("apiinfo.version", auth=False)
        hosts = lv.call("host.get", {"output": ["hostid", "host", "name", "status"], "selectParentTemplates": ["templateid"],
                                     "selectInterfaces": ["ip", "dns", "main"]})
    except ZbxError as e:
        falha("LV: %s" % e)
    ok("LV %s: o token enxerga %d hosts" % (vlv, len(hosts)))

    loc = Api(LOCAL_URL)
    try:
        vloc = loc.call("apiinfo.version", auth=False)
    except ZbxError as e:
        falha("O Zabbix da UpDown não respondeu em %s (%s)." % (LOCAL_URL, e))
    if versao(vlv) > versao(vloc):
        falha("O LV (%s) é mais novo que o Zabbix da UpDown (%s): o import não aceita. Atualize o 19090 primeiro." % (vlv, vloc))
    usuario = input("Usuário administrador do Zabbix da UpDown [Admin]: ").strip() or "Admin"
    try:
        loc.token = loc.call("user.login", {"username": usuario, "password": getpass.getpass("Senha de %s: " % usuario)}, auth=False)
    except ZbxError as e:
        falha("Não entrou no Zabbix da UpDown: %s" % e)

    try:
        existentes = loc.call("host.get", {"output": ["host", "name"], "selectInterfaces": ["ip"]})
        nomes = {h["host"].lower() for h in existentes} | {h["name"].lower() for h in existentes}
        ips = {i["ip"] for h in existentes for i in h["interfaces"] if i["ip"] not in ("", "127.0.0.1")}
        copiar, pulados = [], []
        for h in hosts:
            curto = h["name"].split("|")[-1].strip().lower()   # "18400 UPT | OLT C300" -> "olt c300"
            if FILTRO and not any(f in h["name"].lower() for f in FILTRO):
                continue
            ip = next((i["ip"] for i in h["interfaces"] if i["main"] == "1"), "")
            if {h["host"].lower(), h["name"].lower(), curto} & nomes or (ip and ip in ips):
                pulados.append(h["name"])
            else:
                copiar.append(h)

        info("Já existem no 19090 (não mexo): %d%s" % (len(pulados), (" — " + ", ".join(pulados[:8]) + ("…" if len(pulados) > 8 else "")) if pulados else ""))
        info("A copiar: %d hosts" % len(copiar))
        for h in copiar[:40]:
            print("   ", h["name"])
        if len(copiar) > 40:
            print("    … e mais %d" % (len(copiar) - 40))
        if not copiar or input("Copiar agora? [s/N] ").strip().lower() not in ("s", "sim"):
            info("Nada foi alterado.")
            return

        R = regras(vloc)
        tids = {t["templateid"] for h in copiar for t in h["parentTemplates"]}
        if tids:
            ts = templates_com_pais(lv, tids)
            ja = {t["host"] for t in loc.call("template.get", {"output": ["host"], "filter": {"host": list(ts.values())}})}
            faltam = [tid for tid, nome in ts.items() if nome not in ja]   # os que já existem aqui não são tocados
            if faltam:
                exp = json.loads(lv.call("configuration.export", {"format": "json", "options": {"templates": faltam}}))
                try:
                    loc.call("configuration.import", {"format": "json", "rules": R, "source": json.dumps(exp)})
                    ok("Templates criados: %d (já existiam: %d)" % (len(faltam), len(ja)))
                except ZbxError as e:
                    aviso("Templates não importaram (%s); os hosts que dependem deles vão falhar." % e)
            else:
                ok("Templates: todos os %d já existem aqui" % len(ts))

        feitos, erros, secretas = 0, [], {}
        for h in copiar:
            try:
                exp = sem_proxy(json.loads(lv.call("configuration.export", {"format": "json", "options": {"hosts": [h["hostid"]]}})))
                loc.call("configuration.import", {"format": "json", "rules": R, "source": json.dumps(exp)})
                feitos += 1
                ms = macros_secretas(exp)
                if ms:
                    secretas[h["name"]] = ms
            except ZbxError as e:
                erros.append((h["name"], str(e)))
        ok("Hosts copiados: %d de %d" % (feitos, len(copiar)))
        for n, e in erros:
            aviso("%s: %s" % (n, e[:200]))
        if secretas:
            aviso("Macros secretas vieram vazias (o Zabbix não exporta o valor). Preencha em Data collection → Hosts → Macros:")
            for n, ms in secretas.items():
                print("    %s: %s" % (n, ", ".join(ms)))
        info("Os hosts novos coletam a partir deste servidor: ele precisa alcançar o IP de cada um (SNMP/agent).")
    finally:
        try:
            loc.call("user.logout", [])
        except ZbxError:
            pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
        falha("Interrompido.")
