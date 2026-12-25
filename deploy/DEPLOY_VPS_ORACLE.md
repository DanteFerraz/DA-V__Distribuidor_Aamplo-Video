# Guia operacional de deploy do Rendezvous Dual-Stack e Relay blindado na Oracle Cloud VPS

Este guia atualiza o microserviço `dav_rendezvous.py` (**v3.4.0**) na instância Linux da Oracle Cloud para habilitar:

1. **Autenticação estrita de Blind Relay (`DAV_RLY2` + `X-DAV-Relay-Token`)**: impede sequestro de túnel, injeção de pacotes e uso como relay aberto apenas com o PIN.
2. **Proteção anti-enumeração e anti-sobrescrita**: `409 Conflict` ao tentar registrar PIN já ativo, rate-limit deslizante (`429 Too Many Requests`) após 5 falhas/minuto em `/p2p/resolve`, limites de sessões por IP/globais e `POST /p2p/unregister`.
3. **Blindagem HTTP e privacidade**: confiança em `X-Real-IP` / `X-Forwarded-For` restrita ao proxy Nginx local (`127.0.0.1` / `::1`), remoção de `Access-Control-Allow-Origin: *` e registro apenas de `pin_id` anonimizado no `journalctl`.
4. **Suporte completo Dual-Stack (`[::]`)**: Blind Relay Cross-Family (`IPv4 <-> IPv6`), HTTP-Stream (`80/443`) e WebSocket RFC 6455.

## 1. Atualizar o arquivo na VPS e reiniciar o serviço systemd

O serviço systemd `dav-rendezvous.service` executa diretamente `/opt/dav_rendezvous/dav_rendezvous.py` (sem clone local em `/opt/dav`). A partir da estação local, envie o arquivo atualizado por `scp`, valide o hash SHA-256 e a compilação sintática, preserve backup e reinicie o serviço:

```bash
scp -i "<CAMINHO_CHAVE_SSH>" src/signaling/server/dav_rendezvous.py ubuntu@129.148.26.150:/tmp/dav_rendezvous.py.new
ssh -i "<CAMINHO_CHAVE_SSH>" ubuntu@129.148.26.150 '
  set -euo pipefail
  python3 -m py_compile /tmp/dav_rendezvous.py.new
  TS="$(date -u +%Y%m%dT%H%M%SZ)"
  cp -a /opt/dav_rendezvous/dav_rendezvous.py "/opt/dav_rendezvous/dav_rendezvous.py.bak-${TS}"
  install -m 0644 /tmp/dav_rendezvous.py.new /opt/dav_rendezvous/dav_rendezvous.py
  rm -f /tmp/dav_rendezvous.py.new
  sudo systemctl restart dav-rendezvous.service
  systemctl is-active dav-rendezvous.service
  curl -fsS http://127.0.0.1:8765/p2p/health
'
```

A resposta esperada deve conter `"version": "3.4.0"`, `"dualstack": true`, `"http_relay": true`, `"unattended_mode": true` e `"strict_relay_auth": true`.

### Janela opcional de transição para clientes v5.2.0

Por padrão (`DAV_STRICT_RELAY_AUTH=1`), o servidor rejeita envelopes legados `DAV_RLY1` sem token e solicitações HTTP Relay sem `X-DAV-Relay-Token`. Caso precise manter clientes `v5.2.0` operando no Relay durante uma janela curta de migração, defina `Environment=DAV_STRICT_RELAY_AUTH=0` na unit systemd `dav-rendezvous.service` e remova-a após concluir a atualização dos clientes.

## 2. Liberar UDP `8768` no firewall do SO e na VCN da Oracle Cloud

No servidor Linux (Ubuntu/Oracle Linux):

```bash
sudo iptables -I INPUT 6 -p udp --dport 8768 -j ACCEPT
sudo ip6tables -I INPUT 6 -p udp --dport 8768 -j ACCEPT 2>/dev/null || true
sudo netfilter-persistent save 2>/dev/null || true
```

No console web da Oracle Cloud (**Networking -> Virtual Cloud Networks -> Sub-rede -> Security List -> Ingress Rules**):

- Regra IPv4: **Stateless=No**, Source CIDR `0.0.0.0/0`, IP Protocol **UDP**, Destination Port Range **`8768`**.
- Regra IPv6: **Stateless=No**, Source CIDR `::/0`, IP Protocol **UDP**, Destination Port Range **`8768`** (além de TCP `80` e `443`).

## 3. Configuração recomendada no Nginx para HTTP-Stream, WebSocket e TLS

No bloco `location /p2p/` do Nginx (`/etc/nginx/sites-available/sde_opme.conf`), garanta o repasse do cabeçalho `X-DAV-Relay-Token` e dos cabeçalhos de IP real:

```nginx
location /p2p/ {
    proxy_pass http://127.0.0.1:8765/p2p/;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-DAV-Relay-Token $http_x_dav_relay_token;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $http_connection;
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 3600s;
}
```

Valide e recarregue o Nginx:

```bash
sudo nginx -t && sudo systemctl reload nginx
```

## 4. Migração recomendada para HTTPS/TLS (porta 443)

Para cifrar também a camada de sinalização HTTP (evitando exposição de metadados de sessão em redes Wi-Fi/ISP):

1. Aponte um subdomínio DNS (ex.: `rendezvous.seudominio.com`) com registros `A` (IPv4) e `AAAA` (IPv6) para a VPS.
2. Emita certificado automático via Certbot (`sudo certbot --nginx -d rendezvous.seudominio.com`).
3. Configure os clientes com `DAV_RENDEZVOUS_HOST=rendezvous.seudominio.com` e `DAV_RENDEZVOUS_PORT=443` (o `P2PChannelClient` ativa `https://` automaticamente na porta `443`).
