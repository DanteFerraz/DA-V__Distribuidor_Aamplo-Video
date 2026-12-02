---
doc_type: session-report
diataxis_quadrant: explanation
project: "DA-V (Distribuidor Amplo de Video)"
session_date: 2026-12-02
main_line: "Auditoria de seguranca completa e blindagem anti-RAT do DA-V v5.3.0"
author: "Dante Ferraz"
status: "verified"
related_adrs: ["ADR-0005"]
related_commits: []
---

# Relatorio de sessao — 2026-12-02: Auditoria de seguranca completa e blindagem anti-RAT do DA-V v5.3.0

## Resumo executivo

Realizada auditoria integral de codigo do DA-V v5.2.0, implementada a versao blindada **v5.3.0** cobrindo 13 achados confirmados (7 criticos, 4 altos e 2 medios) e concluido o deploy em producao do `dav_rendezvous.py` **v3.3.0** e do Nginx na Oracle Cloud VPS. A entrega elimina o bypass de criptografia AEAD por downgrade, impede quebra offline do PIN, remove vazamentos de PIN no LAN Beacon e nos logs, institui consentimento interativo obrigatorio com codigo SAS e banner permanente no Host, isola permissoes por peer, exige autenticacao estrita no Blind Relay (`DAV_RLY2` e `X-DAV-Relay-Token`), exige verificacao HTTPS e SHA-256 no Auto-Updater e restringe as regras de firewall a redes privadas. Toda a suite automatizada (`120 passed`), os testes P2P E2E (`3/3`), o `--self-check` e as sondas externas na VPS em producao foram validados com sucesso.

## Requisitos e objetivos enderecados

- **OBJ-01:** Eliminar o bypass de autenticacao AEAD ChaCha20-Poly1305 (`flags = 0`) em `packetizer.py` e `data_plane.py`, exigindo confirmacao PAKE antes de aceitar `PT_INPUT` ou `PT_WORKSPACE`.
- **OBJ-02:** Eliminar o oraculo offline do PIN (`pin_tag` deterministico sem salt), migrar a geracao de PIN para CSPRNG (`secrets`), derivar codigo visual SAS de 6 caracteres e aplicar lockout apos falhas consecutivas no handshake CPace.
- **OBJ-03:** Remover a transmissao de PIN em texto claro no `LanBeaconService` (`9005/udp`) e oferecer interruptor explicito de privacidade na interface.
- **OBJ-04:** Implementar blindagem anti-RAT no Host com aprovacao modal obrigatoria (`HostApprovalDialog`, auto-recusa em 30 s), banner persistente sempre visivel (`HostSessionBanner`), isolamento de `SecurityGate` por peer, bloqueio padrao do terminal remoto oculto, prioridade fisica do Host, remocao do UAC automatico e bloqueio de execucao headless nao assistida (`--auto-send` em builds frozen e CLI remoto).
- **OBJ-05:** Blindar `dav_rendezvous.py` (`v3.3.0`) com autenticacao de Relay por token (`DAV_RLY2` e `X-DAV-Relay-Token`), protecao contra sobrescrita de PIN (`409`), rate-limiting em `/p2p/resolve` (`429`), remocao de `CORS: *` e mascaramento de PINs nos logs.
- **OBJ-06:** Proteger o supply-chain do Auto-Updater (HTTPS + allowlist GitHub + `SHA256SUMS.txt` fail-closed + verificacao SHA-256 do `ViGEmBusSetup_x64.msi`), streaming seguro em disco com quarentena `.bloqueado` para arquivos executaveis P2P, firewall escopado a `profile=private`, ACL privada no broker elevado e redacao de segredos no `DiagnosticPackager`.

## Alteracoes realizadas por artefato

