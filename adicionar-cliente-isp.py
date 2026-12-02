#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Põe um cliente ISP no Monitoramento de Links (9443) e na TV /tv-isp.

  sudo python3 adicionar-cliente-isp.py

Padrão: UPDOWN CENTRO (BASE 9 DE ABRIL), subinterface GigabitEthernet0/1/9.2028 do
NE8000 F1A PPPOE BASE (tráfego) + a porta física GigabitEthernet0/1/9 (estado e RX/TX).

Com a CCR2004 da base cadastrada no Zabbix (cadastrar-ccr.py), ela entra como outra ponta:
  OUTRA_HOST="CCR2004 UPDOWN CENTRO" OUTRA_IFACE="sfp-sfpplus1" sudo -E python3 adicionar-cliente-isp.py

Outro cliente:
  ID=fulano NOME="Fulano" LOCAL="..." HOST="NE8000 F1A PPPOE BASE" \
  IFACE="GigabitEthernet0/1/7.300" FISICA="GigabitEthernet0/1/7" sudo -E python3 adicionar-cliente-isp.py

Edita /etc/painel-links/links.json (guarda uma cópia antes). O painel relê o
arquivo sozinho em até 30 s; não precisa reiniciar nada. Pode rodar de novo:
se o cliente já está lá, os dados dele são atualizados.
"""
import json
import os
import shutil
import sys
import time

ARQ = os.environ.get("LINKS_JSON", "/etc/painel-links/links.json")
ID = os.environ.get("ID", "updown")
NOME = os.environ.get("NOME", "UPDOWN CENTRO")
LOCAL = os.environ.get("LOCAL", "BASE 9 DE ABRIL")
HOST = os.environ.get("HOST", "NE8000 F1A PPPOE BASE")
IFACE = os.environ.get("IFACE", "GigabitEthernet0/1/9.2028")
FISICA = os.environ.get("FISICA", "GigabitEthernet0/1/9")   # vazio = sem porta física
# outra ponta (a CCR2004 da base): host no Zabbix e interface; vazio = sem outra ponta
OUTRA_HOST = os.environ.get("OUTRA_HOST", "")
OUTRA_IFACE = os.environ.get("OUTRA_IFACE", "")
OUTRA_SIGLA = os.environ.get("OUTRA_SIGLA", "CENTRO")
# nome do quadrinho de cada porta no card (vazio = sigla + interface)
FISICA_ROTULO = os.environ.get("FISICA_ROTULO", "ROTA VILA NOVA")
OUTRA_ROTULO = os.environ.get("OUTRA_ROTULO", "CCR PORTA2")


def ok(m):    print("\033[32m✔\033[0m " + m)
def info(m):  print("\033[36m•\033[0m " + m)
def falha(m):
    print("\033[31m✘ " + m + "\033[0m", file=sys.stderr)
    sys.exit(1)


def main():
    if not os.path.isfile(ARQ):
        falha("Não achei %s. O Monitoramento de Links está instalado neste servidor?" % ARQ)
    try:
        with open(ARQ, encoding="utf-8") as f:
            cfg = json.load(f)
    except ValueError as e:
        falha("%s não é um JSON válido (%s). Corrija antes." % (ARQ, e))

    equip = cfg.setdefault("equipamentos", {})
    chave = next((k for k, e in equip.items() if str(e.get("zabbix", "")).strip().upper() == HOST.upper()), None)
    if not chave:
        chave = "NE8000_CUB" if "NE8000_CUB" not in equip else "EQ_" + str(len(equip) + 1)
        equip[chave] = {"zabbix": HOST, "sigla": "CUB", "nome": HOST}
        info("Equipamento %s acrescentado como %s." % (HOST, chave))
    else:
        info("Equipamento %s = %s no links.json." % (HOST, chave))

    secoes = cfg.setdefault("secoes", [])
    isp = next((s for s in secoes if s.get("id") == "isp"), None)
    if isp is None:
        isp = {"id": "isp", "titulo": "Clientes ISP", "detalhe": "saída = para o cliente", "links": []}
        secoes.append(isp)
    link = {"id": ID, "nome": NOME, "trafego": [[chave, IFACE]]}
    if LOCAL:
        link["local"] = LOCAL
    if FISICA:
        link["membros"] = [[chave, FISICA] + ([FISICA_ROTULO] if FISICA_ROTULO else [])]
    if OUTRA_HOST and OUTRA_IFACE:
        ch2 = next((k for k, e in equip.items() if str(e.get("zabbix", "")).strip().upper() == OUTRA_HOST.upper()), None)
        if not ch2:
            ch2 = "CCR_" + OUTRA_SIGLA.upper()
            equip[ch2] = {"zabbix": OUTRA_HOST, "sigla": OUTRA_SIGLA, "nome": OUTRA_HOST}
            info("Equipamento %s acrescentado como %s." % (OUTRA_HOST, ch2))
        link["outra_ponta"] = [[ch2, OUTRA_IFACE] + ([OUTRA_ROTULO] if OUTRA_ROTULO else [])]

    links = isp.setdefault("links", [])
    for s in secoes:                      # o mesmo id não pode estar em duas seções
        if s is not isp and any(l.get("id") == ID for l in s.get("links", [])):
            falha('Já existe um link "%s" na seção "%s". Use outro ID=.' % (ID, s.get("id")))
    atual = next((i for i, l in enumerate(links) if l.get("id") == ID), None)
    if atual is not None and "outra_ponta" not in link and links[atual].get("outra_ponta"):
        # rodar de novo não tira a CCR; só acerta o rótulo dela
        link["outra_ponta"] = [p[:2] + ([OUTRA_ROTULO] if OUTRA_ROTULO else []) for p in links[atual]["outra_ponta"]]
    if atual is not None:
        if links[atual] == link:
            ok('"%s" já está no Clientes ISP, igual. Nada a fazer.' % NOME)
            return
        links[atual] = link
        acao = "atualizado"
    else:
        links.append(link)
        acao = "acrescentado"

    copia = "%s.bak-%s" % (ARQ, time.strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(ARQ, copia)
    st = os.stat(ARQ)
    tmp = ARQ + ".novo"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.chmod(tmp, st.st_mode & 0o7777)
    try:
        os.chown(tmp, st.st_uid, st.st_gid)
    except OSError:
        pass
    os.replace(tmp, ARQ)
    ok("Cópia do links.json anterior: " + copia)
    ok('"%s" %s no Clientes ISP: tráfego %s %s%s%s.' % (
        NOME, acao, chave, IFACE, (" · porta física " + FISICA) if FISICA else "",
        (" · outra ponta %s %s" % tuple(link["outra_ponta"][0][:2])) if link.get("outra_ponta") else ""))
    info("O painel relê o arquivo em até 30 s (9443 e /tv-isp).")


if __name__ == "__main__":
    main()
