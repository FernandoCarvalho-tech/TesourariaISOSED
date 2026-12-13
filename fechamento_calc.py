"""Regras de cálculo do fechamento mensal (repasses, saídas e saldos).

Objetivo:
    Concentrar num só lugar, sem Flask e sem banco, a regra de quanto vai para a
    Sede Mundial, o Fundo e a Sede Regional, e como isso entra no total de saídas
    e nos saldos do fechamento. A tela e o PDF usam o mesmo resultado, então não
    podem mais divergir.

Entradas:
    Valores em reais (float, Decimal ou str). Tudo é convertido para Decimal.
Saídas:
    Decimals já arredondados em centavos (ROUND_HALF_UP).
Dependências:
    Só a biblioteca padrão.

Por que Decimal e arredondamento por linha:
    O relatório antigo somava floats sem arredondar e só formatava no fim, então
    as linhas impressas (545,24 + 109,05 + 181,75 = 836,04) não batiam com o total
    impresso (836,03). Aqui cada repasse é arredondado antes de somar: o total é
    sempre a soma do que aparece no papel.

Versão: 1.0 (2026-12-13)
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Mapping, Union

Numero = Union[int, float, str, Decimal]

CENTAVO = Decimal("0.01")

TAXA_SEDE = Decimal("0.15")
TAXA_FUNDO = Decimal("0.03")
TAXA_REGIONAL = Decimal("0.05")

# Categoria de saída usada para lançar o PAGAMENTO real dos repasses (caixa).
# No fechamento (competência) os repasses entram pelo valor calculado, então
# saídas nessa categoria não são somadas de novo, para não contar em dobro.
CATEGORIA_REPASSES = "Porcentagens"


def dinheiro(valor: Numero | None) -> Decimal:
    """Converte para Decimal com 2 casas, arredondando meio centavo para cima.

    str(float) evita herdar o erro binário do float (ex.: 181.745 vira
    181.74499999... em Decimal(float), mas "181.745" em str).
    """
    if valor is None:
        return Decimal("0.00")
    if not isinstance(valor, Decimal):
        valor = Decimal(str(valor))
    return valor.quantize(CENTAVO, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Repasses:
    """Repasses de um mês, cada linha já arredondada."""

    sede: Decimal
    fundo: Decimal
    regional: Decimal
    dizimo_pastor: Decimal
    incluir_dizimo_pastor: bool

    @property
    def total_taxas(self) -> Decimal:
        """Sede + Fundo + Regional (os 23%), soma das linhas arredondadas."""
        return self.sede + self.fundo + self.regional

    @property
    def total_enviado_sede(self) -> Decimal:
        """O que vai para a Sede Mundial: Sede + Fundo + Dízimo do Pastor."""
        return self.sede + self.fundo + self.dizimo_pastor

    @property
    def total_nas_saidas(self) -> Decimal:
        """Quanto dos repasses entra no total de saídas do mês."""
        extra = self.dizimo_pastor if self.incluir_dizimo_pastor else Decimal("0.00")
        return self.total_taxas + extra


def calcular_repasses(
    total_bruto: Numero,
    dizimo_pastor: Numero | None = 0,
    incluir_dizimo_pastor: bool = False,
) -> Repasses:
    """Calcula os repasses do mês sobre o total bruto de entradas."""
    bruto = dinheiro(total_bruto)
    if bruto < 0:
        raise ValueError(f"total_bruto negativo: {bruto}")
    return Repasses(
        sede=dinheiro(bruto * TAXA_SEDE),
        fundo=dinheiro(bruto * TAXA_FUNDO),
        regional=dinheiro(bruto * TAXA_REGIONAL),
        dizimo_pastor=dinheiro(dizimo_pastor),
        incluir_dizimo_pastor=incluir_dizimo_pastor,
    )


@dataclass(frozen=True)
class ResumoMes:
    """Linha de resumo do fechamento de um mês."""

    total_bruto: Decimal
    total_despesas: Decimal
    total_repasses: Decimal

    @property
    def total_saidas(self) -> Decimal:
        return self.total_despesas + self.total_repasses

    @property
    def saldo_mes(self) -> Decimal:
        return self.total_bruto - self.total_saidas


def calcular_resumo(total_bruto: Numero, total_despesas: Numero, repasses: Repasses) -> ResumoMes:
    """Resumo do mês: despesas lançadas + repasses calculados."""
    return ResumoMes(
        total_bruto=dinheiro(total_bruto),
        total_despesas=dinheiro(total_despesas),
        total_repasses=repasses.total_nas_saidas,
    )


def repasses_acumulados(
    brutos_por_mes: Mapping[str, Numero],
    dizimos_pastor_por_mes: Mapping[str, Numero] | None = None,
    incluir_dizimo_pastor: bool = False,
) -> Decimal:
    """Soma dos repasses de vários meses, calculados e arredondados mês a mês.

    Mês a mês (e não 23% do total acumulado) para o saldo acumulado bater com a
    soma dos fechamentos mensais impressos.
    """
    dizimos = dizimos_pastor_por_mes or {}
    meses = set(brutos_por_mes) | (set(dizimos) if incluir_dizimo_pastor else set())
    total = Decimal("0.00")
    for mes in meses:
        rep = calcular_repasses(
            brutos_por_mes.get(mes, 0), dizimos.get(mes, 0), incluir_dizimo_pastor
        )
        total += rep.total_nas_saidas
    return total