| Arquivo | Acao | Camada / Bloco C4 | Descricao objetiva da alteracao |
| :--- | :--- | :--- | :--- |
| `src/dav/modules/transport_p2p/packetizer.py` | Modificado | `transport_p2p` | Rejeicao fail-closed de pacotes sem `FLAG_AEAD` quando `aead_cipher` esta ativo. |
| `src/dav/modules/transport_p2p/crypto_pake.py` | Modificado | `transport_p2p` | Tag constante `b"DAV5"`, `generate_secure_pin()` via `secrets`, derivacao de `sas_code`, lockout por falhas e `PakeRateLimiter`. |
| `src/dav/modules/transport_p2p/data_plane.py` | Modificado | `transport_p2p` | Exigencia estrita de `pake.confirmed` para processar `PT_INPUT`/`PT_WORKSPACE` e propagacao do estado `pake_locked`. |
| `src/dav/modules/transport_p2p/lan_beacon.py` | Modificado | `transport_p2p` | Remocao total do campo `"pin"` em `BEACON`/`PING`/`PONG`, remocao de varredura `/24` no startup e controle `set_enabled()`. |
| `src/dav/modules/transport_p2p/blind_relay.py` | Modificado | `transport_p2p` | Adicionado envelope autenticado `DAV_RLY2` de 25 bytes com tag SHA-256[:8] do `relay_token`. |
| `src/dav/modules/transport_p2p/http_tunnel_relay.py` | Modificado | `transport_p2p` | Envio do cabecalho `X-DAV-Relay-Token` nas conexoes HTTP-Stream downlink e uplink. |
| `src/dav/modules/transport_p2p/signaling_client.py` | Modificado | `transport_p2p` | Tratamento de `409 Conflict`, propagacao de `relay_token`, `POST /p2p/unregister` no encerramento e remocao de PIN em sondas UDP legadas. |
| `src/signaling/server/dav_rendezvous.py` | Modificado | `signaling/server` | Versao 3.3.0 com `DAV_RLY2` e `X-DAV-Relay-Token`, `409 Conflict`, rate-limit `429`, filtro de `X-Real-IP`, remocao de `CORS: *` e `pin_id` anonimizado. |
| `src/dav/modules/remote_desktop/security_gate.py` | Modificado | `remote_desktop` | Politica anti-RAT bloqueando `allow_shell` por padrao e sob privilégio Admin, override fisico do Host e trilha `SecurityAuditLog`. |
| `src/dav/modules/remote_desktop/workspace_agent.py` | Modificado | `remote_desktop` | Streaming de arquivos P2P direto em disco (`.part`), teto de concorrencia, anti-symlink e quarentena `.bloqueado` para extensoes executaveis. |
| `src/dav/modules/remote_desktop/elevation.py` | Modificado | `remote_desktop` | Pasta privada com ACL para o arquivo de token, token-bucket interno e auto-encerramento por ociosidade. |
| `src/dav/modules/stream_engine/subprocess_sender.py` | Modificado | `stream_engine` | `SecurityGate` isolado por peer adicional, portao `require_host_approval`, encerramento do broker elevado no Panic Switch, `DAV_RLY2` e remocao de `MAGIC_PLI`/`MAGIC_SYN` em texto claro. |
| `src/dav/modules/stream_engine/sender_worker.py` | Modificado | `stream_engine` | Mesma blindagem de isolamento por peer, `approve_peer`/`reject_peer`, `PakeRateLimiter`, `DAV_RLY2` e revogacao do broker elevado. |
| `src/dav/modules/stream_engine/receiver_worker.py` | Modificado | `stream_engine` | Propagacao de `relay_token` em `DAV_RLY2` e `HttpTunnelRelayClient`, e remocao de manipulador legado `MAGIC_SYN`/`MAGIC_ACK`. |
| `src/dav/modules/stream_engine/service.py` | Modificado | `stream_engine` | Orquestracao de `require_host_approval`, `approve_peer`, `reject_peer`, `relay_token`, eventos de seguranca no `EventBus` e remocao de PIN dos logs. |
| `src/dav/kernel/contracts.py` | Modificado | `kernel` | Adicionados topicos `EVENT_PEER_APPROVAL_REQUEST` e `EVENT_SECURITY_LOCKOUT`. |
| `src/ui/glass/security_ui.py` | Criado | `ui/glass` | Novos componentes `HostApprovalDialog`, `HostSessionBanner` e `UriConnectConfirmDialog`. |
| `src/ui/glass/sheets.py` | Modificado | `ui/glass` | Separacao granular de Clipboard vs Arquivos, bloqueio visual de shell remoto conforme politica anti-RAT e toggle de descoberta LAN. |
| `src/ui/main_window.py` | Modificado | `ui` | Integracao de aprovacao obrigatoria no Host, banner persistente, confirmacao de URI `dav://`, geracao CSPRNG de PIN, remocao de UAC automatico, mascaramento de PIN nos logs e firewall privado. |
| `scripts/gui_app.py` | Modificado | `scripts` | Bloqueio de `--auto-send` em builds empacotados e validacao estrita de `--uri` por regex. |
| `scripts/dav_sender_worker.py` | Modificado | `scripts` | Remocao do PIN fixo `777-888` e restricao da CLI headless exclusivamente a loopback (`127.0.0.1`/`::1`). |
| `src/dav/modules/updater/auto_installer.py` | Modificado | `updater` | Allowlist HTTPS oficial do GitHub (incluindo redirecionamentos), sanitizacao de nome, diretorio privado `0o700` e validacao obrigatoria SHA-256. |
| `src/dav/modules/updater/update_checker.py` | Modificado | `updater` | Descoberta automatica de `SHA256SUMS.txt` e remocao do fallback cego para `assets[0]`. |
| `src/dav/modules/updater/update_dialog.py` | Modificado | `updater` | Passagem de `checksums_url` e `expected_sha256` em modo `require_checksum=True`. |
| `src/dav/modules/universal_input/gamepad_virtual_hub.py` | Modificado | `universal_input` | Verificacao SHA-256 pinada do `ViGEmBusSetup_x64.msi` antes de disparar `msiexec.exe` via UAC. |
| `src/dav/modules/telemetry/diagnostic_packager.py` | Modificado | `telemetry` | Redacao automatica de PINs, tokens e URIs `dav://` antes da geracao do ZIP de diagnostico. |
| `scripts/setup_firewall.ps1` | Modificado | `scripts` | Regras de entrada restritas a `profile=private`, vinculacao ao binario `DA-V.exe` e `9005/udp` opt-in com `remoteip=localsubnet`. |
| `scripts/dav_installer_win.py` | Modificado | `scripts` | Guarda anti-Zip-Slip na extracao, firewall `profile=private`, protocolo `--uri "%1"` e passagem segura de caminhos via variaveis de ambiente ao PowerShell. |
| `installer/windows/dav_setup.iss` | Modificado | `installer` | Registro `dav://` com `--uri "%1"` e regras de firewall restritas a `profile=private` vinculadas ao executavel. |
| `.github/workflows/release.yml` | Modificado | `ci/release` | Geracao automatica do manifesto `SHA256SUMS.txt` no job `publish-release`. |
| `tests/test_security_hardening.py` | Criado | `tests` | Nova suite de 12 testes automatizados validando todos os controles CRIT-01 a MED-12. |
| `tests/test_v52_resilience_and_zero_ghosting.py` | Modificado | `tests` | Atualizacao do teste de Blind Relay HTTP/UDP para utilizar `relay_token` autenticado (`DAV_RLY2` e `X-DAV-Relay-Token`). |
| `tests/test_p2p_e2e.py` | Modificado | `tests` | Propagacao do `relay_token` retornado pelo Rendezvous no cenario E2E de CGNAT simetrico. |
| `VERSION` | Modificado | `release` | Atualizacao da versao canonica para `5.3.0`. |
| `CHANGELOG.md` | Modificado | `docs` | Registro completo da release `5.3.0`. |
| `deploy/DEPLOY_VPS_ORACLE.md` | Modificado | `deploy` | Guia operacional atualizado para `dav_rendezvous.py` v3.3.0, `X-DAV-Relay-Token` no Nginx e migracao TLS/HTTPS. |
| `docs/decisions/0005-blindagem-seguranca-e-soberania-anti-rat-v5-3.md` | Criado | `docs/decisions` | Registro MADR 4.0 da arquitetura de blindagem v5.3.0. |

