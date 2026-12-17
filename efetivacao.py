"""Regras da efetivação do fechamento e dos comprovantes (sem Flask e sem banco).

Objetivo:
    1. Efetivação: no dia em que as taxas do mês são enviadas de fato (normalmente
       até o 5º dia útil do mês seguinte), gerar as saídas de pagamento (categoria
       "Porcentagens") com a data REAL do envio, ligadas ao mês de competência do
       fechamento. Assim o saldo das contas bate com o banco no dia a dia e o
       fechamento continua mostrando o mês certo.
    2. Comprovantes: validar e reduzir os arquivos (PDF ou imagem) antes de gravar
       no banco, para o Supabase free (500 MB) aguentar anos de anexos.

Entradas:  valores digitados no formulário (str), bytes do arquivo enviado.
Saídas:    Decimals em centavos, listas de saídas a lançar, bytes prontos p/ gravar.
Dependências: Pillow (já vem com o reportlab) e fechamento_calc.

Versão: 1.0 (2026-12-17)
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from fechamento_calc import dinheiro

# --- Efetivação -------------------------------------------------------------------

# Ordem e rótulos das taxas lançadas como saída. Dízimo do Pastor fica de fora de
# propósito: pela regra confirmada em 13/12/2026 ele NÃO entra nas saídas.
TAXAS_EFETIVACAO = (
    ("sede", "Repasse Sede Mundial (15%)"),
    ("fundo", "Repasse Fundo Sede Mundial (3%)"),
    ("regional", "Repasse Sede Regional (5%)"),
)

_RE_MES = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


class EntradaInvalida(ValueError):
    """Dado do formulário que não pode ser aceito; a mensagem vai para o usuário."""


def validar_mes(mes: str) -> str:
    """Aceita só AAAA-MM (o valor vai para SQL parametrizado e para nomes de arquivo)."""
    mes = (mes or "").strip()
    if not _RE_MES.match(mes):
        raise EntradaInvalida("Mês de referência inválido.")
    return mes


def rotulo_mes(mes: str) -> str:
    """'2026-12' -> '12/2026'."""
    return f"{mes[5:7]}/{mes[:4]}"


def ler_valor(texto: str | None, campo: str) -> Decimal:
    """Converte o valor digitado (aceita vírgula) para Decimal >= 0 em centavos."""
    bruto = (texto or "").strip().replace("R$", "").replace(" ", "")
    if not bruto:
        return Decimal("0.00")
    if "," in bruto:  # formato brasileiro: 1.234,56
        bruto = bruto.replace(".", "").replace(",", ".")
    try:
        valor = dinheiro(Decimal(bruto))
    except InvalidOperation as exc:
        raise EntradaInvalida(f"Valor inválido em {campo}.") from exc
    if valor < 0:
        raise EntradaInvalida(f"Valor negativo em {campo}.")
    return valor


def validar_data_envio(texto: str | None, mes: str) -> date:
    """Data real do envio: obrigatória e não pode ser anterior ao mês do fechamento."""
    try:
        data_envio = date.fromisoformat((texto or "").strip())
    except ValueError as exc:
        raise EntradaInvalida("Informe a data do envio das taxas.") from exc
    inicio_mes = date(int(mes[:4]), int(mes[5:7]), 1)
    if data_envio < inicio_mes:
        raise EntradaInvalida(
            f"A data do envio não pode ser anterior ao mês do fechamento ({rotulo_mes(mes)})."
        )
    return data_envio


@dataclass(frozen=True)
class SaidaRepasse:
    chave: str
    motivo: str
    valor: Decimal


def montar_saidas(mes: str, valores: dict[str, Decimal]) -> list[SaidaRepasse]:
    """Saídas a lançar na efetivação; taxas com valor zero não geram lançamento."""
    saidas = [
        SaidaRepasse(chave, f"{rotulo} - ref. {rotulo_mes(mes)}", valores.get(chave, Decimal("0.00")))
        for chave, rotulo in TAXAS_EFETIVACAO
    ]
    saidas = [s for s in saidas if s.valor > 0]
    if not saidas:
        raise EntradaInvalida("Nenhuma taxa com valor maior que zero para efetivar.")
    return saidas


# --- Comprovantes -----------------------------------------------------------------

TIPOS_COMPROVANTE = {
    "sede": "Sede Mundial (15%)",
    "fundo": "Fundo (3%)",
    "regional": "Sede Regional (5%)",
    "dizimo_pastor": "Dízimo do Pastor",
    "outro": "Outro",
}

# Lado maior da imagem depois de reduzida: legível para conferir valores e datas
# de um comprovante, e em geral fica entre 150 e 400 KB em JPEG.
LADO_MAX_IMAGEM = 1800
QUALIDADE_JPEG = 80
# Barreira contra "bomba de descompressão" (imagem minúscula que explode na RAM).
PIXELS_MAX = 50_000_000

_EXT_SEGURA = re.compile(r"[^A-Za-z0-9._-]+")


class ComprovanteInvalido(ValueError):
    """Arquivo recusado; a mensagem vai para o usuário."""


@dataclass(frozen=True)
class ArquivoPronto:
    nome: str
    mime: str
    conteudo: bytes


def _nome_seguro(nome: str, extensao: str) -> str:
    base = (nome or "comprovante").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    base = base.rsplit(".", 1)[0] if "." in base else base
    base = _EXT_SEGURA.sub("_", base).strip("._") or "comprovante"
    return f"{base[:80]}.{extensao}"


def preparar_comprovante(nome: str, dados: bytes, max_bytes: int) -> ArquivoPronto:
    """Valida o arquivo pelo conteúdo (não pela extensão) e reduz imagens.

    PDF: aceito como está, se couber no limite.
    Imagem (JPG, PNG, WEBP...): corrigida a rotação, reduzida e salva em JPEG.
    """
    if not dados:
        raise ComprovanteInvalido("Arquivo vazio.")

    if dados[:5] == b"%PDF-":
        if len(dados) > max_bytes:
            raise ComprovanteInvalido(
                f"PDF com {len(dados) / 1_048_576:.1f} MB; o limite é "
                f"{max_bytes / 1_048_576:.0f} MB. Gere o comprovante de novo ou envie uma foto."
            )
        return ArquivoPronto(_nome_seguro(nome, "pdf"), "application/pdf", dados)

    from PIL import Image, ImageOps, UnidentifiedImageError

    Image.MAX_IMAGE_PIXELS = PIXELS_MAX
    try:
        with Image.open(io.BytesIO(dados)) as img:
            img.load()
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                fundo = Image.new("RGB", img.size, "white")
                rgba = img.convert("RGBA")
                fundo.paste(rgba, mask=rgba.split()[-1])
                img = fundo
            img.thumbnail((LADO_MAX_IMAGEM, LADO_MAX_IMAGEM))
            saida = io.BytesIO()
            img.save(saida, "JPEG", quality=QUALIDADE_JPEG, optimize=True)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
        raise ComprovanteInvalido(
            "Formato não reconhecido. Envie PDF ou imagem (JPG, PNG)."
        ) from exc

    conteudo = saida.getvalue()
    if len(conteudo) > max_bytes:
        raise ComprovanteInvalido("Imagem grande demais mesmo depois de reduzida.")
    return ArquivoPronto(_nome_seguro(nome, "jpg"), "image/jpeg", conteudo)


def tamanho_legivel(n: int | None) -> str:
    n = int(n or 0)
    if n < 1024:
        return f"{n} B"
    if n < 1_048_576:
        return f"{n / 1024:.0f} KB"
    return f"{n / 1_048_576:.1f} MB".replace(".", ",")
