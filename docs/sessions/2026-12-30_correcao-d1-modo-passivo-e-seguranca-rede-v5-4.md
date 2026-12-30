---
doc_type: session-report
diataxis_quadrant: explanation
project: "DA-V (Distribuidor Amplo de Video)"
session_date: 2026-12-30
main_line: "Correcao do Defeito D1, modo passivo Zero-Gap, seguranca TLS 1.3 e performance de transmissao v5.4.0"
author: "Dante Ferraz"
status: "verified"
related_adrs: []
related_commits: []
---

# Relatório de sessão — 2026-12-30: Correção do Defeito D1, modo passivo Zero-Gap, segurança TLS 1.3 e performance de transmissão v5.4.0

## Resumo executivo

A sessão auditou a infraestrutura de sinalização na VPS Oracle (`129.148.26.150`), integrou o servidor Rendezvous ao Hub **SDE v2.0** em modo híbrido e executou a correção completa do Defeito D1 junto à revisão de segurança de rede, estabilidade e performance do **DA-V v5.4.0**. Foram implantados o certificado Let's Encrypt TLS 1.3 em `dav-handshake.mono-tech-sistemas.com.br`, o Relay WebSocket binário full-duplex (`wss://`), a presença passiva com handoff Zero-Gap de socket UDP, a identidade `Ed25519` persistente e o controle anti-downgrade por versão (`>= 5.4` estrito com isolamento legado `5.3.x` em modo efêmero). Todas as suítes de testes em Windows e Linux (WSL2) foram validadas sem regressões, mantendo o plano multi-peer e hotkeys singulares preservado para a próxima iteração.

## Requisitos e objetivos endereçados

- **OBJ-01:** Diagnosticar a saúde do `dav-rendezvous.service` na VPS e conectá-lo por sondas híbridas (Sentinel 15 s + push autenticado) ao Hub **SDE v2.0** (`129.148.26.150:5001`), diferenciando formalmente SDE (observabilidade) de SGE (plataforma educacional).
- **OBJ-02:** Corrigir as causas raízes do Defeito D1 (D1-A separação `routing_pin` vs `pake_secret`; D1-B recarga imediata ao salvar na bandeja ou janela principal; D1-C presença passiva automática e `Ed25519` sem `409 Conflict`; D1-D encerramento limpo em `closeEvent`, `3x PEER_BYE` + `/p2p/peer_bye`, heartbeat AEAD `1,5 s` e `idle_timeout` `6,0 s`).
- **OBJ-03:** Substituir o standby ocioso do subprocesso `DAV-Sender-Engine` por `UnattendedPresenceAgent` de baixo consumo com `StatelessCookieManager`, `DAV_SALT_REQ1` autenticado e transferência Zero-Gap do descritor UDP via `multiprocessing.reduction`.
- **OBJ-04:** Provisionar TLS 1.3 em `dav-handshake.mono-tech-sistemas.com.br`, ativar Relay WebSocket binário full-duplex (`wss://.../p2p/ws_relay`), compactar `DAV_RLY3` (`29 B` + `ReplayWindow(256)`), adotar MTU `1150 B` em Relay/IPv6, `ReplayWindow(1024)` e `_CipherEpoch` imutável lock-free com rotação de chaves X25519+HKDF.
- **OBJ-05:** Aplicar política anti-downgrade (`HTTP 426` em modo não supervisionado `< 5.4`; isolamento `DAV_RLY2` restrito à perna `5.3.x` efêmera), endurecer o parser HTTP (`HTTP 413`/`431` + `Connection: close`), bloquear acesso externo direto à porta `8765/tcp` e restringir o serviço `systemd`.

## Alterações realizadas por artefato

