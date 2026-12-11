-- =============================================================================
-- 2026-12-11_keepalive.sql
-- Objetivo : dar ao Supabase (plano free) atividade real pela API REST, para o
--            projeto não ser pausado por inatividade. O SELECT 1 do /health,
--            feito pelo pooler, não foi contado como atividade.
-- Cria     : tabela public.keepalive (1 linha, sem dado pessoal) e a função
--            public.keepalive_ping(), a ÚNICA coisa que a chave publishable/anon
--            pode executar aqui.
-- Onde     : Supabase > SQL Editor do projeto tesouraria-sosed (rodar uma vez).
-- Idempotente: pode rodar de novo sem duplicar nada.
-- Rollback : ver bloco no fim do arquivo.
-- Versão 1.0 - 2026-12-11
-- =============================================================================

begin;

create table if not exists public.keepalive (
    id        smallint    primary key default 1 check (id = 1),
    last_ping timestamptz not null default now(),
    pings     bigint      not null default 0
);

insert into public.keepalive (id) values (1) on conflict (id) do nothing;

-- Ninguém de fora lê ou escreve a tabela diretamente; só via função.
alter table public.keepalive enable row level security;
revoke all on table public.keepalive from anon, authenticated;

-- SECURITY DEFINER: roda com o dono da função, então anon não precisa de
-- permissão na tabela. search_path fixo evita sequestro de objetos.
create or replace function public.keepalive_ping()
returns timestamptz
language sql
security definer
set search_path = public, pg_temp
as $$
    insert into public.keepalive as k (id, last_ping, pings)
    values (1, now(), 1)
    on conflict (id) do update
        set last_ping = now(),
            pings     = k.pings + 1
    returning last_ping;
$$;

revoke all on function public.keepalive_ping() from public;
revoke all on function public.keepalive_ping() from anon, authenticated;
grant execute on function public.keepalive_ping() to anon;

commit;

-- Faz a API REST enxergar a função nova na hora.
notify pgrst, 'reload schema';

-- Teste rápido (no SQL Editor):
--   select public.keepalive_ping();
--   select * from public.keepalive;

-- -----------------------------------------------------------------------------
-- Rollback (só se quiser desfazer):
--   drop function if exists public.keepalive_ping();
--   drop table if exists public.keepalive;
-- -----------------------------------------------------------------------------
