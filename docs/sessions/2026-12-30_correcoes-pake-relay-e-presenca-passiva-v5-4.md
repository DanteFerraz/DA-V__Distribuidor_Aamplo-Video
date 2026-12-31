---
doc_type: session-report
diataxis_quadrant: explanation
project: "DA-V (Distribuidor Amplo de Video)"
session_date: 2026-12-30
main_line: "Correcoes de estabilizacao PAKE, Blind Relay e presenca passiva no acesso nao supervisionado v5.4.0"
author: "Dante Ferraz"
status: "verified"
related_adrs: []
related_commits: []
---

# Relatório de sessão — 2026-12-30: Correções de estabilização PAKE, Blind Relay e presença passiva no acesso não supervisionado v5.4.0

## Resumo executivo

A investigação forense de pacotes de diagnóstico reais (cliente + servidor) e registros do `dav-rendezvous.service` / Nginx na VPS revelou cinco defeitos encadeados que impediam o estabelecimento da sessão de acesso não supervisionado após uma primeira falha de autenticação PAKE. Todas as cinco causas raiz foram corrigidas com cobertura dedicada de testes (`6` novos testes de regressão), elevando a suíte completa para `160 passed, 1 skipped` com `DAV_SELF_CHECK_OK` no Windows e no Linux (WSL2). O servidor de sinalização `dav_rendezvous.py` foi promovido para `v3.7.1` na VPS Oracle (`dav-handshake.mono-tech-sistemas.com.br`), validado em TLS 1.3 e integrado ao Hub **SDE v2.0**, com as minicorreções registradas em `CHANGELOG.md` para iteração de release.

## Requisitos e objetivos endereçados

- **OBJ-01:** Eliminar falsos negativos na identificação de datagramas vindos do Blind Relay UDP quando `self.relay_addr` armazena FQDN (`dav-handshake.mono-tech-sistemas.com.br`) e `recvfrom()` entrega IPv4/IPv6 resolvido, impedindo o banimento do IP do servidor Relay no `PakeRateLimiter` e o ciclo de reconexões `wss://` no `ReceiverWorker`.
- **OBJ-02:** Corrigir o lockout global instantâneo de `5 min` no `PakeSession` deduplicando falhas PAKE por `peer_nonce` (tanto em `PakeSession` quanto no `PakeRateLimiter` por IP), descartando ecos do próprio papel (`p_role == self.role`) antes da checagem de lockout e aplicando throttle de `30 s` por IP no evento `SECURITY_LOCKOUT`.
- **OBJ-03:** Introduzir notificação compacta de rejeição `DAV_P2P_REJ1` (`29 B`, vinculada ao `client_nonce`, sem amplificação UDP) e detecção rápida `pake_auth_mismatch` no receptor para encerrar a tela de espera com mensagem explícita de senha incorreta ou bloqueio temporário, emitindo `P2P_LOCKED` / `on_route_locked` apenas após confirmação criptográfica PAKE.
- **OBJ-04:** Consultar `POST /p2p/presence` (passivo, agora retornando `auth_salt` para hosts `unattended` com anti-downgrade `HTTP 426`) antes de exibir o prompt de senha no cliente, mantendo o Host em `0% GPU` durante a digitação e adicionando retorno automático ao `UnattendedPresenceAgent` após `25 s` sem confirmação PAKE.
- **OBJ-05:** Filtrar interfaces virtuais (`192.168.56.*`, `vEthernet`, `Hyper-V`) e IPs locais não-loopback do próprio host em `build_peer_candidates()` para eliminar auto-loopback entre adaptadores VirtualBox compartilhados.

## Alterações realizadas por artefato

