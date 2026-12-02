---
doc_type: session-report
diataxis_quadrant: explanation
project: "DA-V (Distribuidor Amplo de Vídeo)"
session_date: 2026-11-26
main_line: "Deploy do Rendezvous v3.2.0 e validação Dual-Stack IPv4/IPv6 da v5.2.0"
author: "Dante Ferraz"
status: "verified"
related_adrs:
  - "docs/decisions/0004-arquitetura-dualstack-ipv6-zero-ghosting-vigem-e-relay-hibrido.md"
related_commits:
  - "be666fcbacedf3d8e6b7a146ba4560ec9fc1380a"
---

# Relatório de sessão — 2026-11-26: Deploy do Rendezvous v3.2.0 e validação Dual-Stack IPv4/IPv6 da v5.2.0

## Resumo executivo

A sessão retomou o contexto da release `5.2.0`, confirmou o commit `be666fc`, a tag `v5.2.0`, os workflows do GitHub Actions e os artefatos publicados, e concluiu a atualização operacional do Rendezvous na Oracle Cloud. O serviço foi atualizado para `v3.2.0` no caminho efetivamente usado pelo systemd, o Nginx foi preparado para HTTP-Stream/WebSocket e o firewall IPv6 foi persistido. As sondas externas comprovaram STUN UDP em IPv4 e IPv6, Relay HTTP/WebSocket e encaminhamento UDP Cross-Family nos dois sentidos, sem alterar os quatro artefatos de design preservados na árvore de trabalho.

A implementação de código e os resultados originais da release estão documentados no [relatório de implementação da v5.2.0](./2026-11-26_dualstack-ipv6-zero-ghosting-vigem-e-relay-v5-2.md). Este relatório registra exclusivamente a retomada, o deploy e a validação operacional posterior, sem duplicar o inventário dos 39 arquivos do commit já publicado.

## Requisitos e objetivos endereçados

- **OBJ-01:** Confirmar que `main`, tag `v5.2.0`, workflows e release pública apontavam para o commit `be666fc` e que os artefatos Windows/Linux foram gerados sem o travamento anterior do build de `vgamepad`.
- **OBJ-02:** Implantar `src/signaling/server/dav_rendezvous.py` no destino real do serviço systemd, preservando backup e validando integridade por SHA-256.
- **OBJ-03:** Configurar o proxy `/p2p/` para WebSocket e garantir persistência das regras de firewall necessárias ao Relay UDP IPv4/IPv6.
- **OBJ-04:** Validar em produção o Rendezvous `v3.2.0`, STUN UDP, HTTP-Stream, WebSocket e Blind Relay Cross-Family entre IPv4 e IPv6.
- **OBJ-05:** Verificar a atribuição do endereço IPv6 público `2603:c021:c012:4600:0:8162:136c:b919` e comprovar sua utilização pelo Rendezvous e pelo Relay.
- **OBJ-06:** Preservar integralmente os quatro artefatos existentes em `design/blocks_components/` e não executar commits, pushes ou tags adicionais nesta sessão.

## Alterações realizadas por artefato

| Arquivo | Ação | Camada / Bloco C4 | Descrição objetiva da alteração |
| :--- | :--- | :--- | :--- |
| `src/signaling/server/dav_rendezvous.py` | Implantado | Sinalização / VPS | A cópia pertencente ao commit `be666fc` foi transferida para o destino real do serviço, `/opt/dav_rendezvous/dav_rendezvous.py`, com SHA-256 `6e32ab89869d2e203df7baa30aa9df914fce286ffb43872fa7d5f21e34d2c106` idêntico na origem e no destino. O arquivo local do repositório não foi editado nesta sessão. |
| `/opt/dav_rendezvous/dav_rendezvous.py.bak-20261126T194956Z` | Criado | Sinalização / VPS | Backup da versão anterior preservado antes da substituição e reinicialização do serviço. |
| `/etc/nginx/sites-available/sde_opme.conf` | Modificado | Edge / Nginx | O bloco `location /p2p/` recebeu `proxy_set_header Upgrade $http_upgrade;` e `proxy_set_header Connection $http_connection;`, mantendo buffering e cache desativados e timeout de 3600 segundos. |
| `/etc/nginx/sites-available/sde_opme.conf.bak-v52-20261126T195304Z` | Criado | Edge / Nginx | Backup da configuração anterior criado antes da validação `nginx -t` e do recarregamento. |
| `/etc/iptables/rules.v6` | Modificado | Rede / Firewall IPv6 | Regra persistente de entrada `ACCEPT` para UDP `8768` adicionada com `netfilter-persistent save`; a regra IPv4 correspondente já existia e não foi duplicada. |
| `docs/sessions/2026-11-26_deploy-rendezvous-dualstack-ipv6-e-relay-v5-2.md` | Criado | Governança / Sessão | Registro das operações de deploy e das evidências de produção obtidas nesta sessão. |
| `design/blocks_components/` | Preservado | Design | Nenhum dos quatro artefatos modificados ou não rastreados preexistentes foi editado, stageado ou incluído em commit. |

