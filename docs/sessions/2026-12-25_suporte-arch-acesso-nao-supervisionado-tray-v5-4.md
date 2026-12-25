---
doc_type: session-report
diataxis_quadrant: explanation
project: "DA-V"
session_date: 2026-12-25
main_line: "Compatibilidade Arch Linux Kernel 7.2, acesso nao supervisionado, bandeja multi-SO e release test-build v5.4.0"
author: "Dante Ferraz"
status: "verified"
related_adrs: []
related_commits: []
---

# Relatório de sessão — 2026-12-25: compatibilidade Arch Linux 7.2, acesso não supervisionado e release test-build v5.4.0

## Resumo executivo

Esta sessão consolidou o suporte nativo do **DA-V v5.4.0** para distribuições **Arch Linux (Kernel 7.2+, KDE Plasma 6, Python 3.14 e GCC 15/16)** e implementou em paridade **Windows 10/11 e Linux** o modo de **acesso não supervisionado por ID fixo e senha do host** (`Scrypt` + `CPace-X25519 PAKE`), execução em segundo plano na bandeja (`--tray`) com espera em *standby* de 0% de captura até a autenticação de clientes, controle de até 4 pares simultâneos com desconexão via `WsMsgType.PEER_BYE`, **Registro de Funções** e leitura da trilha de auditoria JSONL. Ao término do ciclo, o microserviço `dav_rendezvous.py` (`v3.4.0`) foi atualizado na VPS Oracle Cloud e os pacotes instaláveis Windows e Linux `v5.4.0` foram compilados e validados.

## Requisitos e objetivos endereçados

- **OBJ-01:** Expandir compatibilidade Linux para Arch Kernel 7.2+ e KDE Plasma 6 com no máximo 1 autorização de ambiente (`persist_mode=2` + `restore_token`, regra `udev` em `/dev/uinput`, backend prioritário PipeWire e suporte a `firewalld`/`ufw`/`nftables` + `packaging/arch/PKGBUILD`).
- **OBJ-02:** Implementar acesso remoto não supervisionado por ID fixo (`XXX-XXX-XXX`) e senha protegida no sistema local (`DPAPI` no Windows; AEAD `ChaCha20Poly1305` vinculado ao `machine-id` com permissão `0600` no Linux), preservando bloqueio permanente de `allow_shell` e elevação dinâmica UAC/Polkit.
- **OBJ-03:** Implementar execução na bandeja do sistema (`QSystemTrayIcon` + KDE SNI), inicialização automática em `--tray` (`HKCU\...\Run` no Windows e `~/.config/autostart/dav-tray.desktop` no Linux), *standby* sem captura ativa antes do primeiro cliente e retorno automático ao *standby* via `PEER_BYE` ou promoção de par adicional.
- **OBJ-04:** Expor o **Registro de Funções**, diagnóstico multi-SO (`ViGEmBus`/DPAPI e `/dev/uinput`/Wayland token) e auditoria JSONL em `SettingsSheet` e `StatsSheet -> Registros`, além de incorporar instalação silenciosa verificada por SHA-256 do `ViGEmBus` em UAC único no instalador Windows.

## Alterações realizadas por artefato

