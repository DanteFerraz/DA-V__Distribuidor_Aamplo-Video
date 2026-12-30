---
doc_type: session-report
diataxis_quadrant: explanation
project: "DA-V (Distribuidor Amplo de Video)"
session_date: 2026-12-30
main_line: "Sessao multi-peer concorrente, controle padrao teclado e mouse e hotkeys singulares v5.4.0"
author: "Dante Ferraz"
status: "verified"
related_adrs: []
related_commits: []
---

# Relatório de sessão — 2026-12-30: Sessão multi-peer concorrente, controle padrão teclado e mouse e hotkeys singulares v5.4.0

## Resumo executivo

A entrega implementou suporte concorrente multi-peer (até `8` clientes P2P/LAN e até `4` clientes via Relay), habilitação padrão de controle remoto de teclado e mouse para clientes `>= 5.4` (mantendo demais privilégios bloqueados por padrão e clientes `5.3.x` em modo fail-closed) e hotkeys singulares configuráveis para alternar teclado e mouse independentemente no Host e no Espectador. O servidor de sinalização `dav_rendezvous.py` foi atualizado para `v3.7.0` na VPS Oracle (`129.148.26.150`) com roteamento unicast por `slot_id` e validado em TLS 1.3 e no Hub **SDE v2.0**. As suítes completas no Windows (`154 passed, 1 skipped`) e no Linux WSL2 (`154 passed, 1 skipped`) passaram integralmente junto ao `--self-check`.

## Requisitos e objetivos endereçados

- **OBJ-01:** Eliminar amplificação `O(N^2)` e colisões de `ReplayWindow(256)` em sessões multi-peer via Relay introduzindo roteamento unicast por `slot_id` (`1..16`) no `dav_rendezvous.py` `v3.7.0`, `DAV_RLY3` e WebSocket binário (`wss://`).
- **OBJ-02:** Implementar pareamento concorrente de até `8` peers no `SenderWorker` e `SubprocessSender` com `PendingPeerHandshake` (retry `45 ms`, fallback UDP/WSS Relay, TTL `8 s`), `peer_bye` granular por `slot_id`, promoção limpa preservando rota/MTU, broadcast *Shard & FEC Once* com pacing intercalado (`<= 2 ms`) e `MultiPeerBitrateCoordinator`.
- **OBJ-03:** Definir teclado e mouse como ativos por padrão após aprovação para sessões `v5.4+`, preservando bloqueio inicial de arquivos, área de transferência, gamepads, terminal remoto e elevação Admin, bem como fail-closed para clientes legados `v5.3`.
- **OBJ-04:** Implementar `ActiveInputLease` (`800 ms`) contra entrelaçamento de modificadores, `StuckKeyWatchdog` isolado por `peer_id` com `RELEASE_KEYBOARD`/`RELEASE_MOUSE`, `HotkeyInputGuard` contra disparo remoto de hotkeys do Host/Panic Switch e fila serializada não-reentrante de aprovação.
- **OBJ-05:** Entregar hotkeys singulares configuráveis (`hotkeys.json` `0600`), captura global com 0% CPU em repouso (Win32 `RegisterHotKey` + X11 `XGrabKey`), canal IPC autenticado `--ctl` (`QLocalServer` com `UserAccessOption` + `HMAC-SHA256` + cooldown de `3 s` pós-Panic Switch) e `PeerRosterWidget` na UI.

## Alterações realizadas por artefato

