---
doc_type: session-report
diataxis_quadrant: explanation
project: "DA-V (Distribuidor Amplo de Video)"
session_date: 2026-12-31
main_line: "Qualidade de vida, fidelidade 1:1, Visao Limpa e pilula discreta do Host na v5.4.0"
author: "Dante Ferraz"
status: "verified"
related_adrs: []
related_commits: []
---

# Relatório de sessão — 2026-12-31: Qualidade de vida, fidelidade 1:1, Visão Limpa e pílula discreta do Host

## Resumo executivo

Concluída a entrega final de qualidade de vida e fidelidade visual do ciclo DA-V v5.4.0, abrangendo a eliminação do cursor local duplicado no cliente em modo interativo, a atualização do pipeline de vídeo para fidelidade gráfica 1:1 (BT.709, croma 4:4:4 com fallback automático para 4:2:0, NVENC `p4` VBR CQ com Spatial AQ e renderização HiDPI-aware), o Modo Visão Limpa no cliente (`Ctrl+Alt+H`) e a substituição do banner superior do servidor por uma pílula translúcida discreta inspirada na cápsula HUD do cliente com exclusão da captura Windows (`WDA_EXCLUDEFROMCAPTURE`). A suíte completa atingiu 166 testes aprovados e 1 ignorado tanto no Windows quanto no Linux WSL2.

## Requisitos e objetivos endereçados

- **OBJ-01:** Ocultar o ponteiro local do cliente sobre o viewport de vídeo quando a janela estiver em foco com controle remoto de mouse ativo, restaurando-o automaticamente fora do vídeo, sobre controles da UI, ao abrir folhas modais ou perder o foco.
- **OBJ-02:** Elevar a nitidez e a fidelidade cromática da transmissão em direção a 1:1 mantendo latência baixa e perfil de banda leve, com fallback transparente em hardware sem suporte a croma 4:4:4.
- **OBJ-03:** Disponibilizar o Modo Visão Limpa no cliente para remover 100% das sobreposições de interface durante a visualização ao vivo, com alternância segura por botão e atalho `Ctrl+Alt+H`.
- **OBJ-04:** Substituir o aviso superior intrusivo do servidor por uma pílula discreta no estilo da cápsula HUD do cliente contendo o tipo de transmissão, ícone com contador de pares conectados e ícones dos dispositivos de interação ativos, sem vazamento para o stream capturado no Windows.

## Alterações realizadas por artefato

| Arquivo | Ação | Camada / Bloco C4 | Descrição objetiva da alteração |
| :--- | :--- | :--- | :--- |
| `src/dav/modules/codec/encoder.py` | Modificado | `codec` (Vertical Slice) | Adicionado `fidelity_profile` (`auto`, `fidelity_444`, `balanced_420`), sinalização BT.709 explícita, `VideoReformatter` persistente multithread, NVENC `p4` VBR CQ 18/19 com `spatial-aq=1` e fallback automático para `yuv420p` e `libx264`. |
| `src/dav/modules/codec/decoder.py` | Modificado | `codec` (Vertical Slice) | Adicionado `VideoReformatter` persistente (`threads=4`) preservando metadados BT.709 e faixa de cor para `yuv444p` e `yuv420p`, além de telemetria de formato decodificado. |
| `src/dav/modules/codec/service.py` | Modificado | `codec` (Vertical Slice) | Propagado `fidelity_profile` em `CodecService.create_encoder()`. |
| `src/dav/modules/stream_engine/service.py` | Modificado | `stream_engine` (Vertical Slice) | Propagado `fidelity_profile` em `start_transmission()` e `start_sender()`. |
| `src/dav/modules/stream_engine/subprocess_sender.py` | Modificado | `stream_engine` (Vertical Slice) | Propagado `fidelity_profile` ao `VideoEncoder` e atualizado redimensionamento de captura WGC/X11 para `cv2.INTER_AREA` em redução de escala. |
| `src/ui/qt_compat.py` | Modificado | `ui` (Presentation) | Exportado `QFontMetrics` nos adaptadores PySide6 e PyQt6. |
| `src/ui/glass/icons.py` | Modificado | `ui/glass` (Design System) | Adicionado suporte a cor opcional em `_render_shadowed()` e novos ícones vetoriais `draw_eye`, `draw_peers`, `draw_keyboard`, `draw_mouse`, `draw_clipboard`, `draw_files`, `draw_lock_revoke` e `draw_stop_square`. |
| `src/ui/glass/security_ui.py` | Modificado | `ui/glass` (Host UI) | Refatorado `HostSessionBanner` para pílula translúcida discreta (`30 px`, canto superior direito, arrastável) com tipo de transmissão, pares conectados, ícones de dispositivos ativos, botões-ícone discretos e `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` no Windows. |
| `src/ui/glass/widgets.py` | Modificado | `ui/glass` (Client UI) | Adicionada zona `ZONE_CLEAN_VIEW` e sinal `clean_view_toggled` em `VideoOverlayControls`. |
| `src/ui/widgets/canvas.py` | Modificado | `ui/widgets` (Viewport) | Implementado `sync_local_cursor()` (`BlankCursor` escopado ao widget), atalho local `Ctrl+Alt+H`, aviso transitório de `1,8 s` e renderização HiDPI-aware alternando `SmoothPixmapTransform` conforme correspondência 1:1 física. |
| `src/ui/glass/sheets.py` | Modificado | `ui/glass` (Settings) | Adicionados `chk_hide_local_cursor`, `chk_clean_view` (aba Receptor) e `cmb_fidelity` (aba Transmissor). |
| `src/ui/main_window.py` | Modificado | `ui` (Shell) | Integrados Modo Visão Limpa (`_set_clean_view`, `Ctrl+Alt+H`, restauração automática), sincronização de cursor local em foco/folhas/permissões, propagação de `fidelity_profile` e atualização do tipo de rota na pílula do Host. |
| `tests/test_qol_fidelity_v5_4.py` | Criado | `tests` (Verificação) | Nova suíte automatizada cobrindo cursor local, perfis 4:4:4/4:2:0 BT.709, fallback sem 4:4:4, HiDPI 1:1, Visão Limpa e pílula discreta do Host com `WDA_EXCLUDEFROMCAPTURE`. |
| `CHANGELOG.md` | Modificado | Governança | Registradas as quatro melhorias na seção `5.4.0`. |