| Arquivo | Ação | Camada / Bloco C4 | Descrição objetiva da alteração |
| :--- | :--- | :--- | :--- |
| `src/dav/modules/transport_p2p/crypto_pake.py` | Modificado | Transport P2P / Criptografia | Adicionados `StatelessCookieManager`, `_CipherEpoch` imutável lock-free, `ReplayWindow(1024)` para vídeo/FEC, suporte a `rekey` X25519+HKDF (janela de coexistência de 5 s) e `SYN2` de 65 B ou 81 B. |
| `src/dav/modules/transport_p2p/packetizer.py` | Modificado | Transport P2P / Protocolo | Promovido o byte `03` do cabeçalho de 32 B para `key_epoch`, adicionado `epoch_snapshot` em `pack_datagram`/`pack_frame` e parâmetro `require_aead` em `unpack_and_decrypt`. |
| `src/dav/modules/transport_p2p/blind_relay.py` | Modificado | Transport P2P / Relay | Implementados `DAV_RLY3` (`29 B` com `relay_seq uint32` e `HMAC-SHA256[:8]`), `unwrap_relay_packet_v3` e `RelayPacketFramer`. |
| `src/dav/modules/transport_p2p/dualstack.py` | Modificado | Transport P2P / Rede | Definidos `IPV6_SAFE_MTU = 1150`, `DAV_RELAY_MTU = 1150` e `effective_mtu_for_ip(..., use_relay=False)` para garantir pacotes `<= 1275 B` no fio. |
| `src/dav/modules/transport_p2p/data_plane.py` | Modificado | Transport P2P / Data Plane | Adicionados `DAV_SALT_REQ1`/`RSP1`, `SaltProbeRateLimiter` (5 req/min/IP), `DAV_HB1`, `DAV_PLI1`, `DAV_RK1O`/`DAV_RK1A`, `epoch_snapshot` único por quadro e `require_aead=True`. |
| `src/dav/modules/transport_p2p/http_tunnel_relay.py` | Modificado | Transport P2P / Relay TCP | Implementado cliente WebSocket binário RFC 6455 (`wss://.../p2p/ws_relay`, `TCP_NODELAY=1`, 0% Base64, fila drop-oldest de 96 pacotes, cabeçalhos HTTP e SNI sobre NAT64) com fallback SSE+POST. |
| `src/dav/modules/transport_p2p/signaling_client.py` | Modificado | Transport P2P / Sinalização | Alterado default para `https://dav-handshake.mono-tech-sistemas.com.br` (443), adicionado `fetch_challenge`, assinatura `Ed25519`, `check_host_availability` (`/p2p/presence`), `notify_peer_bye` (`/p2p/peer_bye`), SSE autenticado por cabeçalhos e `stop()` com `/p2p/unregister` síncrono. |
| `src/dav/modules/transport_p2p/presence_agent.py` | Criado | Transport P2P / Presença | Implementado `UnattendedPresenceAgent` com espera `select(0.25s)`, `StatelessCookieManager`, `DAV_SALT_REQ1`, registro `Ed25519`, handoff Zero-Gap do socket UDP e `resume_socket_ownership()`. |
| `src/dav/modules/remote_desktop/unattended_store.py` | Modificado | Remote Desktop / Cofre | Persistida identidade `Ed25519` por `host_id` (preservada em trocas de senha e rotacionada em `rotate_host_id`) com selagem DPAPI/AEAD e `sign_challenge()`. |
| `src/dav/modules/stream_engine/service.py` | Modificado | Stream Engine / Serviço | Separado `routing_pin` de `pin`, adicionado suporte a `inherited_sock`/`initial_packet`, `promote_passive_socket_to_sender()` e `notify_peer_bye_by_ip()`. |
| `src/dav/modules/stream_engine/sender_worker.py` | Modificado | Stream Engine / Sender | Separado `routing_pin`, integrado `DAV_RLY3`, `DAV_SALT_REQ1`, `DAV_PLI1` com cooldown de 200 ms, `DAV_HB1`, `rekey`, MTU `1150 B` em relay e `idle_timeout = 6,0 s`. |
| `src/dav/modules/stream_engine/subprocess_sender.py` | Modificado | Stream Engine / Subprocesso | Adotado `inherited_sock` Zero-Gap, bootstrap de pacote inicial, comando `PEER_BYE_BY_IP`, `DAV_RLY3`, `DAV_SALT_REQ1`, `DAV_PLI1`, `DAV_HB1`, `rekey`, `select(0.05s)` ocioso e metadado `legacy_peer`. |
| `src/dav/modules/stream_engine/receiver_worker.py` | Modificado | Stream Engine / Receiver | Separado `routing_pin`, migrado `request_pli()` exclusivamente para AEAD (`DAV_PLI1` + `WsMsgType.PLI_REQ`), suporte a `pake_cookie`, `rekey`, `DAV_HB1`, `3x PEER_BYE` e callback HTTP `/p2p/peer_bye`. |
| `src/signaling/server/dav_rendezvous.py` | Modificado | Signaling Server (v3.6.0) | Adicionados `GET /p2p/challenge`, `POST /p2p/presence`, `POST /p2p/peer_bye`, verificação `Ed25519`, anti-downgrade (`HTTP 426`), `DAV_RLY3` + `ReplayWindow(256)` com suporte a Host IDs de 9 dígitos, filas de 96 pacotes, `HTTP 413`/`431` + `Connection: close` e contadores de segurança. |
| `src/signaling/server/dav_sde_exporter.py` | Criado | Signaling Server / Observabilidade | Implementadas sondas internas UDP STUN/event-loop/RSS/FDs e exportador push autenticado para o Hub SDE v2.0 com alertas de anomalias de segurança. |
| `src/ui/glass/security_ui.py` | Modificado | Apresentação / Segurança | Adicionado aviso explícito de compatibilidade no `HostApprovalDialog` para clientes legados `v5.3`. |
| `src/ui/views/discovery_view.py` | Modificado | Apresentação / Descoberta | Atualizados rótulos para "Disponivel — requer chave" / "Detectado — requer chave" e botão "Selecionar". |
| `src/ui/main_window.py` | Modificado | Apresentação / Shell | Integrado `UnattendedPresenceAgent` com handoff Zero-Gap e retorno automático, recarga imediata ao salvar credenciais (D1-B), encerramento de `is_receiving` no `closeEvent` (D1-D), supressão de `TELEMETRY-TX` com 0 quadros e remoção de conexão automática em hosts descobertos. |
| `tests/test_network_security_v5_4.py` | Criado | Testes Automatizados | Adicionada suíte de 6 cenários cobrindo D1-A/B/C/D, `Ed25519`, anti-downgrade `426`, `DAV_RLY3` anti-replay, WSS binário com Host ID de 9 dígitos, `PresenceAgent`, `ReplayWindow(1024)`, `_CipherEpoch` rekey e `HTTP 413`/`431`. |
| `tests/test_rendezvous_health_sde.py` | Criado | Testes Automatizados | Adicionada suíte de sondas de saúde do Rendezvous, sanitização de contexto e exportação para o Hub SDE v2.0. |
| `tests/test_unattended_and_registry.py` | Modificado | Testes Automatizados | Atualizados testes para validar `DAV_SALT_REQ1` autenticado e rejeição `HTTP 426` para clientes `< 5.4` em modo não supervisionado. |
| `tests/test_v52_resilience_and_zero_ghosting.py` | Modificado | Testes Automatizados | Atualizado teste de relay cross-family para `DAV_RLY3` em clientes `5.4.0`. |
| `tests/test_security_hardening.py` | Modificado | Testes Automatizados | Removida sensibilidade intermitente ao campo `timestamp` na verificação de não exposição de PIN no LAN Beacon. |

