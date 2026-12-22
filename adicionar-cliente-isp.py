#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Põe um cliente ISP no Monitoramento de Links (9443) e na TV /tv-isp.

  sudo python3 adicionar-cliente-isp.py

Padrão: UPDOWN CENTRO (BASE 9 DE ABRIL), LACP do NE8000 F1A PPPOE BASE com a CCR2004: soma das
portas GigabitEthernet0/1/9 (ROTA VILA NOVA) e 0/1/1 (ROTA FABRIL), com estado e RX/TX de cada uma. A subinterface .2028 não serve: o NE8000 parou de entregar o contador dela.

Com a CCR2004 da base cadastrada no Zabbix (cadastrar-ccr.py), ela entra como outra ponta:
  OUTRA_HOST="CCR2004 UPDOWN CENTRO" OUTRA_IFACE="sfp-sfpplus1" sudo -E python3 adicionar-cliente-isp.py

Outro cliente (LACP: portas e rótulos separados por vírgula em IFACE, FISICA e FISICA_ROTULO):
  ID=fulano NOME="Fulano" LOCAL="..." HOST="NE8000 F1A PPPOE BASE" \
  IFACE="GigabitEthernet0/1/7.300" FISICA="GigabitEthernet0/1/7" sudo -E python3 adicionar-cliente-isp.py