## Decisoes arquiteturais e justificativas

- **Decisao registrada:** [ADR-0005](../decisions/0005-blindagem-seguranca-e-soberania-anti-rat-v5-3.md) formaliza a defesa em cinco camadas (AEAD fail-closed, CPace sem oraculo offline + SAS, aprovacao interativa no Host + banner sempre visivel, isolamento por peer preservando `allow_gamepad` co-op sem heranca de controle do SO, bloqueio padrao de shell remoto/CLI headless e Blind Relay autenticado `DAV_RLY2`).

## Evidencias de verificacao e testes

- **Suite unitaria, regressao e seguranca:** `py -m pytest tests/ -v --tb=short` (com `QT_QPA_PLATFORM=offscreen` e `DAV_HEADLESS_SYNTHETIC=1`)
  - **Resultado observado:** `120 passed, 2 warnings in 21.41s` (incluindo os 12 testes novos de `tests/test_security_hardening.py` e todas as suites de fronteiras arquiteturais, criptografia PAKE, UI sem emojis, area remota, multi-gamepad e Dual-Stack).
- **Suite P2P E2E real (STUN + Hole-Punching + Blind Relay UDP autenticado `DAV_RLY2`):** `py tests/test_p2p_e2e.py`
  - **Resultado observado:** `3/3` cenarios aprovados (11 quadros H.264 via P2P Direto e 8 quadros / 505 datagramas via Blind Relay UDP `DAV_RLY2`).