| Arquivo | Ação | Camada / Bloco C4 | Descrição objetiva da alteração |
| :--- | :--- | :--- | :--- |
| `src/dav/modules/transport_p2p/blind_relay.py` | Modificado | Transport P2P / Relay | Adicionada codificação `slot_id` (`1..16`) no byte de papel `DAV_RLY3`, framing multiplex de 3 bytes (`pack_ws_slot_frame`/`unpack_ws_slot_frame`) e suporte a `slot_id`/`target_slot_id` no `RelayPacketFramer`. |
| `src/dav/modules/transport_p2p/http_tunnel_relay.py` | Modificado | Transport P2P / Relay TCP | Adicionados parâmetros `slot_id`, `multiplex_slots`, cabeçalhos `X-DAV-Relay-Slot`/`X-DAV-Relay-Multiplex` e `send_datagram(..., target_slot_id)`. |
| `src/dav/modules/transport_p2p/sqp_controller.py` | Modificado | Transport P2P / Controle de Fluxo | Implementados `MultiPeerInterleavedPacer` (despacho intercalado em janela `<= 2 ms`) e `MultiPeerBitrateCoordinator` (orçamento WAN/Relay + mínimo SQP). |
| `src/dav/modules/transport_p2p/data_plane.py` | Modificado | Transport P2P / Data Plane | Adicionados `PreparedVideoShards`, `prepare_video_shards`, `choose_fec_parity`, `build_encrypted_video_datagrams` e `record_video_frame_dispatched` para fatiar e calcular FEC uma vez por classe de MTU. |
| `src/dav/modules/transport_p2p/signaling_client.py` | Modificado | Transport P2P / Sinalização | Propagado `relay_slot` em `res_data["relay"]["slot_id"]` para identificação unicast do receptor. |
| `src/signaling/server/dav_rendezvous.py` | Modificado | Signaling Server (`v3.7.0`) | Adicionados `RelayReceiverSlot` (token e `ReplayWindow(256)` individuais por slot), roteamento unicast UDP e WSS/SSE por `slot_id`, teto `MAX_RELAY_RECEIVERS_PER_SESSION=4`, `/p2p/peer_bye` por slot e `relay_unicast_slots: true` em `/p2p/health`. |
| `src/dav/modules/remote_desktop/protocol.py` | Modificado | Remote Desktop / Protocolo | Adicionados `EvType.RELEASE_KEYBOARD = 12` e `EvType.RELEASE_MOUSE = 13` para soltura cirúrgica de teclas/botões. |
| `src/dav/modules/remote_desktop/security_gate.py` | Modificado | Remote Desktop / Controle de Acesso | Divididas permissões `allow_keyboard` e `allow_mouse`, criada `default_session_permissions(legacy_peer=...)`, validação granular por dispositivo e `set_protected_host_combos` (`HotkeyInputGuard`). |
| `src/dav/modules/remote_desktop/hotkey_config.py` | Criado | Remote Desktop / Domínio Hotkeys | Persistência atômica `0600` (`hotkeys.json`), normalização canônica, validação anti-conflito de combinações reservadas e tabelas HID/Win32/X11. |
| `src/dav/modules/remote_desktop/injector_base.py` | Modificado | Remote Desktop / Injeção | Implementados `ActiveInputLease` (`0,80 s`), `StuckKeyWatchdog` por `peer_id` (`drain_release_keyboard`/`mouse`/`modifiers`/`peer`) e guarda `HotkeyInputGuard` contra modificadores retidos no injetor. |
| `src/dav/modules/remote_desktop/unattended_store.py` | Modificado | Remote Desktop / Cofre | Preservados `allow_keyboard`/`allow_mouse` na sanitização de permissões e inicialização de novos perfis com `default_session_permissions()`. |
| `src/dav/modules/remote_desktop/function_registry.py` | Modificado | Remote Desktop / Registro | Registradas funções `remote_keyboard`, `remote_mouse`, `multipeer_session` e `global_hotkeys`. |
| `src/dav/kernel/contracts.py` | Modificado | Kernel / Contratos | Adicionado evento `EVENT_PEER_ROSTER_CHANGED`. |
| `src/dav/modules/stream_engine/multipeer_state.py` | Criado | Stream Engine / Multi-Peer | Centralizados limites (`MAX_EXTRA_PEERS=7`, TTL `8 s`), `PendingPeerHandshake` e `broadcast_video_frame_interleaved`. |
| `src/dav/modules/stream_engine/sender_worker.py` | Modificado | Stream Engine / Sender | Integrados `PendingPeerHandshake`, `StatelessCookieManager` anti-DoS, `PakeRateLimiter` em `_extra_peers`, demux unicast por `slot_id`, promoção limpa preservando rota/MTU, `ActiveInputLease`, `HotkeyInputGuard`, `set_peer_permissions` e `get_peer_roster`. |
| `src/dav/modules/stream_engine/subprocess_sender.py` | Modificado | Stream Engine / Subprocesso | Paridade completa com `SenderWorker` para multi-peer, `SET_PEER_PERMS`, `DISCONNECT_PEER`, `SET_PROTECTED_HOST_COMBOS`, `PEER_ROSTER`, `RELEASE_KEYBOARD`/`RELEASE_MOUSE` e pré-aprovação fail-closed. |
| `src/dav/modules/stream_engine/receiver_worker.py` | Modificado | Stream Engine / Receiver | Propagado `relay_slot_id` para `RelayPacketFramer` e `HttpTunnelRelayClient` e adicionado gating granular teclado/mouse em `send_remote_input`. |
| `src/dav/modules/stream_engine/service.py` | Modificado | Stream Engine / Serviço | Inicializadas permissões padrão `v5.4+` e expostos `set_peer_permissions`, `disconnect_peer`, `set_protected_host_combos`, `get_peer_roster`, `approve_peer(..., grant_control=...)` e `notify_peer_bye_by_ip(..., relay_slot_id=...)`. |
| `src/ui/hotkey_manager.py` | Criado | Apresentação / Hotkeys e IPC | Implementados `DavHotkeyManager`, `Win32HotkeyThread` (`RegisterHotKey`/`GetMessageW`), `X11HotkeyThread` (`XGrabKey` + `XSetErrorHandler`), `DavControlIpcServer` (`QLocalServer` + `UserAccessOption` + `HMAC-SHA256` + cooldown pós-Panic) e cliente stdlib `send_ctl_command` (Named Pipe / `AF_UNIX`). |
| `src/ui/qt_compat.py` | Modificado | Apresentação / Compatibilidade | Exportado `QKeySequenceEdit` em PySide6 e PyQt6. |
| `scripts/gui_app.py` | Modificado | CLI / Entrypoint | Adicionado modo `--ctl <cmd>` para acionamento IPC autenticado sem inicializar a janela principal. |
| `src/ui/widgets/canvas.py` | Modificado | Apresentação / Canvas | Separados `host_allows_keyboard`/`mouse` e `remote_keyboard_enabled`/`mouse_enabled` com retrocompatibilidade. |
| `src/ui/glass/views.py` | Modificado | Apresentação / Views | `SenderHomePage.switch_interactive` alterado para `checked=True` por padrão (somente teclado e mouse). |
| `src/ui/glass/security_ui.py` | Modificado | Apresentação / Segurança | Adicionado `chk_grant_control` em `HostApprovalDialog` (forçado `False` em `legacy_peer=True`), rótulos singulares e contagem multi-peer em `HostSessionBanner`, e divisão teclado/mouse em `UnattendedConfigDialog`. |
| `src/ui/glass/sheets.py` | Modificado | Apresentação / Painéis | Separados checkboxes de teclado e mouse em `SettingsSheet`, adicionada seção de configuração de hotkeys + snippet Wayland/Niri e criado `PeerRosterWidget` em `RemoteWorkspaceView`. |
| `src/ui/main_window.py` | Modificado | Apresentação / Shell | Integrados `DavHotkeyManager`, `PeerRosterWidget`, fila assíncrona não-reentrante de `HostApprovalDialog`, ações de bandeja para teclado/mouse, preservação de peers ativos em `_on_security_lockout` e roteamento de `relay_slot` em `_on_presence_peer_bye`. |
| `scripts/build_windows.ps1`, `scripts/build_linux_bundle.sh`, `.github/workflows/release.yml` | Modificado | Empacotamento / Build | Incluídos `--hidden-import` para `hotkey_config`, `multipeer_state`, `hotkey_manager` e `PySide6.QtNetwork`. |
| `tests/test_multipeer_hotkeys_v5_4.py` | Criado | Testes Automatizados | Criada suíte com 10 cenários cobrindo Relay unicast `v3.7.0`, retry/fallback/promoção limpa, benchmark *Shard & FEC Once* com 8 peers, `HotkeyInputGuard`, cookie anti-DoS, `ActiveInputLease`, política `v5.4` vs `v5.3`, `HotkeyConfigStore`, IPC HMAC/cooldown e UI headless. |
| `tests/test_security_hardening.py`, `tests/test_glass_ui.py` | Modificado | Testes Automatizados | Atualizados `CRIT-05` e `test_interactive_switch_and_glass_installers` para refletir controle padrão teclado/mouse `v5.4+` e bloqueio pré-aprovação. |

