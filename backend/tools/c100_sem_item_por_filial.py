"""Documentos sem item na EFD ICMS/IPI (C100 + C190 e CF-e SAT C800 + C850), por filial.

Complemento de `c170_entradas_por_filial.py`. Lá sai todo item de nota de
entrada; aqui saem **os documentos que a EFD traz sem item**, que são os que
pedem o XML para a CAT 42:

* **entrada sem C170** — no acervo medido (empresa 17, 14/12/2026) são as notas
  de emissão própria (`IND_EMIT = 0`), 34% das entradas, quase todas de uma
  filial só;
* **saída em C100** — a EFD de saída não leva C170 (nota modelo 55 e NFC-e
  modelo 65 vêm só com C100 e C190);
* **CF-e SAT (C800)** — a venda ao consumidor até o fim do SAT em SP. Na
  empresa 17 é o grosso da saída de 2020 a 2025 (só a matriz tem ~1,2 milhão
  por ano) e o arquivo não traz o item (não há C810): o XML é a única fonte.

Cada documento leva o resumo do analítico dele (C190 da nota, C850 do cupom):
quais CFOP e CST e se há indício de ST pelo mesmo critério da série do de-para
(`SQL_CST_ST`/`SQL_CFOP_ST`, reescrito em Python em `tem_st` para o cupom). É
o indício que deixa pedir só o XML que interessa ao ressarcimento.

Saída, por filial:

* `C100_sem_item_<cnpj>_<loja>.xlsx` — uma linha por nota C100, abas
  `ENTRADA_SEM_ITEM_n` e `SAIDA_n`, com participante (0150) e somas do C190;
* `chaves/..._chaves.csv` — as chaves das notas C100;
* `chaves/..._chaves_sat.csv` — as chaves dos CF-e SAT. **O SAT não vai para
  planilha**: são dezenas de milhões de cupons (mais de cem abas de 1 milhão);
  o total por mês está no resumo.

O resumo (`00_RESUMO_C100_sem_item_Todas_Filiais.xlsx`) traz o controle por
filial e por arquivo, os totais por modelo e por CFOP/CST — estes do C190 e do
C850, que é onde o valor por CFOP mora.

O que fica de fora é contado, não some: entrada **com** item (está na planilha
do C170), C190 sem C100, C850 sem C800, C170 de saída, o cupom de ECF
(C405/C460) e o SAT consolidado (C860) — estes por arquivo em `Arquivos_EFD`.

A leitura, a retomada por partes, a escolha entre original e retificadora e a
gravação em ZIP64 com quebra de aba são as do C170 (ver o topo daquele módulo);
aqui só muda o que se recorta.

Uso:
    c100_sem_item_por_filial.py <destino> --origem <pasta> [--origem <pasta> ...]
        [--de AAAA-MM] [--ate AAAA-MM] [--leitores 6] [--escritores 3]
        [--so-listar]
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import time
from collections import defaultdict
from concurrent.futures import as_completed
from dataclasses import asdict, dataclass

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from cat.infraestrutura.sped.leitor import campos, codificacao_de
from cat.infraestrutura.sped.registros_icms import CAMPOS
from cat.log import configurar, obter_log
from tools.c170_entradas_por_filial import (
    LINHAS_POR_ABA,
    PASTA_DAS_PARTES,
    PASTA_DO_RASCUNHO,
    _PROIBIDO_EM_NOME,
    Arquivo,
    _dentro,
    _executor,
    _gravar_aba,
    _livro,
    achar_arquivos,
    escolher_versoes,
)
from tools.depara_serie_passos import SQL_CFOP_ST, SQL_CST_ST

log = obter_log(__name__)

ENTRADA = "ENTRADA SEM ITEM"
SAIDA = "SAÍDA"
SAIDA_SAT = "SAÍDA CF-e SAT"
ABA_DO_TIPO = {ENTRADA: "ENTRADA_SEM_ITEM", SAIDA: "SAIDA"}

# campos do C100 que vão para a nota, com o nome da planilha
_DO_C100 = {
    "IND_OPER": "IND_OPER", "IND_EMIT": "IND_EMIT", "COD_PART": "COD_PART",
    "COD_MOD": "COD_MOD", "COD_SIT": "COD_SIT", "SER": "SER", "NUM_DOC": "NUM_DOC",
    "CHV_NFE": "CHV_NFE", "DT_DOC": "DT_DOC", "DT_E_S": "DT_E_S", "VL_DOC": "VL_DOC",
    "VL_DESC": "VL_DESC", "VL_MERC": "VL_MERC", "VL_FRT": "VL_FRT", "VL_SEG": "VL_SEG",
    "VL_OUT_DA": "VL_OUT_DA", "VL_BC_ICMS": "VL_BC_ICMS", "VL_ICMS": "VL_ICMS",
    "VL_BC_ICMS_ST": "VL_BC_ICMS_ST", "VL_ICMS_ST": "VL_ICMS_ST", "VL_IPI": "VL_IPI",
}
_DO_C190 = ("CST_ICMS", "CFOP", "ALIQ_ICMS", "VL_OPR", "VL_BC_ICMS", "VL_ICMS",
            "VL_BC_ICMS_ST", "VL_ICMS_ST", "VL_RED_BC", "VL_IPI")
_DO_0150 = ("PARTICIPANTE", "CNPJ_CPF_PART", "IE_PART", "COD_MUN_PART")

# C800 e C850 não estão no leiaute do sistema (`registros_icms.CAMPOS`), que não
# lê cupom. Ordem do Guia Prático da EFD ICMS/IPI, conferida numa EFD de
# janeiro/2025 da empresa 17: |C800|59|00|584902|02012025|81,4|0,29|1,34||77131|
# <chave>|5|81,4|0|1,4|0|0| e |C850|000|5102|18|7,79|7,79|1,4||
C800 = ("REG", "COD_MOD", "COD_SIT", "NUM_CFE", "DT_DOC", "VL_CFE", "VL_PIS",
        "VL_COFINS", "CNPJ_CPF", "NR_SAT", "CHV_CFE", "VL_DESC", "VL_MERC",
        "VL_OUT_DA", "VL_ICMS", "VL_PIS_ST", "VL_COFINS_ST")
C850 = ("REG", "CST_ICMS", "CFOP", "ALIQ_ICMS", "VL_OPR", "VL_BC_ICMS", "VL_ICMS", "COD_OBS")
_DO_C800 = ("COD_MOD", "COD_SIT", "NUM_CFE", "DT_DOC", "VL_CFE", "VL_DESC", "VL_MERC",
            "VL_ICMS", "CNPJ_CPF", "NR_SAT", "CHV_CFE")

P_C100 = {c: CAMPOS["C100"].index(campo) for c, campo in _DO_C100.items()}
P_C190 = {c: CAMPOS["C190"].index(c) for c in _DO_C190}
P_C800 = {c: C800.index(c) for c in _DO_C800}
P_C850 = {c: C850.index(c) for c in ("CST_ICMS", "CFOP", "ALIQ_ICMS", "VL_OPR", "VL_BC_ICMS",
                                     "VL_ICMS")}
P_0150 = {c: CAMPOS["0150"].index(c) for c in ("NOME", "CNPJ", "CPF", "IE", "COD_MUN")}
P_0000 = {c: CAMPOS["0000"].index(c) for c in ("COD_FIN", "DT_INI", "NOME", "CNPJ")}

# a parte guarda texto, como veio do arquivo; número e data viram tipo na montagem
COLUNAS_DA_NOTA: tuple[str, ...] = (
    "TIPO", "IND_OPER", "IND_EMIT", "COD_PART", *_DO_0150,
    "COD_MOD", "COD_SIT", "SER", "NUM_DOC", "CHV_NFE", "DT_DOC", "DT_E_S",
    "VL_DOC", "VL_DESC", "VL_MERC", "VL_FRT", "VL_SEG", "VL_OUT_DA", "VL_BC_ICMS",
    "VL_ICMS", "VL_BC_ICMS_ST", "VL_ICMS_ST", "VL_IPI", "LINHA",
)
COLUNAS_DO_C190: tuple[str, ...] = ("LINHA", *_DO_C190)
COLUNAS_DO_SAT: tuple[str, ...] = (*_DO_C800, "QTD_C850", "CFOPS", "CSTS_ICMS",
                                   "INDICIO_ST", "LINHA")
COLUNAS_DO_C850 = ("CST_ICMS", "CFOP", "ALIQ_ICMS", "QTD_C850", "VL_OPR", "VL_BC_ICMS",
                   "VL_ICMS")

# as colunas da planilha, na ordem
COLUNAS: tuple[str, ...] = (
    "CNPJ_LOJA", "LOJA", "COMPETENCIA", *COLUNAS_DA_NOTA[:-1],
    "QTD_C190", "CFOPS", "CSTS_ICMS", "C190_VL_OPR", "C190_VL_BC_ICMS", "C190_VL_ICMS",
    "C190_VL_BC_ICMS_ST", "C190_VL_ICMS_ST", "INDICIO_ST", "ARQUIVO",
)
NUMERICAS = frozenset({
    "VL_DOC", "VL_DESC", "VL_MERC", "VL_FRT", "VL_SEG", "VL_OUT_DA", "VL_BC_ICMS",
    "VL_ICMS", "VL_BC_ICMS_ST", "VL_ICMS_ST", "VL_IPI",
})
DATAS = ("DT_DOC", "DT_E_S")
VALORES_DO_C190 = ("VL_OPR", "VL_BC_ICMS", "VL_ICMS", "VL_BC_ICMS_ST", "VL_ICMS_ST")

NOME_DO_RESUMO = "00_RESUMO_C100_sem_item_Todas_Filiais.xlsx"
PASTA_DAS_CHAVES = "chaves"
LINHAS_POR_BLOCO = 200_000  # a parte é gravada em blocos: a memória não cresce com o arquivo

_CST_ST = frozenset({"10", "30", "60", "70"})
_CSOSN_ST = frozenset({"201", "202", "203", "500"})
_CFOP_ST = frozenset({"40", "41", "65"})


def tem_st(cst: str, cfop: str) -> bool:
    """O critério de `SQL_CST_ST`/`SQL_CFOP_ST`, para o analítico do cupom.

    Um teste confere que os dois dão a mesma resposta.
    """
    return (cst[-2:] in _CST_ST or cst in _CSOSN_ST
            or cfop.replace(".", "")[1:3] in _CFOP_ST)


def _valor(texto: str) -> float:
    if not texto:
        return 0.0
    try:
        return float(texto.replace(",", "."))
    except ValueError:
        return 0.0


@dataclass
class Leitura:
    """O que a leitura de um arquivo apurou. Vira o `.json` ao lado da parte."""

    arquivo: str
    caminho: str
    origem: int
    tamanho: int
    modificado: float
    parte: str = ""
    cnpj: str = ""
    competencia: str = ""
    cod_fin: str = ""
    nome: str = ""
    fantasia: str = ""
    linhas: int = 0
    linhas_tortas: int = 0
    c100_entrada: int = 0
    c100_entrada_com_item: int = 0
    c100_entrada_sem_item: int = 0
    c100_saida: int = 0
    c170_de_saida: int = 0
    c190_gravado: int = 0
    c190_sem_c100: int = 0
    nota_sem_0150: int = 0
    c800: int = 0
    c800_com_st: int = 0
    c850: int = 0
    c850_sem_c800: int = 0
    c405: int = 0
    c460: int = 0
    c860: int = 0
    tem_9999: bool = False
    segundos: float = 0.0


def _campo(campos_da_linha: list[str], posicao: int) -> str:
    return campos_da_linha[posicao] if posicao < len(campos_da_linha) else ""


class _Escritor:
    """Grava uma tabela de texto em blocos, para a parte não ocupar a memória toda."""

    def __init__(self, caminho: str, colunas: tuple[str, ...]):
        self.colunas = colunas
        self.esquema = pa.schema([(c, pa.string()) for c in colunas])
        self.dados: dict[str, list[str]] = {c: [] for c in colunas}
        self.escritor = pq.ParquetWriter(caminho, self.esquema, compression="zstd")

    def pendentes(self) -> int:
        return len(self.dados[self.colunas[0]])

    def descarregar(self) -> None:
        if self.pendentes():
            self.escritor.write_table(pa.table(self.dados, schema=self.esquema))
            self.dados = {c: [] for c in self.colunas}

    def fechar(self) -> None:
        self.descarregar()
        self.escritor.close()


@dataclass
class Destinos:
    """Os quatro arquivos de uma parte."""

    notas: str
    c190: str
    sat: str
    c850: str

    @classmethod
    def da_parte(cls, notas: str) -> "Destinos":
        base = notas[: -len(".notas.parquet")]
        return cls(notas, base + ".c190.parquet", base + ".sat.parquet", base + ".c850.parquet")

    def todos(self) -> tuple[str, ...]:
        return (self.notas, self.c190, self.sat, self.c850)


def ler_arquivo(caminho: str, destinos: Destinos) -> Leitura:
    """Uma passada: cada documento fecha quando chega o próximo (ou o fim do bloco C).

    Só então se sabe se a entrada teve item. A nota de entrada com item e os C190
    dela são descartados aqui: estão na planilha do C170.
    """
    estado = os.stat(caminho)
    leitura = Leitura(os.path.basename(caminho), caminho, -1, estado.st_size, estado.st_mtime)
    notas = _Escritor(destinos.notas, COLUNAS_DA_NOTA)
    c190 = _Escritor(destinos.c190, COLUNAS_DO_C190)
    sat = _Escritor(destinos.sat, COLUNAS_DO_SAT)
    analitico_sat: dict[tuple[str, str, str], list[float]] = {}
    participantes: dict[str, list[str]] = {}
    codificacao = codificacao_de(caminho)
    nota: list[str] | None = None
    linha_da_nota = 0
    itens = 0
    analiticos: list[list[str]] = []
    cupom: list[str] | None = None
    linha_do_cupom = 0
    cfops: set[str] = set()
    csts: set[str] = set()
    qtd_c850 = 0
    st_do_cupom = False
    inicio = time.time()

    def fechar_nota() -> None:
        nonlocal nota, itens, analiticos
        if nota is None:
            return
        entrada = _campo(nota, 1) == "0"
        if entrada and itens:
            leitura.c100_entrada_com_item += 1
        else:
            if entrada:
                leitura.c100_entrada_sem_item += 1
            else:
                leitura.c170_de_saida += itens
            d = notas.dados
            d["TIPO"].append(ENTRADA if entrada else SAIDA)
            for coluna, posicao in P_C100.items():
                d[coluna].append(_campo(nota, posicao))
            parte = participantes.get(_campo(nota, P_C100["COD_PART"]))
            if parte is None:
                if _campo(nota, P_C100["COD_PART"]):
                    leitura.nota_sem_0150 += 1
                parte = ["", "", "", ""]
            for coluna, valor in zip(_DO_0150, parte):
                d[coluna].append(valor)
            d["LINHA"].append(str(linha_da_nota))
            g = c190.dados
            for analitico in analiticos:
                g["LINHA"].append(str(linha_da_nota))
                for coluna in _DO_C190:
                    g[coluna].append(_campo(analitico, P_C190[coluna]))
            leitura.c190_gravado += len(analiticos)
            if notas.pendentes() >= LINHAS_POR_BLOCO:
                notas.descarregar()
                c190.descarregar()
        nota = None
        itens = 0
        analiticos = []

    def fechar_cupom() -> None:
        nonlocal cupom, cfops, csts, qtd_c850, st_do_cupom
        if cupom is None:
            return
        d = sat.dados
        for coluna, posicao in P_C800.items():
            d[coluna].append(_campo(cupom, posicao))
        d["QTD_C850"].append(str(qtd_c850))
        d["CFOPS"].append(" / ".join(sorted(cfops)))
        d["CSTS_ICMS"].append(" / ".join(sorted(csts)))
        d["INDICIO_ST"].append("sim" if st_do_cupom else "")
        d["LINHA"].append(str(linha_do_cupom))
        if st_do_cupom:
            leitura.c800_com_st += 1
        if sat.pendentes() >= LINHAS_POR_BLOCO:
            sat.descarregar()
        cupom = None
        cfops, csts, qtd_c850, st_do_cupom = set(), set(), 0, False

    try:
        with open(caminho, "rb", buffering=8 * 1024 * 1024) as arquivo:
            for numero, bruta in enumerate(arquivo, start=1):
                leitura.linhas = numero
                if bruta[:1] != b"|" or bruta[5:6] != b"|":
                    leitura.linhas_tortas += 1
                    continue
                registro = bruta[1:5]
                if registro == b"C850":
                    leitura.c850 += 1
                    if cupom is None:
                        leitura.c850_sem_c800 += 1
                        continue
                    f = campos(bruta.decode(codificacao, errors="replace"))
                    cst, cfop = _campo(f, P_C850["CST_ICMS"]), _campo(f, P_C850["CFOP"])
                    qtd_c850 += 1
                    if cfop:
                        cfops.add(cfop)
                    if cst:
                        csts.add(cst)
                    if tem_st(cst, cfop):
                        st_do_cupom = True
                    chave = (cst, cfop, _campo(f, P_C850["ALIQ_ICMS"]))
                    soma = analitico_sat.get(chave)
                    if soma is None:
                        soma = analitico_sat[chave] = [0, 0.0, 0.0, 0.0]
                    soma[0] += 1
                    soma[1] += _valor(_campo(f, P_C850["VL_OPR"]))
                    soma[2] += _valor(_campo(f, P_C850["VL_BC_ICMS"]))
                    soma[3] += _valor(_campo(f, P_C850["VL_ICMS"]))
                elif registro == b"C800":
                    fechar_nota()
                    fechar_cupom()
                    cupom = campos(bruta.decode(codificacao, errors="replace"))
                    linha_do_cupom = numero
                    leitura.c800 += 1
                elif registro == b"C190":
                    if nota is None:
                        leitura.c190_sem_c100 += 1
                    else:
                        analiticos.append(campos(bruta.decode(codificacao, errors="replace")))
                elif registro == b"C170":
                    itens += 1
                elif registro == b"C100":
                    fechar_nota()
                    fechar_cupom()
                    nota = campos(bruta.decode(codificacao, errors="replace"))
                    linha_da_nota = numero
                    if _campo(nota, 1) == "0":
                        leitura.c100_entrada += 1
                    else:
                        leitura.c100_saida += 1
                elif registro[:2] == b"C1" or registro[:3] in (b"C81", b"C85"):
                    continue  # filho do C100 ou do C800 que não interessa (C110, C195, C855...)
                elif registro[:1] == b"C" or registro in (b"D001", b"E001", b"9999"):
                    # qualquer outro registro do bloco C, ou o fim dele, encerra o documento
                    fechar_nota()
                    fechar_cupom()
                    if registro == b"C405":
                        leitura.c405 += 1
                    elif registro == b"C460":
                        leitura.c460 += 1
                    elif registro == b"C860":
                        leitura.c860 += 1
                    elif registro == b"9999":
                        leitura.tem_9999 = True
                        break
                elif registro == b"0150":
                    f = campos(bruta.decode(codificacao, errors="replace"))
                    documento = _campo(f, P_0150["CNPJ"]) or _campo(f, P_0150["CPF"])
                    participantes[_campo(f, 1)] = [_campo(f, P_0150["NOME"]), documento,
                                                   _campo(f, P_0150["IE"]),
                                                   _campo(f, P_0150["COD_MUN"])]
                elif registro == b"0000":
                    f = campos(bruta.decode(codificacao, errors="replace"))
                    leitura.cnpj = _campo(f, P_0000["CNPJ"])
                    leitura.cod_fin = _campo(f, P_0000["COD_FIN"])
                    leitura.nome = _campo(f, P_0000["NOME"])
                    inicio_do_periodo = _campo(f, P_0000["DT_INI"])
                    if len(inicio_do_periodo) == 8:
                        leitura.competencia = f"{inicio_do_periodo[4:]}-{inicio_do_periodo[2:4]}"
                elif registro == b"0005":
                    leitura.fantasia = _campo(campos(bruta.decode(codificacao, errors="replace")),
                                              1).strip()
        # arquivo cortado antes do fim do bloco C: o último documento ainda vale
        fechar_nota()
        fechar_cupom()
    finally:
        notas.fechar()
        c190.fechar()
        sat.fechar()
    chaves = sorted(analitico_sat)
    pq.write_table(pa.table({
        "CST_ICMS": [c[0] for c in chaves], "CFOP": [c[1] for c in chaves],
        "ALIQ_ICMS": [c[2] for c in chaves],
        "QTD_C850": pa.array([analitico_sat[c][0] for c in chaves], type=pa.int64()),
        "VL_OPR": pa.array([round(analitico_sat[c][1], 2) for c in chaves], type=pa.float64()),
        "VL_BC_ICMS": pa.array([round(analitico_sat[c][2], 2) for c in chaves], type=pa.float64()),
        "VL_ICMS": pa.array([round(analitico_sat[c][3], 2) for c in chaves], type=pa.float64()),
    }, schema=pa.schema([("CST_ICMS", pa.string()), ("CFOP", pa.string()),
                         ("ALIQ_ICMS", pa.string()), ("QTD_C850", pa.int64()),
                         ("VL_OPR", pa.float64()), ("VL_BC_ICMS", pa.float64()),
                         ("VL_ICMS", pa.float64())])), destinos.c850, compression="zstd")
    leitura.segundos = round(time.time() - inicio, 2)
    return leitura


def _nome_da_parte(arquivo: Arquivo) -> str:
    return f"{os.path.splitext(arquivo.nome)[0]}__{arquivo.tamanho}.notas.parquet"


def extrair_parte(arquivo: Arquivo, pasta_partes: str) -> Leitura:
    """Lê o arquivo e grava as quatro tabelas. Se a parte já fechou, só a devolve."""
    nome = _nome_da_parte(arquivo)
    finais = Destinos.da_parte(os.path.join(pasta_partes, nome))
    marca = finais.notas + ".json"
    if os.path.isfile(marca) and all(os.path.isfile(p) for p in finais.todos()):
        with open(marca, encoding="utf-8") as f:
            return Leitura(**json.load(f))
    provisorios = Destinos(*(p + ".tmp" for p in finais.todos()))
    try:
        leitura = ler_arquivo(arquivo.caminho, provisorios)
    except OSError as erro:
        log.error("arquivo não abriu", extra={"arquivo": arquivo.caminho, "motivo": str(erro)})
        raise
    leitura.origem = arquivo.origem
    leitura.parte = nome
    if not leitura.cnpj or not leitura.competencia:
        log.warning("arquivo sem 0000 legível: não é EFD ICMS/IPI ou veio cortado",
                    extra={"arquivo": arquivo.caminho, "linhas": leitura.linhas})
    if not leitura.tem_9999:
        log.warning("arquivo sem |9999|: pode estar truncado",
                    extra={"arquivo": arquivo.caminho, "linhas": leitura.linhas,
                           "bytes": leitura.tamanho})
    for provisorio, final in zip(provisorios.todos(), finais.todos()):
        os.replace(provisorio, final)
    with open(marca + ".tmp", "w", encoding="utf-8") as f:
        json.dump(asdict(leitura), f, ensure_ascii=False)
    os.replace(marca + ".tmp", marca)
    return leitura


def _sql(texto: str) -> str:
    return texto.replace("'", "''")


def _num(coluna: str) -> str:
    return f"TRY_CAST(replace(nullif(trim({coluna}), ''), ',', '.') AS DOUBLE)"


def _data(coluna: str) -> str:
    return f"TRY_STRPTIME(nullif({coluna}, ''), '%d%m%Y')::DATE"


def _select_da_nota(parte_notas: str, arquivo: str, cnpj: str, competencia: str, loja: str,
                    tipo: str) -> str:
    """A nota tipada, com o resumo dos C190 dela, na ordem do arquivo."""
    parte_c190 = Destinos.da_parte(parte_notas).c190
    expressoes = [f"'{cnpj}' AS CNPJ_LOJA", f"'{_sql(loja)}' AS LOJA",
                  f"'{competencia}' AS COMPETENCIA"]
    for coluna in COLUNAS_DA_NOTA[:-1]:
        if coluna in NUMERICAS:
            expressoes.append(f"{_num('n.' + coluna)} AS {coluna}")
        elif coluna in DATAS:
            expressoes.append(f"{_data('n.' + coluna)} AS {coluna}")
        else:
            expressoes.append(f"nullif(n.{coluna}, '') AS {coluna}")
    expressoes += [
        "coalesce(g.qtd, 0) AS QTD_C190", "g.cfops AS CFOPS", "g.csts AS CSTS_ICMS",
        *[f"g.{v} AS C190_{v}" for v in VALORES_DO_C190],
        f"CASE WHEN coalesce(g.st, false) OR coalesce({_num('n.VL_ICMS_ST')}, 0) > 0 "
        "THEN 'sim' END AS INDICIO_ST",
        f"'{_sql(arquivo)}' AS ARQUIVO",
    ]
    st = (f"{SQL_CST_ST.format(cst='CST_ICMS')} OR {SQL_CFOP_ST.format(cfop='CFOP')}"
          f" OR coalesce({_num('VL_BC_ICMS_ST')}, 0) > 0 OR coalesce({_num('VL_ICMS_ST')}, 0) > 0")
    somas = ", ".join(f"round(sum(coalesce({_num(v)}, 0)), 2) AS {v}" for v in VALORES_DO_C190)
    return f"""
        WITH g AS (
            SELECT LINHA, count(*) AS qtd,
                   array_to_string(list_sort(list_distinct(list(nullif(CFOP, '')))), ' / ') AS cfops,
                   array_to_string(list_sort(list_distinct(list(nullif(CST_ICMS, '')))), ' / ') AS csts,
                   {somas}, bool_or({st}) AS st
            FROM read_parquet('{_sql(parte_c190)}') GROUP BY LINHA)
        SELECT {", ".join(expressoes)}
        FROM read_parquet('{_sql(parte_notas)}') n LEFT JOIN g ON g.LINHA = n.LINHA
        WHERE n.TIPO = '{tipo}'
        ORDER BY TRY_CAST(n.LINHA AS BIGINT)"""


def nome_da_planilha(cnpj: str, fantasia: str) -> str:
    loja = _PROIBIDO_EM_NOME.sub(" ", fantasia).strip() or "SEM NOME"
    return f"C100_sem_item_{cnpj}_{loja}.xlsx"


def _conexao(rascunho: str, memoria: str = "1GB") -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute(f"SET temp_directory = '{_sql(rascunho)}'")
    con.execute(f"SET memory_limit = '{memoria}'")
    con.execute("SET threads = 2")
    return con


CABECALHO_CHAVES = ("CHV_NFE", "TIPO", "COD_MOD", "COD_SIT", "COMPETENCIA", "DT_DOC", "VL_DOC",
                    "INDICIO_ST", "CFOPS", "CSTS_ICMS")
CABECALHO_CHAVES_SAT = ("CHV_CFE", "COD_SIT", "COMPETENCIA", "DT_DOC", "VL_CFE", "NR_SAT",
                        "INDICIO_ST", "CFOPS", "CSTS_ICMS")


def _escrever_csv(caminho: str, cabecalho: tuple[str, ...], cursores) -> int:
    """CSV em `;`, escrito em fluxo: um cursor por vez, lote a lote.

    Em fluxo e não num `COPY` só: juntar as consultas de 80 meses numa estourou
    a memória do DuckDB na empresa 17 (14/12/2026)."""
    linhas = 0
    with open(caminho + ".tmp", "w", newline="", encoding="utf-8") as f:
        escritor = csv.writer(f, delimiter=";")
        escritor.writerow(cabecalho)
        for cursor in cursores:
            while lote := cursor.fetchmany(50_000):
                escritor.writerows(lote)
                linhas += len(lote)
    os.replace(caminho + ".tmp", caminho)
    return linhas


def _linhas_do_csv(caminho: str) -> int:
    with open(caminho, encoding="utf-8") as f:
        return sum(1 for _ in f) - 1


def _caminho_das_chaves(destino: str, cnpj: str, fantasia: str) -> str:
    pasta = os.path.join(destino, PASTA_DAS_CHAVES)
    os.makedirs(pasta, exist_ok=True)
    return os.path.join(pasta, nome_da_planilha(cnpj, fantasia)[:-5])


def gravar_chaves(con: duckdb.DuckDBPyConnection, cnpj: str, fantasia: str,
                  partes: list[tuple[str, str, str, str]], destino: str) -> tuple[int, int]:
    """As chaves da filial em CSV, nota e cupom separados: o que se manda para
    quem vai baixar o XML. Devolve (chaves de nota, chaves de cupom). Arquivo
    já pronto não é refeito."""
    base = _caminho_das_chaves(destino, cnpj, fantasia)
    ordenadas = sorted(partes, key=lambda p: (p[3], p[1]))
    if os.path.isfile(base + "_chaves.csv"):
        chaves = _linhas_do_csv(base + "_chaves.csv")
    else:
        chaves = _escrever_csv(base + "_chaves.csv", CABECALHO_CHAVES, (
            con.execute(f"""
                SELECT CHV_NFE, strip_accents(TIPO), COD_MOD, COD_SIT, COMPETENCIA, DT_DOC,
                       VL_DOC, INDICIO_ST, CFOPS, CSTS_ICMS
                FROM ({_select_da_nota(p, a, cnpj, c, fantasia, tipo)})
                WHERE CHV_NFE IS NOT NULL""")
            for tipo in (ENTRADA, SAIDA) for p, a, _, c in ordenadas))
    if os.path.isfile(base + "_chaves_sat.csv"):
        chaves_sat = _linhas_do_csv(base + "_chaves_sat.csv")
    else:
        chaves_sat = _escrever_csv(base + "_chaves_sat.csv", CABECALHO_CHAVES_SAT, (
            con.execute(f"""
                SELECT trim(CHV_CFE), nullif(COD_SIT, ''), '{c}', {_data('DT_DOC')},
                       {_num('VL_CFE')}, nullif(NR_SAT, ''), nullif(INDICIO_ST, ''),
                       nullif(CFOPS, ''), nullif(CSTS_ICMS, '')
                FROM read_parquet('{_sql(Destinos.da_parte(p).sat)}')
                WHERE nullif(trim(CHV_CFE), '') IS NOT NULL
                ORDER BY TRY_CAST(LINHA AS BIGINT)""")
            for p, _, _, c in ordenadas))
    return chaves, chaves_sat


def apurar_filial(con: duckdb.DuckDBPyConnection, cnpj: str, fantasia: str,
                  partes: list[tuple[str, str, str, str]]) -> dict:
    """Os totais da filial para o resumo, uma parte (um mês) por vez.

    Por parte e não sobre a base inteira: 22 milhões de notas e 80 milhões de
    cupons juntos não cabem na memória que a máquina tem."""
    st_do_c190 = (f"{SQL_CST_ST.format(cst='CST_ICMS')} OR {SQL_CFOP_ST.format(cfop='CFOP')}"
                  f" OR coalesce({_num('VL_BC_ICMS_ST')}, 0) > 0"
                  f" OR coalesce({_num('VL_ICMS_ST')}, 0) > 0")
    somas_c190 = ", ".join(f"round(sum(coalesce({_num('g.' + v)}, 0)), 2)"
                           for v in VALORES_DO_C190)
    modelo: list[tuple] = []
    cfop_cst: list[tuple] = []
    participantes: dict[tuple[str, str], list] = {}
    for p, _, _, c in sorted(partes, key=lambda p: (p[3], p[1])):
        d = Destinos.da_parte(p)
        notas, c190 = f"read_parquet('{_sql(d.notas)}')", f"read_parquet('{_sql(d.c190)}')"
        sat, c850 = f"read_parquet('{_sql(d.sat)}')", f"read_parquet('{_sql(d.c850)}')"
        for linha in con.execute(f"""
                SELECT TIPO, COD_MOD, count(*), count(chave),
                       count(*) FILTER (WHERE COD_SIT IN ('02', '03')), count(*) FILTER (WHERE st),
                       round(sum(vl_doc), 2), round(sum(vl_icms), 2), round(sum(vl_icms_st), 2)
                FROM (
                    SELECT b.TIPO, b.COD_MOD, b.COD_SIT, nullif(trim(b.CHV_NFE), '') AS chave,
                           coalesce(g.st, false) OR coalesce({_num('b.VL_ICMS_ST')}, 0) > 0 AS st,
                           coalesce({_num('b.VL_DOC')}, 0) AS vl_doc,
                           coalesce({_num('b.VL_ICMS')}, 0) AS vl_icms,
                           coalesce({_num('b.VL_ICMS_ST')}, 0) AS vl_icms_st
                    FROM {notas} b
                    LEFT JOIN (SELECT LINHA, bool_or({st_do_c190}) AS st FROM {c190}
                               GROUP BY LINHA) g ON g.LINHA = b.LINHA
                    UNION ALL
                    SELECT '{SAIDA_SAT}', COD_MOD, COD_SIT, nullif(trim(CHV_CFE), ''),
                           INDICIO_ST = 'sim', coalesce({_num('VL_CFE')}, 0),
                           coalesce({_num('VL_ICMS')}, 0), 0
                    FROM {sat})
                GROUP BY ALL ORDER BY 1, 2""").fetchall():
            modelo.append((cnpj, fantasia, c, *linha))
        for linha in con.execute(f"""
                SELECT * FROM (
                    SELECT n.TIPO, 'C190', g.CFOP, g.CST_ICMS, count(DISTINCT g.LINHA), {somas_c190}
                    FROM {c190} g JOIN {notas} n ON n.LINHA = g.LINHA GROUP BY ALL
                    UNION ALL
                    SELECT '{SAIDA_SAT}', 'C850', CFOP, CST_ICMS, sum(QTD_C850),
                           round(sum(VL_OPR), 2), round(sum(VL_BC_ICMS), 2),
                           round(sum(VL_ICMS), 2), NULL, NULL
                    FROM {c850} GROUP BY ALL)
                ORDER BY 1, 3, 4""").fetchall():
            cfop_cst.append((cnpj, fantasia, c, *linha))
        for tipo, documento, nome, quantas, valor in con.execute(f"""
                SELECT TIPO, CNPJ_CPF_PART, any_value(PARTICIPANTE), count(*),
                       sum(coalesce({_num('VL_DOC')}, 0))
                FROM {notas} WHERE nullif(CNPJ_CPF_PART, '') IS NOT NULL
                GROUP BY ALL""").fetchall():
            atual = participantes.setdefault((tipo, documento), [nome, 0, 0.0])
            atual[1] += quantas
            atual[2] += valor or 0.0
    return {"modelo": modelo, "cfop_cst": cfop_cst,
            "participantes": [(t, d, n, q, v) for (t, d), (n, q, v) in participantes.items()],
            "sat": sum(r[5] for r in modelo if r[3] == SAIDA_SAT)}


def _contar_notas(con: duckdb.DuckDBPyConnection, partes: list[tuple[str, str, str, str]],
                  tipo: str) -> int:
    return sum(con.execute(f"SELECT count(*) FROM read_parquet('{_sql(p[0])}') "
                           f"WHERE TIPO = '{tipo}'").fetchone()[0] for p in partes)


def gravar_filial(cnpj: str, fantasia: str, partes: list[tuple[str, str, str, str]],
                  destino: str, rascunho: str) -> dict:
    """A planilha de uma filial (entradas sem item e saídas em abas separadas),
    os CSV de chaves e os totais para o resumo. O que já está pronto não é refeito."""
    inicio = time.time()
    caminho = os.path.join(destino, nome_da_planilha(cnpj, fantasia))
    provisorio = caminho + ".tmp.xlsx"
    contagem = {ENTRADA: 0, SAIDA: 0}
    abas = 0
    con = _conexao(rascunho)
    # retomada: o nome final só aparece quando a planilha fechou inteira
    if os.path.isfile(caminho):
        for tipo in contagem:
            contagem[tipo] = _contar_notas(con, partes, tipo)
        abas = sum(max(1, -(-n // LINHAS_POR_ABA)) for n in contagem.values() if n)
        log.info("planilha da filial já pronta: pulando",
                 extra={"cnpj": cnpj, "arquivo": caminho, **contagem})
    else:
        livro = _livro(provisorio, rascunho)
        negrito = livro.add_format({"bold": True})
        data = livro.add_format({"num_format": "dd/mm/yyyy"})
        a, b = COLUNAS.index("DT_DOC"), COLUNAS.index("DT_E_S")
        ordenadas = sorted(partes, key=lambda p: (p[3], p[1]))
        for tipo in (ENTRADA, SAIDA):
            planilha = None
            linha_na_aba = LINHAS_POR_ABA
            n_da_aba = 0
            for parte, arquivo, _, competencia in ordenadas:
                cursor = con.execute(_select_da_nota(parte, arquivo, cnpj, competencia,
                                                     fantasia, tipo))
                while lote := cursor.fetchmany(50_000):
                    for registro in lote:
                        if linha_na_aba >= LINHAS_POR_ABA:
                            n_da_aba += 1
                            abas += 1
                            planilha = livro.add_worksheet(f"{ABA_DO_TIPO[tipo]}_{n_da_aba}")
                            planilha.write_row(0, 0, COLUNAS, negrito)
                            planilha.freeze_panes(1, 0)
                            linha_na_aba = 0
                        linha_na_aba += 1
                        planilha.write_row(linha_na_aba, 0, registro[:a])
                        if registro[a] is not None:
                            planilha.write_datetime(linha_na_aba, a, registro[a], data)
                        if registro[b] is not None:
                            planilha.write_datetime(linha_na_aba, b, registro[b], data)
                        planilha.write_row(linha_na_aba, b + 1, registro[b + 1:])
                    contagem[tipo] += len(lote)
        if not abas:
            # filial sem nenhuma nota sem item: a planilha diz isso, não some
            vazia = livro.add_worksheet(f"{ABA_DO_TIPO[ENTRADA]}_1")
            vazia.write_row(0, 0, COLUNAS, negrito)
            abas = 1
        livro.close()
        os.replace(provisorio, caminho)
    chaves, chaves_sat = gravar_chaves(con, cnpj, fantasia, partes, destino)
    totais = apurar_filial(con, cnpj, fantasia, partes)
    con.close()
    segundos = round(time.time() - inicio, 1)
    log.info("planilha da filial gravada",
             extra={"cnpj": cnpj, "loja": fantasia, "entradas_sem_item": contagem[ENTRADA],
                    "saidas": contagem[SAIDA], "chaves": chaves, "cupons_sat": totais["sat"],
                    "chaves_sat": chaves_sat, "abas": abas, "arquivo": caminho,
                    "mb": round(os.path.getsize(caminho) / 1e6, 1), "segundos": segundos})
    return {"cnpj": cnpj, "loja": fantasia, "entradas": contagem[ENTRADA],
            "saidas": contagem[SAIDA], "chaves": chaves, "chaves_sat": chaves_sat,
            "abas": abas, "arquivo": os.path.basename(caminho), "segundos": segundos, **totais}


def gravar_resumo(destino: str, rascunho: str, escolhidas: list[Leitura],
                  descartadas: list[tuple[Leitura, str]], filiais: list[dict],
                  origens: list[str]) -> str:
    """Controle por filial e por arquivo, e os totais por modelo e por CFOP/CST,
    já apurados filial a filial em `apurar_filial`."""
    caminho = os.path.join(destino, NOME_DO_RESUMO)
    livro = _livro(caminho + ".tmp.xlsx", rascunho)
    negrito = livro.add_format({"bold": True})

    competencias: dict[str, list[str]] = defaultdict(list)
    for x in escolhidas:
        competencias[x.cnpj].append(x.competencia)
    controle = []
    for f in sorted(filiais, key=lambda f: f["cnpj"]):
        meses = sorted(competencias.get(f["cnpj"], []))
        controle.append((f["cnpj"], f["loja"], len(meses), f["entradas"], f["saidas"],
                         f["chaves"], f["sat"], f["chaves_sat"], f["abas"], f["arquivo"],
                         meses[0] if meses else "", meses[-1] if meses else ""))
    _gravar_aba(livro, "Controle_Arquivos",
                ["CNPJ_LOJA", "LOJA", "QTD_EFDS", "NOTAS_ENTRADA_SEM_ITEM", "NOTAS_SAIDA",
                 "CHAVES_NOTA_NO_CSV", "CUPONS_SAT", "CHAVES_SAT_NO_CSV", "ABAS",
                 "ARQUIVO_EXCEL", "PRIMEIRA_COMPETENCIA", "ULTIMA_COMPETENCIA"],
                controle, negrito)

    arquivos = []
    for x, situacao in [(x, "usado") for x in escolhidas] + descartadas:
        arquivos.append((x.arquivo, x.cnpj, x.competencia, x.cod_fin,
                         origens[x.origem] if 0 <= x.origem < len(origens) else "",
                         x.tamanho, x.c100_entrada, x.c100_entrada_com_item,
                         x.c100_entrada_sem_item, x.c100_saida, x.c170_de_saida,
                         x.c190_gravado, x.c190_sem_c100, x.nota_sem_0150,
                         x.c800, x.c800_com_st, x.c850, x.c850_sem_c800,
                         x.c405, x.c460, x.c860, x.linhas_tortas,
                         "sim" if x.tem_9999 else "NÃO", situacao))
    arquivos.sort(key=lambda r: (r[1], r[2], r[0]))
    _gravar_aba(livro, "Arquivos_EFD",
                ["ARQUIVO", "CNPJ", "COMPETENCIA", "COD_FIN", "ORIGEM", "BYTES",
                 "C100_ENTRADA", "C100_ENTRADA_COM_ITEM", "C100_ENTRADA_SEM_ITEM",
                 "C100_SAIDA", "C170_DE_SAIDA", "C190_GRAVADO", "C190_SEM_C100",
                 "NOTA_SEM_0150", "C800_CFE_SAT", "C800_COM_INDICIO_ST", "C850",
                 "C850_SEM_C800", "C405_REDUCAO_Z", "C460_CUPOM_ECF",
                 "C860_SAT_CONSOLIDADO", "LINHAS_TORTAS", "TEM_9999", "SITUACAO"],
                arquivos, negrito)

    modelo = sorted((r for f in filiais for r in f.get("modelo", [])),
                    key=lambda r: (r[0], r[2], r[3], r[4] or ""))
    cfop_cst = sorted((r for f in filiais for r in f.get("cfop_cst", [])),
                      key=lambda r: (r[0], r[2], r[3], r[5] or "", r[6] or ""))
    juntos: dict[tuple[str, str], list] = {}
    for f in filiais:
        for tipo, documento, nome, quantas, valor in f.get("participantes", []):
            atual = juntos.setdefault((tipo, documento), [nome, 0, 0.0])
            atual[1] += quantas
            atual[2] += valor
    participante = sorted(((t, d, n, q, round(v, 2)) for (t, d), (n, q, v) in juntos.items()),
                          key=lambda r: (r[0], -r[4]))
    _gravar_aba(livro, "Loja_Mes_Tipo_Modelo",
                ["CNPJ_LOJA", "LOJA", "COMPETENCIA", "TIPO", "COD_MOD", "DOCUMENTOS",
                 "COM_CHAVE", "CANCELADOS", "COM_INDICIO_ST", "VL_DOC", "VL_ICMS",
                 "VL_ICMS_ST"], modelo, negrito)
    _gravar_aba(livro, "Loja_Mes_CFOP_CST",
                ["CNPJ_LOJA", "LOJA", "COMPETENCIA", "TIPO", "REGISTRO", "CFOP", "CST_ICMS",
                 "DOCUMENTOS", *VALORES_DO_C190], cfop_cst, negrito)
    _gravar_aba(livro, "Participante",
                ["TIPO", "CNPJ_CPF_PART", "PARTICIPANTE", "NOTAS", "VL_DOC"],
                participante, negrito)
    log.info("abas do resumo gravadas", extra={"modelo": len(modelo), "cfop_cst": len(cfop_cst),
                                               "participante": len(participante)})
    livro.close()
    os.replace(caminho + ".tmp.xlsx", caminho)
    return caminho


def competencia_do_nome(nome: str) -> str | None:
    """A competência pelo nome do arquivo da Receita (`<cnpj>-<ie>-<AAAAMMDD>-...`)."""
    m = re.search(r"-(\d{4})(\d{2})\d{2}-\d{8}-", nome)
    return f"{m.group(1)}-{m.group(2)}" if m else None


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("destino")
    parser.add_argument("--origem", action="append", required=True,
                        help="pasta com as EFD ICMS/IPI; a primeira informada vence no repetido")
    parser.add_argument("--de", help="primeira competência, AAAA-MM")
    parser.add_argument("--ate", help="última competência, AAAA-MM")
    parser.add_argument("--leitores", type=int, default=6)
    parser.add_argument("--escritores", type=int, default=3)
    parser.add_argument("--so-listar", action="store_true",
                        help="só varre as origens e diz o que leria")
    args = parser.parse_args(argv)
    configurar()

    destino = os.path.abspath(args.destino)
    pasta_partes = os.path.join(destino, PASTA_DAS_PARTES)
    rascunho = os.path.join(destino, PASTA_DO_RASCUNHO)
    os.makedirs(pasta_partes, exist_ok=True)
    os.makedirs(rascunho, exist_ok=True)

    inicio = time.time()
    arquivos = achar_arquivos(args.origem)
    por_origem = defaultdict(lambda: [0, 0])
    for a in arquivos:
        por_origem[a.origem][0] += 1
        por_origem[a.origem][1] += a.tamanho
    for indice, (n, b) in sorted(por_origem.items()):
        log.info("a ler desta origem", extra={"origem": args.origem[indice], "arquivos": n,
                                               "gb": round(b / 1e9, 2)})
    if args.so_listar:
        return 0

    a_ler = [a for a in arquivos
             if (c := competencia_do_nome(a.nome)) is None or _dentro(c, args.de, args.ate)]
    total_bytes = sum(a.tamanho for a in a_ler)
    log.info("leitura começando", extra={"arquivos": len(a_ler), "gb": round(total_bytes / 1e9, 2),
                                         "leitores": args.leitores})
    leituras: list[Leitura] = []
    falhas = 0
    lidos_bytes = 0
    with _executor(args.leitores) as pool:
        futuros = {pool.submit(extrair_parte, a, pasta_partes): a for a in a_ler}
        for i, futuro in enumerate(as_completed(futuros), start=1):
            arquivo = futuros[futuro]
            try:
                leitura = futuro.result()
            except Exception as erro:  # registrado e contado; o arquivo fica de fora
                falhas += 1
                log.error("arquivo não lido", extra={"arquivo": arquivo.caminho,
                                                     "motivo": repr(erro)})
                continue
            leituras.append(leitura)
            lidos_bytes += arquivo.tamanho
            decorrido = time.time() - inicio
            ritmo = lidos_bytes / decorrido if decorrido else 0
            falta = (total_bytes - lidos_bytes) / ritmo if ritmo else 0
            log.info("arquivo lido",
                     extra={"n": i, "de": len(a_ler), "arquivo": leitura.arquivo,
                            "cnpj": leitura.cnpj, "competencia": leitura.competencia,
                            "entradas_sem_item": leitura.c100_entrada_sem_item,
                            "saidas": leitura.c100_saida, "cupons_sat": leitura.c800,
                            "segundos": leitura.segundos, "mb_por_s": round(ritmo / 1e6, 2),
                            "faltam_min": round(falta / 60, 1)})
    if falhas:
        log.error("arquivos que não foram lidos", extra={"quantos": falhas})

    leituras = [x for x in leituras if not x.competencia or _dentro(x.competencia, args.de, args.ate)]
    escolhidas, descartadas = escolher_versoes(leituras)

    fantasia_de: dict[str, str] = {}
    for x in sorted(escolhidas, key=lambda x: x.competencia):
        fantasia_de[x.cnpj] = x.fantasia or x.nome or x.cnpj
    partes_de: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    notas_de: dict[str, int] = defaultdict(int)
    cupons_de: dict[str, int] = defaultdict(int)
    for x in escolhidas:
        partes_de[x.cnpj].append((os.path.join(pasta_partes, x.parte), x.arquivo, x.cnpj,
                                  x.competencia))
        notas_de[x.cnpj] += x.c100_entrada_sem_item + x.c100_saida
        cupons_de[x.cnpj] += x.c800
    log.info("montagem das planilhas começando",
             extra={"filiais": len(partes_de), "efd_usadas": len(escolhidas),
                    "efd_descartadas": len(descartadas), "notas": sum(notas_de.values()),
                    "cupons_sat": sum(cupons_de.values()), "escritores": args.escritores})

    filiais: list[dict] = []
    ordem = sorted(partes_de, key=lambda c: notas_de[c], reverse=True)
    with _executor(args.escritores) as pool:
        futuros = {pool.submit(gravar_filial, c, fantasia_de[c], partes_de[c], destino,
                               rascunho): c for c in ordem}
        for futuro in as_completed(futuros):
            cnpj = futuros[futuro]
            try:
                filiais.append(futuro.result())
            except Exception as erro:  # registrado; o resumo mostra a filial sem planilha
                log.error("planilha da filial falhou", extra={"cnpj": cnpj, "motivo": repr(erro)})
                filiais.append({"cnpj": cnpj, "loja": fantasia_de[cnpj], "entradas": 0,
                                "saidas": 0, "chaves": 0, "sat": 0, "chaves_sat": 0, "abas": 0,
                                "arquivo": f"FALHOU: {erro!r}"[:200], "modelo": [],
                                "cfop_cst": [], "participantes": []})

    resumo = gravar_resumo(destino, rascunho, escolhidas, descartadas, filiais, args.origem)
    notas_lidas, cupons_lidos = sum(notas_de.values()), sum(cupons_de.values())
    notas_gravadas = sum(f["entradas"] + f["saidas"] for f in filiais)
    cupons_gravados = sum(f["sat"] for f in filiais)
    certo = notas_lidas == notas_gravadas and cupons_lidos == cupons_gravados and not falhas
    (log.info if certo else log.error)(
        "concluído", extra={"resumo": resumo, "filiais": len(filiais),
                            "notas_lidas": notas_lidas, "notas_gravadas": notas_gravadas,
                            "cupons_lidos": cupons_lidos, "cupons_gravados": cupons_gravados,
                            "arquivos_com_falha": falhas,
                            "minutos": round((time.time() - inicio) / 60, 1)})
    return 0 if certo else 1


if __name__ == "__main__":
    raise SystemExit(principal())