- **Auto-verificacao de inicializacao da GUI desktop:** `py scripts/gui_app.py --self-check`
  - **Resultado observado:** `DAV_SELF_CHECK_OK` com codigo de saida `0`.
- **Deploy e integridade na Oracle Cloud VPS (`/opt/dav_rendezvous/dav_rendezvous.py` e Nginx):** transferencia via `scp` com backup da `v3.2.0` e do `sde_opme.conf`, verificacao `py_compile`, `sudo nginx -t`, recarregamento do Nginx com `X-DAV-Relay-Token` e reinicio de `dav-rendezvous.service`.
  - **Resultado observado:** SHA-256 identico na origem e na VPS (`219fafe8a1dff2bedc5c1ff8cd87babf614de459fb7b4a0b2aae10104910e7d8`), `dav-rendezvous.service=active`, `nginx=active`, `http://129.148.26.150/p2p/health` retornando `version=3.3.0`, `strict_relay_auth=true` e sem `Access-Control-Allow-Origin: *`.
- **Sondas externas de seguranca em producao (`129.148.26.150:80` e `8768/udp`):**
  - **Resultado observado:** `/p2p/register` duplicado bloqueado com `409 Conflict`; `/p2p/relay_push` via Nginx retornou `403` sem token, `403` com token de papel cruzado e `200` com `X-DAV-Relay-Token` valido; STUN UDP IPv4 `status=ok`; Blind Relay UDP descartou `DAV_RLY1` legado e `DAV_RLY2` de papel cruzado e retornou `DAV_RLY_ACK` para `DAV_RLY2` autenticado; `/p2p/unregister` exigiu token valido (`403` invalido / `200` valido) deixando `active_sessions=0`; `journalctl` registrou apenas `pin_id` anonimizado sem PIN em texto claro.

## Estado da infraestrutura e servicos

| Servico / No | Alvo logico | Estado observado | Observacoes |
| :--- | :--- | :--- | :--- |
| DAV-Rendezvous (Oracle Cloud VPS) | `129.148.26.150:80` / `[2603:c021:c012:4600:0:8162:136c:b919]:80` e `8768/udp` | Online (`v3.3.0`, `strict_relay_auth=true`) | Atualizado com SHA-256 validado e backup preservado; `DAV_RLY2`, `X-DAV-Relay-Token`, `409 Conflict` e mascaramento `pin_id` confirmados em producao. |
| Nginx (Oracle Cloud VPS) | `/etc/nginx/sites-available/sde_opme.conf` | Online (`nginx -t` aprovado) | Cabecalho `proxy_set_header X-DAV-Relay-Token $http_x_dav_relay_token;` aplicado no bloco `location /p2p/` com backup preservado. |

## Riscos, divida tecnica e desvios conhecidos

- A sinalizacao HTTP na VPS permanece na porta 80 ate o apontamento de dominio DNS com certificado TLS Let's Encrypt na porta 443 (documentado na Secao 4 de `deploy/DEPLOY_VPS_ORACLE.md`).
- A cota mensal do GitHub Actions do repositorio atingiu o limite; o commit da `v5.3.0` na `main` utiliza `[skip ci]` para evitar falhas de workflow ate a renovacao da cota ou compilacao local dos instaladores.
- Os arquivos de arte em `design/blocks_components/` permaneceram intactos fora do stage e do commit.

## Proximos passos verificaveis

1. Apontar dominio DNS com registros `A`/`AAAA` + certificado TLS Let's Encrypt na VPS para migrar a sinalizacao do Rendezvous para HTTPS (porta 443).
2. Quando desejar publicar os binarios oficiais da `v5.3.0`, gerar os pacotes e o manifesto `SHA256SUMS.txt` (localmente ou apos renovacao da cota de GitHub Actions) e criar a tag `v5.3.0`.
3. Validar em campo uma sessao real da `v5.3.0` ponta a ponta via Relay `DAV_RLY2` e aprovacao visual SAS no Host.