## Decisões arquiteturais e justificativas

- **WebSocket binário (`wss://`) como primário sobre TCP/TLS com fallback SSE+POST:** O servidor Rendezvous já implementava RFC 6455; promover `wss://.../p2p/ws_relay` em stdlib pura elimina 33% de overhead Base64 do SSE e o RTT síncrono do `POST /p2p/relay_push`, mantendo SSE+POST como contingência para proxies restritivos.
- **Identidade `Ed25519` desacoplada da senha Scrypt:** Usar `owner_proof` derivado da senha causava `HTTP 409 Conflict` por até 900 s após troca de senha. Vincular a propriedade do `host_id` a um par `Ed25519` estável no cofre local permite renovar `auth_salt` e credenciais atomicamente sem conflito e sem enfraquecer a proteção contra sequestro de ID.
- **Transferência de socket UDP Zero-Gap (`multiprocessing.reduction`) e `PresenceAgent` leve:** Evita manter o subprocesso de vídeo (`~60–110 MiB`) em repouso e impede `ICMP Port Unreachable` durante a transição de posse da porta UDP no despertar sob demanda.
- **Compatibilidade `5.3.x` restrita a `mode="ephemeral"`:** A versão `5.3.0` não possuía acesso não supervisionado; exigir `>= 5.4` em `mode="unattended"` elimina vetores de downgrade para `DAV_RLY2` e HTTP sem TLS, preservando interoperabilidade controlada em sessões efêmeras por PIN.
- **Indexação de prefixo de 8 bytes + validação MAC no UDP Gateway:** Host IDs de 9 dígitos excedem o campo fixo de 8 bytes do envelope compacto `DAV_RLY3` (`29 B`). Filtrar candidatos pelo prefixo de 8 bytes e selecionar a sessão exata via `HMAC-SHA256[:8]` mantém o envelope dentro do orçamento RFC 8200 (`1275 B <= 1280 B`) sem ambiguidade.

## Evidências de verificação e testes