## Decisões arquiteturais e justificativas

- **NVENC `p4` + `rc=vbr` + `cq=18` + `spatial-aq=1` + `yuv444p` BT.709 (padrão `auto` em `>= 10 Mbps`):** Benchmark em regime permanente (`1920x1080 @ 60 FPS`, teto de `12 Mbps`, PyAV `18.1.0`) reduziu o payload médio de desktop em 30% (`11,4 KB` para `8,0 KB/quadro`), elevou o PSNR global de `30,11 dB` para `35,29 dB` e o PSNR do canal vermelho de `27,56 dB` para `36,99 dB` (`+9,43 dB`), mantendo `7,04 ms` de encode e `5,62 ms` de decode dentro do orçamento de `16,67 ms`. O uso de `color_range=1` (BT.709 MPEG) foi preferido sobre faixa completa por entregar maior PSNR e ampla compatibilidade sem alertas de depreciação em decoders FFmpeg.
- **Cursor oculto estritamente por widget (`QWidget.setCursor` / `unsetCursor`):** Descartou-se `QApplication.setOverrideCursor` para eliminar risco de cursor invisível retido em diálogos ou janelas irmãs. A API foi validada via Context7 MCP (`/websites/doc_qt_io_qtforpython-6` e `/pyav-org/pyav`).
- **Saída do Modo Visão Limpa via `Ctrl+Alt+H` em vez de zona quente permanente no topo:** Evita interceptar cliques legítimos do mouse remoto em abas de navegador e barras de título maximizadas no servidor durante o modo interativo.

## Evidências de verificação e testes

- **Suíte completa no Windows (Python 3.13):** `py -3.13 -m pytest -q` (com `DAV_HEADLESS_SYNTHETIC=1` e `QT_QPA_PLATFORM=offscreen`)
  - **Resultado observado:** `166 passed, 1 skipped in 41.79s`
- **Suíte completa no Linux WSL2 (Python 3.12):** `~/dav_build_linux/.venv-build/bin/python -m pytest -q`
  - **Resultado observado:** `166 passed, 1 skipped in 74.42s`
- **Autodiagnóstico de inicialização (Windows e Linux WSL2):** `scripts/gui_app.py --self-check`
  - **Resultado observado:** Executado em ambos os ambientes com verificação de integridade de carregamento da GUI e módulos.
- **Validação visual da interface:** Renderização headless nativa da nova pílula `HostSessionBanner` em quatro cenários (`LAN`, `P2P`, `RELAY`, `NAO SUP.`) e dos cinco botões de `VideoOverlayControls` confirmando proporção, contraste e alinhamento de ícones vetoriais.

## Riscos, dívida técnica e desvios conhecidos

- Em compositores Wayland no Linux, não existe equivalente universal ao `WDA_EXCLUDEFROMCAPTURE` do Windows; a pílula discreta do Host permanece ancorada no canto superior direito para evitar colisão com a `FloatingNavPill` central do cliente.
- A validação de fluidez perceptiva em sessão real Host-Cliente (cursor único, nitidez 1:1 em monitor físico e exclusão da pílula na captura WGC ao vivo) requer teste manual após a atualização dos binários de pré-release.

## Próximos passos verificáveis

1. Executar o commit versionado em Git (com `[skip ci]` e autoria canônica) e reconstruir os artefatos Windows x64 e Linux x86_64 para a pré-release `test-build-v5.4.0` quando solicitado pelo usuário.
2. Realizar teste manual ponta a ponta entre Host e Cliente validando ausência de cursor duplicado, fidelidade de fontes pequenas em 4:4:4 BT.709, alternância `Ctrl+Alt+H` e pílula do Host oculta no stream WGC.