## Decisões arquiteturais e justificativas

- **Roteamento unicast por `slot_id` no byte de papel `DAV_RLY3`:** Aproveitar faixas distintas do byte de papel (`0x40 + slot` / `0x80 + slot`) evita ampliar o cabeçalho compacto de 29 B, mantém pacotes dentro do limite RFC 8200 (`<= 1275 B`) e isola a `ReplayWindow(256)` de cada receptor sem amplificação `O(N^2)`.
- **Threads dedicadas sem `QAbstractNativeEventFilter` na `QApplication`:** Conforme verificado na documentação oficial do Qt for Python 6 via Context7 MCP, `installNativeEventFilter` invoca o callback Python para cada evento nativo da fila gráfica, degradando renderização a 60–120 FPS; threads bloqueantes (`GetMessageW` e `select()` em conexão X11 dedicada) mantêm consumo de CPU nulo em repouso.
- **Cliente IPC `--ctl` em stdlib sobre `QLocalServer(UserAccessOption)`:** Utilizar `QLocalServer` com `UserAccessOption` no servidor Qt garante ACL de SID no Windows Named Pipe e permissão `0600` no socket `AF_UNIX` Linux (dentro de diretório `0700` não-symlink), enquanto o cliente `--ctl` em stdlib evita ~250 ms de inicialização do Qt e elimina bloqueios do `QWindowsPipeWriter` fora do loop de eventos.
- **Desbloqueio padrão apenas de teclado e mouse pós-aprovação (`v5.4+`):** Atende ao uso colaborativo imediato sem reduzir o isolamento de dados sensíveis; arquivos, área de transferência, gamepads, terminal remoto e elevação Admin permanecem desabilitados até ação manual, e clientes `5.3.x` permanecem em modo somente vídeo.