## Decisões arquiteturais e justificativas

- **Decisão registrada:** A arquitetura Dual-Stack, o Relay híbrido e o pipeline Zero-Ghosting permanecem regidos pelo [ADR-0004](../decisions/0004-arquitetura-dualstack-ipv6-zero-ghosting-vigem-e-relay-hibrido.md), sem nova decisão arquitetural nesta sessão.
- **Deploy pelo caminho efetivo do systemd:** A inspeção de `ExecStart` mostrou `/opt/dav_rendezvous/dav_rendezvous.py` e inexistência de `/opt/dav`. Por isso, foi descartado o `git pull` indicado para um clone inexistente e adotada transferência direta do arquivo do commit publicado, com backup, compilação sintática, hash e rollback preparado.
- **Alteração mínima do Nginx:** A configuração já possuía HTTP/1.1, buffering/cache desativados e timeouts adequados. Apenas os dois cabeçalhos necessários ao upgrade WebSocket foram inseridos, evitando reescrita do bloco ou alteração das demais rotas hospedadas.

## Evidências de verificação e testes

- **Baseline da release:** `py -m pytest tests/ -v`, `py tests/test_p2p_e2e.py` e `py scripts/gui_app.py --self-check`.
  - **Resultado registrado no commit `be666fc`:** `108 passed`, três cenários P2P aprovados e `DAV_SELF_CHECK_OK`; esses testes não foram repetidos nesta sessão de deploy.
- **Integridade e inicialização do arquivo implantado:** compilação por `compile()` na origem e na VPS, comparação SHA-256 e reinicialização de `dav-rendezvous.service`.
  - **Resultado observado:** sintaxe válida, hashes idênticos, serviço `active/running` e health com `version=3.2.0`, `dualstack=true`, `http_relay=true` e `ws_relay=true`.
- **Validação do proxy:** `sudo nginx -t && sudo systemctl reload nginx`.
  - **Resultado observado:** configuração sintaticamente válida, Nginx ativo e handshake WebSocket externo `101 Switching Protocols` em IPv4 e IPv6.
- **Health público IPv4:** `curl -fsS http://129.148.26.150/p2p/health`.
  - **Resultado observado:** HTTP 200 com os campos da versão `3.2.0` e sessões de teste expiradas ao final.
- **STUN UDP IPv4 externo:** datagrama `DAV_STUN_REQ` para `129.148.26.150:8768`.
  - **Resultado observado:** resposta JSON `status=ok` em aproximadamente `26,1 ms`; anteriormente, a sonda interna respondeu em `0,29 ms`.
- **STUN UDP IPv6 externo:** datagrama `DAV_STUN_REQ` para `[2603:c021:c012:4600:0:8162:136c:b919]:8768`.
  - **Resultado observado:** resposta JSON `status=ok` em aproximadamente `41 ms`; a sonda IPv6 interna para `::1` respondeu em `0,27 ms`.
- **Relay HTTP IPv4 e IPv6:** registro temporário, abertura de `/p2p/relay_stream`, envio por `/p2p/relay_push` e comparação integral do payload recebido.
  - **Resultado observado:** registro, stream, uplink e entrega aprovados nas duas famílias; os PINs temporários expiraram pelo TTL do serviço.