| Arquivo | Ação | Camada / Bloco C4 | Descrição objetiva da alteração |
| :--- | :--- | :--- | :--- |
| `src/dav/kernel/linux_platform.py` | Criado | Kernel / Plataforma | Detecção de distro/compositor KDE Plasma 6, diagnóstico `/dev/uinput`, multi-firewall e CLI `--apply-host-setup`. |
| `src/dav/modules/remote_desktop/unattended_store.py` | Criado | Remote Desktop / Segurança | Cofre local para ID fixo, derivação Scrypt (`MIN_UNATTENDED_PASSWORD_LEN = 8`), `owner_proof` HMAC-SHA256, selagem DPAPI/AEAD e `sanitize_unattended_permissions()` compatível com dict e `WorkspacePermissions`. |
| `src/dav/modules/remote_desktop/autostart.py` | Criado | Remote Desktop / Sistema | Registro `--tray` no Registro do Windows e entrada XDG `dav-tray.desktop` com `X-KDE-autostart-after=panel`. |
| `src/dav/modules/remote_desktop/function_registry.py` | Criado | Remote Desktop / Diagnóstico | Catálogo de funções ativas, leitura do `ModuleRegistry` e diagnóstico `collect_platform_readiness()`. |
| `src/dav/modules/capture/wayland_portal.py` | Modificado | Capture / Linux | `persist_mode=2`, salvamento atômico `0600` de `restore_token` e pré-autorização 1x para Wayland. |
| `src/dav/modules/audio/capturer.py` | Modificado | Audio / Linux | Preferência nativa por `pw-record` / `pw-cat` quando socket PulseAudio estiver ausente. |
| `src/dav/modules/stream_engine/sender_worker.py` | Modificado | Stream Engine / Host | Captura sob demanda em *standby*, desconexão `PEER_BYE` com `remaining_peers` e snapshot `list(self._extra_peers.values())`. |
| `src/dav/modules/stream_engine/subprocess_sender.py` | Modificado | Stream Engine / Host | Paridade de *standby* 0%, `UNATTENDED_PEER_CONNECTED`, `PEER_DISCONNECTED` e iteração concorrente segura em `_extra_peers`. |
| `src/dav/modules/stream_engine/receiver_worker.py` | Modificado | Stream Engine / Cliente | Envio de `WsMsgType.PEER_BYE` no encerramento de sessão. |
| `src/signaling/server/dav_rendezvous.py` | Modificado | Signaling / Cloud | Versão `3.4.0` com `UNATTENDED_TTL_SEC = 900`, `owner_proof` (`409 Conflict`), `/p2p/heartbeat` e cursor `since_index`. |
| `src/dav/modules/transport_p2p/signaling_client.py` | Modificado | Transport P2P / Sinalização | Suporte a `mode="unattended"`, `owner_proof`, `auth_salt` e thread de heartbeat automático. |
| `src/dav/modules/transport_p2p/data_plane.py` | Modificado | Transport P2P / Data Plane | Sonda UDP `MAGIC_SALT_REQ`/`MAGIC_SALT_RSP` (`query_direct_endpoint_mode()`) para conexões LAN/IPv6 diretas. |
| `src/dav/modules/remote_desktop/security_gate.py` | Modificado | Remote Desktop / Segurança | Leitor `SecurityAuditLog.read_recent()` e permissão de controle `WsMsgType.PEER_BYE`. |
| `src/ui/qt_compat.py` | Modificado | UI / Compatibilidade | Exportação de `QAction`, `QMenu`, `QStyle` e `QSystemTrayIcon` em PySide6 e PyQt6. |
| `src/ui/glass/security_ui.py` | Modificado | UI / Glass Segurança | Diálogos modais `UnattendedConfigDialog` (área rolável, `MIN_UNATTENDED_PASSWORD_LEN`, Enter padrão) e `UnattendedPasswordPromptDialog` sem emojis. |
| `src/ui/glass/sheets.py` | Modificado | UI / Configurações | Grupo de acesso não supervisionado, bandeja e autostart em `SettingsSheet`. |
| `src/ui/views/troubleshoot_view.py` | Modificado | UI / Registros | Subvisões *Log de Sessão*, *Auditoria (JSONL)* e *Registro de Funções* com parsing de `ts_utc` e `details`. |
| `src/ui/main_window.py` | Modificado | UI / Shell Principal | Ícone de bandeja com retentativa (`_ensure_tray_icon`), `closeEvent` reversível para *standby*, alerta explícito em erro de escrita e prompt de senha no receptor. |
| `scripts/gui_app.py` | Modificado | CLI / Entrypoint | Flag `--tray` condicionada à existência de credencial configurada (fail-closed) e `--apply-linux-setup`. |
| `scripts/dav_installer_win.py` | Modificado | Instalador / Windows | Verificação SHA-256 e instalação silenciosa do `ViGEmBusSetup_x64.msi` no fluxo UAC único via `-EncodedCommand`. |
| `packaging/arch/PKGBUILD` | Criado | Empacotamento / Arch | Receita nativa Arch Linux com `dav.install`, módulo `uinput`, regra `udev` e atalho desktop. |
| `scripts/build_linux_bundle.sh` | Modificado | Build / Linux | Inclusão de módulos v5.4.0, diretório `packaging/` no tarball e remoção de `libstdc++`/`libgcc_s` conflitantes. |
| `scripts/build_windows.ps1` | Modificado | Build / Windows | Inclusão explícita de módulos de acesso não supervisionado e UI no empacotamento PyInstaller. |
| `tests/test_arch_linux_compat.py` | Criado | Testes / Arch Linux | Regressão de detecção de distro, KDE Plasma 6, `/dev/uinput`, `pkexec`, firewall e PipeWire. |
| `tests/test_unattended_and_registry.py` | Criado | Testes / v5.4.0 | Regressão de Scrypt/DPAPI/AEAD, autostart Windows/Linux, Registro de Funções, Rendezvous v3.4, E2E multi-peer e GUI headless. |