| Arquivo | Ação | Camada / Bloco C4 | Descrição objetiva da alteração |
| :--- | :--- | :--- | :--- |
| `src/dav/kernel/contracts.py` | Modificado | Kernel / Contratos | Adicionado tópico `EVENT_AUTH_REJECTED = "security.auth_rejected"`. |
| `src/dav/modules/transport_p2p/dualstack.py` | Modificado | Transport P2P / Dual-Stack | Adicionados `_resolve_host_ip_lists()` e `resolve_host_all_ips()` com cache DNS thread-safe (TTL `60 s`), reutilizados também em `format_sendto_addr()`. |
| `src/dav/modules/transport_p2p/crypto_pake.py` | Modificado | Transport P2P / Criptografia | Adicionados `MAGIC_PAKE_REJECT` (`DAV_P2P_REJ1`, `29 B`), `build_pake_reject()`, `parse_pake_reject()`, deduplicação de falhas por `peer_nonce` (`_failed_nonces`, TTL `60 s`), `has_failed_nonce()` e descarte de `p_role == self.role` antes da checagem de lockout. |
| `src/dav/modules/transport_p2p/data_plane.py` | Modificado | Transport P2P / Data Plane | `DataPlaneSender.handle_incoming_packet()` ignora eco do próprio papel e emite `pake_auth_failed` / `pake_locked` com payload `DAV_P2P_REJ1`; `DataPlaneReceiver.process_packet()` decodifica `pake_rejected` (validando `local_nonce` e ignorando pós-confirmação) e detecta `pake_auth_mismatch`. |
| `src/signaling/server/dav_rendezvous.py` | Modificado | Signaling Server (`v3.7.1`) | `POST /p2p/presence` retorna `auth_salt` para hosts em modo `unattended` sem acordar o Host nem expor IPs/tokens e rejeita clientes `< 5.4` com `HTTP 426`; versão promovida para `3.7.1`. |
| `src/dav/modules/transport_p2p/signaling_client.py` | Modificado | Transport P2P / Sinalização | Adicionados `_get_own_local_ips()`, exclusão de sub-redes/adaptadores virtuais (`192.168.56.*`, `vEthernet`, `Hyper-V`), filtro `exclude_self_ips` em `build_peer_candidates()` e tratamento de `HTTP 426` em `check_host_availability()`. |
| `src/dav/modules/transport_p2p/candidates.py` | Modificado | Transport P2P / Candidatos | Aplicado filtro de IPs locais do próprio host em `build_peer_candidates()` quando existem candidatos remotos válidos. |
| `src/dav/modules/stream_engine/receiver_worker.py` | Modificado | Stream Engine / Receiver | Detecção de Relay UDP via `was_udp_relay` + `_is_udp_relay_addr()` (FQDN e todos os IPs A/AAAA), encerramento imediato com `on_auth_rejected` em `pake_rejected` ou `pake_auth_mismatch` (`>= 2` pacotes ou `1,2 s`) e emissão de `on_route_locked` somente após confirmação PAKE. |
| `src/dav/modules/stream_engine/subprocess_sender.py` | Modificado | Stream Engine / Subprocesso | Detecção de Relay UDP via `was_udp_relay` + `_is_udp_relay_addr()`, deduplicação por `(ip, peer_nonce)` no `PakeRateLimiter`, throttle de `30 s` por IP em `SECURITY_LOCKOUT`, envio de `DAV_P2P_REJ1` com throttle `0,5 s`, emissão de `P2P_LOCKED` somente após confirmação PAKE e limpeza de candidatos em `PEER_BYE_BY_IP` não autenticado. |
| `src/dav/modules/stream_engine/sender_worker.py` | Modificado | Stream Engine / Sender | Paridade completa com `subprocess_sender.py` para `_is_udp_relay_addr()`, `was_udp_relay`, `_record_pake_ip_failure()`, `_emit_lockout_throttled()`, `_send_pake_reject_throttled()` e `on_route_locked` pós-confirmação. |
| `src/dav/modules/stream_engine/service.py` | Modificado | Stream Engine / Serviço | Propagado `on_auth_rejected` e publicação de `EVENT_AUTH_REJECTED` no `EventBus` em `start_reception()` e `start_receiver()`. |
| `src/ui/main_window.py` | Modificado | Apresentação / Shell | Pré-verificação passiva `check_host_availability()` + coleta de senha antes de `resolve_receiver_target()`, temporizador de retorno ao `UnattendedPresenceAgent` (`25 s` sem confirmação), liberação limpa em `_toggle_sender()` e handler `_on_auth_rejected()` exibindo erro claro no Modo Espectador. |
| `tests/test_unattended_pake_relay_fixes_v5_4.py` | Criado | Testes Automatizados | Criada suíte com 6 cenários de regressão cobrindo Relay FQDN vs. IP, 1 senha errada multi-rota seguida da senha correta, lockout após 5 nonces distintos + throttle, `DAV_P2P_REJ1` ponta a ponta, `/p2p/presence` com `auth_salt` + `HTTP 426` e filtragem de auto-loopback. |
| `tests/test_multipeer_hotkeys_v5_4.py` | Modificado | Testes Automatizados | Atualizada asserção de versão para `3.7.x` e consumido o pacote `DAV_P2P_REJ1` retornado pelo Host no teste de `PakeRateLimiter` em `_extra_peers`. |
| `CHANGELOG.md` | Modificado | Governança / Release | Registradas as minicorreções de estabilização sob a versão `[5.4.0]` para iteração contínua do changelog. |

## Decisões arquiteturais e justificativas

