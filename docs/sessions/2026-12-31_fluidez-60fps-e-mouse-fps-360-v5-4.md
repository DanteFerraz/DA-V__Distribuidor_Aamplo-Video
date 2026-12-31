---
doc_type: session-report
diataxis_quadrant: explanation
project: "DA-V (Distribuidor Amplo de Video)"
session_date: 2026-12-31
main_line: "Eliminacao de engasgos 60 FPS e Mouse FPS 360 continuo sem bloqueio de borda na v5.4.0"
author: "Dante Ferraz"
status: "verified"
related_adrs: []
related_commits: []
---

# Relatório de sessão — 2026-12-31: Estabilização de cadência 60 FPS e Mouse FPS 360° contínuo

## Resumo executivo

Diagnosticadas e corrigidas as duas regressões de fluidez e jogabilidade relatadas em jogos 3D de primeira pessoa sobre a pré-release `test-build-v5.4.0` (`bdec6f8`), preservando integralmente a fidelidade gráfica 1:1 (`yuv444p` 4:4:4 BT.709, `cq=18`, `spatial-aq=1` e renderização HiDPI). As correções eliminaram micro-rajadas IDR de `172–260 KB` sem pacing a cada 2 segundos, re-codificação de quadros duplicados sob mutex no WGC e travamento do ponteiro nas bordas da janela em jogos FPS (via captura `WM_INPUT` + `ClipCursor` no Windows, *anchor-warp* no Linux e detecção automática de cursor oculto/confinado no Host). A suíte automatizada fechou com 174 testes aprovados e 1 ignorado tanto no Windows quanto no Linux WSL2.

## Requisitos e objetivos endereçados

- **OBJ-01:** Reduzir quedas de quadros e micro-engasgos na transmissão em jogos 3D mantendo 100% da fidelidade gráfica 1:1 atual (`yuv444p` 4:4:4 BT.709 `cq=18`).
- **OBJ-02:** Eliminar o travamento do mouse nos limites da janela ou monitor em jogos de primeira pessoa, permitindo rotação contínua 360° sem perda de resposta e retorno automático ao cursor posicional 1:1 (`MOVE_ABS`) em menus/inventário.
- **OBJ-03:** Garantir liberação fail-safe imediata do confinamento de ponteiro ao acionar `Ctrl+Alt+M`, `Alt+Tab`, abrir folhas sobrepostas, revogar permissão ou desconectar.

## Alterações realizadas por artefato

| Arquivo | Ação | Camada / Bloco C4 | Descrição objetiva da alteração |
| :--- | :--- | :--- | :--- |
| `src/dav/modules/codec/encoder.py` | Modificado | `codec` (Vertical Slice) | Ampliado GOP periódico cego de `2 s` para `10 s` (`fps * 10`) e ajustado `bufsize` VBV para `0,35x`, mantendo `yuv444p`, BT.709, `preset=p4`, `cq=18/19` e `spatial-aq=1` intactos. |
| `src/dav/modules/codec/decoder.py` | Modificado | `codec` (Vertical Slice) | Escaladas threads de decodificação *slice* e `VideoReformatter` para `min(8, max(4, os.cpu_count()))`. |
| `src/dav/modules/transport_p2p/fec_engine.py` | Modificado | `transport_p2p` (Vertical Slice) | Paridade FEC proporcional (`ceil(k_data * 0.045)`, até 8 fragmentos) em keyframes grandes (`k_data >= 40`) mantendo `m=0` em P-frames limpos. |
| `src/dav/modules/transport_p2p/data_plane.py` | Modificado | `transport_p2p` (Vertical Slice) | Micro-pacing automático (`2,0–4,5 ms`) para quadros grandes (`k_data >= 28` ou keyframes) preservando *cut-through* para P-frames pequenos. |
| `src/dav/modules/stream_engine/multipeer_state.py` | Modificado | `stream_engine` (Vertical Slice) | Adicionado `TripleFrameRing` (`O(1)` swap sem cópia de `8,3 MB` sob mutex) e micro-pacing em rajadas grandes no broadcast multi-peer. |
| `src/dav/modules/stream_engine/subprocess_sender.py` | Modificado | `stream_engine` (Vertical Slice) | Integrado `TripleFrameRing` sincronizado a `new_frame_evt` no WGC (elimina *beat judder* e re-encode de quadros duplicados), acoplado SQP em sessões 1-para-1 sob congestão e integrada sonda `HostCursorProbe` (`40 ms`). |
| `src/dav/modules/stream_engine/sender_worker.py` | Modificado | `stream_engine` (Vertical Slice) | Integrada sonda `HostCursorProbe` e acoplamento SQP para 1 peer sob congestão real. |
| `src/dav/modules/stream_engine/receiver_worker.py` | Modificado | `stream_engine` (Vertical Slice) | Ativado `timeBeginPeriod(1)` + prioridade elevada no Windows, drenagem UDP não-bloqueante em lote de até `32` pacotes/ciclo via `select(0,004 s)` e tratamento de `WsMsgType.HOST_CURSOR_STATE`. |
| `src/dav/modules/stream_engine/service.py` | Modificado | `stream_engine` (Vertical Slice) | Publicado tópico `EVENT_HOST_CURSOR_STATE` a partir do `ReceiverWorker`. |
| `src/dav/kernel/contracts.py` | Modificado | `kernel` (Core Kernel) | Registrada constante de evento `EVENT_HOST_CURSOR_STATE`. |
| `src/dav/modules/remote_desktop/protocol.py` | Modificado | `remote_desktop` (Vertical Slice) | Adicionado `WsMsgType.HOST_CURSOR_STATE (0x0F)` e corrigido limite superior de `InputEventPacket.unpack()` para aceitar `RELEASE_KEYBOARD (12)` e `RELEASE_MOUSE (13)`. |
| `src/dav/modules/remote_desktop/host_cursor_probe.py` | Criado | `remote_desktop` (Vertical Slice) | Detector leve de cursor oculto (`GetCursorInfo`) ou confinado em caixa central (`GetClipCursor`) no Host com debounce de `80 ms`. |
| `src/ui/raw_mouse_capture.py` | Criado | `ui` (Input Capture) | Implementados `Win32RawMouseGrabber` (`WM_INPUT` foreground + `ClipCursor` + limpeza `atexit`, structs `c_int32` portáveis) e `AnchorWarpController` (âncora fixa sem eco para Linux/fallback). |
| `src/ui/widgets/canvas.py` | Modificado | `ui/widgets` (Viewport) | Integrados modo Mouse FPS 360° automático e manual (`Ctrl+Alt+M`), coalescência de `2 ms`, `handle_win32_raw_input_msg()`, liberação fail-safe em perda de foco/folhas e repintura restrita à região suja do HUD (`_hud_dirty_rect()`). |
| `src/ui/glass/sheets.py` | Modificado | `ui/glass` (Settings) | Adicionada opção `chk_auto_fps_mouse` na aba Receptor. |
| `src/ui/main_window.py` | Modificado | `ui` (Shell) | Integrado `nativeEvent` Win32 para encaminhamento de `WM_INPUT`, assinatura de `EVENT_HOST_CURSOR_STATE`, atualização de `ClipCursor` em `moveEvent`/`resizeEvent` e liberação garantida em `closeEvent`. |
| `tests/test_fps_mouse_and_pacing_v5_4.py` | Criado | `tests` (Verificação) | Nova suíte de 7 testes cobrindo protocolo, `TripleFrameRing`, pacing IDR + recuperação FEC sob perda de 5 pacotes consecutivos, `HostCursorProbe`, alinhamento `RAWMOUSE`, rotação 360° acumulada e fail-safe de liberação. |
| `scripts/build_windows.ps1`, `scripts/build_linux_bundle.sh`, `.github/workflows/release.yml` | Modificado | `build` (Empacotamento) | Incluídos hidden-imports explícitos de `host_cursor_probe` e `raw_mouse_capture` para PyInstaller em Windows e Linux. |
| `CHANGELOG.md` | Modificado | Governança | Adicionada seção de estabilização 60 FPS e Mouse FPS 360° na versão `5.4.0`. |