- **Suíte Windows completa + auto-verificação GUI:**
  ```powershell
  $env:QT_QPA_PLATFORM="offscreen"; $env:DAV_HEADLESS_SYNTHETIC="1"; py -3.13 -m pytest tests/ -q --tb=short; py -3.13 scripts/gui_app.py --self-check
  ```
  - **Resultado observado:** `144 passed, 1 skipped, 6 warnings in 33.01s` e `DAV_SELF_CHECK_OK` (código de saída `0`).
- **Suíte Linux (WSL2):**
  ```bash
  QT_QPA_PLATFORM=offscreen DAV_HEADLESS_SYNTHETIC=1 PYTHONPATH=. /home/ante/dav_build_linux/.venv_rel/bin/python -m pytest tests/ -q --tb=short
  ```
  - **Resultado observado:** `143 passed, 1 skipped` na rodada integral, seguidos de `18 passed` na revalidação de `tests/test_security_hardening.py` + `tests/test_network_security_v5_4.py` após ajuste no teste de `timestamp` do LAN Beacon, além de `DAV_SELF_CHECK_OK` no Linux WSL2.
- **Verificação externa em produção contra VPS (`dav-handshake.mono-tech-sistemas.com.br`):**
  - TLS negociado: `TLSv1.3` (`TLS_AES_256_GCM_SHA384`), certificado Let's Encrypt válido até `2027-03-30`.
  - `/p2p/health`: `version: 3.6.0`, `status: online`, `relay_v3: true`, `ed25519_auth: true`, `udp_stun_ok: true (0.3 ms)`, `udp_stun_v6_ok: true`, `sde_push_enabled: true`.
  - Porta `8765/tcp` externa: bloqueada (`TimeoutError` via `iptables`/`ip6tables` persistidos com `netfilter-persistent`).
  - Porta `8768/udp` (STUN): resposta válida com IP/porta reflexivos.
  - Teste real E2E via `P2PChannelClient` + `HttpTunnelRelayClient`: registro TLS -> presença passiva -> resolução -> troca bidirecional em `wss://` (`transport_mode == "ws"`) -> `/p2p/unregister` síncrono.
  - Compatibilidade legada `http://129.148.26.150/p2p/health`: `HTTP 200`.
  - Logs Nginx `/var/log/nginx/dav_p2p_access.log`: formato `dav_redacted` sem query strings; sondas em `/` derrubadas com `HTTP 444`.

## Estado da infraestrutura e serviços

| Serviço / Nó | Alvo lógico | Estado observado | Observações |
| :--- | :--- | :--- | :--- |
| `dav-rendezvous.service` (VPS Oracle) | `https://dav-handshake.mono-tech-sistemas.com.br/p2p/health` | Online | Versão `3.6.0`, TLS 1.3 Let's Encrypt, RSS `32,28 MB`, `9` FDs, cgroup `MemoryMax=128M`, `8765/tcp` restrita a `lo` e `172.17.0.0/16`. |
| Gateway STUN / Blind Relay UDP | `dav-handshake.mono-tech-sistemas.com.br:8768/udp` | Online | Dual-Stack IPv4/IPv6 ativo, `DAV_RLY3` anti-replay operacional, latência STUN local `0,27–0,30 ms`. |
| Hub SDE v2.0 (Sentinel + Ingestion) | `127.0.0.1:5001` (`sde_systems.id = 7`) | Online | Sonda híbrida (`hybrid`) registrando `DAV-Rendezvous v3.6.0` (HTTP `16,85 ms` + STUN `0,27 ms`). |

## Riscos, dívida técnica e desvios conhecidos

- Os arquivos não versionados e modificações pré-existentes em `design/blocks_components/` permaneceram intocados fora do escopo desta entrega.
- O domínio externo `https://sde.mono-tech-sistemas.com.br` continua dependendo de ajuste de apontamento DNS (atualmente roteado à VPS do SGE), sem impacto sobre a ingestão local do Rendezvous no SDE v2.0 (`127.0.0.1:5001`).

## Próximos passos verificáveis

1. Executar validação manual ponta a ponta entre dois hosts (Windows 11 e Linux) cobrindo descoberta passiva, troca de senha pela bandeja, `Alt+F4` e reconexão imediata em P2P e `wss://` Relay.
2. Retomar a implementação do plano salvo de controle padrão multi-peer e hotkeys singulares de teclado/mouse após confirmação dos testes manuais da `v5.4.0`.
3. Realizar commit estruturado (`dante-commit`) e publicação da release multi-OS `v5.4.0` quando autorizado pelo mantenedor.
