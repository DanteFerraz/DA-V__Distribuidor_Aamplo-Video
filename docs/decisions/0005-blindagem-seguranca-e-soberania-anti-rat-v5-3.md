---
status: "accepted"
date: 2026-12-02
decision-makers: ["Dante Ferraz"]
consulted: []
informed: []
---

# Instituir arquitetura de blindagem criptografica fail-closed e soberania anti-RAT no DA-V v5.3

## Context and problem statement

Uma auditoria integral do DA-V v5.2.0 identificou vulnerabilidades criticas de protocolo e vetores de abuso que permitiriam utilizar o software como ferramenta de acesso remoto nao autorizado (RAT/spyware) ou burlar sua criptografia de ponta a ponta. Entre os principais achados estavam o bypass da verificacao ChaCha20-Poly1305 AEAD via downgrade de cabecalho (`flags = 0`), a quebra offline do PIN em milissegundos atraves do `pin_tag` sem salt, o anuncio do PIN em texto claro via broadcast UDP `9005`, a ausencia de consentimento interativo obrigatorio e de indicador persistente no Host, o compartilhamento do mesmo `SecurityGate` entre multiplos peers, a execucao de shell remoto oculto (`CREATE_NO_WINDOW`), a ausencia de autenticacao por token no Blind Relay do Rendezvous e a execucao de binarios do Auto-Updater sem verificacao SHA-256 nem restricao de dominio HTTPS.

## Decision drivers

* Eliminar 100% dos vetores de bypass criptografico e de ataque offline ao PIN sem degradar a latencia de streaming de 60 FPS nem quebrar a compatibilidade Dual-Stack IPv4/IPv6.
* Garantir soberania absoluta e transparencia visual do dono da maquina Host, impedindo operacao silenciosa, oculta ou nao assistida em distribuicoes finais.
* Blindar a infraestrutura de sinalizacao e Blind Relay na VPS contra enumeracao de PINs, sequestro de sessao, abuso de banda e ataques cross-origin via navegador.
* Proteger a cadeia de suprimentos (Auto-Updater, instaladores e driver ViGEmBus) com verificacao criptografica fail-closed (SHA-256 + allowlist HTTPS).
* Preservar o isolamento de fatias do MonoTech Core Kernel e a integridade da suite automatizada.

## Considered options

* Opcao 1: Blindagem integral em cinco camadas (AEAD fail-closed, CPace sem `pin_tag` + lockout + SAS, aprovacao interativa obrigatoria no Host + banner sempre visivel + `SecurityGate` por peer + bloqueio de shell/CLI headless, Blind Relay autenticado `DAV_RLY2`/`X-DAV-Relay-Token` no Rendezvous v3.3 e Auto-Updater com `SHA256SUMS.txt`).
* Opcao 2: Correcao apenas das falhas criptograficas e de rede (AEAD, `pin_tag`, Beacon e Relay), mantendo pareamento automatico sem modal de aprovacao no Host e terminal remoto ativo.
* Opcao 3: Manter o modelo v5.2.0 atual apenas documentando boas praticas de firewall e senha.

## Decision outcome

Chosen option: "Opcao 1", because corrigir apenas criptografia de transporte nao impede abuso malicioso do aplicativo como RAT caso o PIN seja obtido por engenharia social ou acesso fisico breve. A combinacao de defesa criptografica fail-closed com controles visuais e interativos obrigatorios no Host (aprovacao explicita com codigo SAS, banner sempre visivel, isolamento de permissoes por peer, quarentena de executaveis, desativacao padrao do shell remoto e bloqueio de `--auto-send` em binarios empacotados) atende integralmente aos requisitos de seguranca e usabilidade.

### Consequences

* Good, because qualquer datagrama forjado com `flags = 0` ou XOR legado e descartado imediatamente antes de atingir `PT_INPUT`, `PT_WORKSPACE` ou o decoder de video, e sessoes PAKE nao confirmadas nao aceitam eventos interativos.
* Good, because a remocao do `pin_tag` derivado do PIN (substituido pela tag constante `b"DAV5"`) e a remocao do campo `"pin"` do `LanBeaconService` eliminam a recuperacao offline/passiva do PIN.
* Good, because nenhum quadro de video, audio ou entrada remota trafega antes da aprovacao explicita no `HostApprovalDialog` (fail-closed em 30 s) e o usuario mantem visibilidade permanente via `HostSessionBanner` com revogacao em um clique.
* Good, because o Rendezvous v3.3 impede sobrescrita de PIN (`409`), enumeracao por forca bruta (`429`) e sequestro de Relay (`403` / drop sem `DAV_RLY2`).
* Bad, because clientes v5.2.0 que dependem de Blind Relay exigirao atualizacao para v5.3.0 quando `DAV_STRICT_RELAY_AUTH=1` estiver ativo na VPS (mitigavel temporariamente via `DAV_STRICT_RELAY_AUTH=0` durante janela de migracao).
* Bad, because o terminal remoto integrado (`PtyShellManager`) permanece desativado por padrao na distribuicao final, exigindo uso do terminal visivel na propria tela compartilhada ou opt-in explicito por variavel de ambiente `DAV_ENABLE_REMOTE_SHELL=1`.

### Confirmation

Conformidade validada continuamente por `tests/test_security_hardening.py` (12 testes dedicados cobrindo CRIT-01 a MED-12), pela suite integral (`120 passed` via `py -m pytest tests/ -v`), pela validacao E2E (`py tests/test_p2p_e2e.py`) e pelo passo de geracao automatica de `SHA256SUMS.txt` em `.github/workflows/release.yml`. As assinaturas e garantias de seguranca das bibliotecas externas foram verificadas via Context7 MCP nos identificadores `/pyca/cryptography` (ChaCha20Poly1305 AEAD, autenticacao AAD e `InvalidTag`) e `/websites/doc_qt_io_qtforpython-6` (flags `Qt.WindowType.WindowStaysOnTopHint`, `Qt.WindowType.FramelessWindowHint`, `Qt.WindowType.Tool` e `Qt.WindowType.WindowDoesNotAcceptFocus`).

## Pros and cons of the options

### Opcao 1: Blindagem integral em cinco camadas

* Good, because elimina simultaneamente vulnerabilidades tecnicas exploraveis e vetores de abuso anti-RAT.
* Neutral, because acrescenta um clique de aprovacao no Host ao inicio da sessao em troca de garantia criptografica e visual (SAS).
* Bad, because requer sincronizacao de deploy do `dav_rendezvous.py` v3.3.0 na VPS Oracle para ativar o modo estrito de `relay_token`.

### Opcao 2: Correcao apenas de transporte e criptografia

* Good, because mantem conexao imediata sem interacao no Host apos digitacao do PIN.
* Bad, because deixa aberto o cenario de vigilancia silenciosa e controle remoto nao consentido (especialmente com `--auto-send`, janela minimizada e shell `CREATE_NO_WINDOW`).

### Opcao 3: Manter o modelo v5.2.0 atual

* Good, because evita qualquer mudanca de protocolo ou deploy de servidor.
* Bad, because mantem ativas falhas criticas de bypass AEAD (`flags = 0`), quebra offline do PIN e RCE sem verificacao no Auto-Updater.
