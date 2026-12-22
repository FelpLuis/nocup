# nocup

Scripts e painéis do NOC da UpDown Internet.

| Arquivo | O que é |
|---|---|
| `painel-olt.html`, `instalar-login.sh` | Painel das OLTs (porta 8443) e login |
| `instalar-links.sh`, `instalar-tv.sh` | Painel de links (porta 9443) e telas de TV |
| `provisionar-zabbix.py`, `iniciar_migracao_pon.py` | Provisionamento do Zabbix próprio |
| `copiar-zabbix-lv.py` | Copia os hosts e templates do Zabbix da LV (zbx7) para o Zabbix próprio (19090) |
| `painel-pon/`, `instalar-pon.sh` | Tela de TV de alertas PON down / CTO down (porta 8446) — veja [painel-pon/README.md](painel-pon/README.md) |
| `documentacao/`, `instalar-documentacao.sh` | Documentação de equipamentos (racks 3D por site, interfaces editáveis + Zabbix) em https://documentacao.noc.updown.com.br — veja [documentacao/README.md](documentacao/README.md) |
| `vincular-portal.sh`, `vincular-portal.py` | Liga todos os painéis acima ao login único do [Portal NOC](https://portal.updown.com.br) |

## Login único (Portal NOC)

O usuário criado em **https://portal.updown.com.br** (Usuários → sistemas liberados) é o mesmo em todos os painéis.
Em cada servidor que tem painéis:

```bash
cd nocup && git pull
sudo bash vincular-portal.sh
```

O script troca, no nginx, o login próprio de cada painel (painel-auth, `/entrar`, `/login`) pela consulta ao portal
(`auth_request` → `/sso/verificar?sistema=<id>`), liga `PORTAL=1` no painel-pon e na documentação e, se o portal roda
na mesma máquina, oferece trazer os usuários antigos do painel-auth com a mesma senha. Faz backup, testa com `nginx -t`
e desfaz sozinho se algo falhar. `sudo bash vincular-portal.sh --desfazer` volta ao login antigo.

| Painel | Sistema no portal |
|---|---|
| Painel das OLTs (:8443) | `olts` |
| Painel de Links (:9443) | `links` |
| TV · Links (`/tv`) / TV · ISP (`/tv-isp`) | `tv-links` / `tv-isp` (a API de dados aceita quem tiver links ou uma das TVs) |
| Alertas PON / CTO (:8446) | `pon` |
| Documentação | `documentacao` (quem edita continua sendo o `EDITORES` do config.env; vazio = todos) |

Rodou de novo algum `instalar-*.sh` (eles reescrevem o nginx)? Rode o `vincular-portal.sh` depois. (O `instalar-pon.sh` já mantém o login do portal sozinho quando o painel PON estava vinculado.)

## Porta de cliente no Zabbix + card na dashboard "Clientes ISP"

No UPT-UBUNTU02, como root:

```bash
python3 monitorar-porta-isp.py
```

Padrão: porta 9 do F1A BASE (UPDOWN CENTRO, BASE 9 DE ABRIL), card "UPDOWN CENTRO" na dashboard "Clientes ISP".
Para outra porta/cliente: `HOST=F1A PORTA=9 NOME="UPDOWN CENTRO" DASH="Clientes ISP" python3 monitorar-porta-isp.py`.
Só testar, sem gravar: `SIMULAR=1 python3 monitorar-porta-isp.py`.

Para o mesmo cliente aparecer no Monitoramento de Links (9443) e na TV `/tv-isp`:

```bash
sudo python3 adicionar-cliente-isp.py
```

Padrão: UPDOWN CENTRO (BASE 9 DE ABRIL), LACP do NE8000 F1A PPPOE BASE com a CCR2004, soma de `GigabitEthernet0/1/9` (ROTA VILA NOVA) e `GigabitEthernet0/1/1` (ROTA FABRIL), com estado e RX/TX de cada; a subinterface `.2028` deixou de entregar contador por SNMP.
O painel relê o `links.json` sozinho. A TV `/tv-isp` ganha linhas quando passa de 10 clientes (`sudo bash instalar-tv.sh`).

Clientes dedicados com bloco /30 (CELERIX, UNIMETAL, BCS, T5S, VIBRA, RAIZEN, CESARI): guia **Clientes Dedicados** em
https://monitoramento.updown.com.br:9443/ e TV de 43" em https://monitoramento.updown.com.br:9443/tv-dedicados,
cada card com tráfego e sinal da fibra (RX/TX):

```bash
sudo python3 adicionar-clientes-30.py
sudo bash instalar-tv.sh          # cria a /tv-dedicados (uma vez)
sudo bash vincular-portal.sh      # se usa o login do portal (TV dedicados = permissão tv-isp)
```

O script acha a porta de cada cliente no Zabbix pelo nome na descrição da interface; quem já tinha card em
outra guia (a CELERIX nos Clientes ISP) é movido com as mesmas portas. Outros clientes:
`CLIENTES="CELERIX,UNIMETAL,BCS,T5S,VIBRA,RAIZEN,CESARI,FULANO" sudo -E python3 adicionar-clientes-30.py`.

CCR2004 da UPDOWN CENTRO (outra ponta do link) no Zabbix:

```bash
python3 cadastrar-ccr.py
```

No fim ele mostra o comando `OUTRA_HOST=… OUTRA_IFACE=… sudo -E python3 adicionar-cliente-isp.py` que liga a porta da CCR ao card.
O quadrinho da CCR no card é opcional: rodar `adicionar-cliente-isp.py` sem `OUTRA_HOST` tira ele. O script também confere a coleta de cada porta e mostra o motivo de um "Sem leitura de tráfego".
Na TV `/tv-isp`, a UPDOWN CENTRO fica em destaque no topo (linha inteira); a lista é `ISP_TOPO` no tv.html.
