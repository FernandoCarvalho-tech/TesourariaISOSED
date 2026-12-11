# Keepalive do Supabase (plano free)

## Problema
O Supabase free pausa o projeto quando não vê atividade suficiente em 7 dias.
O projeto `tesouraria-sosed` foi pausado em 23/10, 29/10, 06/11, 24/11, 04/12 e
11/12/2026. Desde 25/10 o UptimeRobot chama `/health` a cada 5 min e o `/health`
faz `SELECT 1` pelo pooler. Entre 06/12 e 11/12 esse `SELECT 1` respondeu 200
o tempo todo, e houve uso real (lançamentos em 06/12), e o projeto foi pausado
mesmo assim. Conclusão: consulta direta pelo pooler não conta como atividade.

## Solução
Gerar atividade pela API REST do Supabase (PostgREST), que é o caminho que o
Supabase reconhece como "requisição do app":

```
UptimeRobot --(5 min)--> /health --(no máx. 1x a cada 6 h, em thread)-->
  POST https://<ref>.supabase.co/rest/v1/rpc/keepalive_ping
  -> grava last_ping na tabela public.keepalive (1 linha)
```

- Sem agendador novo e sem custo: reaproveita o UptimeRobot que já existe.
- O ping nunca altera a resposta do `/health` nem atrasa ela (roda em thread).
- Falha só vai para o log (`keepalive: HTTP 404`, `keepalive: falha de rede`),
  sem a chave. Após falha, nova tentativa no máximo a cada 15 min.
- Desativado automaticamente se `SUPABASE_URL` ou `SUPABASE_KEEPALIVE_KEY`
  não estiverem definidas.

## Segurança
- A chave usada é a **publishable** (`sb_publishable_...`) ou a anon legada.
  Na migração, essa chave só ganha `EXECUTE` em `keepalive_ping()`; a tabela
  tem RLS ligado e nenhum acesso direto.
- A função é `SECURITY DEFINER` com `search_path` fixo.
- A chave fica só na variável de ambiente do Render.

## Implantação (nesta ordem)
1. Supabase > SQL Editor: rodar `sql/2026-12-11_keepalive.sql`.
2. Render > tesouraria-sosed > Environment: criar `SUPABASE_URL` e
   `SUPABASE_KEEPALIVE_KEY` (opcional: `KEEPALIVE_INTERVAL_H`, padrão 6).
3. Merge na `main` (deploy automático).
4. Conferir nos logs do Render a linha `keepalive: ok (last_ping=...)` e, no
   Supabase, `select * from public.keepalive;`.

## Monitorar
- Log do Render: `keepalive: ok` cerca de 4x por dia.
- Se chegar e-mail "is going to be paused" mesmo assim, avisar: o próximo
  passo é aumentar a frequência ou, se o sistema for crítico, o plano Pro.

## Testes
`pip install pytest && python -m pytest -q tests` (sem rede e sem banco).

## Rollback
Remover as duas variáveis no Render (desativa na hora) e, se quiser, rodar o
bloco de rollback do arquivo SQL.