## Decisões arquiteturais e justificativas

- **Win32 `WM_INPUT` em `DavMainWindow.nativeEvent` (sem `WA_NativeWindow` no canvas filho):** Encaminhar `WM_INPUT` a partir do HWND raiz preserva a composição translúcida de `FloatingNavPill` e `VideoOverlayControls` e lê contadores relativos brutos (`lLastX`, `lLastY`) imunes às bordas do monitor e a eventos sintéticos de `SetCursorPos`. APIs PySide6 (`nativeEvent`, `QCursor.setPos`) verificadas via Context7 MCP (`/websites/doc_qt_io_qtforpython-6`).
- **Tipos `ctypes.c_int32` nas estruturas Win32:** Garante layout binário de 24 bytes em `_RAWMOUSE` tanto em Windows LLP64 quanto na execução de testes unitários em Linux LP64.
- **Preservação integral da qualidade 4:4:4 BT.709 (`cq=18`):** Em vez de rebaixar croma ou quantização, os engasgos foram mitigados no domínio temporal (GOP 10 s, pacing de 2–4,5 ms em IDRs, FEC proporcional de keyframes e *triple-buffer* acoplado a VSync).

## Evidências de verificação e testes

- **Suíte completa no Windows (Python 3.13):** `py -3.13 -m pytest -q` + `py -3.13 scripts/gui_app.py --self-check`
  - **Resultado observado:** `174 passed, 1 skipped in 37.28s` + `DAV_SELF_CHECK_OK`
- **Suíte completa no Linux WSL2 (Python 3.12):** `~/dav_build_linux/.venv-build/bin/python -m pytest -q` + `scripts/gui_app.py --self-check`
  - **Resultado observado:** `174 passed, 1 skipped in 59.09s` + `DAV_SELF_CHECK_OK`
- **Verificação de ABI `nativeEvent` / `RAWMOUSE` no PySide6 `6.11.2`:** Confirmados `sizeof(_RAWINPUTHEADER) == 24`, `sizeof(_RAWMOUSE) == 24`, `lLastX.offset == 12`, `lLastY.offset == 16` e conversão direta de `shiboken6.VoidPtr` via `int(message)`.

## Riscos, dívida técnica e desvios conhecidos

- Em compositores Wayland puros no lado cliente Linux, `QCursor.setPos` pode ser restrito pela política de segurança do compositor; nesses ambientes o usuário pode usar tela cheia ou XWayland/X11 para rotação relativa contínua.
- Recomenda-se teste manual em jogo de primeira pessoa após a atualização dos binários de pré-release para validar a sensação de mira 360° e estabilidade de quadros em rede real.

## Próximos passos verificáveis

1. Comitar as alterações com `[skip ci]` e autoria canônica, recompilar os pacotes Windows x64 e Linux x86_64 e atualizar a pré-release `test-build-v5.4.0` mediante confirmação do usuário.
2. Validar manualmente em sessão real com jogo 3D de primeira pessoa a rotação contínua 360°, a transição automática para menus (`Esc`/inventário), a liberação imediata por `Ctrl+Alt+M` e a ausência de engasgos em giros rápidos de câmera.
