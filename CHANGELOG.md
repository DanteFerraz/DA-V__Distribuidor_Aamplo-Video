# Changelog — DA-V (Distribuidor Amplo de Vídeo)

Todas as mudanças arquiteturais, melhorias de protocolo e marcos de governança relevantes do projeto estão documentados neste arquivo, seguindo [Semantic Versioning](https://semver.org/lang/pt-BR/).

---

## [5.4.0] — 2026-12-31

### Qualidade de vida, fidelidade gráfica 1:1, Visão Limpa e pílula discreta do Host (`codec`, `stream_engine`, `ui`)
- **Eliminação do cursor local duplicado no cliente (`canvas.py`, `main_window.py`, `sheets.py`):** Adicionada ocultação automática (`Qt.CursorShape.BlankCursor`) em `VideoCanvasWidget.sync_local_cursor()` somente quando a janela do receptor estiver ativa e em foco, com controle remoto de mouse habilitado, nenhuma folha modal aberta e o ponteiro dentro do retângulo efetivo do vídeo; restauração imediata via `unsetCursor()` ao sair do vídeo, passar sobre controles flutuantes (`FloatingNavPill`, `VideoOverlayControls`), abrir painéis, perder o foco ou pausar o controle (preferência configurável em `Configurações -> Receptor`).
- **Pipeline de fidelidade 1:1 em BT.709 com perfil leve (`encoder.py`, `decoder.py`, `subprocess_sender.py`, `service.py`, `canvas.py`, `sheets.py`):** Introduzido seletor de fidelidade de croma (`auto` [padrão: 4:4:4 em `>= 10 Mbps` / 4:2:0 BT.709 abaixo], `fidelity_444` e `balanced_420`) com *fallback* transparente para `yuv420p` em hardware sem 4:4:4; sinalização explícita ITU-R BT.709 (`colorspace=1`, `color_primaries=1`, `color_trc=1`, `color_range=1`), `VideoReformatter` persistente multithread (`threads=4`) no encoder e decoder, ajuste NVENC ULL (`preset=p4`, `rc=vbr`, `cq=18/19`, `spatial-aq=1`, `aq-strength=8`) com redução medida de 30% no tráfego médio de desktop e ganho de `+9,4 dB` no canal vermelho, filtro `cv2.INTER_AREA` no *downscale* de captura WGC/X11 e renderização HiDPI-aware no `VideoCanvasWidget` (pixel-exact `SmoothPixmapTransform=False` apenas em 1:1 físico e interpolação suave sob reescala).
- **Modo Visão Limpa no cliente (`widgets.py`, `icons.py`, `canvas.py`, `main_window.py`, `sheets.py`):** Adicionado botão vetorial dedicado (`ZONE_CLEAN_VIEW`) em `VideoOverlayControls`, caixa de seleção em `Configurações -> Receptor` e atalho prioritário `Ctrl+Alt+H` (operacional mesmo durante captura ativa de teclado remoto) que oculta integralmente `FloatingNavPill`, `VideoOverlayControls` e o HUD do canvas com aviso transitório de `1,8 s` e restauração automática ao sair, desconectar ou trocar de modo.
- **Substituição do aviso superior do Host por pílula discreta estilo cliente (`security_ui.py`, `icons.py`, `main_window.py`):** Refatorado `HostSessionBanner` para cápsula translúcida compacta (`30 px`, `rgba(8, 52, 70, 196)`) ancorada no canto superior direito (arrastável) exibindo tipo de transmissão (`LAN`, `P2P`, `IPv6`, `RELAY`, `NAO SUP.`, `AO VIVO`), ícone vetorial + contador de pares conectados, ícones dos dispositivos com interações habilitadas no momento (áudio, teclado, mouse, gamepad, clipboard, arquivos, admin), botões-ícone discretos de revogação/encerramento e exclusão da captura WGC no Windows via `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`.

### Correções de estabilização no acesso não supervisionado, PAKE e Blind Relay (`transport_p2p`, `stream_engine`, `signaling`, `ui`)
- **Detecção de Blind Relay UDP por FQDN e IPs resolvidos (`dualstack.py`, `receiver_worker.py`, `sender_worker.py`, `subprocess_sender.py`):** Adicionado cache DNS `resolve_host_all_ips()` (TTL `60 s`, reutilizado em `format_sendto_addr()`) e validação por proveniência `DAV_RLY3` + todos os registros `A`/`AAAA` resolvidos do servidor Relay, eliminando falsos negativos na comparação `addr == self.relay_addr` que baniam o IPv6 do servidor Relay no `PakeRateLimiter` do Host e derrubavam o túnel `wss://` em loop no `ReceiverWorker`.
- **Contagem de falhas PAKE por tentativa distinta (`peer_nonce`) e feedback imediato de rejeição (`crypto_pake.py`, `data_plane.py`, `contracts.py`, `service.py`, `main_window.py`):** Deduplicadas retransmissões multi-rota pelo `peer_nonce` em `PakeSession._failed_nonces` e no registro de falhas por IP (`60 s`), evitando lockout global de `5 min` após um único erro de senha em rajada; descartados ecos do próprio papel (`p_role == self.role`) antes da checagem de lockout; adicionado throttle de `30 s` por IP em `SECURITY_LOCKOUT`, protocolo compacto de rejeição `DAV_P2P_REJ1` (`29 B`, vinculado ao `client_nonce`, com motivos `auth_failed`/`locked_out`), detecção local rápida (`pake_auth_mismatch`) no receptor e restrição da emissão de `P2P_LOCKED` / `on_route_locked` apenas após confirmação criptográfica PAKE.
- **Pré-verificação passiva com `auth_salt`, retorno automático ao modo passivo e filtro de auto-loopback (`dav_rendezvous.py` v3.7.1, `signaling_client.py`, `candidates.py`, `main_window.py`):** `POST /p2p/presence` passa a retornar `auth_salt` para hosts em modo `unattended` (com anti-downgrade `HTTP 426` para clientes `< 5.4`, sem expor IPs/tokens e sem acordar o Host), permitindo coletar a senha no cliente antes de acionar `POST /p2p/resolve`; adicionado temporizador de retorno automático (`25 s`) ao `UnattendedPresenceAgent` (`0% GPU`) quando nenhum peer confirma PAKE após despertar sob demanda, liberação limpa em `_toggle_sender()` e filtragem de interfaces virtuais (`192.168.56.*`, `vEthernet`/`Hyper-V`) e IPs locais do próprio host em `build_peer_candidates()`.

### Sessão multi-peer concorrente, controle padrão teclado/mouse e hotkeys singulares (`transport_p2p`, `stream_engine`, `remote_desktop`, `signaling`, `ui`)
- **Relay unicast por `slot_id` e fan-out intercalado (`dav_rendezvous.py` v3.7.0, `blind_relay.py`, `http_tunnel_relay.py`, `sqp_controller.py`, `data_plane.py`, `multipeer_state.py`):** Codificação zero-overhead de `slot_id` (`1..16`) no byte de papel `DAV_RLY3` e prefixo de 3 bytes em WebSocket binário (`wss://`), cada receptor com token e `ReplayWindow(256)` isolados (suporte a até `8` peers P2P/LAN e `4` peers Relay simultâneos sem amplificação `O(N^2)`), `PendingPeerHandshake` com retry (`45 ms`), fallback UDP/WSS Relay e TTL de `8 s`, `/p2p/peer_bye` granular por `slot_id`, promoção limpa preservando rota/MTU, *Shard & FEC Once* por classe MTU com pacing intercalado (`<= 2 ms`) e `MultiPeerBitrateCoordinator`.
- **Controle de teclado e mouse ativo por padrão na v5.4+ e isolamento por peer (`security_gate.py`, `injector_base.py`, `sender_worker.py`, `subprocess_sender.py`, `receiver_worker.py`, `service.py`):** Nova política `default_session_permissions(legacy_peer=False)` habilita apenas teclado e mouse após aprovação para clientes `>= 5.4`, mantendo arquivos, área de transferência, gamepads, terminal remoto e elevação Admin desativados por padrão (e clientes legados `5.3.x` em modo fail-closed somente vídeo); arbitragem `ActiveInputLease` (`800 ms`) com soltura de modificadores na troca de condutor (evitando entrelaçamento de teclas modificadoras), `StuckKeyWatchdog` isolado por `peer_id` com `RELEASE_KEYBOARD`/`RELEASE_MOUSE`, proteção `StatelessCookieManager` anti-DoS em `SYN2` não anunciado e `PakeRateLimiter` em `_extra_peers` preservando peers autenticados.
- **Hotkeys singulares configuráveis, `HotkeyInputGuard` e canal IPC `--ctl` (`hotkey_config.py`, `hotkey_manager.py`, `gui_app.py`, `sheets.py`, `security_ui.py`, `canvas.py`, `main_window.py`):** Separação completa entre permissões de teclado e mouse no Host e no Espectador, persistência atômica `0600` em `hotkeys.json` com validação anti-conflito, captura global com 0% CPU em repouso via threads dedicadas (`RegisterHotKey`/`GetMessageW` no Windows e `XGrabKey`/`select()` com `XSetErrorHandler` não-fatal no Linux X11, sem `QAbstractNativeEventFilter` na `QApplication`), servidor IPC local autenticado (`QLocalServer` com `UserAccessOption` + `HMAC-SHA256` + cooldown de `3 s` pós-Panic Switch) para `--ctl` em Wayland/Niri/Hyprland/CLI, `HotkeyInputGuard` bloqueando disparo remoto de atalhos do Host, fila serializada não-reentrante de `HostApprovalDialog`, `PeerRosterWidget` e ações de bandeja sincronizadas.

### Correção do Defeito D1, presença passiva Zero-Gap e hardening de rede (`transport_p2p`, `stream_engine`, `remote_desktop`, `signaling`, `ui`)
- **Correção integral do Defeito D1 (`receiver_worker.py`, `sender_worker.py`, `subprocess_sender.py`, `main_window.py`):** Separação estrita entre `routing_pin` (`host_id`/PIN público no Rendezvous e Relay) e `pake_secret` (local no `PakeSession`), recarga/re-registro síncrono ao salvar credenciais pela bandeja ou janela principal, identidade `Ed25519` persistente no cofre local (`unattended_store.py`) eliminando `409 Conflict` na troca de senha, `/p2p/unregister` síncrono (`1,2 s`), encerramento de sessão receptora em `closeEvent` (`3x PEER_BYE` + `POST /p2p/peer_bye`), heartbeat AEAD `DAV_HB1` (`1,5 s`), `idle_timeout` de `6,0 s` e supressão de `TELEMETRY-TX` com `0` quadros.
- **Presença passiva sob demanda com transferência Zero-Gap (`presence_agent.py`, `service.py`):** Substituição do subprocesso ocioso de vídeo por `UnattendedPresenceAgent` em `select(0,25 s)` protegida por `StatelessCookieManager` (`DAV_P2P_CK01`), sonda direta autenticada `DAV_SALT_REQ1` (`5 req/min/IP` sem ecoar `host_id`) e duplicação do descritor UDP aberto via `multiprocessing.reduction` ao despertar o `DAV-Sender-Engine` sem fechar a porta NAT/STUN.
- **Sinalização TLS 1.3, Binary WebSocket Relay (`wss://`) e anti-downgrade (`signaling_client.py`, `http_tunnel_relay.py`, `dav_rendezvous.py` v3.6.0, `blind_relay.py`):** Endpoint padrão HTTPS em `dav-handshake.mono-tech-sistemas.com.br` com credenciais em cabeçalhos HTTP e SNI explícito sobre NAT64; WebSocket binário RFC 6455 (`TCP_NODELAY=1`, 0% Base64, fila drop-oldest de `96` pacotes) como modo primário sobre TCP/TLS com fallback SSE+POST; envelope `DAV_RLY3` (`29 B` + `ReplayWindow(256)`), exigência estrita de protocolo `>= 5.4` em modo não supervisionado (`HTTP 426` para `< 5.4`) e isolamento por perna para clientes legados `5.3.x` em modo efêmero (com aviso no `HostApprovalDialog`).
- **Criptografia de data plane, MTU RFC 8200 e observabilidade SDE v2.0 (`crypto_pake.py`, `packetizer.py`, `data_plane.py`, `dualstack.py`, `dav_sde_exporter.py`):** `_CipherEpoch` imutável lock-free por quadro com rotação X25519+HKDF (`DAV_RK1O`/`DAV_RK1A`, janela de coexistência de `5 s`), `ReplayWindow(1024)` em vídeo/FEC, `DAV_PLI1` autenticado via AEAD com cooldown de `200 ms`, MTU `1150 B` em Relay/IPv6 (`<= 1275 B` no fio), proteção HTTP anti-smuggling (`HTTP 413`/`431` + `Connection: close`) e exportação híbrida de saúde e anomalias de segurança para o Hub **SDE v2.0**.

### Acesso não supervisionado por senha do host, segundo plano na bandeja e Registro de Funções (`remote_desktop`, `stream_engine`, `transport_p2p`, `ui`)
- **Cofre local e derivação zero-knowledge (`unattended_store.py`):** Novo identificador fixo de 9 dígitos por máquina (`host_id`), proteção da credencial por DPAPI (`CryptProtectData` + `CRYPTPROTECT_UI_FORBIDDEN`) no Windows e AEAD `ChaCha20Poly1305` vinculado ao `/etc/machine-id` (`0600`) no Linux, com derivação `Scrypt` (`n=16384, r=8, p=1`) de senha -> chave PAKE e `owner_proof` HMAC-SHA256 contra sequestro de ID no Rendezvous.
- **Standby com carga zero de captura e até 4 usuários simultâneos (`subprocess_sender.py`, `receiver_worker.py`, `dav_rendezvous.py` v3.4.0):** Adiado o início do capturador WGC / PipeWire / MSS e áudio WASAPI / PipeWire até a confirmação do primeiro cliente autenticado por PAKE (`0% GPU` em standby), adicionado encerramento limpo via `WsMsgType.PEER_BYE = 0x7E`, promoção automática de peer secundário, bloqueio rígido de `allow_shell` e elevação UAC/Polkit dinâmica em sessões não supervisionadas, heartbeat automático (`UNATTENDED_TTL_SEC = 900`) e sonda direta `MAGIC_SALT_REQ`/`RSP` para links LAN/IPv6.
- **Bandeja do sistema e inicialização automática multi-SO (`main_window.py`, `autostart.py`, `gui_app.py`):** Ícone na bandeja via `QSystemTrayIcon` + KDE SNI, flag `--tray` sujeita à existência de credencial configurada (mantendo `--auto-send` bloqueado em binários empacotados), registro no Windows (`HKCU\...\Run\DA-V`) e XDG (`~/.config/autostart/dav-tray.desktop` com `X-KDE-autostart-after=panel`).
- **Registro de Funções e Auditoria JSONL (`function_registry.py`, `troubleshoot_view.py`, `sheets.py`):** Nova seção de configuração na aba Sistema (`SettingsSheet`) e painel consolidado em `StatsSheet -> Registros` com *Log de Sessão*, *Auditoria (JSONL)* (`SecurityAuditLog.read_recent`) e *Registro de Funções* em tempo real para Windows e Linux.

### Compatibilidade expandida Linux (Arch Linux Kernel 7.2+ / KDE Plasma 6) e instalador Windows unificado
- **Portal Wayland persistente e `/dev/uinput` em uma autorização (`linux_platform.py`, `wayland_portal.py`, `capturer.py`):** Suporte a `persist_mode=2` com `restore_token` (`~/.local/share/dav/wayland_portal_restore.json`), backend prioritário PipeWire `pw-record` / `pw-cat`, detecção unificada de firewall (`firewalld`, `ufw`, `nftables`), instalação opcional nativa via `packaging/arch/PKGBUILD` e remoção de bibliotecas `libstdc++`/`libgcc_s` conflitantes do bundle PyInstaller.
- **Instalador Windows com ViGEmBus em UAC único (`dav_installer_win.py`):** Integração da verificação SHA-256 e instalação silenciosa do `ViGEmBusSetup_x64.msi` junto às regras de Firewall privado em uma única solicitação UAC.

---

## [5.3.0] — 2026-12-02

### Blindagem criptográfica fail-closed e proteção de credenciais (`transport_p2p`)
- **Bloqueio total de downgrade AEAD (`packetizer.py` e `data_plane.py`):** `unpack_and_decrypt()` passa a exigir obrigatoriamente `FLAG_AEAD` e tag ChaCha20-Poly1305 válida sempre que uma cifra AEAD estiver presente (rejeitando `flags = 0` e XOR legado); `DataPlaneSender` rejeita `PT_INPUT` e `PT_WORKSPACE` antes de `pake.confirmed == True`.
- **Eliminação da quebra offline do PIN, CSPRNG, SAS e lockout (`crypto_pake.py`):** Removido o `pin_tag(pin)` sem salt (substituído pela tag constante de protocolo `b"DAV5"`), adicionada derivação de código de verificação visual **SAS** de 6 caracteres (`XXX-XXX`), gerador criptográfico `generate_secure_pin()` via `secrets` e bloqueio automático (`PakeRateLimiter` + lockout após 5 `ACK2` inválidos), além da remoção de sondas legadas não autenticadas (`MAGIC_PLI`, `MAGIC_SYN`/`MAGIC_ACK`) no motor de transmissão.
- **Sanitização do LAN Beacon (`lan_beacon.py` e `sheets.py`):** Removido completamente o campo `"pin"` dos pacotes UDP `9005` (`BEACON`, `PING`, `PONG`), desativada a varredura `/24` automática ao abrir o aplicativo e adicionado controle explícito na aba Sistema para ligar ou desligar a descoberta LAN.

### Soberania do Host e proteção anti-RAT (`remote_desktop`, `stream_engine` e `src/ui/glass/`)
- **Consentimento interativo obrigatório e banner persistente (`security_ui.py` e `main_window.py`):** Novo modal `HostApprovalDialog` exibindo dispositivo, origem/rota, código SAS e auto-recusa fail-closed em 30 segundos (nenhum quadro de vídeo, áudio ou entrada remota trafega antes da aprovação explícita), acompanhado do banner flutuante sempre visível `HostSessionBanner` (`WindowStaysOnTopHint`) com emblemas de permissões ativas e botões de revogação/encerramento em 1 clique.
- **Isolamento de `SecurityGate` por peer e política anti-RAT (`security_gate.py`, `subprocess_sender.py` e `sender_worker.py`):** Cada peer adicional (`_extra_peers`) recebe seu próprio `SecurityGate` isolado (jamais herda mouse/teclado, clipboard, arquivos, shell ou admin do peer primário); terminal remoto oculto (`PtyShellManager`) desativado por padrão e bloqueado sob privilégio Admin; removida a elevação automática de UAC ao ativar o Modo Interativo; adicionada prioridade física do Host (`notify_local_host_activity`), encerramento automático do broker elevado no Panic Switch (`Ctrl+Alt+Shift+Esc`) e trilha local de auditoria `SecurityAuditLog`.
- **Bloqueio de vetores headless e hardening de links `dav://` (`gui_app.py`, `dav_sender_worker.py`, `dav_installer_win.py` e `dav_setup.iss`):** Bloqueado `--auto-send` em binários empacotados, restrita a execução CLI de `dav_sender_worker.py` a loopback (`127.0.0.1`/`::1`), removido o PIN padrão fixo `"777-888"`, migrado o registro do protocolo para `--uri "%1"` com validação estrita e confirmação modal `UriConnectConfirmDialog`.

### Servidor Rendezvous v3.3, Auto-Updater verificado, sandbox de arquivos e firewall
- **Rendezvous e Blind Relay autenticados (`dav_rendezvous.py` v3.3.0, `blind_relay.py`, `http_tunnel_relay.py` e `signaling_client.py`):** Novo envelope UDP autenticado `DAV_RLY2` e cabeçalho HTTP `X-DAV-Relay-Token` com tokens por papel (`sender_relay_token` / `receiver_relay_token`), proteção contra sobrescrita de PIN (`409 Conflict`), rate-limit anti-enumeração por IP em `/p2p/resolve` (`429 Too Many Requests`), confiança em `X-Real-IP` restrita ao proxy loopback, endpoint `POST /p2p/unregister`, remoção de `Access-Control-Allow-Origin: *` e anonimização de PINs nos logs do servidor (`pin_id`).
- **Supply-chain do Auto-Updater e ViGEmBus (`auto_installer.py`, `update_checker.py`, `gamepad_virtual_hub.py` e `release.yml`):** Exigência de HTTPS + allowlist oficial do GitHub (inclusive em redirecionamentos), sanitização anti-traversal, diretório temporário privado (`0o700`), verificação obrigatória de SHA-256 contra `SHA256SUMS.txt` (gerado automaticamente no pipeline de release) e verificação SHA-256 pinada do `ViGEmBusSetup_x64.msi` antes de acionar UAC.
- **Transferência P2P de arquivos em disco, firewall privado e privacidade de logs (`workspace_agent.py`, `diagnostic_packager.py`, `elevation.py` e `setup_firewall.ps1`):** Recepção de arquivos em streaming direto para disco com teto de concorrência (`3`), guarda anti-symlink e quarentena automática (`.bloqueado`) para extensões executáveis/scripts; regras de Windows Firewall escopadas a `profile=private` e ao executável `DA-V.exe`; guarda Zip-Slip no instalador Windows; pasta privada com ACL para o token do broker elevado; redação automática de PINs, tokens e URIs no `DiagnosticPackager`.

---

## [5.2.0] — 2026-11-26

### Suporte nativo Dual-Stack IPv6 e hosts IPv6-Only (`src/dav/modules/transport_p2p/dualstack.py`)
- **Socket único Dual-Stack (`AF_INET6` + `IPV6_V6ONLY=0` em `[::]`):** Todos os sockets de mídia (`TransportService`, `SenderTransportEndpoint`, `find_available_port`) e o servidor `dav_rendezvous.py` (v3.2.0) passam a aceitar tráfego IPv6 nativo e IPv4 mapeado (`::ffff:x.x.x.x`) no mesmo descritor, com normalização canônica (`normalize_recv_addr`) e ajuste automático de MTU para `1180 B` em rotas IPv6 (`<= 1280 B` RFC 8200).
- **Descoberta STUN RFC 5389 IPv6 (`0x02`), síntese NAT64 (RFC 7050) e URI direta IPv6:** `signaling_client.py` e `stun.py` passam a decodificar `XOR-MAPPED-ADDRESS` de 128 bits (`family == 0x02`), priorizar candidatos IPv6 Global Unicast (`2000::/3`, sem CGNAT) acima de WAN IPv4, sintetizar rotas NAT64 via `ipv4only.arpa` para clientes IPv6-only atrás de NAT64 e aceitar `dav://[ipv6]:porta/PIN`, `[ipv6]:porta`, literais IPv6 puros e registros DNS `AAAA` na interface (`views.py`, `sheets.py` e `main_window.py`), além do botão **Copiar Link Direto IPv6** no Modo Transmissor.
- **Blind Relay Cross-Family (`IPv4 <-> IPv6`) e HTTP-Stream/WebSocket (`80/443`):** Adicionado `HttpTunnelRelayClient` (`http_tunnel_relay.py`) e endpoints `/p2p/relay_stream` (`X-Accel-Buffering: no`), `/p2p/relay_push` (keep-alive em lotes binários) e `/p2p/ws_relay` (RFC 6455 stdlib) em `dav_rendezvous.py` com acionamento automático em `1,70 s` quando o UDP `8768` estiver bloqueado por firewalls institucionais, acompanhado do guia operacional `deploy/DEPLOY_VPS_ORACLE.md`.

### Eliminação do loop de re-pareamento e pipeline Zero-Ghosting H.264
- **Correção da regressão de `1,2 s` em `signaling_client.py` e blindagem PAKE:** Janela de deduplicação elevada para `60 s` contra servidores Rendezvous legados sem `since_index`, idempotência de `PAIR_PEER` em `subprocess_sender.py` e `sender_worker.py`, e rejeição de `MAGIC_PAKE_SYN` espúrio durante sessões AEAD ativas (`< 4,0 s`) em `crypto_pake.py`.
- **Block-RS FEC (`algo = 2`) para Mega-IDRs (`fec_engine.py` e `data_plane.py`):** Quadros-chave acima de `200` fragmentos (até `4096`) são particionados em sub-blocos contíguos de `160` shards com paridade Cauchy Reed-Solomon `GF(2^8)` independente por sub-bloco, eliminando o teto silencioso de `255` que deixava Mega-IDRs sem proteção FEC.
- **Gate Zero-Ghosting ponta a ponta e trava de cadência WGC:** Removido o abandono sujo de `450 ms` em `ReceiverWorker`, adicionado `WsMsgType.PLI_REQ = 0x0E` autenticado, inspeção de `frame.is_corrupt` + `flush()` em `VideoDecoder`, modo *fast-catchup* preservando o DPB sem descarte silencioso de P-frames em `DecodeWorker` (`bridge.py` + `main_window.py`) e remoção de `GAMEPAD_STATE` de `input_wake_evt` com piso `0.96 * frame_interval` (eliminando picos de `99 FPS / 21,8 Mbps`).

### ViGEm pré-compilado versionado no Git e build Windows zero-travamento (`universal_input` + CI)
- **Adaptador nativo `ctypes` (`vigem_ctypes.py`) sobre `ViGEmClient.dll` pré-compilado:** Versionados `third_party/vigem/x64/ViGEmClient.dll` (`130 KB`, MIT) e `third_party/vigem/install/x64/ViGEmBusSetup_x64.msi` (`856 KB`) com exceção explícita em `.gitignore`, removendo `vgamepad` de `requirements.txt` (eliminando travamentos >2h no GitHub Actions) e restaurando emulação real Xbox 360 + DualShock 4 em 100% dos instaladores oficiais Windows.

---

## [5.1.0] — 2026-11-24

### Universalizador de entradas de teclado e controles (`src/dav/modules/universal_input/`)
- **11ª fatia vertical no MonoTech Core Kernel (`IUniversalInputService`):** Novo domínio puro isento de acoplamento com UI contendo tradutor semântico de teclado (`keyboard_translator.py`), normalizador heurístico de gamepads (`gamepad_normalizer.py`), capturador multi-backend com vibração local (`gamepad_capturer.py`) e barramento de controles virtuais no Host (`gamepad_virtual_hub.py`).
- **Tradução fiel ao teclado do cliente conectado (`EvType.KEY_UNICODE = 10`):** Habilitada composição nativa de *dead keys* (`WA_InputMethodEnabled` + `inputMethodEvent` em `VideoCanvasWidget`) e tradução automática de símbolos do layout do cliente (`~`, `~/`, `ã`, `õ`, `ç`, `/`, `?`, `\`, `|`, `'`, `"` e combinações `AltGr`), reproduzidos de forma determinística no Host via `SendInput(KEYEVENTF_UNICODE)` UTF-16LE no Windows, `NotifyKeyboardKeysym` no Wayland XDG Portal, `XChangeKeyboardMapping` em X11 e sequências XKB em `/dev/uinput` no Linux, preservando `KEY_DOWN/KEY_UP` HID para jogos (`WASD`) e atalhos (`Ctrl+~`, `Ctrl+C`, `Alt+Tab`).
- **Suporte universal a DualShock 4, DualSense, Xbox, Switch Pro e Gamepads Genéricos (`EvType.GAMEPAD_STATE = 11`):** Leitura unificada via `SDL2` (`SDL_GameController` + `SDL_Joystick` + `SDL_Haptic` + HIDAPI PS4/PS5 Rumble) com contingência nativa `XInput`/`WinMM` no Windows e `evdev` (`FF_RUMBLE`) no Linux, empacotada nos exatos 24 bytes de `PT_INPUT` sem alterar o protocolo de rede.
- **Múltiplos controles simultâneos via acessos P2P concorrentes (`VirtualGamepadHub`):** Suporte a até 4 pares P2P autenticados simultaneamente no mesmo PIN (`dav_rendezvous.py`, `signaling_client.py` e roteamento por nonce CPace no `stream_engine`) e até 8 slots de controles virtuais no Host (`VDS4Gamepad` para DualShock 4/DualSense e `VX360Gamepad` para Xbox/Genéricos via `ViGEmBus` no Windows; `/dev/uinput` com recepção `EV_FF` no Linux).
- **Botão flutuante de controles (`ZONE_GAMEPAD`) e Testador de Controles com vibração remota:** Novo botão vetorial de ativar/desativar controles em `VideoOverlayControls` ao lado do botão de mouse, além do painel `GamepadTesterWidget` (aba `Controles` da `StatsSheet`), cujo botão **Testar Controle (Vibrar Cliente)** dispara pulso bimotor (`WsMsgType.GAMEPAD_RUMBLE`) que vibra fisicamente o controle do cliente remoto e exibe confirmação em tempo real (`GAMEPAD_RUMBLE_ACK` com nome do dispositivo e RTT).

### Recuperação e blindagem da transmissão de áudio (`src/dav/modules/audio/` e `src/ui/audio_sink.py`)
- **Preservação do decodificador Opus entre reconexões e troca de modo:** Corrigida falha em que `DesktopAudioPlayer.stop()` destruía permanentemente `OpusAudioDecoder._codec_ctx = None`; adicionados `OpusAudioDecoder.ensure_open()` e `AudioJitterAsrcBuffer.reset()`.
- **Cadência contínua de quadros de áudio TX e reconexão automática WASAPI / PipeWire:** Removido descarte de quadros silenciosos em `_audio_tx_worker` que desalinhava `frame_id` no buffer ASRC, adicionada reconexão automática contra `AUDCLNT_E_DEVICE_INVALIDATED` (prompts UAC e troca de fone/HDMI), decodificação universal PCM `int16`/`int24`/`int32`/`float32` + downmix 5.1/7.1, leitura não-bloqueante `--raw` com injeção de silêncio em `LinuxPipeWireAudioCapturer` e negociação automática `Int16`/`Float32` + *hot-plug* em `QAudioSink`.

---

## [5.0.0] — 2026-11-24

### Módulo completo de compartilhamento de área de trabalho (`src/dav/modules/remote_desktop/`)
- **10ª fatia vertical no MonoTech Core Kernel:** Implementação completa de controle remoto bidirecional e espaço de trabalho compartilhado (`protocol.py`, `keymap.py`, `security_gate.py`, `injector_base.py`, `injector_win32.py`, `injector_linux.py`, `elevation.py`, `workspace_agent.py`, `service.py`, `manifest.py`), preservando a arquitetura P2P Single-Socket com PAKE CPace-X25519 + ChaCha20-Poly1305 AEAD sobre LAN Direto, WAN STUN e CGNAT Blind Relay (`DAV_RLY1`).
- **Canal de entrada sub-milissegundo (`PT_INPUT = 0x04`) e meta Input-to-Photon <= 15 ms:** Pacote compacto de 24 bytes (`!BBBBiiIQ`) sem bloqueio *Head-of-Line*, envio redundante `2x` para transições críticas (cliques/teclas), remoção do `sleep(0.05)` no loop reverso (`select(..., 0.002)` + `input_wake_evt` + DSCP EF `IP_TOS=0xB8`), coalescência de ponteiro a `250 Hz` no receptor e injeção nativa (`user32.SendInput` 40B no Windows; cascata `/dev/uinput`, XDG `RemoteDesktop` Portal e `libXtst.so.6` no Linux).
- **Segurança Zero-Trust, Switch de Modo Interativo e Broker Administrativo (UAC / Polkit):** Sessões iniciam em modo *Somente Visualização* por padrão, com `GlassToggleSwitch` de **Transmissão Interativa** no `SenderHomePage`, revogação de emergência `Ctrl+Alt+Shift+Esc`, `StuckKeyWatchdog` (soltura automática em perda de foco ou timeout de 350 ms) e micro-broker isolado (`--elevated-input-broker`, autenticado via HMAC-SHA256) acionado sob demanda por UAC (`ShellExecuteW("runas")`) no Windows e Polkit (`pkexec`) no Linux.
- **Canal confiável de área de trabalho (`PT_WORKSPACE = 0x05`) e telemetria TUPÃ:** Sincronização bidirecional de Clipboard deduplicada por SHA-256, transferência P2P de arquivos por *Drag & Drop* com verificação SHA-256 e proteção contra *path traversal*, terminal remoto persistente estilo LTSP (`PtyShellManager` + aba `Terminal` na `StatsSheet`) e nova sonda `TupaInputLatencyProbe` no `TupaView`.

### Redesign Glassmorphism dos instaladores e automação Linux
- **Design System Glassmorphism unificado nos instaladores (`src/ui/glass/installer_shell.py`):** Novo `DavGlassInstallerDialog` compartilhado por `scripts/dav_installer_win.py` e `scripts/dav_installer_linux.py` com gradiente atmosférico, `GlassCard(dark=True)`, Stepper lateral em pílula neon, ícones vetoriais sombreados, estilo `Fusion` + paleta escura (`apply_glass_app_theme`) imune a temas claros de sistema (GNOME Adwaita).
- **Desempacotador e assistente Linux (`install_linux.sh`):** Script shell automatizado que detecta pacotes locais ou diretório já desempacotado, valida dependências gráficas X11/Wayland/PipeWire, atualiza `~/.local/share/dav` de forma limpa e abre o instalador gráfico Glassmorphism.

---

## [4.9.0] — 2026-11-18

### Governança Jurídica, Licenciamento GNU AGPLv3 + Seção 7 (NOTICE) e Compliance
- **Instituição da Licença GNU AGPLv3 com Termos Adicionais da Seção 7 (`AGPL-3.0-or-later`):** Substituição da licença anterior pelo texto oficial da **GNU Affero General Public License v3.0** suplementado pelas alíneas **7(b) a 7(e)** e **Seção 5(d)** (`LICENSE` e `NOTICE`), tornando juridicamente obrigatória a preservação do arquivo `NOTICE` e da atribuição autoral a **Dante Ferraz (MonoTech)** na interface gráfica e em qualquer redistribuição ou serviço em rede.
- **Compliance Integral de Componentes de Terceiros e Marca:** Adicionados `NOTICE`, `TRADEMARK.md`, `THIRD_PARTY_LICENSES.md`, `LICENSES/` (`AGPL-3.0.txt`, `GPL-3.0.txt`, `LGPL-3.0.txt`), `third_party/kcp/LICENSE` e cabeçalhos padronizados SPDX em todos os módulos Python e C/C++ autorais; atualizado o diálogo *"Sobre o Autor & Tecnologias"* (`AuthorShowcaseDialog`) com abas dedicadas ao `NOTICE` obrigatório e às licenças de terceiros (`PySide6/Qt6`, `FFmpeg`, `x264/x265`, `KCP`, `OpenSSL 3`).
- **Ícone Oficial Glassmorphism Multiplataforma:** Novo ícone multirresolução (`installer/dav_icon.ico` no padrão Win32 `BMP/DIB + PNG` e `installer/dav_icon.png`) integrado ao aplicativo e aos atalhos de Área de Trabalho/Menu em Windows e Linux com invalidação automática de cache de ícones do Shell.

### Experiência do Usuário (UX), Sombreamento e Navegação Resiliente
- **Controles Vetoriais Flutuantes na Transmissão (`VideoOverlayControls`):** Adicionados botões de **Ativar/Desativar Áudio** (`draw_speaker`) e **Tela Cheia** (`draw_fullscreen_corners`) no canto inferior direito com sombreamento projetado e sincronização bidirecional com `SettingsSheet.chk_audio_rx`, `chk_audio_tx`, `DesktopAudioPlayer`, `StreamEngineService.set_sender_audio_muted` e eventos de janela (`F11` / `Esc`).
- **Sombreamento (`Drop-Shadow`) Vetorial e Tipográfico:** Adicionados tokens de sombra (`tokens.py`) e camada dupla de sombra suave em todos os ícones vetoriais (`icons.py`) e textos (`paint_shadowed_text` em `paint.py`, aplicado em `GlassLabel`, `GlassButton` e `GlassSegmented`), preservando integralmente o layout dos cards principais.
- **Correção Definitiva de Navegação (`ZONE_SWAP`) e Reinício de Transmissão:** O botão central da barra superior (`_swap_mode`) protege transmissões ativas contra interrupção acidental (`flash_warning`); `_on_target_updated` preserva `txt_send_ip` e `spn_send_port` após pareamento P2P para garantir descoberta STUN e registro limpo no reinício; adicionado `_sender_session_epoch` em `_bg_register_sender` e `join(timeout=0.8)` após `terminate()` em `StreamEngineService.stop()`.

### Motor Salsify / SQP, Áudio Opus Low-Delay e Estabilização WAN (v4.7–v4.8)
- **Subprocesso TX Lockless & Pacing Cut-Through / Burst-Guard:** Desacoplamento de fila de áudio Opus 48 kHz + pré-empção no micro-pacer e FEC adaptado para links WAN com perda.
- **Controle SQP em 3 Zonas & BDP Imune a Bufferbloat:** Janela deslizante de RTT base (`15 s`), zona de retenção (Hold) sem serrilhado e histerese VBV segura para `libx264` e `h264_nvenc`.

---

## [4.0.0] — 2026-11-11

### Arquitetura & Modularização Completa (MonoTech Core Kernel v2.0)
- **Migração Modular em Fatias Verticais (`src/dav/`):** Refatoração integral do monólito em fatias modulares desacopladas e autônomas:
  - `src/dav/kernel/`: Núcleo funcional corporativo contendo `result.py` (`ServiceResult[T]`, `FrameDTO`, `RouteDTO`, `TelemetryDTO`), `registry.py` (`ModuleRegistry` & `ModuleManifest` com descoberta dinâmica e ciclo de vida topológico), `event_bus.py` (Barramento de eventos thread-safe não-bloqueante), `buffer_pool.py` (`L1BufferPool` com memória contígua `O(1)` e fallback seguro), `circuit_breaker.py` (Máquina de estados `CLOSED`, `OPEN`, `HALF_OPEN` para isolamento de latência e falhas de rede externa), e `config.py` (`ConfigEngine` hierárquico com suporte a `dav.toml` e variáveis de ambiente).
  - `src/dav/modules/capture/`: Fatia de captura de tela com fábrica multiplataforma (`WindowsCapturer` com WGC Direct3D / MSS, `LinuxCapturer` com Wayland PipeWire Portal / X11 sentinela anti-black-frame, e `SyntheticCapturer` para ambientes de testes e CI/CD).
  - `src/dav/modules/codec/`: Fatia de compressão e descompressão de vídeo com suporte a aceleração por hardware NVIDIA NVENC, CPU multi-core `libx264` AVX2 sliced-threads, escala e conversão de espaço de cores SIMD em passe único (`bgra -> yuv420p`), e decodificador PyAV com garantia estrita de buffers C-contíguos para qualquer resolução (ex: notebooks `1366x768`).
  - `src/dav/modules/transport_p2p/`: Fatia de rede P2P Single-Socket contendo cabeçalho binário de 32 bytes (`DAV_SSRC`), vetor criptográfico simétrico SIMD derivado do PIN, fragmentador/remontador MTU 1320 com autenticação, consulta STUN RFC 5389 sobre o mesmo socket de mídia, agregador de candidatos ICE-lite (LAN, Overlay Tailscale, WAN STUN, portas adjacentes) e tunelamento Blind Relay UDP (`DAV_RLY1`).
  - `src/dav/modules/stream_engine/`: Motor de streaming ativo desacoplado (`SenderWorker` e `ReceiverWorker`) com cadência precisa de 60/120 FPS, recuperação instantânea de quadros-chave sob demanda (PLI), chaveamento dinâmico LAN Direto / WAN P2P / Blind Relay e orquestrador de alto nível `StreamEngineService`.
  - `src/dav/modules/commercial/`: Governança autoral e módulo aberto (**MonoTech Community Edition 100% Free**): resolução até 4K UHD, 120 FPS, duração de sessão ilimitada, aceleração por hardware irrestrita, sem paywalls ou limitações artificiais, vitrine autoral oficial com atribuição canônica a **Dante Ferraz** e verificador de licenças criptográfico opcional para clusters empresariais.
  - `src/dav/modules/telemetry/`: Observabilidade de streaming em tempo real com sondas de rede baseadas no protocolo **TUPÃ** (cálculo instantâneo de jitter RFC 3550, RTT, perda de pacotes e vazão) e exportador resiliente protegido por CircuitBreaker para o Hub **SDE v2.0** na Oracle Cloud VPS.
  - `src/dav/modules/presentation/`: Diálogo interativo e modal nativo PySide6 *"Sobre o Autor & Tecnologias"* acessível via barra de navegação lateral.

### Segurança, Testes & Governança
- **Snapshot de Transição Seguro:** Criado branch `snapshot-v3.2.1-pre-modularizacao` e tag `v3.2.1-snapshot`, com preservação em arquivo comprimido (`backups/snapshot_v3.2.1_pre_modularizacao/dav_v3.2.1_source_snapshot.zip`) e inventário arquitetural detalhado (`ARCH_V3_SNAPSHOT.md`).
- **Suíte de Testes Automatizados (30/30 Passando):** 100% dos testes unitários e de integração aprovados em tempo recorde (`tests/test_kernel.py`, `tests/test_media_slices.py`, `tests/test_stream_engine.py`, `tests/test_commercial.py`, `tests/test_telemetry.py`, `tests/test_presentation.py`, `tests/test_p2p_e2e.py`, etc.).
- **Compatibilidade Regressiva Total:** Mantida integridade dos scripts de inicialização legados (`scripts/gui_app.py`, `scripts/dav_client.py`).

---

## [3.2.1] — 2026-11-06

### Corrigido
- **Renderização de Resoluções Não Múltiplas de 32 Bytes no Receptor (`1366x768`, `1600x900`, `3440x1440`):** Em resoluções cuja largura em bytes BGR24 (`width * 3`) não é divisível por 32 (como `1366 * 3 = 4098`, alinhado pelo FFmpeg/AVX2 para `linesize = 4128`), `AVFrame.to_ndarray(format="bgr24")` retornava uma visão NumPy não-contígua (`C_CONTIGUOUS = False`), disparando `BufferError: memoryview: underlying buffer is not C-contiguous` ao construir `QImage(bgr.data, ...)` em `DecodeWorker`. `HybridDecoder._convert_frame_to_bgr` e `DecodeWorker._decode_run` agora normalizam buffers não-contíguos via `np.ascontiguousarray` (operação zero-custo quando já contíguo).
- **Atualização Segura com Aplicação Aberta (`dav_installer_win.py`):** O instalador Windows encerra automaticamente instâncias anteriores de `DA-V.exe` antes de extrair os novos binários, evitando bloqueio de DLLs em uso.
- **Sincronia de Estado Conectado e Versão Empacotada:** `ViewerView` sincroniza `video_canvas.is_connected` ao conectar e o arquivo `VERSION` passa a ser embutido nos binários PyInstaller.

---

## [3.2.0] — 2026-11-06

### Adicionado
- **Captura Nativa Wayland via XDG Desktop Portal + PipeWire (`src/capture/linux_wayland_portal.py`):** Elimina a tela preta (`0.02 Mbps` / `1 KB/quadro`) sob Ubuntu GNOME e compositores Wayland (Mutter/KWin/Hyprland). O motor negocia a sessão `org.freedesktop.portal.ScreenCast` via DBus de sistema com ambiente higienizado (desacoplado do `_MEIPASS` em binários PyInstaller), herda o descritor PipeWire Unix e transmite quadros BGRx em baixa latência via GStreamer (`pipewiresrc`) com leitura em double-buffer constante a 60 FPS.
- **Sentinela Automático Anti-Tela-Preta no XWayland:** Caso o fallback X11 (`mss`) detecte quadros vazios (zeros absolutos por isolamento do compositor), comuta a quente e automaticamente para o capturador nativo PipeWire Portal.
- **Resolução Nativa sem Escala (Notebooks 1366x768):** `SenderView` e `DavMainWindow` detectam automaticamente a resolução física do monitor primário quando for menor que 1080p, evitando *upscaling* 2x via CPU e dobrando o FPS e a nitidez.
- **Escala SIMD em Passe Único no FFmpeg (`libswscale`):** `HybridEncoder` unifica o redimensionamento e a conversão de espaço de cores `bgr0 -> yuv420p` em uma única passagem C/AVX2 acelerada.
- **Multi-Core Adaptativo no `libx264`:** Escalonamento automático de threads para compressão H.264 por software (`threads=min(8, os.cpu_count())` e `sliced-threads=1`), sustentando 60 FPS em CPUs modestas.
- **HUD Dinâmico no Receptor:** Telemetria da interface com cálculo em tempo real de `KB/quadro`, rótulo `Latência Rede` e resolução do fluxo recebido, removendo strings estáticas de GPU no cliente receptor.

---

## [3.1.1] — 2026-11-06

### Corrigido
- **Instaladores Autossuficientes (Windows & Linux):** `DA-V_Instalador_Windows_x64.exe` e `DA-V_Instalador_Linux_x86_64` agora trazem embutido o pacote completo da aplicação compilada (`DA-V.exe` / `DA-V` ELF + runtime PySide6 + FFmpeg/PyAV + SIMD), extraindo-o automaticamente em `%LOCALAPPDATA%\Programs\DA-V` (Windows) e `~/.local/share/dav` (Linux). Corrige a falha em que o atalho da Área de Trabalho apontava para o diretório temporário de download sem iniciar o aplicativo.
- **Isolamento Multiprocesso em Binário Congelado:** Adicionado `multiprocessing.freeze_support()` e importação diferida de Qt em `scripts/gui_app.py`, garantindo que o subprocesso `DAV-Sender-Engine` inicie em `< 80 ms` sem reabrir janelas duplicadas.
- **Atalhos Nativos e Ícone Oficial:** Resolução dinâmica de `Desktop` e `Menu Iniciar` via `WScript.Shell.SpecialFolders` (compatível com pastas sincronizadas pelo OneDrive) e adição dos ícones oficiais `installer/dav_icon.ico` e `installer/dav_icon.png`.
- **Renderização Mermaid na Página Principal:** Padronizados conectores `sequenceDiagram` e `flowchart` no `README.md`.

---

## [3.1.0] — 2026-11-06

### Adicionado
- **STUN RFC 5389 Single-Socket:** A descoberta de IP e porta pública externa agora ocorre diretamente no mesmo descritor de arquivo (`socket`) usado pela transmissão e recepção de vídeo, preservando o mapeamento na tabela NAT do roteador e classificando empiricamente o NAT (`cone` vs `symmetric`).
- **Coleta Multi-Candidato (ICE-Lite Nativo):** Sondagem concorrente de interfaces locais físicas (`LAN`), malhas virtuais (`Overlay` `100.64.0.0/10` Tailscale/WireGuard), endpoint público STUN (`WAN`) e predição sequencial de portas adjacentes.
- **Blind Encrypted UDP Relay Real (`DAV_RLY1`):** Implementado no `RendezvousUdpGateway` (`dav_rendezvous.py`, porta `8768/udp`) encaminhamento em memória `O(1)` de datagramas já criptografados ponta a ponta quando ambos os nós operam sob CGNAT Simétrico estrito.
- **Recuperação Instantânea de Keyframe (PLI):** O Receptor solicita quadro IDR + cabeçalhos `SPS/PPS` sob demanda (`DAV_P2P_PLI`) caso ingresse no meio de uma transmissão ou sofra perda no pacote inicial de abertura do NAT.
- **Fallback Automático `libx264` Zero-Latency:** Em máquinas Linux ou Windows sem GPU NVIDIA dedicada, o `HybridEncoder` comuta automaticamente para `libx264` (`ultrafast` + `zerolatency` + `sliced-threads`) via PyAV, sem depender de OpenCV.
- **Pipeline Oficial CI/CD Multiplataforma:** Workflow GitHub Actions (`.github/workflows/release.yml`) para compilação nativa e publicação automática de artefatos Windows (`x64`) e Linux (`x86_64`) a cada tag `v*`.
- **Unidade Systemd de Produção:** Adicionado `deploy/dav-rendezvous.service` para implantação resiliente na VPS Oracle Cloud.

### Corrigido
- Eliminada divergência de protocolo binário (*split-brain*) entre Windows e Linux unificando o motor padrão multiprocesso/SIMD nos dois sistemas operacionais.
- Corrigida rejeição de pacotes de controle menores que 32 bytes no loop de recepção (`dav_client.py`) e adicionada validação estrita de versão/SSRC do cabeçalho RTP-like de 32 bytes.
- Desativado `SIO_UDP_CONNRESET` (`WinError 10054`) nos sockets UDP do Windows durante rajadas de Hole-Punching.
- Corrigido tratamento de convites `dav://connect/<PIN>` para iniciar diretamente em Modo PIN Universal em vez de `127.0.0.1`.
- Unificadas as faixas de portas nos scripts de Firewall Windows/Linux (`UDP 9000-9020`, `19000-19010` e `9005`).

---

## [3.0.0] — 2026-11-03

### Adicionado
- Pareamento instantâneo via **Server-Sent Events (SSE)** (`< 50 ms`) no servidor Rendezvous com fallback resiliente para HTTP Polling.
- Modo **Standby On-Demand** no Transmissor (0% de uso de GPU/captura enquanto aguarda pareamento).
- Instaladores gráficos nativos em tema *Dark Obsidian* para Windows (`dav_installer_win.py`) e Linux (`dav_installer_linux.py`) com associação do protocolo `dav://`.
- Portabilidade C++23 para GCC 15 no Ubuntu 26.04 LTS (`libdav_core.so` e `dav_daemon`).

---

## [1.0.0] — 2026-09-15

### Adicionado
- Captura nativa Windows Graphics Capture (WGC Direct3D), DXGI Desktop Duplication e X11 MIT-SHM.
- Codificação de hardware NVIDIA NVENC (`p1` Ultra-Low Latency) a 1080p 60 FPS cravados.
- Interface Desktop modular em PySide6 com telemetria TUPÃ em tempo real e descoberta automática LAN Beacon.

