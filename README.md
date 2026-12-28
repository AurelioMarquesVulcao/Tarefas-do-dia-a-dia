# Rotina da Casa

PWA em português para o checklist doméstico, cronômetros e análises.

## Estado desta versão

- O protótipo v2 está preservado na tag Git `prototipo-v2` e separado em `frontend/`; o catálogo tem 49 tarefas.
- Há API FastAPI com health/readiness, sessões Argon2, origem/CSRF, catálogo/today e comandos transacionais de cronômetro.
- A interface já usa a API para login, catálogo/checklist, iniciar, pausar, retomar, concluir e cancelar cronômetros. “Usar só neste dispositivo” continua disponível, sem sincronização.
- Interrupções com encadeamento e retomada fora de ordem, cronômetro pausável de intervalo, análises, importação/exportação e sincronização completa do histórico legado ainda não estão implementados. Esta é uma primeira versão utilizável, mas ainda não cobre todo o aceite do guia.
- O primeiro proprietário é criado sem cadastro público. A senha inicial desta instalação ficou fora do repositório, em arquivo restrito no host; entre e altere-a em **Mais → Conta e sincronização**.

## Configuração protegida

Em produção, a configuração fica fora do repositório em `~/.config/rotina-da-casa/app.env` (pasta `0700`, arquivo `0600`). O `.env.example` contém apenas nomes de variáveis. Não registre URI, sessão ou payloads pessoais.

## Operação

```bash
.venv/bin/python -m backend.app.cli doctor
.venv/bin/python -m backend.app.cli migrate --plan
.venv/bin/python -m backend.app.cli migrate --apply
.venv/bin/python -m backend.app.cli bootstrap-owner
.venv/bin/python -m backend.app.cli seed --file backend/seeds/tasks.v1.json
.venv/bin/uvicorn backend.app.main:app --host 127.0.0.1 --port 8088
```

A implantação de produção usa `deploy/rotina-da-casa.service` e systemd de usuário. O OpenAPI não fica exposto em produção. O Tailscale Serve oferece a URL HTTPS e encaminhamento TCP direto na porta 8088, restritos à tailnet; não há exposição pública pela internet.