## Evidências de verificação e testes

- **Suíte dedicada multi-peer/hotkeys + suíte completa Windows + auto-verificação:**
  ```powershell
  $env:QT_QPA_PLATFORM="offscreen"; $env:DAV_HEADLESS_SYNTHETIC="1"; py -3.13 -m pytest tests/test_multipeer_hotkeys_v5_4.py -vv --tb=short; py -3.13 -m pytest tests/ -q --tb=short; py -3.13 scripts/gui_app.py --self-check
  ```
  - **Resultado observado:** `10 passed in 3.29s` na suíte dedicada, `154 passed, 1 skipped, 6 warnings in 34.24s` na suíte completa e `DAV_SELF_CHECK_OK` (código de saída `0`).
- **Suíte completa Linux (WSL2) + auto-verificação:**
  ```bash
  QT_QPA_PLATFORM=offscreen DAV_HEADLESS_SYNTHETIC=1 PYTHONFAULTHANDLER=1 PYTHONUNBUFFERED=1 python -m pytest tests/ -q --tb=short && QT_QPA_PLATFORM=offscreen DAV_HEADLESS_SYNTHETIC=1 python scripts/gui_app.py --self-check
  ```
  - **Resultado observado:** `154 passed, 1 skipped, 7 warnings in 40.01s` e `DAV_SELF_CHECK_OK` (código de saída `0`).
- **Verificação do deploy em produção na VPS Oracle (`dav-handshake.mono-tech-sistemas.com.br`):**
  - Hash SHA-256 local e remoto idêntico (`95ae55527762de7850d4ca0cbc0641219a03e5f3db7d430eb2233521439420b2`), `systemd` `active`.
  - Consulta externa `https://dav-handshake.mono-tech-sistemas.com.br/p2p/health`: `version: 3.7.0`, `status: online`, `relay_unicast_slots: true`, `udp_stun_ok: true` (`0,28 ms`), `udp_stun_v6_ok: true`, `event_loop_lag_ms: 0,23`, `rss_mb: 30,24`, `fd_count: 9`, `sde_push_enabled: true`, `total_exceptions: 0`.
  - Hub **SDE v2.0** (`127.0.0.1:5001`, `sde_systems.id = 7`): `HTTP 200` (`50 ms`), registro `DAV-Rendezvous v3.7.0`, modo `hybrid`, latência `22,5 ms` + STUN `3,38 ms`, `RSS 32,4 MB`, `9` FDs.

## Estado da infraestrutura e serviços

| Serviço / Nó | Alvo lógico | Estado observado | Observações |
| :--- | :--- | :--- | :--- |
| `dav-rendezvous.service` (VPS Oracle) | `https://dav-handshake.mono-tech-sistemas.com.br/p2p/health` | Online | Versão `3.7.0`, TLS 1.3 Let's Encrypt, `relay_unicast_slots: true`, `RSS 30,24–32,4 MB`, `9` FDs, `0` exceções. |
| Gateway STUN / Blind Relay UDP | `dav-handshake.mono-tech-sistemas.com.br:8768/udp` | Online | Dual-Stack IPv4/IPv6 ativo, `DAV_RLY3` unicast por `slot_id`, latência STUN `0,28–3,38 ms`. |
| Hub SDE v2.0 (Sentinel + Ingestion) | `127.0.0.1:5001` (`sde_systems.id = 7`) | Online | Sonda híbrida registrando `DAV-Rendezvous v3.7.0`. |

## Riscos, dívida técnica e desvios conhecidos

- Os arquivos não versionados e alterações pré-existentes em `design/blocks_components/` permaneceram fora do stage e do escopo desta entrega.
- A cota de minutos do GitHub Actions permanece esgotada até 2027; os commits usam `[skip ci]` e os pacotes de pré-release são compilados localmente em Windows e Linux WSL2 com manifesto `SHA256SUMS.txt`.

## Próximos passos verificáveis

1. Validar em hosts reais (Windows 11 + Arch Linux / KDE Plasma 6 / Wayland Niri) uma sessão com 2+ convidados simultâneos (P2P e Relay `wss://`), testando alternância singular de teclado/mouse por atalho global (`Ctrl+Alt+F9` / `Ctrl+Alt+F10`), `--ctl` e `PeerRosterWidget`.
2. Após confirmação em hosts reais, promover a tag estável `v5.4.0`.
