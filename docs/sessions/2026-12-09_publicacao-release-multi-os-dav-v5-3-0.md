---
doc_type: session-report
diataxis_quadrant: explanation
project: "DA-V (Distribuidor Amplo de Vídeo)"
session_date: 2026-12-09
main_line: "Compilação local multi-OS (Windows + WSL2 Ubuntu) e publicação da release v5.3.0 no GitHub"
author: "Dante Ferraz"
status: "verified"
related_adrs:
  - "docs/decisions/0005-blindagem-seguranca-e-soberania-anti-rat-v5-3.md"
related_commits:
  - "5869bcee3e205d1e62d624b40f2b5e0177b0b62f"
---

# Relatório de sessão — 2026-12-09: Compilação local multi-OS e publicação da release v5.3.0 no GitHub

## Resumo executivo

Concluída a geração local multiplataforma e a publicação oficial da release **v5.3.0** (`tag v5.3.0` no commit `5869bce`) no GitHub sem acionar o GitHub Actions (`[skip ci]` respeitado devido ao limite anual de cota relatado). Para viabilizar o pacote Linux localmente após confirmação de virtualização ativa no firmware (`VirtualizationFirmwareEnabled = True`), foi identificado e corrigido o bloqueio de hipervisor (`hypervisorlaunchtype Auto` + `HypervisorPlatform`), permitindo executar no WSL2 Ubuntu 24.04 a compilação C++23 nativa (`libdav_core.so` e `dav_daemon`), toda a suíte `pytest` (`120 passed`), os testes P2P E2E (`3/3`) e o empacotamento PyInstaller. Todos os **7 artefatos** (Windows x64 e Linux x86_64) e o manifesto `SHA256SUMS.txt` foram publicados e validados em produção contra o `UpdateChecker` e o `AutoInstaller` do DA-V.

## Requisitos e objetivos endereçados

- **OBJ-01:** Diagnosticar e habilitar o ambiente WSL2 Ubuntu 24.04 (`HCS_E_HYPERV_NOT_INSTALLED` -> `HypervisorPresent = True`) para gerar o bundle Linux com paridade ao pipeline `.github/workflows/release.yml`.
- **OBJ-02:** Consolidar os artefatos Windows x64 (`dav_core.dll`, `DA-V_v5.3.0_Windows_x64.zip`, `DA-V_Instalador_Windows_x64.exe`) e Linux x86_64 (`libdav_core.so`, `DA-V_v5.3.0_Linux_x86_64.tar.gz`, `DA-V_Instalador_Linux_x86_64`, `install_linux.sh`) correspondentes ao commit `5869bce`.
- **OBJ-03:** Gerar e verificar `SHA256SUMS.txt` no formato compatível com `parse_sha256sums_manifest()` para validação fail-closed no `AutoInstaller` (`CRIT-08`).
- **OBJ-04:** Autenticar o GitHub CLI (`gh`), criar e enviar a tag anotada `v5.3.0` sem disparar execuções no GitHub Actions, e publicar a release oficial `--latest` com os 8 anexos.

## Alterações realizadas por artefato

| Arquivo | Ação | Camada / Bloco C4 | Descrição objetiva da alteração |
| :--- | :--- | :--- | :--- |
| `docs/sessions/2026-12-09_publicacao-release-multi-os-dav-v5-3-0.md` | Criado | Governança / Sessão | Registro da compilação local Windows/WSL2, checksums SHA-256 e evidências de publicação da release `v5.3.0`. |
| `release_assets/` (não versionado) | Gerado / Publicado | Release / Distribuição | Pacotes locais gerados para `v5.3.0`: `DA-V_Instalador_Windows_x64.exe`, `DA-V_v5.3.0_Windows_x64.zip`, `dav_core.dll`, `DA-V_Instalador_Linux_x86_64`, `DA-V_v5.3.0_Linux_x86_64.tar.gz`, `install_linux.sh`, `libdav_core.so` e `SHA256SUMS.txt`. |
| `tag v5.3.0` (GitHub / `origin`) | Criada / Publicada | Release / GitHub | Tag anotada apontando para `5869bce` e GitHub Release oficial publicada (`publishedAt=2026-12-09T19:10:58Z`). |
| `design/blocks_components/` | Preservado | Design | Todos os arquivos de arte locais permaneceram intactos e fora do stage/commit. |

## Decisões arquiteturais e justificativas

- **Decisão aplicada:** Mantida integralmente a especificação de integridade de entregas definida no [ADR-0005](../decisions/0005-blindagem-seguranca-e-soberania-anti-rat-v5-3.md), utilizando compilação local reproduzível a partir de `git archive HEAD` (`5869bce`) em WSL2 Ubuntu 24.04 (Python 3.12.3) e Windows x64 (MSVC 19.44 / PyInstaller 6.22.3).
- **Publicação direta sem disparo de CI:** A tag anotada `v5.3.0` referencia o commit `5869bce` (com `[skip ci]`) e traz `[skip ci]` em sua anotação; a criação da release via `gh release create` publicou os 8 arquivos diretamente no GitHub Releases sem gerar nenhuma execução no histórico do GitHub Actions.