- **Blind Relay UDP Cross-Family:** BIND de receptor IPv6 e transmissor IPv4 seguido de payloads autenticáveis pelo envelope de teste nos dois sentidos.
  - **Resultado observado:** `IPv4 -> VPS -> IPv6` e `IPv6 -> VPS -> IPv4` aprovados, incluindo `DAV_RLY_ACK` em ambos os BINDs.
- **Configuração IPv6 da instância:** `ip -6 addr show scope global` e `ip -6 route show default`.
  - **Resultado observado:** endereço atribuído em `ens3` como `/128 scope global dynamic` e rota padrão recebida por Router Advertisement.
- **Auditoria documental:** `py "<CAMINHO_SKILL_DANTE_DOCS>/scripts/doc_lint.py" "docs/sessions/2026-11-26_deploy-rendezvous-dualstack-ipv6-e-relay-v5-2.md" --type session`.
  - **Resultado observado:** `[PASS]` após a gravação final deste relatório.

## Estado da infraestrutura e serviços

| Serviço / Nó | Alvo lógico | Estado observado | Observações |
| :--- | :--- | :--- | :--- |
| Rendezvous HTTP/SSE | `129.148.26.150:80` e `[2603:c021:c012:4600:0:8162:136c:b919]:80` | Online | Versão `3.2.0`, Dual-Stack, HTTP Relay e WebSocket habilitados. |
| STUN / Blind Relay UDP IPv4 | `129.148.26.150:8768` | Online | Resposta externa comprovada após liberação da regra na camada OCI. |
| STUN / Blind Relay UDP IPv6 | `[2603:c021:c012:4600:0:8162:136c:b919]:8768` | Online | Resposta externa e Relay Cross-Family bidirecional comprovados. |
| Nginx | VPS Oracle Cloud | Online | `nginx -t` aprovado, configuração recarregada e upgrade WebSocket validado. |
| Saída IPv6 para serviços públicos de terceiros | VPS Oracle Cloud | Degradado | Novas conexões para Google, Cloudflare e `api64.ipify.org` sofreram timeout; revisar a regra OCI Egress para `::/0`. Os fluxos stateful do DA-V testados não foram impedidos. |
| GitHub Actions e release `v5.2.0` | Repositório público DA-V | Online | Workflows da `main` e da tag concluídos com sucesso e sete artefatos publicados. |

## Riscos, dívida técnica e desvios conhecidos

- A saída IPv6 da VPS para novos destinos externos permanece filtrada ou sem regra adequada na camada OCI. Embora as respostas stateful e o Relay Cross-Family tenham passado, a regra Egress deve ser corrigida para evitar limitações futuras de integrações IPv6.
- Clientes estritamente IPv6-Only ainda precisam aprender o endereço do Rendezvous por `DAV_RENDEZVOUS_HOST_V6` ou por um domínio com registros `A` e `AAAA`; habilitar IPv6 na VNIC não configura automaticamente esse parâmetro nos clientes.
- Permanecem fora do escopo desta sessão os testes de campo com usuários em rede institucional e com host estritamente IPv6-Only, assim como a validação física de gamepads/ViGEm no instalador oficial.
- Nenhum código-fonte, teste ou artefato de design foi alterado nesta sessão; as modificações de infraestrutura possuem backups no próprio servidor.

## Próximos passos verificáveis

1. Revisar a regra OCI Egress IPv6 para `::/0` e repetir conexões novas da VPS para pelo menos dois serviços públicos independentes, exigindo resposta sem timeout.
2. Configurar um domínio com registros `A` e `AAAA` ou distribuir `DAV_RENDEZVOUS_HOST_V6=2603:c021:c012:4600:0:8162:136c:b919`, validando o PIN automático em um cliente IPv6-Only sem NAT64.
3. Executar o teste de campo em rede institucional com NAT simétrico, exigindo conexão pelo Relay, vídeo sem ghosting e cadência compatível com a configuração.
4. Validar no instalador oficial Windows a criação de controles virtuais ViGEm e o retorno de vibração com dispositivos físicos.