- **Proveniência `DAV_RLY3` + resolução multi-IP para `from_udp_relay`:** Comparar o endereço literal contra `self.relay_addr` falha sempre que o servidor é configurado por domínio DNS (requisito obrigatório do TLS 1.3). Combinar a marcação de proveniência do desembrulho `DAV_RLY3` com o cache de todos os registros `A`/`AAAA` (`resolve_host_all_ips`) garante identificação determinística em IPv4, IPv6 e NAT64 sem chamadas DNS bloqueantes no loop de 60 FPS.
- **Deduplicação por `peer_nonce` em vez de ampliar o teto de falhas:** Elevar o limite de tentativas enfraqueceria a proteção contra força bruta. Contabilizar cada `peer_nonce` distinto apenas uma vez preserva rigorosamente o lockout após `5` palpites distintos de senha enquanto impede que retransmissões multi-rota de `1` único erro humano bloqueiem o cliente por `5 min`.
- **`auth_salt` no `POST /p2p/presence` (sem IPs/tokens e sem despertar Host):** O sal Scrypt de 16 bytes é público por definição (já trafegava em `/p2p/resolve` e `DAV_SALT_RSP1`). Entregá-lo em `/p2p/presence` (sob rate-limit por IP e anti-downgrade `426`) permite coletar a senha localmente enquanto o Host permanece adormecido em `0% GPU`, eliminando o acúmulo de `SYN2` e o fallback prematuro para Relay durante a digitação.

## Evidências de verificação e testes

- **Suíte completa Windows + auto-verificação:**
  ```powershell
  $env:QT_QPA_PLATFORM="offscreen"; $env:DAV_HEADLESS_SYNTHETIC="1"; py -3.13 -m pytest tests/ -q --tb=short; py -3.13 scripts/gui_app.py --self-check
  ```
  - **Resultado observado:** `160 passed, 1 skipped, 6 warnings in 67.50s` e `DAV_SELF_CHECK_OK` (código de saída `0`).
- **Suíte completa Linux (WSL2) + auto-verificação:**
  ```bash
  QT_QPA_PLATFORM=offscreen DAV_HEADLESS_SYNTHETIC=1 PYTHONFAULTHANDLER=1 PYTHONUNBUFFERED=1 .venv-build/bin/python -m pytest tests/ -q --tb=short && QT_QPA_PLATFORM=offscreen DAV_HEADLESS_SYNTHETIC=1 .venv-build/bin/python scripts/gui_app.py --self-check
  ```
  - **Resultado observado:** `160 passed, 1 skipped, 7 warnings in 42.44s` e `DAV_SELF_CHECK_OK` (código de saída `0`).
- **Verificação do deploy em produção na VPS Oracle (`dav-handshake.mono-tech-sistemas.com.br`):**
  - Hash SHA-256 local e remoto idêntico (`445806f96167096e528aec4f6ec2b80be5bfbe0b7f45c6f6b2e0734e20e568a3`), `dav-rendezvous.service` `active`.
  - Consulta externa `https://dav-handshake.mono-tech-sistemas.com.br/p2p/health`: `version: 3.7.1`, `status: online`, `dualstack: true`, `relay_unicast_slots: true`, `udp_stun_ok: true` (`1,0 ms`), `udp_stun_v6_ok: true`, `event_loop_lag_ms: 0,28`, `rss_mb: 30,23`, `fd_count: 9`, `sde_push_enabled: true`, `total_exceptions: 0`.
  - Hub **SDE v2.0** (`127.0.0.1:5001/sde/live` na VPS): `HTTP 200` (`105 ms`), exportador SDE ativo em ciclo de `15 s`.

## Estado da infraestrutura e serviços

| Serviço / Nó | Alvo lógico | Estado observado | Observações |
| :--- | :--- | :--- | :--- |
| `dav-rendezvous.service` (VPS Oracle) | `https://dav-handshake.mono-tech-sistemas.com.br/p2p/health` | Online | Versão `3.7.1`, TLS 1.3 Let's Encrypt, `/p2p/presence` com `auth_salt` e anti-downgrade `426`, `RSS 30,23 MB`, `9` FDs, `0` exceções. |
| Gateway STUN / Blind Relay UDP | `dav-handshake.mono-tech-sistemas.com.br:8768/udp` | Online | Dual-Stack IPv4/IPv6 ativo, `DAV_RLY3` unicast por `slot_id`, latência STUN `1,0 ms`. |
| Hub SDE v2.0 (Sentinel + Ingestion) | `127.0.0.1:5001/sde/live` | Online | `HTTP 200` (`105 ms`), recebendo sondas periódicas do `DAV-Rendezvous v3.7.1`. |

## Riscos, dívida técnica e desvios conhecidos

- Os arquivos não versionados e alterações pré-existentes em `design/blocks_components/` permaneceram fora do stage e do escopo desta entrega.
- A cota de minutos do GitHub Actions segue esgotada até 2027; o commit utiliza `[skip ci]` e os pacotes Windows + Linux da pré-release `test-build-v5.4.0` são compilados localmente com verificação de `SHA256SUMS.txt`.

## Próximos passos verificáveis

1. Atualizar os dois terminais de teste (`Dante_PC` e `NoteBook-juli`) com a nova pré-release `test-build-v5.4.0` e validar: (a) conexão não supervisionada com senha correta em 1-RTT sem fallback prematuro; (b) 1 tentativa proposital com senha errada exibindo erro claro no cliente seguida imediatamente pela senha correta sem lockout.
2. Após validação positiva em hosts reais, promover a tag estável `v5.4.0`.
