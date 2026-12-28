# Rotina da Casa

Aplicação privada para checklist doméstico, cronômetros e análises compartilhados.

## Estado

A interface v2 foi preservada na tag Git `prototipo-v2` e organizada em `frontend/`; o catálogo v1 contém 49 tarefas. O backend ainda não está pronto para dados reais. Não apontar esta versão a um banco de produção nem habilitar acesso remoto antes de concluir autenticação, isolamento por casa, idempotência, transações e os testes de aceite do guia original.

A configuração protegida esperada é `~/.config/rotina-da-casa/app.env` (diretório 0700, arquivo 0600). `.env.example` contém nomes, nunca valores secretos.

## Desenvolvimento

Requer Python 3.11+. Instale dependências com `python -m pip install -e '.[test]'`. Os comandos do serviço serão documentados quando o backend estiver implementado.
