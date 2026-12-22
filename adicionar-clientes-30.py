#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Põe os clientes dedicados (bloco IP /30) na guia "Clientes Dedicados" do Monitoramento de
Links (https://monitoramento.updown.com.br:9443/) e na TV /tv-dedicados: um card por cliente
com o tráfego e o sinal da fibra (RX/TX) da porta dele.
Cliente que já está em outra guia (ex.: CELERIX nos Clientes ISP) é movido para cá, com as mesmas portas.

  sudo python3 adicionar-clientes-30.py

Acha a porta de cada cliente no Zabbix pela descrição da interface (o nome do cliente
na descrição da porta ou da subinterface). Se achar mais de uma, pergunta qual.
Outros clientes:  CLIENTES="CELERIX,UNIMETAL,BCS,T5S,VIBRA,RAIZEN,CESARI,FULANO" sudo -E python3 adicionar-clientes-30.py
Cliente que não achou (descrição sem o nome): ponha à mão com o adicionar-cliente-isp.py,
  SECAO=dedicados SECAO_TITULO="Clientes Dedicados" ID=bcs NOME="BCS" LOCAL="" HOST="..." \\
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

CLIENTES = [c.strip() for c in os.environ.get("CLIENTES", "CELERIX,UNIMETAL,BCS,T5S,VIBRA,RAIZEN,CESARI").split(",") if c.strip()]
SECAO = os.environ.get("SECAO", "dedicados")
SECAO_TITULO = os.environ.get("SECAO_TITULO", "Clientes Dedicados")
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


def mover_existentes():
    """Clientes que já têm card em outra guia vão para a dos dedicados, com as mesmas portas."""
    with open(isp.ARQ, encoding="utf-8") as f:
        cfg = isp.json.load(f)
    secoes = cfg.setdefault("secoes", [])
    ded = next((s for s in secoes if s.get("id") == SECAO), None)
    if ded is None:
        ded = {"id": SECAO, "titulo": SECAO_TITULO, "detalhe": "saída = para o cliente", "links": []}
        secoes.append(ded)
    movidos, mudou = [], False
    for cliente in CLIENTES:
        alvo = re.sub(r"\W+", "-", cliente.lower()).strip("-")
        if any(l.get("id") == alvo or str(l.get("nome", "")).strip().upper() == cliente.upper() for l in ded["links"]):
            isp.ok('%s: já está em "%s" (para trocar a porta, tire o card do links.json e rode de novo).' % (cliente, SECAO_TITULO))
            movidos.append(cliente)
            continue
        for s in secoes:
            for l in list(s.get("links", [])):
                if s is not ded and (l.get("id") == alvo or str(l.get("nome", "")).strip().upper() == cliente.upper()):
                    s["links"].remove(l)
                    ded["links"].append(l)
                    movidos.append(cliente)
                    mudou = True
                    isp.info('%s: estava em "%s", movido para "%s".' % (cliente, s.get("titulo", s.get("id")), SECAO_TITULO))
    for t in cfg.get("totais") or []:        # o total da guia antiga não soma mais quem saiu
        if t.get("links"):
            ids = {l["id"] for l in ded["links"]}
            t["links"] = [i for i in t["links"] if i not in ids]
    if mudou:
        copia = "%s.bak-%s" % (isp.ARQ, isp.time.strftime("%Y%m%d-%H%M%S"))
        isp.shutil.copy2(isp.ARQ, copia)
        tmp = isp.ARQ + ".novo"
        with open(tmp, "w", encoding="utf-8") as f:
            isp.json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
        st = os.stat(isp.ARQ)
        os.chmod(tmp, st.st_mode & 0o7777)
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            pass
        os.replace(tmp, isp.ARQ)
        isp.ok("Cópia do links.json anterior: " + copia)
    return movidos


def main():
    call = zabbix()
    feitos, faltam = [], []
    movidos = mover_existentes()
    feitos += movidos
    for cliente in [c for c in CLIENTES if c not in movidos]:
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
    isp.ok("Guia \"%s\" em https://monitoramento.updown.com.br:9443/ : %s." % (SECAO_TITULO, ", ".join(feitos) or "nenhum"))
    isp.info("TV: https://monitoramento.updown.com.br:9443/tv-dedicados (instale/atualize com: sudo bash instalar-tv.sh)")
    if faltam:
        isp.aviso("Sem porta achada: %s. Veja o topo deste arquivo para pôr à mão." % ", ".join(faltam))


if __name__ == "__main__":
    main()
