"""Entradas consolidadas: os itens do C170, o C190 e o relatório do ERP, numa planilha só.

Irmã de `saidas_consolidadas.py`, com o mesmo leiaute: uma linha por código + CFOP + CST + unidade + origem, todas as
filiais somadas, e a coluna `ORIGEM` em tudo.

De onde sai cada coisa:

- **C170**: as partes que `c170_entradas_por_filial.py` já extraiu (item, fornecedor do 0150 e cadastro do 0200).
- **C190** e os totais do C100 de entrada: lidos da própria EFD ICMS/IPI, separando a nota que tem C170 da que não tem.
  A nota de emissão própria (devolução de cliente, ajuste do CD) vem sem item.
- **Relatório**: os itens de entrada de `itens_do_relatorio.parquet`. Ele não diz de que filial é; quem diz é a EFD, pela
  chave. Sai em duas origens: da nota que **tem** C170 (a mesma compra, não somar) e da que **não tem** (complementa).

O valor do item é líquido (`VL_ITEM` menos `VL_DESC`), para a quantidade dividir certo; o desconto vai ao lado.

Abas: "Leia-me", "Itens", "C190", "Conferência" (C170 contra C190 e contra o relatório, por filial e mês) e "Fora da EFD"
(o que o relatório traz de nota que nenhuma EFD escriturou).

Uso:
    entradas_consolidadas.py <planilha.xlsx> --trabalho <pasta> --partes-c170 <partes de c170_entradas_por_filial>
        --partes-sem-item <partes de c100_sem_item_por_filial> --itens-do-relatorio <itens_do_relatorio.parquet>
        [--de AAAA-MM] [--ate AAAA-MM] [--leitores 4] [--memoria 5GB]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import time
from concurrent.futures import as_completed

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from cat.infraestrutura.sped.leitor import BUFFER_DE_REDE
from cat.log import configurar, obter_log
from tools.c100_sem_item_por_filial import ENTRADA
from tools.c170_entradas_por_filial import Leitura, _dentro, _executor, _livro, escolher_versoes
from tools.saidas_consolidadas import _ean, _num, _numero, _sql, conexao, gravar_aba, gravar_capa

log = obter_log(__name__)

ORIGEM_C170 = "C170 - EFD ICMS/IPI"
ORIGEM_C190 = "C190 - EFD ICMS/IPI"
ORIGEM_REL_COM = "Relatório do ERP - nota com C170"
ORIGEM_REL_SEM = "Relatório do ERP - nota sem C170"

ESQUEMA_ANALITICO = pa.schema([
    ("registro", pa.string()), ("modelo", pa.string()), ("com_item", pa.bool_()), ("cfop", pa.string()),
    ("cst", pa.string()), ("aliquota", pa.float64()), ("notas", pa.int64()),
    *((c, pa.float64()) for c in ("valor", "bc_icms", "icms", "bc_st", "icms_st", "reducao", "ipi"))])


# ---------------------------------------------------------------------------
# C100 e C190 de entrada
# ---------------------------------------------------------------------------
def ler_analitico(caminho: str) -> list[tuple]:
    """O C100 e o C190 das entradas de uma EFD, somados, com a nota que tem C170 separada da que não tem.

    O C190 vem depois do C170 da mesma nota, então ao chegar nele já se sabe se houve item."""
    somas: dict[tuple, list] = {}

    def somar(chave: tuple, valores: list[float]) -> None:
        soma = somas.get(chave)
        if soma is None:
            somas[chave] = soma = [0, *([0.0] * 7)]
        soma[0] += 1
        for i, valor in enumerate(valores, start=1):
            soma[i] += valor

    nota: list[bytes] | None = None
    com_item = False

    def fechar() -> None:
        if nota is not None:
            somar(("C100", nota[5], com_item, b"", b"", 0.0), [_numero(nota[12])])

    with open(caminho, "rb", buffering=BUFFER_DE_REDE) as arquivo:
        for linha in arquivo:
            registro = linha[1:5]
            if registro == b"C190":
                if nota is not None:
                    p = linha.split(b"|", 12)
                    somar(("C190", nota[5], com_item, p[3], p[2], _numero(p[4])), [_numero(x) for x in p[5:12]])
            elif registro == b"C170":
                com_item = True
            elif registro == b"C100":
                fechar()
                nota = linha.split(b"|", 13) if linha.startswith(b"|C100|0|") else None
                com_item = False
            elif registro in (b"C990", b"D001", b"E001", b"9999"):
                break
        fechar()
    return [(r, m.decode(), i, f.decode() or None, c.decode() or None, a, s[0], *(round(v, 2) for v in s[1:]))
            for (r, m, i, f, c, a), s in sorted(somas.items())]


def extrair_analitico(leitura: Leitura, pasta: str) -> str:
    """Grava a soma de uma EFD; a que já foi lida só devolve o caminho."""
    destino = os.path.join(pasta, os.path.splitext(leitura.parte)[0] + ".analitico.parquet")
    if not os.path.isfile(destino):
        if not os.path.isfile(leitura.caminho):
            raise SystemExit(f"a EFD que gerou a parte do C170 não está mais em {leitura.caminho}")
        colunas = list(zip(*ler_analitico(leitura.caminho))) or [[] for _ in ESQUEMA_ANALITICO.names]
        pq.write_table(pa.table([pa.array(c, type=t.type) for c, t in zip(colunas, ESQUEMA_ANALITICO)],
                                schema=ESQUEMA_ANALITICO), destino + ".tmp", compression="zstd")
        os.replace(destino + ".tmp", destino)
    return destino


def carregar_analitico(con: duckdb.DuckDBPyConnection, efds: list[Leitura], trabalho: str, leitores: int) -> None:
    """A tabela `analitico`, por filial e mês."""
    pasta = os.path.join(trabalho, "analitico")
    os.makedirs(pasta, exist_ok=True)
    con.execute("""CREATE TABLE analitico (cnpj VARCHAR, competencia VARCHAR, registro VARCHAR, modelo VARCHAR,
        com_item BOOLEAN, cfop VARCHAR, cst VARCHAR, aliquota DOUBLE, notas BIGINT, valor DOUBLE, bc_icms DOUBLE,
        icms DOUBLE, bc_st DOUBLE, icms_st DOUBLE, reducao DOUBLE, ipi DOUBLE)""")
    inicio, feito, total = time.time(), 0, sum(e.tamanho for e in efds)
    with _executor(leitores) as pool:
        futuros = {pool.submit(extrair_analitico, e, pasta): e for e in efds}
        for n, futuro in enumerate(as_completed(futuros), start=1):
            e = futuros[futuro]
            con.execute(f"INSERT INTO analitico SELECT '{e.cnpj}', '{e.competencia}', * "
                        f"FROM read_parquet('{_sql(futuro.result())}')")
            feito += e.tamanho
            if n % 100 == 0 or n == len(efds):
                log.info("C190 das entradas em leitura", extra={
                    "n": n, "de": len(efds),
                    "faltam_min": round((total - feito) / max(feito / (time.time() - inicio), 1) / 60, 1)})


# ---------------------------------------------------------------------------
# itens
# ---------------------------------------------------------------------------
def efds_do_c170(partes: str, de: str | None, ate: str | None) -> list[Leitura]:
    leituras = []
    for marca in glob.glob(os.path.join(glob.escape(partes), "*.parquet.json")):
        with open(marca, encoding="utf-8") as f:
            leitura = Leitura(**json.load(f))
        if leitura.competencia and _dentro(leitura.competencia, de, ate):
            leituras.append(leitura)
    if not leituras:
        raise SystemExit(f"nenhuma parte do C170 no período em {partes}")
    return escolher_versoes(leituras)[0]


def carregar_c170(con: duckdb.DuckDBPyConnection, partes: str, efds: list[Leitura]) -> None:
    """As tabelas `item` (C170 somado por filial, mês e fornecedor), `nota` e `loja`."""
    con.execute("""CREATE TABLE item (origem VARCHAR, cnpj VARCHAR, competencia VARCHAR, modelo VARCHAR,
        codigo VARCHAR, descricao VARCHAR, ean VARCHAR, ncm VARCHAR, cfop VARCHAR, cst_icms VARCHAR, unidade VARCHAR,
        cnpj_fornecedor VARCHAR, fornecedor VARCHAR, quantidade DOUBLE, valor DOUBLE, desconto DOUBLE, bc_icms DOUBLE,
        icms DOUBLE, bc_st DOUBLE, icms_st DOUBLE, linhas BIGINT)""")
    con.execute("""CREATE TABLE nota (chave VARCHAR, cnpj VARCHAR, competencia VARCHAR, com_item BOOLEAN,
        cnpj_fornecedor VARCHAR, fornecedor VARCHAR)""")
    con.execute("CREATE TABLE loja (cnpj VARCHAR, nome VARCHAR)")
    nomes: dict[str, str] = {}
    for e in sorted(efds, key=lambda e: e.competencia):
        nomes[e.cnpj] = e.fantasia or nomes.get(e.cnpj) or e.nome
        fonte = f"read_parquet('{_sql(os.path.join(partes, e.parte))}')"
        quem = f"'{e.cnpj}', '{e.competencia}'"
        con.execute(f"""
            INSERT INTO item SELECT '{ORIGEM_C170}', {quem}, COD_MOD, COD_ITEM, any_value(nullif(DESCR_ITEM, '')),
                any_value({_ean('COD_BARRA')}), any_value(nullif(NCM, '')), CFOP, right(CST_ICMS, 2),
                nullif(UNID, ''), nullif(CNPJ_CPF_FORN, ''), any_value(nullif(FORNECEDOR, '')), sum({_num('QTD')}),
                sum({_num('VL_ITEM')} - {_num('VL_DESC')}), sum({_num('VL_DESC')}), sum({_num('VL_BC_ICMS')}),
                sum({_num('VL_ICMS')}), sum({_num('VL_BC_ICMS_ST')}), sum({_num('VL_ICMS_ST')}), count(*)
            FROM {fonte} GROUP BY ALL""")
        con.execute(f"""INSERT INTO nota SELECT CHV_NFE, {quem}, true, any_value(nullif(CNPJ_CPF_FORN, '')),
                        any_value(nullif(FORNECEDOR, '')) FROM {fonte} WHERE CHV_NFE <> '' GROUP BY CHV_NFE""")
    con.executemany("INSERT INTO loja VALUES (?, ?)", sorted(nomes.items()))


def carregar_notas_sem_item(con: duckdb.DuckDBPyConnection, partes: str, de: str | None, ate: str | None) -> None:
    """As notas de entrada sem C170, para o relatório saber de que filial e mês é cada chave."""
    for marca in glob.glob(os.path.join(glob.escape(partes), "*.notas.parquet.json")):
        with open(marca, encoding="utf-8") as f:
            e = json.load(f)
        if e["competencia"] and _dentro(e["competencia"], de, ate) and e["c100_entrada_sem_item"]:
            con.execute(f"""INSERT INTO nota SELECT CHV_NFE, '{e['cnpj']}', '{e['competencia']}', false,
                                any_value(nullif(CNPJ_CPF_PART, '')), any_value(nullif(PARTICIPANTE, ''))
                            FROM read_parquet('{_sql(os.path.join(partes, e['parte']))}')
                            WHERE TIPO = '{ENTRADA}' AND CHV_NFE <> '' GROUP BY CHV_NFE""")


def carregar_relatorio(con: duckdb.DuckDBPyConnection, itens: str, de: str | None, ate: str | None) -> None:
    """Os itens de entrada do relatório em `item`; a nota que nenhuma EFD do período tem vai para `fora`."""
    # a mesma chave em duas competências é retificação de escrituração: fica a primeira
    con.execute("""CREATE TABLE nota_unica AS SELECT chave, arg_min(cnpj, competencia) AS cnpj,
        min(competencia) AS competencia, bool_or(com_item) AS com_item,
        arg_min(cnpj_fornecedor, competencia) AS cnpj_fornecedor, arg_min(fornecedor, competencia) AS fornecedor
        FROM nota GROUP BY chave""")
    # a mesma linha em dois arquivos conta uma vez; sem número do item não dá para dizer que é a mesma
    fonte = f"""(SELECT chave, n_item, any_value(arquivo) AS arquivo, codigo, gtin, descricao, ncm, cfop, cst_icms, unidade,
                     quantidade, valor, bc_icms, valor_icms, bc_st, valor_st
                 FROM (SELECT *, coalesce(numero_item, -row_number() OVER ()) AS n_item
                       FROM read_parquet('{_sql(itens)}') WHERE left(cfop, 1) IN ('1', '2', '3'))
                 GROUP BY ALL)"""
    con.execute(f"""
        INSERT INTO item SELECT CASE WHEN n.com_item THEN '{ORIGEM_REL_COM}' ELSE '{ORIGEM_REL_SEM}' END, n.cnpj,
            n.competencia, substr(r.chave, 21, 2), r.codigo, any_value(nullif(r.descricao, '')),
            any_value({_ean('r.gtin')}), any_value(nullif(r.ncm, '')), r.cfop, right(r.cst_icms, 2),
            nullif(r.unidade, ''), n.cnpj_fornecedor, any_value(n.fornecedor), sum(r.quantidade)::DOUBLE,
            sum(r.valor)::DOUBLE, NULL, sum(r.bc_icms)::DOUBLE, sum(r.valor_icms)::DOUBLE, sum(r.bc_st)::DOUBLE,
            sum(r.valor_st)::DOUBLE, count(*)
        FROM {fonte} r JOIN nota_unica n USING (chave) GROUP BY ALL""")
    # o mês é o da emissão (posições 3 a 6 da chave), o único que se conhece sem a EFD
    emissao = "'20' || substr(chave, 3, 2) || '-' || substr(chave, 5, 2)"
    con.execute(f"""
        CREATE TABLE fora AS SELECT arquivo, {emissao} AS emissao, substr(chave, 21, 2) AS modelo, cfop,
            count(DISTINCT chave) AS notas, count(*) AS linhas, sum(valor)::DOUBLE AS valor
        FROM {fonte} WHERE chave NOT IN (SELECT chave FROM nota_unica)
            AND {emissao} >= '{de or '0000'}' AND {emissao} <= '{ate or '9999'}' GROUP BY ALL""")
    for origem, linhas, valor in con.execute("SELECT origem, sum(linhas), round(sum(valor), 2) FROM item "
                                             "GROUP BY 1 ORDER BY 1").fetchall():
        log.info("itens de entrada somados", extra={"origem_do_dado": origem, "linhas": linhas, "valor": valor})


# ---------------------------------------------------------------------------
# planilha
# ---------------------------------------------------------------------------
CAB_ITENS = ("ORIGEM", "COD_ITEM", "DESCRIÇÃO", "EAN", "NCM", "CFOP", "CST ICMS", "MODELO", "UNIDADE", "QUANTIDADE",
             "VALOR DO ITEM", "VALOR UNITÁRIO MÍNIMO", "VALOR UNITÁRIO MÉDIO", "VALOR UNITÁRIO MÁXIMO",
             "VL_DESC (JÁ ABATIDO)", "BC ICMS", "ICMS", "BC ICMS ST", "ICMS ST", "FORNECEDOR PRINCIPAL",
             "Nº DE FORNECEDORES", "Nº DE FILIAIS", "PRIMEIRO MÊS", "ÚLTIMO MÊS", "LINHAS SOMADAS")
CAB_C190 = ("ORIGEM", "CNPJ", "FILIAL", "MÊS", "MODELO", "TEM C170?", "CFOP", "CST ICMS", "ALÍQUOTA ICMS", "NOTAS",
            "VL_OPR", "VL_BC_ICMS", "VL_ICMS", "VL_BC_ICMS_ST", "VL_ICMS_ST", "VL_RED_BC", "VL_IPI")
CAB_CONFERENCIA = ("CNPJ", "FILIAL", "MÊS", "NOTAS COM C170", "C190 das notas com C170", "C170", "C170 − C190",
                   "Relatório das notas com C170", "Relatório − C170", "NOTAS SEM C170", "C190 das notas sem C170",
                   "Relatório das notas sem C170", "Relatório − C190 (notas sem C170)")
CAB_FORA = ("ARQUIVO", "MÊS DE EMISSÃO", "MODELO", "CFOP", "NOTAS", "LINHAS SOMADAS", "VALOR DO ITEM")


def itens_consolidados() -> str:
    """Uma linha por origem + código + CFOP + CST + unidade, com todas as filiais somadas.

    O unitário mínimo e o máximo são o preço médio do mês numa filial, como na planilha das saídas."""
    return """
        WITH mes AS (
            SELECT origem, codigo, cfop, cst_icms, unidade, cnpj, competencia,
                   CASE WHEN sum(quantidade) > 0 AND sum(valor) > 0 THEN sum(valor) / sum(quantidade) END AS unitario
            FROM item GROUP BY ALL),
        preco AS (SELECT origem, codigo, cfop, cst_icms, unidade, min(unitario) AS minimo, max(unitario) AS maximo
                  FROM mes GROUP BY ALL),
        f AS (SELECT origem, codigo, cfop, cst_icms, unidade, fornecedor, sum(valor) AS valor
              FROM item GROUP BY ALL),
        maior AS (SELECT origem, codigo, cfop, cst_icms, unidade, arg_max(fornecedor, valor) AS fornecedor
                  FROM f GROUP BY ALL),
        g AS (
            SELECT origem, codigo, cfop, cst_icms, unidade, arg_max(descricao, valor) AS descricao,
                   arg_max(ean, valor) AS ean, arg_max(ncm, valor) AS ncm,
                   string_agg(DISTINCT modelo, ' / ' ORDER BY modelo) AS modelos, sum(quantidade) AS quantidade,
                   sum(valor) AS valor, sum(desconto) AS desconto, sum(bc_icms) AS bc_icms, sum(icms) AS icms,
                   sum(bc_st) AS bc_st, sum(icms_st) AS icms_st, count(DISTINCT cnpj_fornecedor) AS fornecedores,
                   count(DISTINCT cnpj) AS filiais, min(competencia) AS de, max(competencia) AS ate,
                   sum(linhas) AS linhas
            FROM item GROUP BY ALL)
        SELECT g.origem, g.codigo, g.descricao, g.ean, g.ncm, g.cfop, g.cst_icms, g.modelos, g.unidade,
               round(g.quantidade, 4), round(g.valor, 2), round(p.minimo, 4),
               round(g.valor / nullif(g.quantidade, 0), 4), round(p.maximo, 4), round(g.desconto, 2),
               round(g.bc_icms, 2), round(g.icms, 2), round(g.bc_st, 2), round(g.icms_st, 2), m.fornecedor,
               g.fornecedores, g.filiais, g.de, g.ate, g.linhas
        FROM g
        JOIN preco p ON p.origem = g.origem AND p.codigo = g.codigo AND p.cfop = g.cfop
            AND p.cst_icms IS NOT DISTINCT FROM g.cst_icms AND p.unidade IS NOT DISTINCT FROM g.unidade
        JOIN maior m ON m.origem = g.origem AND m.codigo = g.codigo AND m.cfop = g.cfop
            AND m.cst_icms IS NOT DISTINCT FROM g.cst_icms AND m.unidade IS NOT DISTINCT FROM g.unidade
        ORDER BY TRY_CAST(g.codigo AS BIGINT), g.codigo, g.origem, g.cfop, g.cst_icms, g.unidade"""


SQL_C190 = f"""
    SELECT '{ORIGEM_C190}', cnpj, nome, competencia, modelo, CASE WHEN com_item THEN 'sim' ELSE 'não' END, cfop, cst,
           aliquota, notas, round(valor, 2), round(bc_icms, 2), round(icms, 2), round(bc_st, 2), round(icms_st, 2),
           round(reducao, 2), round(ipi, 2)
    FROM analitico LEFT JOIN loja USING (cnpj) WHERE registro = 'C190'
    ORDER BY cnpj, competencia, modelo, com_item DESC, cfop, cst, aliquota"""

SQL_CONFERENCIA = f"""
    WITH u AS (
        SELECT cnpj, competencia, CASE WHEN com_item THEN 'nc' ELSE 'ns' END AS k, notas::DOUBLE AS valor
            FROM analitico WHERE registro = 'C100'
        UNION ALL SELECT cnpj, competencia, CASE WHEN com_item THEN 'ac' ELSE 'as_' END, valor
            FROM analitico WHERE registro = 'C190'
        UNION ALL SELECT cnpj, competencia, CASE origem WHEN '{ORIGEM_C170}' THEN 'i' WHEN '{ORIGEM_REL_COM}' THEN 'rc'
            ELSE 'rs' END, valor FROM item),
    p AS (SELECT cnpj, competencia, {", ".join(f"sum(valor) FILTER (WHERE k = '{k}') AS {k}"
                                               for k in ('nc', 'ac', 'i', 'rc', 'ns', 'as_', 'rs'))}
          FROM u GROUP BY ALL),
    -- fora dos meses do relatório não há o que comparar
    tem AS (SELECT DISTINCT competencia, true AS tem FROM item WHERE origem <> '{ORIGEM_C170}')
    SELECT cnpj, nome, competencia, nc::BIGINT, round(ac, 2), round(i, 2), round(coalesce(i, 0) - ac, 2), round(rc, 2),
           CASE WHEN tem THEN round(coalesce(rc, 0) - i, 2) END, ns::BIGINT, round(as_, 2), round(rs, 2),
           CASE WHEN tem THEN round(coalesce(rs, 0) - as_, 2) END
    FROM p LEFT JOIN loja USING (cnpj) LEFT JOIN tem USING (competencia) ORDER BY cnpj, competencia"""

SQL_FORA = """SELECT arquivo, emissao, modelo, cfop, notas, linhas, round(valor, 2) FROM fora
    ORDER BY valor DESC, arquivo, emissao, cfop"""

NOTAS = (
    "A aba Itens é a que cruza com o de-para: uma linha por código, CFOP, CST, unidade e origem, com todas as "
    "filiais somadas. É o mesmo leiaute da planilha de saídas.",
    "Para o total das entradas, somar C170 com \"Relatório do ERP - nota sem C170\". O \"Relatório do ERP - nota com "
    "C170\" é a mesma compra do C170: serve para conferir e para o valor do ST.",
    "VALOR DO ITEM é o VL_ITEM menos o VL_DESC. O valor unitário é por UNIDADE da linha: a caixa e a unidade do mesmo "
    "produto ficam em linhas separadas.",
    "Valor unitário mínimo e máximo: o menor e o maior preço médio de um mês numa filial.",
    "Quantidade e fator: o C170 conta embalagem e a sigla traz quantas unidades há nela (CX12, FD6). O relatório conta "
    "unidade, mesmo quando a sigla é CX. Na mesma nota, quantidade do relatório ÷ quantidade do C170 = fator.",
    "ST: o VL_ITEM do C170 já inclui o ST e o IPI, sem destacar. O relatório traz o valor do item sem o ST e mostra o ST "
    "nas colunas BC ICMS ST e ICMS ST. Por isso \"Relatório − C170\" dá negativo na compra com ST.",
    "A aba Fora da EFD traz o que está no relatório e em nenhuma EFD do período (frete e energia não são C100).",
    "Campo vazio: a origem não traz o dado.",
)


def resumo_das_origens(con: duckdb.DuckDBPyConnection) -> list[tuple]:
    textos = {ORIGEM_C170: "Item da nota de entrada, por produto, CFOP, CST e unidade.",
              ORIGEM_REL_COM: "A mesma nota do C170, no relatório. Não somar com o C170.",
              ORIGEM_REL_SEM: "Item da nota que a EFD escriturou sem C170 (emissão própria)."}
    linhas = [(o, "Itens", textos[o], de, ate, n, v) for o, de, ate, n, v in con.execute(
        "SELECT origem, min(competencia), max(competencia), sum(linhas)::BIGINT, round(sum(valor), 2) "
        "FROM item GROUP BY 1 ORDER BY 1").fetchall()]
    linhas += [(ORIGEM_C190, "C190", "Nota de entrada por CFOP, CST e alíquota. Sem produto.", *r) for r in con.execute(
        "SELECT min(competencia), max(competencia), sum(notas)::BIGINT, round(sum(valor), 2) FROM analitico "
        "WHERE registro = 'C190'").fetchall()]
    return linhas


def gravar_planilha(con: duckdb.DuckDBPyConnection, destino: str, trabalho: str) -> dict[str, int]:
    """A planilha inteira; o nome final só aparece quando fechou."""
    provisorio = destino + ".tmp.xlsx"
    livro = _livro(provisorio, trabalho)
    gravar_capa(livro, "Entradas consolidadas por registro", resumo_das_origens(con), NOTAS)
    contagem = {}
    for nome, cabecalho, consulta in (("Itens", CAB_ITENS, itens_consolidados()), ("C190", CAB_C190, SQL_C190),
                                      ("Conferência", CAB_CONFERENCIA, SQL_CONFERENCIA),
                                      ("Fora da EFD", CAB_FORA, SQL_FORA)):
        contagem[nome] = gravar_aba(livro, nome, cabecalho, con.execute(consulta))
    livro.close()
    os.replace(provisorio, destino)
    return contagem


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("planilha")
    parser.add_argument("--trabalho", required=True)
    parser.add_argument("--partes-c170", required=True, help="pasta `partes` de c170_entradas_por_filial.py")
    parser.add_argument("--partes-sem-item", required=True, help="pasta `partes` de c100_sem_item_por_filial.py")
    parser.add_argument("--itens-do-relatorio", required=True, help="itens_do_relatorio.parquet da execução")
    parser.add_argument("--de", help="primeira competência, AAAA-MM")
    parser.add_argument("--ate", help="última competência, AAAA-MM")
    parser.add_argument("--leitores", type=int, default=4)
    parser.add_argument("--memoria", default="5GB")
    args = parser.parse_args(argv)
    configurar()
    inicio = time.time()
    os.makedirs(args.trabalho, exist_ok=True)
    con = conexao(args.trabalho, args.memoria)
    efds = efds_do_c170(args.partes_c170, args.de, args.ate)
    log.info("EFD do período", extra={"arquivos": len(efds), "filiais": len({e.cnpj for e in efds})})
    carregar_analitico(con, efds, args.trabalho, args.leitores)
    carregar_c170(con, args.partes_c170, efds)
    carregar_notas_sem_item(con, args.partes_sem_item, args.de, args.ate)
    carregar_relatorio(con, args.itens_do_relatorio, args.de, args.ate)
    con.execute(f"COPY (SELECT * FROM item ORDER BY origem, cnpj, codigo, competencia) TO "
                f"'{_sql(os.path.join(args.trabalho, 'itens_por_filial.parquet'))}' (FORMAT parquet, COMPRESSION zstd)")
    os.makedirs(os.path.dirname(os.path.abspath(args.planilha)), exist_ok=True)
    contagem = gravar_planilha(con, args.planilha, args.trabalho)
    log.info("concluído", extra={"planilha": args.planilha, "linhas": contagem,
                                 "valores": {r[0]: r[6] for r in resumo_das_origens(con)},
                                 "mb": round(os.path.getsize(args.planilha) / 1e6, 1),
                                 "minutos": round((time.time() - inicio) / 60, 1)})
    return 0


if __name__ == "__main__":
    raise SystemExit(principal())
