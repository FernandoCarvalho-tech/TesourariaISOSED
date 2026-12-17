# Efetivação das taxas e comprovantes

## O que faz
- **Efetivar** (Fechamento > Envio das taxas): no dia em que as taxas do mês são
  enviadas de fato (normalmente até o 5º dia útil do mês seguinte), lança 3 saídas
  na categoria "Porcentagens" (Sede 15%, Fundo 3%, Regional 5%) com a **data real
  do envio** e a conta escolhida, ligadas ao **mês do fechamento** (competência).
  - Valores vêm preenchidos com o cálculo e podem ser ajustados antes de efetivar.
  - Um mês só pode ser efetivado uma vez (UNIQUE em `fechamento_efetivacoes.mes`);
    tudo numa transação: ou lança tudo, ou nada.
  - Dízimo do Pastor **não** vira saída (regra de 13/12/2026); só o comprovante.
  - Se entradas do mês mudarem depois, a tela avisa a diferença.
  - **Desfazer** (só admin) apaga a efetivação e as saídas geradas; comprovantes ficam.
  - Saída gerada pela efetivação não pode ser excluída avulsa no Extrato.
- **Comprovantes**: PDF ou foto por mês e por pagamento (Sede, Fundo, Regional,
  Dízimo do Pastor, Outro). Fotos são reduzidas (lado máx. 1800 px, JPEG 80);
  PDF até `COMPROVANTE_MAX_MB`. Download individual ou ZIP do mês.

## Banco
Migração automática e só aditiva no `init_db()`:
`fechamento_efetivacoes`, `comprovantes` (BYTEA) e `saidas.efetivacao_id`.
Rollback: o código antigo ignora essas tabelas/coluna; para remover de vez,
`ALTER TABLE saidas DROP COLUMN efetivacao_id; DROP TABLE comprovantes, fechamento_efetivacoes;`.

## Espaço
Comprovante típico: 100–400 KB. 4 por mês ≈ 10–20 MB por ano, bem abaixo dos
500 MB do Supabase free. A tela mostra o total usado.

## Testes
`pytest` (unitários). Ponta a ponta, num Postgres descartável:
`TEST_DATABASE_URL=postgresql://... pytest tests/test_efetivacao_integracao.py`
(o teste APAGA o schema: nunca use a URL de produção).