## Evidências de verificação e testes

- **Build e auto-verificação Windows x64 (`task-11473`):** compilação C++23 (`dav_core.dll` = `325.632` B, `dav_daemon.exe`), PyInstaller `DA-V.exe` e `DA-V_Instalador_Windows_x64.exe` (`312.763.645` B).
  - **Resultado observado:** `DA-V.exe --self-check` encerrado com código `0`; `DA-V_v5.3.0_Windows_x64.zip` (`476.384.808` B) validado via `zipfile.ZipFile.testzip() -> None` com `1.013` arquivos.
- **Suíte Linux Ubuntu 24.04 WSL2 (`task-11560`, `QT_QPA_PLATFORM=offscreen`, `DAV_HEADLESS_SYNTHETIC=1`):** compilação `./build_linux.sh --clean` (`libdav_core.so` = `468.872` B, `dav_daemon`), testes unitários/segurança e testes P2P E2E.
  - **Resultado observado:** `120 passed, 3 warnings in 34.68s`, `test_p2p_e2e.py` `3/3` cenários aprovados (`TODOS OS CENARIOS P2P APROVADOS COM 100% DE EXITO!`) e binário ELF `./dist/DA-V/DA-V --self-check` retornando `DAV_SELF_CHECK_OK`.
- **Integridade do pacote e manifesto Linux (`task-11575`):** inspeção `tar -tzf` em `DA-V_v5.3.0_Linux_x86_64.tar.gz` (`629.824.007` B) e validação do `SHA256SUMS.txt` (`628` B) via `parse_sha256sums_manifest()`.
  - **Resultado observado:** `1.413` entradas no tarball (incluindo `DA-V_Instalador_Linux_x86_64` = `414.821.864` B, `libdav_core.so`, `VERSION`, `NOTICE` e `LICENSES/`) e `PARSE_SHA256SUMS_ALL_7_OK`.
- **Publicação e sonda real do Auto-Updater contra o GitHub (`task-11611` + `UpdateChecker`):**
  - **Resultado observado:** `gh release view v5.3.0` retornando `isDraft=false`, `isPrerelease=false`, 8 assets; nenhuma nova corrida criada em `/actions/runs`; `UpdateChecker().check("5.2.0")` identificando `latest_version=5.3.0` (`DA-V_Instalador_Windows_x64.exe`) e `AutoInstaller.fetch_expected_sha256()` obtendo os digests exatos de Windows (`0e79ac24...db749f92`) e Linux (`64b9832a...66e90a15`) via CDN oficial (`LIVE_UPDATER_VERIFICATION_OK`).
- **Auditoria documental:** validação com `doc_lint.py --type session`.
  - **Resultado observado:** `[PASS]` após a gravação deste relatório.

## Estado da infraestrutura e serviços

| Serviço / Nó | Alvo lógico | Estado observado | Observações |
| :--- | :--- | :--- | :--- |
| GitHub Release `v5.3.0` | `releases/tag/v5.3.0` (commit `5869bce`) | Publicada (`--latest`) | Contém 8 anexos (Windows x64, Linux x86_64, bibliotecas nativas e `SHA256SUMS.txt`). |
| GitHub Actions | `DanteFerraz/DA-V__Distribuidor_Aamplo-Video` | Sem disparos novos | Última execução registrada permanece `v5.2.0` (`be666fc`). |
| DAV-Rendezvous (Oracle Cloud VPS) | `129.148.26.150:80` / `8768/udp` | Online (`v3.3.0`, em produção) | Mantido em produção desde a sessão anterior de 2026-12-02. |

## Riscos, dívida técnica e desvios conhecidos

- Os instaladores Windows (`312,7 MB`) e Linux (`414,8 MB`) permanecem dentro do limite `MAX_UPDATE_BYTES` (`512 MB`) do `AutoInstaller`; caso futuras dependências elevem o instalador Linux acima de 512 MB, esse teto deverá ser ajustado antes da release correspondente.
- O arquivo local `release_assets/` (ignorado pelo `.gitignore`) permanece no workspace com os 8 artefatos gerados localmente.

## Próximos passos verificáveis

1. Testar em campo a atualização automática de um cliente `v5.2.0` para `v5.3.0` pelo diálogo **Verificar Atualizações** do DA-V no Windows e no Linux, confirmando download HTTPS e validação SHA-256 sem falhas.
2. Quando desejar habilitar TLS na sinalização do Rendezvous, apontar subdomínio DNS com registros `A` e `AAAA` para a VPS Oracle seguindo `deploy/DEPLOY_VPS_ORACLE.md`.