Edita /etc/painel-links/links.json (guarda uma cópia antes). O painel relê o
arquivo sozinho em até 30 s; não precisa reiniciar nada. Pode rodar de novo:
se o cliente já está lá, os dados dele são atualizados.
"""
import json
import os
import re
import shutil
import sys
import time
import urllib.request

ARQ = os.environ.get("LINKS_JSON", "/etc/painel-links/links.json")
ID = os.environ.get("ID", "updown")
NOME = os.environ.get("NOME", "UPDOWN CENTRO")
LOCAL = os.environ.get("LOCAL", "BASE 9 DE ABRIL")
HOST = os.environ.get("HOST", "NE8000 F1A PPPOE BASE")
IFACE = os.environ.get("IFACE", "GigabitEthernet0/1/9,GigabitEthernet0/1/1")
FISICA = os.environ.get("FISICA", "GigabitEthernet0/1/9,GigabitEthernet0/1/1")   # vazio = sem porta física
# outra ponta (a CCR2004 da base): host no Zabbix e interface; vazio = sem outra ponta
OUTRA_HOST = os.environ.get("OUTRA_HOST", "")
OUTRA_IFACE = os.environ.get("OUTRA_IFACE", "")
OUTRA_SIGLA = os.environ.get("OUTRA_SIGLA", "CENTRO")
# nome do quadrinho de cada porta no card (vazio = sigla + interface)
FISICA_ROTULO = os.environ.get("FISICA_ROTULO", "ROTA VILA NOVA,ROTA FABRIL")
OUTRA_ROTULO = os.environ.get("OUTRA_ROTULO", "")
# seção do painel onde o card entra (a padrão é a dos Clientes ISP)
SECAO = os.environ.get("SECAO", "isp")
SECAO_TITULO = os.environ.get("SECAO_TITULO", "Clientes ISP")
SIGLA = os.environ.get("SIGLA", "CUB")   # sigla do equipamento, se ele ainda não está no links.json


def aviso(m): print("\033[33m!\033[0m " + m)
def ok(m):    print("\033[32m✔\033[0m " + m)
def info(m):  print("\033[36m•\033[0m " + m)
def falha(m):
    print("\033[31m✘ " + m + "\033[0m", file=sys.stderr)
    sys.exit(1)


def trafego_vivo(itens, velho, agora=None):
    """Entrada e saída com leitura recente (o painel usa o item mais novo de cada sentido)."""
    agora = agora or time.time()
    return all(any(i["key_"].startswith(s) and str(i.get("status", "0")) == "0"
                   and agora - int(i.get("lastclock") or 0) <= velho for i in itens)
               for s in ("net.if.in[", "net.if.out["))


def situacao(i):
    clock = int(i.get("lastclock") or 0)
    txt = "%s: " % i["key_"]
    if clock:
        txt += "%.1f Mb/s, lido há %d min" % (float(i.get("lastvalue") or 0) / 1e6, (time.time() - clock) // 60)
    else:
        txt += "nunca coletou"
    if str(i.get("status", "0")) == "1":
        txt += " · item DESATIVADO"
    if str(i.get("state", "0")) == "1":
        txt += " · não suportado: " + (i.get("error") or "sem detalhe")
    return txt


def recriar(nome_zbx, ifn):
    aviso("É esta a causa do \"Sem leitura de tráfego\". Se for \"No Such Instance\", o ifIndex mudou ou o "
          "equipamento não entrega contador dessa interface. Confira o índice atual com:")
    print('\n  HOST="%s" IFACE="%s" NOME="%s" python3 monitorar-porta-isp.py\n' % (nome_zbx, ifn, NOME))
    if "." in ifn:
        info("Se o índice for o mesmo, é a subinterface que está sem estatística no roteador: use a porta física em IFACE.")


def conferir(cfg, link):
    """Vê cada porta do card como o painel vê: com o token dele, no Zabbix dele."""
    pasta = os.path.dirname(ARQ)
    try:
        token = open(os.path.join(pasta, "token")).read().strip()
    except OSError:
        aviso("Sem acesso ao token do painel (%s/token); rode como root para conferir as portas." % pasta)
        return
    try:
        url = open(os.path.join(pasta, "zabbix_url")).read().strip()
    except OSError:
        url = "http://127.0.0.1:19090/api_jsonrpc.php"

    def call(metodo, params):
        req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "method": metodo, "params": params,
                                                      "id": 1}).encode(),
                                     {"Content-Type": "application/json-rpc", "Authorization": "Bearer " + token})
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.load(r)
        if "error" in d:
            raise RuntimeError(d["error"].get("data") or d["error"].get("message"))
        return d["result"]

    print("\nConferindo as portas do card com o token do painel:")
    equip, faltou = cfg.get("equipamentos", {}), 0
    velho = (cfg.get("limites") or {}).get("dado_velho_seg", 300)
    for papel in ("trafego", "membros", "outra_ponta"):
        for porta in link.get(papel, []):
            eq, ifn = porta[0], porta[1]
            nome_zbx = equip.get(eq, {}).get("zabbix", eq)
            rot = "%s %s (%s)" % (nome_zbx, ifn, {"trafego": "tráfego", "membros": "porta física",
                                                  "outra_ponta": "outra ponta"}[papel])
            try:
                hs = [h for h in call("host.get", {"output": ["hostid", "name"], "search": {"name": nome_zbx}})
                      if re.sub(r"\s+", " ", h["name"].split("|")[-1]).strip().upper()
                      == re.sub(r"\s+", " ", nome_zbx).strip().upper()]
                if not hs:
                    aviso("%s: o painel não enxerga o host. Falta permissão de leitura para o usuário do painel "
                          "(o cadastrar-ccr.py põe a CCR nos grupos do F1A) ou o nome no Zabbix é outro." % rot)
                    faltou += 1
                    continue
                its = call("item.get", {"output": ["name", "key_", "lastclock", "lastvalue", "status",
                                                              "state", "error"], "hostids": [hs[0]["hostid"]],
                                        "search": {"name": "Interface " + ifn},
                                        "startSearch": True})
            except Exception as e:  # noqa
                aviso("%s: não consegui consultar o Zabbix (%s)." % (rot, e))
                return
            its = [i for i in its if re.match(r"^Interface\s+%s(\(|:)" % re.escape(ifn), i["name"])]
            traf = [i for i in its if re.match(r"^net\.if\.(in|out)\[if(HC)?(In|Out)Octets\.", i["key_"])]
            opt = [i for i in its if re.match(r"^(hwEntityOptical|mtxrOptical)(Rx|Tx)Power", i["key_"])]
            if not its:
                aviso("%s: nenhum item dessa porta no Zabbix ainda (a descoberta do template ainda não "
                      "criou; espere alguns minutos)." % rot)
                if papel == "trafego":
                    recriar(nome_zbx, ifn)
                faltou += 1
                continue
            parado = traf and not trafego_vivo(traf, velho)
            partes = ["tráfego %s" % ("sem item" if not traf else "PARADO" if parado else "ok")]
            if papel != "trafego":
                partes.append("RX/TX %s" % ("ok" if opt else "sem item"))
                if not opt and str(eq).startswith("CCR"):
                    partes[-1] += " (rode o cadastrar-ccr.py e escolha essa porta: ele cria o RX/TX)"
            sem_dado = [i for i in traf + opt if str(i.get("lastclock", "0")) == "0"]
            if sem_dado:
                partes.append("%d item(ns) ainda sem a primeira coleta" % len(sem_dado))
            (ok if traf and (opt or papel == "trafego") and not sem_dado and not parado else aviso)(
                "%s: %s" % (rot, ", ".join(partes)))
            for i in traf:
                print("    " + situacao(i))
            if papel == "trafego" and (parado or not traf):
                recriar(nome_zbx, ifn)
    if not faltou:
        info("Se algo apareceu agora, o painel enxerga na próxima releitura (o arquivo salvo agora já força).")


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
        equip[chave] = {"zabbix": HOST, "sigla": SIGLA, "nome": HOST}
        info("Equipamento %s acrescentado como %s." % (HOST, chave))
    else:
        info("Equipamento %s = %s no links.json." % (HOST, chave))

    secoes = cfg.setdefault("secoes", [])
    isp = next((s for s in secoes if s.get("id") == SECAO), None)
    if isp is None:
        isp = {"id": SECAO, "titulo": SECAO_TITULO, "detalhe": "saída = para o cliente", "links": []}
        secoes.append(isp)
    link = {"id": ID, "nome": NOME, "trafego": [[chave, i.strip()] for i in IFACE.split(",")]}
    if LOCAL:
        link["local"] = LOCAL
    if FISICA:
        fis, rots = FISICA.split(","), FISICA_ROTULO.split(",")
        rots += [""] * (len(fis) - len(rots))
        link["membros"] = [[chave, f.strip()] + ([r.strip()] if r.strip() else []) for f, r in zip(fis, rots)]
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
    if atual is not None:
        if links[atual] == link:
            ok('"%s" já está em %s, igual.' % (NOME, isp["titulo"]))
            os.utime(ARQ, None)   # data nova no arquivo: o painel relê os itens do Zabbix agora
            info("Painel avisado para reler os itens do Zabbix (em até 30 s).")
            conferir(cfg, link)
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
    ok('"%s" %s em %s: tráfego %s %s%s%s.' % (
        NOME, acao, isp["titulo"], chave, IFACE, (" · porta física " + FISICA) if FISICA else "",
        (" · outra ponta %s %s" % tuple(link["outra_ponta"][0][:2])) if link.get("outra_ponta") else ""))
    info("O painel relê o arquivo em até 30 s (9443 e /tv-isp).")
    conferir(cfg, link)


if __name__ == "__main__":
    main()
