"""Notas sem item na EFD ICMS/IPI (cabeçalho C100 + analítico C190), por filial.

Complemento de `c170_entradas_por_filial.py`. Lá sai todo item de nota de
entrada; aqui saem **as notas que a EFD traz sem item**, que são as que pedem o
XML para a CAT 42:

* **entrada sem C170** — no acervo medido (empresa 17, 14/12/2026) são as notas
  de emissão própria (`IND_EMIT = 0`), 34% das entradas, quase todas de uma
  filial só;
* **saída** — a EFD de saída não leva C170 (nota modelo 55 e NFC-e modelo 65
  vêm só com C100 e C190).

Uma linha por nota: o C100, o participante (0150) e o resumo dos C190 dela
(quantos, quais CFOP e CST, soma dos valores e se há indício de ST pelo mesmo
critério da série do de-para, `SQL_CST_ST`/`SQL_CFOP_ST`). Por filial sai uma
planilha (`C100_sem_item_<cnpj>_<loja>.xlsx`, abas `ENTRADA_SEM_ITEM_n` e
`SAIDA_n`) e um CSV só com as chaves (`chaves/`), que é o que se manda para
quem vai baixar o XML. O resumo (`00_RESUMO_C100_sem_item_Todas_Filiais.xlsx`)
traz o controle por arquivo, os totais por modelo e por CFOP/CST — estes do
C190, que é onde o valor por CFOP mora.

O que fica de fora é contado, não some: entrada **com** item (está na planilha
do C170), C190 sem C100, C170 de saída, e os documentos que não são C100 — o
cupom de ECF (C405/C460) e o CF-e SAT (C800/C860) aparecem por arquivo em
`Arquivos_EFD`, para se saber se existem antes de pedir outra extração.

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

P_C100 = {c: CAMPOS["C100"].index(campo) for c, campo in _DO_C100.items()}
P_C190 = {c: CAMPOS["C190"].index(c) for c in _DO_C190}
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
NOTAS_POR_BLOCO = 200_000  # a parte é gravada em blocos: a memória não cresce com o arquivo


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
    c405: int = 0
    c460: int = 0
    c800: int = 0
    c860: int = 0
    tem_9999: bool = False
    segundos: float = 0.0


def _campo(campos_da_linha: list[str], posicao: int) -> str:
    return campos_da_linha[posicao] if posicao < len(campos_da_linha) else ""


class _Escritor:
    """Grava uma tabela de texto em blocos, para a parte não ocupar a memória toda."""

    def __init__(self, caminho: str, colunas: tuple[str, ...]):
        self.caminho = caminho
        self.colunas = colunas
        self.esquema = pa.schema([(c, pa.string()) for c in colunas])
        self.dados: dict[str, list[str]] = {c: [] for c in colunas}
        self.escritor = pq.ParquetWriter(caminho, self.esquema, compression="zstd")
        self.linhas = 0

    def pendentes(self) -> int:
        return len(self.dados[self.colunas[0]])

    def descarregar(self) -> None:
        if self.pendentes():
            self.escritor.write_table(pa.table(self.dados, schema=self.esquema))
            self.linhas += self.pendentes()
            self.dados = {c: [] for c in self.colunas}

    def fechar(self) -> None:
        self.descarregar()
        self.escritor.close()


def ler_arquivo(caminho: str, destino_notas: str, destino_c190: str) -> Leitura:
    """Uma passada: cada nota fecha quando chega a próxima (ou o fim do bloco C).

    Só então se sabe se a entrada teve item. A nota de entrada com item e os C190
    dela são descartados aqui: estão na planilha do C170.
    """
    estado = os.stat(caminho)
    leitura = Leitura(os.path.basename(caminho), caminho, -1, estado.st_size, estado.st_mtime)
    notas = _Escritor(destino_notas, COLUNAS_DA_NOTA)
    c190 = _Escritor(destino_c190, COLUNAS_DO_C190)
    participantes: dict[str, list[str]] = {}
    codificacao = codificacao_de(caminho)
    nota: list[str] | None = None
    linha_da_nota = 0
    itens = 0
    analiticos: list[list[str]] = []
    inicio = time.time()

    def fechar() -> None:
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
            if notas.pendentes() >= NOTAS_POR_BLOCO:
                notas.descarregar()
                c190.descarregar()
        nota = None
        itens = 0
        analiticos = []

    try:
        with open(caminho, "rb", buffering=8 * 1024 * 1024) as arquivo:
            for numero, bruta in enumerate(arquivo, start=1):
                leitura.linhas = numero
                if bruta[:1] != b"|" or bruta[5:6] != b"|":
                    leitura.linhas_tortas += 1
                    continue
                registro = bruta[1:5]
                if registro == b"C190":
                    if nota is None:
                        leitura.c190_sem_c100 += 1
                    else:
                        analiticos.append(campos(bruta.decode(codificacao, errors="replace")))
                elif registro == b"C170":
                    itens += 1
                elif registro == b"C100":
                    fechar()
                    nota = campos(bruta.decode(codificacao, errors="replace"))
                    linha_da_nota = numero
                    if _campo(nota, 1) == "0":
                        leitura.c100_entrada += 1
                    else:
                        leitura.c100_saida += 1
                elif registro[:2] == b"C1":
                    continue  # filho do C100 que não interessa (C101, C110, C195...)
                elif registro[:1] == b"C" or registro in (b"D001", b"E001", b"9999"):
                    # qualquer outro registro do bloco C, ou o fim dele, encerra a nota
                    fechar()
                    if registro == b"C405":
                        leitura.c405 += 1
                    elif registro == b"C460":
                        leitura.c460 += 1
                    elif registro == b"C800":
                        leitura.c800 += 1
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
        fechar()  # arquivo cortado antes do fim do bloco C: a última nota ainda vale
    finally:
        notas.fechar()
        c190.fechar()
    leitura.segundos = round(time.time() - inicio, 2)
    return leitura


def _nomes_da_parte(arquivo: Arquivo) -> tuple[str, str]:
    base = f"{os.path.splitext(arquivo.nome)[0]}__{arquivo.tamanho}"
    return f"{base}.notas.parquet", f"{base}.c190.parquet"


def extrair_parte(arquivo: Arquivo, pasta_partes: str) -> Leitura:
    """Lê o arquivo e grava as duas tabelas. Se a parte já fechou, só a devolve."""
    nome_notas, nome_c190 = _nomes_da_parte(arquivo)
    notas = os.path.join(pasta_partes, nome_notas)
    c190 = os.path.join(pasta_partes, nome_c190)
    marca = notas + ".json"
    if os.path.isfile(marca) and os.path.isfile(notas) and os.path.isfile(c190):
        with open(marca, encoding="utf-8") as f:
            return Leitura(**json.load(f))
    try:
        leitura = ler_arquivo(arquivo.caminho, notas + ".tmp", c190 + ".tmp")
    except OSError as erro:
        log.error("arquivo não abriu", extra={"arquivo": arquivo.caminho, "motivo": str(erro)})
        raise
    leitura.origem = arquivo.origem
    leitura.parte = nome_notas
    if not leitura.cnpj or not leitura.competencia:
        log.warning("arquivo sem 0000 legível: não é EFD ICMS/IPI ou veio cortado",
                    extra={"arquivo": arquivo.caminho, "linhas": leitura.linhas})
    if not leitura.tem_9999:
        log.warning("arquivo sem |9999|: pode estar truncado",
                    extra={"arquivo": arquivo.caminho, "linhas": leitura.linhas,
                           "bytes": leitura.tamanho})
    os.replace(notas + ".tmp", notas)
    os.replace(c190 + ".tmp", c190)
    with open(marca + ".tmp", "w", encoding="utf-8") as f:
        json.dump(asdict(leitura), f, ensure_ascii=False)
    os.replace(marca + ".tmp", marca)
    return leitura


def _sql(texto: str) -> str:
    return texto.replace("'", "''")


def _num(coluna: str) -> str:
    return f"TRY_CAST(replace(nullif(trim({coluna}), ''), ',', '.') AS DOUBLE)"


def _select_da_nota(parte_notas: str, parte_c190: str, arquivo: str, cnpj: str,
                    competencia: str, loja: str, tipo: str) -> str:
    """A nota tipada, com o resumo dos C190 dela, na ordem do arquivo."""
    expressoes = [f"'{cnpj}' AS CNPJ_LOJA", f"'{_sql(loja)}' AS LOJA",
                  f"'{competencia}' AS COMPETENCIA"]
    for coluna in COLUNAS_DA_NOTA[:-1]:
        if coluna in NUMERICAS:
            expressoes.append(f"{_num('n.' + coluna)} AS {coluna}")
        elif coluna in DATAS:
            expressoes.append(f"TRY_STRPTIME(nullif(n.{coluna}, ''), '%d%m%Y')::DATE AS {coluna}")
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


def _parte_c190(parte_notas: str) -> str:
    return parte_notas[: -len(".notas.parquet")] + ".c190.parquet"


def nome_da_planilha(cnpj: str, fantasia: str) -> str:
    loja = _PROIBIDO_EM_NOME.sub(" ", fantasia).strip() or "SEM NOME"
    return f"C100_sem_item_{cnpj}_{loja}.xlsx"


def _conexao(rascunho: str, memoria: str = "1GB") -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute(f"SET temp_directory = '{_sql(rascunho)}'")
    con.execute(f"SET memory_limit = '{memoria}'")
    con.execute("SET threads = 2")
    return con


def gravar_chaves(cnpj: str, fantasia: str, partes: list[tuple[str, str, str, str]],
                  destino: str) -> int:
    """As chaves da filial num CSV: o que se manda para quem vai baixar o XML."""
    pasta = os.path.join(destino, PASTA_DAS_CHAVES)
    os.makedirs(pasta, exist_ok=True)
    caminho = os.path.join(pasta, nome_da_planilha(cnpj, fantasia)[:-5] + "_chaves.csv")
    fonte = " UNION ALL ".join(
        f"SELECT TIPO, COD_MOD, COD_SIT, CHV_NFE, DT_DOC, '{competencia}' AS COMPETENCIA "
        f"FROM read_parquet('{_sql(p)}')" for p, _, _, competencia in partes)
    con = duckdb.connect()
    con.execute(f"""
        COPY (SELECT CHV_NFE, strip_accents(TIPO) AS TIPO, COD_MOD, COD_SIT, COMPETENCIA,
                     TRY_STRPTIME(nullif(DT_DOC, ''), '%d%m%Y')::DATE AS DT_DOC
              FROM ({fonte}) WHERE nullif(trim(CHV_NFE), '') IS NOT NULL
              ORDER BY TIPO, COMPETENCIA, CHV_NFE)
        TO '{_sql(caminho + ".tmp")}' (HEADER, DELIMITER ';')""")
    quantas = con.execute(f"SELECT count(*) FROM ({fonte}) "
                          "WHERE nullif(trim(CHV_NFE), '') IS NOT NULL").fetchone()[0]
    con.close()
    os.replace(caminho + ".tmp", caminho)
    return quantas


def gravar_filial(cnpj: str, fantasia: str, partes: list[tuple[str, str, str, str]],
                  destino: str, rascunho: str) -> dict:
    """A planilha de uma filial, entradas sem item e saídas em abas separadas."""
    inicio = time.time()
    caminho = os.path.join(destino, nome_da_planilha(cnpj, fantasia))
    provisorio = caminho + ".tmp.xlsx"
    contagem = {ENTRADA: 0, SAIDA: 0}
    abas = 0
    # retomada: o nome final só aparece quando a planilha fechou inteira
    if os.path.isfile(caminho):
        con = duckdb.connect()
        for tipo in contagem:
            contagem[tipo] = sum(con.execute(
                f"SELECT count(*) FROM read_parquet('{_sql(p[0])}') WHERE TIPO = '{tipo}'"
            ).fetchone()[0] for p in partes)
        con.close()
        abas = sum(max(1, -(-n // LINHAS_POR_ABA)) for n in contagem.values() if n)
        log.info("planilha da filial já pronta: pulando",
                 extra={"cnpj": cnpj, "arquivo": caminho, **contagem})
    else:
        con = _conexao(rascunho)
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
                cursor = con.execute(_select_da_nota(parte, _parte_c190(parte), arquivo, cnpj,
                                                     competencia, fantasia, tipo))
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
        con.close()
        os.replace(provisorio, caminho)
    chaves = gravar_chaves(cnpj, fantasia, partes, destino)
    segundos = round(time.time() - inicio, 1)
    log.info("planilha da filial gravada",
             extra={"cnpj": cnpj, "loja": fantasia, "entradas_sem_item": contagem[ENTRADA],
                    "saidas": contagem[SAIDA], "chaves": chaves, "abas": abas,
                    "arquivo": caminho, "mb": round(os.path.getsize(caminho) / 1e6, 1),
                    "segundos": segundos})
    return {"cnpj": cnpj, "loja": fantasia, "entradas": contagem[ENTRADA],
            "saidas": contagem[SAIDA], "chaves": chaves, "abas": abas,
            "arquivo": os.path.basename(caminho), "segundos": segundos}


def gravar_resumo(destino: str, rascunho: str, escolhidas: list[Leitura],
                  descartadas: list[tuple[Leitura, str]], filiais: list[dict],
                  fantasia_de: dict[str, str], pasta_partes: str, origens: list[str]) -> str:
    """Controle por filial e por arquivo, e os totais por modelo e por CFOP/CST."""
    caminho = os.path.join(destino, NOME_DO_RESUMO)
    con = _conexao(rascunho, "2GB")
    con.execute("CREATE TEMP TABLE loja (cnpj VARCHAR, loja VARCHAR)")
    if fantasia_de:
        con.execute("INSERT INTO loja SELECT * FROM (VALUES "
                    + ", ".join(f"('{c}', '{_sql(n)}')" for c, n in fantasia_de.items())
                    + ")")
    if escolhidas:
        # 1.700 partes num UNION ALL deixam o plano lento; uma leitura só, com o
        # nome do arquivo, e a filial e a competência vindo de uma tabela
        con.execute("CREATE TEMP TABLE mapa (notas VARCHAR, c190 VARCHAR, cnpj VARCHAR, "
                    "competencia VARCHAR)")
        con.execute("INSERT INTO mapa SELECT * FROM (VALUES " + ", ".join(
            f"('{_sql(x.parte)}', '{_sql(_parte_c190(x.parte))}', '{x.cnpj}', '{x.competencia}')"
            for x in escolhidas) + ")")
        lista_notas = ", ".join(f"'{_sql(os.path.join(pasta_partes, x.parte))}'"
                                for x in escolhidas)
        lista_c190 = ", ".join(f"'{_sql(_parte_c190(os.path.join(pasta_partes, x.parte)))}'"
                               for x in escolhidas)
        con.execute(f"""
            CREATE TEMP VIEW notas AS
            SELECT n.*, m.cnpj, m.competencia, m.notas AS parte
            FROM read_parquet([{lista_notas}], filename = true) n
            JOIN mapa m ON m.notas = parse_filename(n.filename)""")
        con.execute(f"""
            CREATE TEMP VIEW c190 AS
            SELECT g.*, m.cnpj, m.competencia, m.notas AS parte
            FROM read_parquet([{lista_c190}], filename = true) g
            JOIN mapa m ON m.c190 = parse_filename(g.filename)""")
    notas = "SELECT * FROM notas"
    c190 = ("SELECT g.*, n.TIPO FROM c190 g "
            "JOIN notas n ON n.parte = g.parte AND n.LINHA = g.LINHA")
    livro = _livro(caminho + ".tmp.xlsx", rascunho)
    negrito = livro.add_format({"bold": True})

    competencias: dict[str, list[str]] = defaultdict(list)
    for x in escolhidas:
        competencias[x.cnpj].append(x.competencia)
    controle = []
    for f in sorted(filiais, key=lambda f: f["cnpj"]):
        meses = sorted(competencias.get(f["cnpj"], []))
        controle.append((f["cnpj"], f["loja"], len(meses), f["entradas"], f["saidas"],
                         f["chaves"], f["abas"], f["arquivo"],
                         meses[0] if meses else "", meses[-1] if meses else ""))
    _gravar_aba(livro, "Controle_Arquivos",
                ["CNPJ_LOJA", "LOJA", "QTD_EFDS", "NOTAS_ENTRADA_SEM_ITEM", "NOTAS_SAIDA",
                 "CHAVES_NO_CSV", "ABAS", "ARQUIVO_EXCEL", "PRIMEIRA_COMPETENCIA",
                 "ULTIMA_COMPETENCIA"], controle, negrito)

    arquivos = []
    for x, situacao in [(x, "usado") for x in escolhidas] + descartadas:
        arquivos.append((x.arquivo, x.cnpj, x.competencia, x.cod_fin,
                         origens[x.origem] if 0 <= x.origem < len(origens) else "",
                         x.tamanho, x.c100_entrada, x.c100_entrada_com_item,
                         x.c100_entrada_sem_item, x.c100_saida, x.c170_de_saida,
                         x.c190_gravado, x.c190_sem_c100, x.nota_sem_0150,
                         x.c405, x.c460, x.c800, x.c860, x.linhas_tortas,
                         "sim" if x.tem_9999 else "NÃO", situacao))
    arquivos.sort(key=lambda r: (r[1], r[2], r[0]))
    _gravar_aba(livro, "Arquivos_EFD",
                ["ARQUIVO", "CNPJ", "COMPETENCIA", "COD_FIN", "ORIGEM", "BYTES",
                 "C100_ENTRADA", "C100_ENTRADA_COM_ITEM", "C100_ENTRADA_SEM_ITEM",
                 "C100_SAIDA", "C170_DE_SAIDA", "C190_GRAVADO", "C190_SEM_C100",
                 "NOTA_SEM_0150", "C405_REDUCAO_Z", "C460_CUPOM_ECF", "C800_CFE_SAT",
                 "C860_SAT_CONSOLIDADO", "LINHAS_TORTAS", "TEM_9999", "SITUACAO"],
                arquivos, negrito)

    if escolhidas:
        modelo = con.execute(f"""
            SELECT b.cnpj, l.loja, b.competencia, b.TIPO, b.COD_MOD, count(*) AS notas,
                   count(nullif(trim(b.CHV_NFE), '')) AS com_chave,
                   count(*) FILTER (WHERE b.COD_SIT IN ('02', '03')) AS canceladas,
                   round(sum(coalesce({_num('b.VL_DOC')}, 0)), 2),
                   round(sum(coalesce({_num('b.VL_ICMS')}, 0)), 2),
                   round(sum(coalesce({_num('b.VL_ICMS_ST')}, 0)), 2)
            FROM ({notas}) b LEFT JOIN loja l ON l.cnpj = b.cnpj
            GROUP BY ALL ORDER BY 1, 3, 4, 5""").fetchall()
        somas = ", ".join(f"round(sum(coalesce({_num('g.' + v)}, 0)), 2)" for v in VALORES_DO_C190)
        cfop_cst = con.execute(f"""
            SELECT g.cnpj, l.loja, g.competencia, g.TIPO, g.CFOP, g.CST_ICMS,
                   count(DISTINCT g.LINHA) AS notas, {somas}
            FROM ({c190}) g LEFT JOIN loja l ON l.cnpj = g.cnpj
            GROUP BY ALL ORDER BY 1, 3, 4, 5, 6""").fetchall()
        participante = con.execute(f"""
            SELECT b.TIPO, b.CNPJ_CPF_PART, any_value(b.PARTICIPANTE), count(*) AS notas,
                   round(sum(coalesce({_num('b.VL_DOC')}, 0)), 2)
            FROM ({notas}) b WHERE nullif(b.CNPJ_CPF_PART, '') IS NOT NULL
            GROUP BY ALL ORDER BY 1, 5 DESC""").fetchall()
    else:
        modelo = cfop_cst = participante = []
    _gravar_aba(livro, "Loja_Mes_Tipo_Modelo",
                ["CNPJ_LOJA", "LOJA", "COMPETENCIA", "TIPO", "COD_MOD", "NOTAS", "COM_CHAVE",
                 "CANCELADAS", "VL_DOC", "VL_ICMS", "VL_ICMS_ST"], modelo, negrito)
    _gravar_aba(livro, "Loja_Mes_CFOP_CST_C190",
                ["CNPJ_LOJA", "LOJA", "COMPETENCIA", "TIPO", "CFOP", "CST_ICMS", "NOTAS",
                 *[f"C190_{v}" for v in VALORES_DO_C190]], cfop_cst, negrito)
    _gravar_aba(livro, "Participante",
                ["TIPO", "CNPJ_CPF_PART", "PARTICIPANTE", "NOTAS", "VL_DOC"],
                participante, negrito)
    log.info("abas do resumo gravadas", extra={"modelo": len(modelo), "cfop_cst": len(cfop_cst),
                                               "participante": len(participante)})
    livro.close()
    con.close()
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
                            "saidas": leitura.c100_saida, "segundos": leitura.segundos,
                            "mb_por_s": round(ritmo / 1e6, 2),
                            "faltam_min": round(falta / 60, 1)})
    if falhas:
        log.error("arquivos que não foram lidos", extra={"quantos": falhas})

    leituras = [x for x in leituras if not x.competencia or _dentro(x.competencia, args.de, args.ate)]
    escolhidas, descartadas = escolher_versoes(leituras)

    fantasia_de: dict[str, str] = {}
    for x in sorted(escolhidas, key=lambda x: x.competencia):
        fantasia_de[x.cnpj] = x.fantasia or x.nome or x.cnpj
    partes_de: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    esperado_de: dict[str, int] = defaultdict(int)
    for x in escolhidas:
        partes_de[x.cnpj].append((os.path.join(pasta_partes, x.parte), x.arquivo, x.cnpj,
                                  x.competencia))
        esperado_de[x.cnpj] += x.c100_entrada_sem_item + x.c100_saida
    log.info("montagem das planilhas começando",
             extra={"filiais": len(partes_de), "efd_usadas": len(escolhidas),
                    "efd_descartadas": len(descartadas),
                    "notas": sum(esperado_de.values()), "escritores": args.escritores})

    filiais: list[dict] = []
    ordem = sorted(partes_de, key=lambda c: esperado_de[c], reverse=True)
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
                                "saidas": 0, "chaves": 0, "abas": 0,
                                "arquivo": f"FALHOU: {erro!r}"[:200]})

    resumo = gravar_resumo(destino, rascunho, escolhidas, descartadas, filiais, fantasia_de,
                           pasta_partes, args.origem)
    esperado = sum(esperado_de.values())
    gravado = sum(f["entradas"] + f["saidas"] for f in filiais)
    certo = esperado == gravado and not falhas
    (log.info if certo else log.error)(
        "concluído", extra={"resumo": resumo, "filiais": len(filiais),
                            "notas_lidas": esperado, "notas_gravadas": gravado,
                            "arquivos_com_falha": falhas,
                            "minutos": round((time.time() - inicio) / 60, 1)})
    return 0 if certo else 1


if __name__ == "__main__":
    raise SystemExit(principal())