## Decisões arquiteturais e justificativas

- **Standby com atraso na abertura do capturador e autenticação zero-knowledge:** Manter o socket UDP ativo aguardando clientes e atrasar `capturer.start()` / áudio até o primeiro par confirmar `CPace-X25519 PAKE` evita consumo de GPU em *idle* e elimina o tráfego da senha em texto claro pela rede ou pelo Rendezvous. A alternativa de iniciar captura contínua com descarte de quadros foi descartada por manter carga permanente de WGC/PipeWire em segundo plano.
- **Uso de `owner_proof` separado da chave PAKE no Rendezvous:** Armazenar um resumo HMAC-SHA256 independente no Rendezvous impede sequestro (`409 Conflict`) de ID fixo por terceiros sem expor material suficiente para ataque offline contra a chave de sessão.

## Evidências de verificação e testes

- **Suíte completa no Windows (`Python 3.13.2`, `QT_QPA_PLATFORM=offscreen DAV_HEADLESS_SYNTHETIC=1`):**
  - `py -3.13 -m pytest tests/ -v --tb=short`
  - **Resultado observado:** 136 aprovados, 1 pulado (específico de leitura `kxkbrc` no Linux) após as correções finais de runtime e testes; validação final pós-edição em `/p2p/health` executada antes do commit e publicação.
- **Suíte completa no WSL2 Linux (`Ubuntu 24.04`, `Python 3.12.3`):**
  - `bash -n` nos scripts `.sh` e `QT_QPA_PLATFORM=offscreen DAV_HEADLESS_SYNTHETIC=1 PYTHONPATH=. /home/ante/dav_build_linux/.venv_rel/bin/python -m pytest tests/ -v --tb=short`
  - **Resultado observado:** 136 aprovados, 1 pulado (específico de `winreg` Windows), `tests/test_p2p_e2e.py` (3/3 cenários) e `scripts/gui_app.py --self-check` retornando `DAV_SELF_CHECK_OK`.
- **Compilação e auto-teste dos binários `v5.4.0`:**
  - `scripts/build_windows.ps1` gerou `DA-V_Instalador_Windows_x64.exe`, `DA-V_v5.4.0_Windows_x64_Portable.zip` e `dav_core.dll` com `--self-check` retornando código de saída 0.
  - Compilação no WSL2 gerou `DA-V_Instalador_Linux_x86_64`, `DA-V_v5.4.0_Linux_x86_64.tar.gz` e `libdav_core.so` (`NVENC=ON`) com `--self-check` retornando código de saída 0.

## Estado da infraestrutura e serviços

| Serviço / Nó | Alvo lógico | Estado observado | Observações |
| :--- | :--- | :--- | :--- |
| `dav-rendezvous.service` | `129.148.26.150` (`8765/tcp`, `8768/udp`) | Online | Atualizado para `v3.4.0` com SHA-256 verificado, `unattended_mode: true` e `strict_relay_auth: true`. |

## Riscos, dívida técnica e desvios conhecidos

- A validação interativa em sessão gráfica real de **Arch Linux (Kernel 7.2+ / KDE Plasma 6)** para ícone SNI, diálogo único do Portal Wayland e `/dev/uinput`, bem como a instalação interativa do UAC único do **ViGEmBus** em estação Windows física, permanecem para testes de campo com a build `test-build-v5.4.0`.

## Próximos passos verificáveis

1. Instalar e validar `DA-V_v5.4.0_Linux_x86_64.tar.gz` (ou `packaging/arch/PKGBUILD`) em host **Arch Linux Kernel 7.2+ / KDE Plasma 6** testando modo `--tray`, pré-autorização Wayland 1x e entrada simultânea de 2 clientes.
2. Validar o fluxo interativo completo **Windows <-> Arch Linux** autenticado via ID fixo e senha através do Rendezvous `v3.4.0`.
3. Promover `v5.4.0` para release estável após conclusão dos testes de campo com a tag `test-build`.
