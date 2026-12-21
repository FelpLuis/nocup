#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Põe os clientes dedicados (bloco IP /30) numa seção própria do Monitoramento de Links
(9443): um card por cliente com o tráfego e o sinal da fibra (RX/TX) da porta dele.

  sudo python3 adicionar-clientes-30.py

Acha a porta de cada cliente no Zabbix pela descrição da interface (o nome do cliente
na descrição da porta ou da subinterface). Se achar mais de uma, pergunta qual.
Outros clientes:  CLIENTES="CELERIX,UNIMETAL,BCS,T5S,FULANO" sudo -E python3 adicionar-clientes-30.py
Cliente que não achou (descrição sem o nome): ponha à mão com o adicionar-cliente-isp.py,
  SECAO=clientes30 SECAO_TITULO="Clientes /30" ID=bcs NOME="BCS" LOCAL="" HOST="..." \\
  IFACE="GigabitEthernet0/1/5.300" FISICA="GigabitEthernet0/1/5" FISICA_ROTULO="" sudo -E python3 adicionar-cliente-isp.py
"""
import importlib.util
import os
import re
import sys

AQUI = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("cliente_isp", os.path.join(AQUI, "adicionar-cliente-isp.py"))
isp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(isp)

CLIENTES = [c.strip() for c in os.environ.get("CLIENTES", "CELERIX,UNIMETAL,BCS,T5S").split(",") if c.strip()]
SECAO = os.environ.get("SECAO", "clientes30")
SECAO_TITULO = os.environ.get("SECAO_TITULO", "Clientes /30")
# "Interface GE0/1/9.300(10G)(CELERIX /30): Bits received" -> GE0/1/9.300 e a descrição
RX_ITEM = re.compile(r"^Interface\s+([^\s(:]+?)(?:\(\d+G\))?(?:\((.*)\))?:\s")


def zabbix():
    pasta = os.path.dirname(isp.ARQ)
    try:
        token = open(os.path.join(pasta, "token")).read().strip()
    except OSError:
        isp.falha("Sem acesso ao token do painel (%s/token). Rode como root no servidor do painel." % pasta)
    try:
        url = open(os.path.join(pasta, "zabbix_url")).read().strip()
    except OSError:
        url = "http://127.0.0.1:19090/api_jsonrpc.php"

    def call(metodo, params):
        req = isp.urllib.request.Request(
            url, isp.json.dumps({"jsonrpc": "2.0", "method": metodo, "params": params, "id": 1}).encode(),
            {"Content-Type": "application/json-rpc", "Authorization": "Bearer " + token})
        with isp.urllib.request.urlopen(req, timeout=30) as r:
            d = isp.json.load(r)
        if "error" in d:
            raise RuntimeError(d["error"].get("data") or d["error"].get("message"))
        return d["result"]
    return call


def portas_do_cliente(call, cliente):
    """[(host, interface)] cuja descrição tem o nome do cliente (palavra inteira)."""
    its = call("item.get", {"output": ["name", "key_"], "selectHosts": ["name"], "monitored": True,
                            "search": {"name": cliente, "key_": "net.if.in["}, "searchByAny": False})
    achou = {}
    for i in its:
        m = RX_ITEM.match(i["name"])
        if m and m.group(2) and re.search(r"(?<![A-Z0-9])%s(?![A-Z0-9])" % re.escape(cliente), m.group(2), re.I):
            achou[(i["hosts"][0]["name"].split("|")[-1].strip(), m.group(1))] = m.group(2)
    return sorted(achou.items(), key=lambda x: ("." not in x[0][1], x[0]))   # subinterface (o /30) primeiro


def main():
    call = zabbix()
    feitos, faltam = [], []
    for cliente in CLIENTES:
        try:
            portas = portas_do_cliente(call, cliente)
        except Exception as e:  # noqa
            isp.falha("Não consegui consultar o Zabbix (%s)." % e)
        if not portas:
            isp.aviso("%s: nenhuma interface com \"%s\" na descrição no Zabbix." % (cliente, cliente))
            faltam.append(cliente)
            continue
        n = 0
        if len(portas) > 1:
            print("\n%s: mais de uma interface com esse nome na descrição." % cliente)
            for k, ((h, ifn), desc) in enumerate(portas):
                print("  %d) %s  %s  (%s)" % (k + 1, h, ifn, desc))
            try:
                n = int(input("Qual é a do cliente? [1]: ").strip() or "1") - 1
            except (ValueError, EOFError):
                n = 0
            n = min(max(n, 0), len(portas) - 1)
        (host, ifn), desc = portas[n]
        fisica = re.sub(r"\.\d+$", "", ifn)   # GE0/1/9.300 -> GE0/1/9 (o RX/TX fica na porta física)
        isp.ID, isp.NOME, isp.LOCAL = re.sub(r"\W+", "-", cliente.lower()).strip("-"), cliente.upper(), desc
        isp.HOST, isp.IFACE = host, ifn
        isp.FISICA = fisica if fisica != ifn else ""   # sem subinterface: a própria porta dá o RX/TX
        isp.FISICA_ROTULO, isp.OUTRA_HOST, isp.OUTRA_IFACE = "", "", ""
        isp.SECAO, isp.SECAO_TITULO = SECAO, SECAO_TITULO
        isp.SIGLA = (re.findall(r"[A-Z0-9]+", host.upper()) or ["EQ"])[-1][:6]
        print("\n== %s: %s %s ==" % (cliente, host, ifn))
        isp.main()
        feitos.append(cliente)
    print()
    isp.ok("Na seção \"%s\" do painel (9443): %s." % (SECAO_TITULO, ", ".join(feitos) or "nenhum"))
    if faltam:
        isp.aviso("Sem porta achada: %s. Veja o topo deste arquivo para pôr à mão." % ", ".join(faltam))


if __name__ == "__main__":
    main()
