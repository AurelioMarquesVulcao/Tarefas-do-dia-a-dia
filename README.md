# Rotina da Casa

PWA em português para o checklist doméstico, cronômetros e análises.

## Estado desta versão

- O protótipo v2 está preservado na tag Git `prototipo-v2` e separado em `frontend/`; o catálogo tem 49 tarefas.
- Há API FastAPI com health/readiness, sessões Argon2, origem/CSRF, catálogo/today e comandos transacionais de cronômetro.
- A interface usa a API para catálogo/checklist e cronômetros; interrupções encadeadas, retomada fora de ordem, intervalo pausável, análises por dia/mês e importação/exportação v1 estão implementados.
- A importação rejeita sessões legadas abertas ou ambíguas para revisão manual; não ativa automaticamente cronômetros do protótipo. O perfil do navegador antigo deve ser preservado até validar uma exportação e a prévia.
- O primeiro proprietário é criado sem cadastro público. Nesta instalação, o pedido da proprietária ativou sessão automática do usuário `Aurelio` somente pela tailnet. Qualquer dispositivo autorizado na tailnet pode editar os dados; não há login por senha na interface.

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
