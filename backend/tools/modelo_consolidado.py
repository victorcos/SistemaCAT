"""Amostra preenchida do "Ressarcimento consolidado por produto", para validar a leitura antes de rodar a base toda.

O modelo é o relatório de 84 colunas usado como referência do de-para: uma linha por produto, com Entradas, Saídas,
ressarcimento por enquadramento e estoque. Aqui cada linha é uma filial + código de venda, o código de compra (o par)
vem ao lado, e entram só os itens da amostra, escolhidos por situação (`SITUACOES`).

O que cada lado conta (a mesma leitura da Ficha 3, e a do modelo):

- **Entradas**: a compra. A devolução ao fornecedor (5202, 5411...) é quantidade negativa **aqui**, não nas saídas.
- **Saídas**: venda, transferência e perda. A devolução do cliente (1202, 1411...) fica **aqui**.
- **Fora da conta**: X.949 e uso e consumo, que a Ficha 3 também tira. O 5929 (NF-e de venda que já saiu no cupom) conta
  como saída, como na Ficha 3 (decisão de 16/09/2026), e aparece à parte.

A quantidade da compra vai para a unidade da venda pelo fator do de-para por CNPJ. O código de compra que abastece mais
de um código de venda é dividido pela venda de cada um.

A prova de que a saída é da própria filial desce a hierarquia da EFD: C100 (quem emitiu) → C190 (CFOP) → item do
relatório, pela chave. Vai por item, no fim da linha, e para a base toda na aba "Prova da saída".

Uso:
    modelo_consolidado.py <planilha.xlsx> --trabalho <pasta> --execucao <pasta dos movimentos> --razao <pasta da Ficha 3>
        --depara <dados.parquet da série> --fatores <depara_formato_do_sistema.parquet> --partes-c100 <pasta>
        --partes-c170 <pasta> [--sugestoes <planilha>]... [--itens 1000] [--empresa "..."] [--cnpj "..."]
        --de AAAA-MM --ate AAAA-MM [--so-planilha] [--completo]

A conta fica guardada em <trabalho>/amostra.pkl; `--so-planilha` regrava a planilha a partir dela, sem refazer a conta.

`--completo` troca a amostra por todo filial + código do de-para (cada um na primeira situação em que se encaixa). A
conta vai para <trabalho>/completo.pkl.

As duas ficam só com o que vai para a CAT (`motivo_sem_st`): sai a linha de entrada e saída sem ST nos dois lados, a de
só entrada sem ST na entrada e a de só saída sem ST na saída. O ST de cada lado se decide pelo CFOP (`st_do_lado`). A
conta guardada leva todas as linhas, e o filtro vem na hora de gravar: `--so-planilha` aplica a regra de hoje.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import pickle
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import duckdb
import openpyxl

from cat.dominio.icms.cat42.enquadramento import (CFOP_DEVOLUCAO, CFOP_OUTRAS_X949, CFOP_REGISTRADO_EM_CUPOM,
                                                  CFOP_TRANSFERENCIA, CFOP_USO_E_CONSUMO)
from cat.log import configurar, obter_log
from tools.entradas_consolidadas import efds_do_c170
from tools.modelo_consolidado_planilha import DEMAIS, SEM_ST, gravar_planilha
from tools.relatorio_cat42_filial_comum import SITUACOES_REGULARES
from tools.saidas_consolidadas import _ean, _lista, _num, _sql, conexao

log = obter_log(__name__)

DEVOLUCAO_DE_VENDA = frozenset(c for c in CFOP_DEVOLUCAO if c[0] in "12")
DEVOLUCAO_DE_COMPRA = frozenset(c for c in CFOP_DEVOLUCAO if c[0] in "56") | {"5413", "6413"}
PERDA = frozenset({"5927"})
# as naturezas que baixam o estoque como saída (a devolução ao fornecedor baixa como entrada negativa)
BAIXA = "('venda_cupom', 'venda_nfe', 'transferencia', 'perda', 'outras', 'cupom_5929')"
# o que a razão apaga dos lançamentos; o resto baixa o estoque da Ficha 3
FORA_DA_FICHA = CFOP_OUTRAS_X949 | CFOP_USO_E_CONSUMO
VENDA = frozenset({"5101", "5102", "5103", "5104", "5105", "5106", "5122", "5401", "5403", "5405", "6101", "6102",
                   "6103", "6104", "6105", "6106", "6107", "6108", "6403", "6404"})
# o ST pela mesma regra da série do de-para (`depara_serie_passos.SQL_CST_ST` e `SQL_CFOP_ST`): CST 10, 30, 60 ou 70,
# CSOSN 201, 202, 203 ou 500; CFOP do grupo 40x/41x (substituição tributária) ou 65x (combustível)
SQL_CST_ST = ("(right(coalesce({cst}, ''), 2) IN ('10','30','60','70')"
              " OR coalesce({cst}, '') IN ('201','202','203','500'))")
SQL_CFOP_ST = "(substr(replace(coalesce({cfop}, ''), '.', ''), 2, 2) IN ('40','41','65'))"


def _cfops(conjunto: frozenset[str]) -> str:
    return "(" + ", ".join(f"'{c}'" for c in sorted(conjunto)) + ")"


def sql_natureza(cfop: str, modelo: str) -> str:
    """O que a linha de saída é. A ordem importa: o que não é venda sai antes."""
    return f"""CASE WHEN {cfop} IN {_cfops(PERDA)} THEN 'perda'
        WHEN {cfop} IN {_cfops(DEVOLUCAO_DE_COMPRA)} THEN 'devolucao'
        WHEN {cfop} IN {_cfops(CFOP_REGISTRADO_EM_CUPOM)} THEN 'cupom_5929'
        WHEN {cfop} IN {_cfops(FORA_DA_FICHA)} THEN 'fora'
        WHEN {cfop} IN {_cfops(CFOP_TRANSFERENCIA)} THEN 'transferencia'
        WHEN {cfop} IN {_cfops(VENDA)} THEN CASE WHEN {modelo} IN ('59', '65') THEN 'venda_cupom' ELSE 'venda_nfe' END
        WHEN left({cfop}, 1) IN ('5', '6', '7') THEN 'outras' ELSE 'cfop_de_entrada' END"""


# ---------------------------------------------------------------------------
# Situações da amostra
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Situacao:
    """Um grupo da amostra: quantos itens, qual candidato serve e o que olhar nele."""

    nome: str
    cota: int
    filtro: str
    conferir: str


# o par só ilustra a situação se a compra dele estiver nesta filial, no período
PAR_COM_COMPRA = "par_aprovado > 0 AND compra_par > 0"
SITUACOES = (
    Situacao("Sugestão aguardando validação", 40, "sugestao AND na_ficha",
             "O par ainda é sugestão: a 'Descrição do par a validar' é o mesmo produto da venda?"),
    Situacao("Linha repetida no relatório de saída", 10, "repetida AND venda > 0 AND compra > 0 AND na_ficha",
             "O relatório trouxe a mesma linha duas vezes. A quantidade de saída conta uma vez só."),
    Situacao("Par pendente ou recusado", 30, "par_pendente > 0 AND NOT sugestao AND na_ficha",
             "O de-para tem trava ou foi recusado. Ver a Trava e a 'Descrição do par a validar'."),
    Situacao("Uma compra para vários códigos de venda", 40, f"{PAR_COM_COMPRA} AND rateio AND na_ficha",
             "A compra foi dividida pela venda de cada código (coluna 'Parte da compra'). Na Ficha 3 ela vai inteira "
             "para um código só."),
    Situacao("Vários códigos de compra para um de venda", 30, f"{PAR_COM_COMPRA} AND par_aprovado > 1 AND NOT rateio AND na_ficha",
             "Todas as compras listadas são mesmo deste produto?"),
    Situacao("Código diferente, com fator de embalagem", 60,
             f"{PAR_COM_COMPRA} AND fator_par_max > 1 AND NOT rateio AND na_ficha",
             "O par e o fator: 1 embalagem comprada = quantas unidades vendidas."),
    Situacao("Código diferente, unidade por unidade", 90, f"{PAR_COM_COMPRA} AND NOT rateio AND na_ficha",
             "O código de compra é o mesmo produto do código de venda?"),
    Situacao("Par aprovado, sem compra do par nesta filial", 20,
             "par_aprovado > 0 AND compra_par = 0 AND compra = 0 AND venda > 0 AND na_ficha",
             "O par está aprovado, mas a compra dele foi em outra filial ou antes do período. A Entrada fica vazia."),
    Situacao("CFOP 5405 com CST 00 na venda", 20, "st_com_cst_00 AND compra > 0 AND par_aprovado = 0",
             "O CFOP é de ST e o CST não. Sem nenhuma saída com CST 60, o código fica fora da Ficha 3."),
    Situacao("Fora da Ficha 3: vendido sem CST 60", 20, "NOT na_ficha AND NOT st_com_cst_00 AND venda > 0 AND compra > 0",
             "Nenhuma saída com CST 60 no período: a Ficha 3 não abre o código. Confirmar que não é ST."),
    Situacao("Fator com nota a conferir", 40, "trava AND par_aprovado = 0 AND na_ficha",
             "Alguma nota traz sigla que não bate com o custo. Ver a coluna Trava."),
    Situacao("Transferência do centro de distribuição", 20, "transferencia > 10 * venda AND compra > 0 AND na_ficha",
             "A saída é transferência para as lojas, não venda."),
    Situacao("Ressarcimento na venda interestadual", 40, "ressarc_4 > 0 AND compra > 0",
             "Bloco Interestadual: ressarcimento e ICMS próprio."),
    Situacao("Ressarcimento na perda (5927)", 40, "ressarc_2 > 0 AND compra > 0 AND venda > 0",
             "Bloco Não-realizado: o ICMS suportado da quantidade perdida."),
    Situacao("Com devolução de compra e de venda", 30, "devolucao > 0 AND dev_venda > 0 AND compra > 0 AND na_ficha",
             "A devolução ao fornecedor abate a entrada; a do cliente fica na saída."),
    Situacao("Estoque fica negativo no período", 40, "negativo AND compra > 0 AND venda > 0",
             "Vendeu mais do que tinha. Ver Estouro no bloco do estoque."),
    Situacao("Saída que não é venda", 50, "venda = 0 AND (perda > 0 OR transferencia > 0 OR devolucao > 0) AND na_ficha",
             "Só perda, transferência ou devolução. Deve precisar de par?"),
    Situacao("Saída sem entrada, com venda", 50,
             "situacao LIKE '%saída sem entrada%' AND venda > 0 AND par_aprovado = 0 AND par_pendente = 0 AND na_ficha",
             "Vende e não tem compra nem par. É produto feito na loja ou falta o par?"),
    Situacao("Saída coberta pelo estoque inicial", 40,
             "situacao LIKE '%estoque inicial' AND venda > 0 AND compra = 0 AND na_ficha",
             "Sem compra no período; o estoque de abertura cobre a venda."),
    Situacao("Comprou só em 2025", 30, "situacao LIKE 'complemento 2025%' AND venda > 0 AND compra = 0 AND na_ficha",
             "A última compra é anterior ao período."),
    Situacao("Entrada sem saída", 50,
             "situacao LIKE '%só entrada%' AND compra > 0 AND venda = 0 AND transferencia = 0 AND na_ficha",
             "Comprou e não vendeu. Falta o código de venda ou é compra recente?"),
    Situacao("Item pesado (KG)", 50, "em_kg AND compra > 0 AND venda > 0 AND fator_max > 0 AND na_ficha",
             "A compra vem em caixa ou peça de N kg. O fator é o peso."),
    Situacao("Mesmo código, unidade por unidade", 60,
             "NOT em_kg AND compra > 0 AND venda > 0 AND fator_max = 1 AND na_ficha",
             "Caso simples: entra e sai no mesmo código e na mesma unidade."),
    Situacao("Mesmo código, compra em embalagem", 100,
             "NOT em_kg AND compra > 0 AND venda > 0 AND fator_max > 1 AND na_ficha",
             "O fator: quantidade de entrada já na unidade da venda."),
)


def escolher(candidatos: dict[str, list[tuple]], cotas: dict[str, int]) -> list[tuple[str, tuple]]:
    """(situação, candidato) até encher cada cota. O candidato é (cnpj, codigo, ...), já na ordem de preferência.

    Reveza as filiais e não repete código enquanto der. O que faltar numa situação vai para as últimas da lista."""
    usados: set[tuple[str, str]] = set()
    codigos: set[str] = set()
    escolhidos: list[tuple[str, tuple]] = []

    def encher(nome: str, quantos: int, repete_codigo: bool) -> int:
        filas: dict[str, list[tuple]] = defaultdict(list)
        for c in candidatos.get(nome, []):
            if (c[0], c[1]) not in usados and (repete_codigo or c[1] not in codigos):
                filas[c[0]].append(c)
        postos = 0
        while filas and postos < quantos:
            for cnpj in sorted(filas):
                while filas[cnpj]:
                    c = filas[cnpj].pop(0)
                    if (c[0], c[1]) in usados or (not repete_codigo and c[1] in codigos):
                        continue
                    usados.add((c[0], c[1]))
                    codigos.add(c[1])
                    escolhidos.append((nome, c))
                    postos += 1
                    break
                if not filas[cnpj]:
                    del filas[cnpj]
                if postos >= quantos:
                    break
        return postos

    sobra = 0
    for nome, cota in cotas.items():
        postos = encher(nome, cota, False)
        postos += encher(nome, cota - postos, True)
        sobra += cota - postos
    for nome in reversed(list(cotas)):
        if sobra <= 0:
            break
        sobra -= encher(nome, sobra, True)
    return escolhidos


# ---------------------------------------------------------------------------
# Base
# ---------------------------------------------------------------------------
def carregar_movimentos(con: duckdb.DuckDBPyConnection, execucao: str, de: str, ate: str) -> None:
    """`mov`: o período, só documento regular, com o CFOP limpo e o valor líquido."""
    regulares = ", ".join(f"'{s}'" for s in SITUACOES_REGULARES)
    con.execute(f"""
        CREATE VIEW mov AS
        SELECT cnpj, competencia, chave, modelo, data, operacao, registro, numero_item, codigo, quantidade,
               replace(cfop, '.', '') AS cfop, cst_icms, upper(trim(coalesce(unidade, ''))) AS unidade,
               valor - coalesce(desconto, 0) AS valor, coalesce(valor_icms, 0) AS icms,
               coalesce(nullif(trim(descricao_relatorio), ''), nullif(trim(descricao_complementar), ''),
                        nullif(trim(descricao), '')) AS descricao
        FROM read_parquet('{_sql(os.path.join(execucao, "movimentos.parquet"))}')
        WHERE competencia BETWEEN DATE '{de}-01' AND DATE '{ate}-01' AND situacao IN ({regulares})
          AND quantidade > 0""")
    con.execute(f"""
        CREATE TABLE por_natureza AS
        SELECT cnpj, codigo, {sql_natureza('cfop', 'modelo')} AS natureza, sum(quantidade)::DOUBLE AS q,
               sum(valor)::DOUBLE AS v, sum(valor) FILTER (WHERE left(cfop, 1) = '6')::DOUBLE AS v_fora,
               bool_or(cfop = '5405' AND right(cst_icms, 2) = '00') AS st_com_cst_00
        FROM mov WHERE operacao = 'saida' GROUP BY ALL""")
    con.execute(f"""
        CREATE TABLE por_entrada AS
        SELECT cnpj, codigo, sum(valor) FILTER (WHERE cfop NOT IN {_cfops(DEVOLUCAO_DE_VENDA | FORA_DA_FICHA)})::DOUBLE AS compra,
               sum(quantidade) FILTER (WHERE cfop IN {_cfops(DEVOLUCAO_DE_VENDA)})::DOUBLE AS dev_venda
        FROM mov WHERE operacao = 'entrada' GROUP BY ALL""")
    # a nota numera os itens de 1 a N: mais linhas do que o maior número é linha repetida
    con.execute("""
        CREATE TABLE mes_repetido AS
        SELECT cnpj, competencia FROM (SELECT cnpj, competencia, chave, count(*) AS n, max(numero_item) AS maior
                                       FROM mov WHERE operacao = 'saida' AND modelo = '65' GROUP BY ALL)
        GROUP BY ALL HAVING sum(n) > 1.05 * sum(maior)""")
    log.info("movimentos do período", extra={
        "itens_com_saida": con.execute("SELECT count(DISTINCT (cnpj, codigo)) FROM por_natureza").fetchone()[0],
        "meses_com_linha_repetida": [f"{c} {m:%Y-%m}" for c, m in con.execute("SELECT * FROM mes_repetido").fetchall()]})


def ler_sugestoes(caminhos: list[str]) -> list[tuple]:
    """(cnpj, código de compra, código de venda, como achei, confiança) das abas 'Item provável' em validação."""
    saida = []
    for caminho in caminhos:
        livro = openpyxl.load_workbook(caminho, read_only=True, data_only=True)
        linhas = list(livro["Item provável"].iter_rows(min_row=3, values_only=True))
        livro.close()
        cabecalho = linhas[0]
        e_venda = "CÓDIGO PROVÁVEL (compra)" in cabecalho       # a planilha parte da venda e sugere a compra
        for linha in linhas[1:]:
            d = dict(zip(cabecalho, linha))
            provavel = d["CÓDIGO PROVÁVEL (compra)" if e_venda else "CÓDIGO PROVÁVEL (venda)"]
            onde = d["Onde comprou" if e_venda else "Onde vendeu"]
            if not d["COD_ITEM"] or not provavel or onde != "nesta filial":
                continue
            compra, venda = (provavel, d["COD_ITEM"]) if e_venda else (d["COD_ITEM"], provavel)
            saida.append((str(d["CNPJ da filial"]), str(compra), str(venda), d["Como achei"], d["Confiança"]))
    log.info("sugestões em validação", extra={"planilhas": len(caminhos), "pares": len(saida)})
    return saida


def carregar_pares(con: duckdb.DuckDBPyConnection, fatores: str, execucao: str, sugestoes: list[tuple]) -> None:
    """`f0220`, `par_unidade` (fator por unidade da nota) e `par` (um por código de compra × código de venda)."""
    con.execute(f"""
        CREATE TABLE f0220 AS
        SELECT cnpj, codigo, upper(trim(unidade)) AS unidade, max_by(fator, competencia)::DOUBLE AS fator
        FROM read_parquet('{_sql(os.path.join(execucao, "conversoes.parquet"))}') WHERE fator > 0 GROUP BY ALL""")
    con.execute(f"""
        CREATE TABLE par_unidade AS
        SELECT cnpj, codigo_entrada AS compra, codigo_saida AS venda,
               regexp_extract(avisos, 'unidade: ([^;]+?) × ([^;]+)', 1) AS unidade,
               regexp_extract(avisos, 'unidade: ([^;]+?) × ([^;]+)', 2) AS unidade_venda, fator::DOUBLE AS fator,
               como_casou, situacao_do_par AS decisao, confianca, travas, avisos LIKE '%a compra é da filial%' AS de_fora
        FROM read_parquet('{_sql(fatores)}')
        WHERE casamento = 'casado' AND codigo_entrada <> '' AND codigo_saida <> ''""")
    if sugestoes:
        con.execute("CREATE TEMP TABLE sug (cnpj VARCHAR, compra VARCHAR, venda VARCHAR, como VARCHAR, conf VARCHAR)")
        con.executemany("INSERT INTO sug VALUES (?, ?, ?, ?, ?)", sugestoes)
        # o fator da sugestão é o que o próprio código de compra já tem
        con.execute("""
            INSERT INTO par_unidade
            SELECT s.cnpj, s.compra, s.venda, f.unidade, NULL, f.fator, s.como, 'sugestão', s.conf, '', false
            FROM sug s LEFT JOIN f0220 f ON f.cnpj = s.cnpj AND f.codigo = s.compra
            WHERE NOT EXISTS (SELECT 1 FROM par_unidade p WHERE p.cnpj = s.cnpj AND p.compra = s.compra
                              AND p.venda = s.venda)""")
    con.execute(f"""
        CREATE TABLE par AS
        WITH g AS (
            SELECT p.cnpj, p.compra, p.venda, any_value(nullif(p.unidade_venda, '')) AS unidade_venda,
                   max(p.fator) AS fator_max, median(p.fator / coalesce(f.fator,
                       TRY_CAST(nullif(regexp_extract(p.unidade, '([0-9.]+)$', 1), '') AS DOUBLE), 1)) AS fator_par,
                   arg_max(p.como_casou, p.fator) AS como, bool_or(p.de_fora) AS de_fora,
                   CASE WHEN bool_or(p.decisao IN ('aprovado', 'não precisa')) THEN
                        CASE WHEN p.compra = p.venda THEN 'não precisa' ELSE 'aprovado' END
                        ELSE any_value(p.decisao) END AS decisao,
                   string_agg(DISTINCT nullif(p.travas, ''), '; ') AS travas
            FROM par_unidade p LEFT JOIN f0220 f ON f.cnpj = p.cnpj AND f.codigo = p.compra AND f.unidade = p.unidade
            GROUP BY p.cnpj, p.compra, p.venda),
        saiu AS (SELECT cnpj, codigo, sum(q) AS q FROM por_natureza
                 WHERE natureza IN {BAIXA} GROUP BY ALL),
        peso AS (SELECT g.*, g.decisao IN ('aprovado', 'não precisa') AND NOT g.de_fora AS vale,
                        coalesce(s.q, 0) / coalesce(nullif(g.fator_par, 0), 1) AS peso
                 FROM g LEFT JOIN saiu s ON s.cnpj = g.cnpj AND s.codigo = g.venda)
        SELECT *, CASE WHEN NOT vale THEN 1.0
                       WHEN sum(peso) FILTER (WHERE vale) OVER w > 0 THEN peso / sum(peso) FILTER (WHERE vale) OVER w
                       ELSE 1.0 / count(*) FILTER (WHERE vale) OVER w END AS parte
        FROM peso WINDOW w AS (PARTITION BY cnpj, compra)""")


def montar_candidatos(con: duckdb.DuckDBPyConnection, depara: str, execucao: str, razao: str) -> None:
    """`candidato`: cada filial + código do de-para com os números que dizem em que situação ele está."""
    con.execute(f"""
        CREATE TABLE cad AS
        SELECT cnpj, codigo, max_by(descricao, competencia) AS descricao, max_by({_ean('codigo_barras')}, competencia) AS ean,
               max_by(ncm, competencia) AS ncm, max_by(cest, competencia) AS cest, max_by(unidade, competencia) AS unidade,
               max_by(aliq_icms, competencia)::DOUBLE AS aliquota
        FROM read_parquet('{_sql(os.path.join(execucao, "itens.parquet"))}') GROUP BY ALL""")
    con.execute(f"CREATE VIEW ficha3 AS SELECT * FROM read_parquet('{_sql(os.path.join(razao, 'ficha3.parquet'))}')")
    con.execute(f"CREATE VIEW fichas AS SELECT * FROM read_parquet('{_sql(os.path.join(razao, 'fichas.parquet'))}')")
    con.execute("""
        CREATE TABLE enquadramento AS
        SELECT cnpj, codigo, enquadramento AS enq, sum(ressarcimento)::DOUBLE AS ressarcimento,
               sum(complemento)::DOUBLE AS complemento, sum(credito_operacao_propria)::DOUBLE AS proprio
        FROM ficha3 WHERE enquadramento IS NOT NULL GROUP BY ALL""")
    con.execute(f"""
        CREATE TABLE candidato AS
        WITH base AS (
            SELECT c00 AS cnpj, c01 AS codigo, regexp_replace(c07, '^fora do v[0-9]+ — ', '') AS situacao
            FROM read_parquet('{_sql(depara)}')),
        chaves AS (SELECT cnpj, codigo FROM base UNION SELECT cnpj, venda FROM par WHERE compra <> venda),
        s AS (SELECT cnpj, codigo, sum(v) FILTER (WHERE natureza LIKE 'venda%') AS venda,
                     sum(v) FILTER (WHERE natureza = 'transferencia') AS transferencia,
                     sum(v) FILTER (WHERE natureza = 'perda') AS perda,
                     sum(v) FILTER (WHERE natureza = 'devolucao') AS devolucao, bool_or(st_com_cst_00) AS st_com_cst_00
              FROM por_natureza GROUP BY ALL),
        cp AS (SELECT p.cnpj, p.venda AS codigo, sum(e.compra) AS compra_par FROM par p
               JOIN por_entrada e ON e.cnpj = p.cnpj AND e.codigo = p.compra
               WHERE p.compra <> p.venda AND p.vale GROUP BY ALL),
        p AS (SELECT cnpj, venda AS codigo, count(*) FILTER (WHERE compra <> venda AND decisao = 'aprovado') AS par_aprovado,
                     count(*) FILTER (WHERE compra <> venda AND decisao IN ('pendente', 'recusado')) AS par_pendente,
                     bool_or(decisao = 'sugestão') AS sugestao, bool_or(compra <> venda AND vale AND parte < 0.999) AS rateio,
                     max(fator_max) FILTER (WHERE compra <> venda AND decisao = 'aprovado') AS fator_par_max,
                     max(fator_max) FILTER (WHERE compra = venda) AS fator_max, bool_or(travas IS NOT NULL) AS trava
              FROM par GROUP BY ALL),
        r AS (SELECT cnpj, codigo, sum(ressarcimento) FILTER (WHERE enq = 2) AS ressarc_2,
                     sum(ressarcimento) FILTER (WHERE enq = 4) AS ressarc_4 FROM enquadramento GROUP BY ALL)
        SELECT c.cnpj, c.codigo, coalesce(b.situacao, 'par do de-para') AS situacao,
               f.cnpj IS NOT NULL AS na_ficha, f.cnpj IS NULL AS nao_participante, coalesce(cp.compra_par, 0) AS compra_par,
               coalesce(s.venda, 0) AS venda, coalesce(s.transferencia, 0) AS transferencia, coalesce(s.perda, 0) AS perda,
               coalesce(s.devolucao, 0) AS devolucao, coalesce(s.st_com_cst_00, false) AS st_com_cst_00,
               coalesce(e.compra, 0) AS compra, coalesce(e.dev_venda, 0) AS dev_venda,
               coalesce(p.par_aprovado, 0) AS par_aprovado, coalesce(p.par_pendente, 0) AS par_pendente,
               coalesce(p.sugestao, false) AS sugestao, coalesce(p.rateio, false) AS rateio,
               coalesce(p.fator_par_max, 1) AS fator_par_max, coalesce(p.fator_max, 0) AS fator_max,
               coalesce(p.trava, false) AS trava, coalesce(r.ressarc_2, 0) AS ressarc_2,
               coalesce(r.ressarc_4, 0) AS ressarc_4, coalesce(f.ficou_negativo, false) AS negativo,
               upper(coalesce(d.unidade, '')) LIKE 'KG%' AS em_kg,
               c.cnpj IN (SELECT cnpj FROM mes_repetido) AS repetida
        FROM chaves c
        LEFT JOIN base b ON b.cnpj = c.cnpj AND b.codigo = c.codigo
        LEFT JOIN s ON s.cnpj = c.cnpj AND s.codigo = c.codigo
        LEFT JOIN por_entrada e ON e.cnpj = c.cnpj AND e.codigo = c.codigo
        LEFT JOIN p ON p.cnpj = c.cnpj AND p.codigo = c.codigo
        LEFT JOIN cp ON cp.cnpj = c.cnpj AND cp.codigo = c.codigo
        LEFT JOIN r ON r.cnpj = c.cnpj AND r.codigo = c.codigo
        LEFT JOIN fichas f ON f.cnpj = c.cnpj AND f.codigo = c.codigo
        LEFT JOIN cad d ON d.cnpj = c.cnpj AND d.codigo = c.codigo""")


def escolher_amostra(con: duckdb.DuckDBPyConnection, itens: int) -> Counter:
    """`alvo`: os itens da amostra, com a situação que cada um representa."""
    total = sum(s.cota for s in SITUACOES)
    cotas = {s.nome: max(1, round(s.cota * itens / total)) for s in SITUACOES}
    cotas[SITUACOES[-1].nome] += itens - sum(cotas.values())
    candidatos = {}
    for s in SITUACOES:
        # metade pelos de maior valor, metade ao acaso (hash, para a amostra sair igual na próxima vez)
        candidatos[s.nome] = con.execute(f"""
            WITH c AS (SELECT cnpj, codigo, row_number() OVER (PARTITION BY cnpj ORDER BY venda + compra DESC, codigo) AS v,
                              row_number() OVER (PARTITION BY cnpj ORDER BY hash(cnpj || codigo)) AS h
                       FROM candidato WHERE {s.filtro})
            SELECT cnpj, codigo FROM c ORDER BY cnpj, least(v * 2 - 1, h * 2), codigo""").fetchall()
        log.info("candidatos", extra={"situacao": s.nome, "cota": cotas[s.nome], "candidatos": len(candidatos[s.nome])})
    escolhidos = escolher(candidatos, cotas)
    con.execute("CREATE TABLE alvo (n INTEGER, grupo VARCHAR, cnpj VARCHAR, codigo VARCHAR)")
    ordem = {s.nome: i for i, s in enumerate(SITUACOES)}
    escolhidos.sort(key=lambda e: ordem[e[0]])
    con.executemany("INSERT INTO alvo VALUES (?, ?, ?, ?)",
                    [(i, grupo, c[0], c[1]) for i, (grupo, c) in enumerate(escolhidos, start=1)])
    return Counter(grupo for grupo, _ in escolhidos)


def todos_os_itens(con: duckdb.DuckDBPyConnection) -> Counter:
    """`alvo` da versão completa: todo filial + código do de-para, cada um na primeira situação em que se encaixa.

    A ordem das situações é a da amostra; o que não se encaixa em nenhuma vai para `DEMAIS`. O filtro de ST vem
    depois, na linha pronta (`motivo_sem_st`), porque depende da entrada que o par trouxe.
    """
    grupo = " ".join(f"WHEN {s.filtro} THEN '{_sql(s.nome)}'" for s in SITUACOES)
    ordem = " ".join(f"WHEN {s.filtro} THEN {i}" for i, s in enumerate(SITUACOES))
    con.execute(f"""
        CREATE TABLE alvo AS
        SELECT (row_number() OVER (ORDER BY ordem, cnpj, codigo))::INTEGER AS n, grupo, cnpj, codigo
        FROM (SELECT cnpj, codigo, CASE {grupo} ELSE '{DEMAIS}' END AS grupo,
                     CASE {ordem} ELSE {len(SITUACOES)} END AS ordem FROM candidato)""")
    return Counter(dict(con.execute("SELECT grupo, count(*) FROM alvo GROUP BY 1").fetchall()))


# ---------------------------------------------------------------------------
# Os blocos de cada item
# ---------------------------------------------------------------------------
def detalhar_entradas(con: duckdb.DuckDBPyConnection, execucao: str) -> None:
    """`liga` (os códigos de compra de cada item), `compra` (linha a linha, já na unidade da venda) e `b_ent`."""
    con.execute("""
        CREATE TABLE liga AS
        SELECT a.n, a.cnpj, a.codigo, a.codigo AS compra, 1.0 AS fator_par, coalesce(p.parte, 1.0) AS parte
        FROM alvo a LEFT JOIN par p ON p.cnpj = a.cnpj AND p.compra = a.codigo AND p.venda = a.codigo
        UNION ALL
        SELECT a.n, a.cnpj, a.codigo, p.compra, coalesce(p.fator_par, 1), p.parte
        FROM alvo a JOIN par p ON p.cnpj = a.cnpj AND p.venda = a.codigo AND p.compra <> a.codigo
        WHERE NOT p.de_fora AND p.decisao <> 'recusado'
          AND (p.decisao <> 'sugestão' OR a.grupo = 'Sugestão aguardando validação')""")
    con.execute(f"""
        CREATE TABLE linha_ent AS
        SELECT l.n, l.compra, l.compra = l.codigo AS do_proprio, l.parte, m.chave, m.cfop, m.cst_icms, m.unidade, m.data,
               m.registro, m.descricao, substr(m.chave, 7, 14) AS fornecedor, m.icms::DOUBLE * l.parte AS icms, m.valor::DOUBLE * l.parte AS valor,
               m.cfop IN {_cfops(DEVOLUCAO_DE_VENDA)} AS dev_venda, m.cfop IN {_cfops(FORA_DA_FICHA)} AS fora,
               -- o relatório conta unidade mesmo com a sigla CX; só o C170 conta embalagem
               CASE WHEN m.registro = 'C170' THEN coalesce(u.fator, f.fator * l.fator_par,
                   TRY_CAST(nullif(regexp_extract(m.unidade, '([0-9.]+)$', 1), '') AS DOUBLE) * l.fator_par, l.fator_par)
                   ELSE l.fator_par END AS fator,
               m.quantidade::DOUBLE AS q_nota
        FROM liga l
        JOIN mov m ON m.cnpj = l.cnpj AND m.codigo = l.compra AND m.operacao = 'entrada'
        LEFT JOIN (SELECT cnpj, compra, venda, unidade, max(fator) AS fator FROM par_unidade GROUP BY ALL) u
               ON u.cnpj = l.cnpj AND u.compra = l.compra AND u.venda = l.codigo AND u.unidade = m.unidade
        LEFT JOIN f0220 f ON f.cnpj = l.cnpj AND f.codigo = l.compra AND f.unidade = m.unidade""")
    con.execute("""
        CREATE TABLE compra AS SELECT *, q_nota * fator * parte AS q FROM linha_ent WHERE NOT dev_venda AND NOT fora""")
    # o ST não vem no C170 do comprador: sai do relatório de entradas, pela mesma nota e código
    con.execute(f"""
        CREATE TABLE st AS
        WITH nota AS (SELECT DISTINCT chave, compra FROM compra WHERE registro = 'C170'),
        r AS (SELECT chave, codigo AS compra, sum(valor)::DOUBLE AS valor, sum(bc_st)::DOUBLE AS bc_st, count(*) AS itens
              FROM read_parquet('{_sql(os.path.join(execucao, "itens_do_relatorio.parquet"))}')
              WHERE chave IN (SELECT chave FROM nota) GROUP BY ALL)
        SELECT c.n, c.chave, c.compra, sum(c.q) AS q, any_value(r.valor * c.parte) AS valor,
               any_value(r.bc_st * c.parte) AS bc_st, any_value(r.itens) AS itens
        FROM compra c JOIN r ON r.chave = c.chave AND r.compra = c.compra GROUP BY ALL""")
    con.execute(f"""
        CREATE TABLE b_ent AS
        WITH c AS (
            SELECT n, sum(q) AS quantidade, sum(q) FILTER (WHERE do_proprio) AS quantidade_propria, sum(valor) AS valor,
                   min(valor / q) AS unit_min, max(valor / q) AS unit_max,
                   sum(icms) AS icms, min(icms / q) AS icms_min, max(icms / q) AS icms_max, min(data) AS data_min,
                   max(data) AS data_max, count(DISTINCT chave) AS nfs, count(DISTINCT unidade) AS unidades_n,
                   string_agg(DISTINCT cfop, ', ' ORDER BY cfop) AS cfops,
                   string_agg(DISTINCT cst_icms, ', ' ORDER BY cst_icms) AS csts,
                   list(DISTINCT fornecedor) AS fornecedores, list(DISTINCT unidade || ' × ' || fator) AS unidades,
                   bool_or({SQL_CST_ST.format(cst='cst_icms')}) AS st_cst,
                   bool_or({SQL_CFOP_ST.format(cfop='cfop')}) AS st_cfop,
                   count(DISTINCT chave) FILTER (WHERE right(cst_icms, 2) NOT IN ('10', '30', '60', '70')) AS nfs_sem_st,
                   arg_max(chave, data) AS chave_exemplo, arg_max(descricao, valor) AS descricao
            FROM compra WHERE q > 0 GROUP BY n),
        s AS (
            SELECT n, min(bc_st / q) FILTER (WHERE bc_st > 0) AS bcst_min, max(bc_st / q) FILTER (WHERE bc_st > 0) AS bcst_max,
                   sum(bc_st) / nullif(sum(q) FILTER (WHERE bc_st > 0), 0) AS bcst_medio,
                   sum(itens) FILTER (WHERE coalesce(bc_st, 0) = 0)::BIGINT AS itens_sem_base,
                   count(DISTINCT chave) FILTER (WHERE coalesce(bc_st, 0) = 0) AS nfs_sem_base,
                   min(bc_st / nullif(valor, 0) - 1) FILTER (WHERE bc_st > 0) AS mva_min,
                   max(bc_st / nullif(valor, 0) - 1) FILTER (WHERE bc_st > 0) AS mva_max,
                   avg(bc_st / nullif(valor, 0) - 1) FILTER (WHERE bc_st > 0) AS mva_medio,
                   sum(bc_st) / nullif(sum(valor) FILTER (WHERE bc_st > 0), 0) - 1 AS iva,
                   bool_or(bc_st > 0) AS st_base
            FROM st WHERE q > 0 GROUP BY n)
        SELECT * FROM c LEFT JOIN s USING (n)""")


def detalhar_saidas(con: duckdb.DuckDBPyConnection, partes_c100: str, de: str, ate: str) -> None:
    """`b_sai`, `b_dev` e `desc_sai` (as descrições do próprio código no relatório de saída).

    A saída vai filial por filial. Numa consulta só, a linha da saída (chave, item, CFOP, CST, descrição) de todo o
    período não cabe na memória: na versão completa da empresa 17 (18/12/2026) a etapa passou de 1h30 com 35 GB de
    rascunho no disco USB. O `movimentos.parquet` vem agrupado por filial, e o filtro pelo CNPJ lê só os blocos dela.
    """
    con.execute("CREATE TABLE nota (cnpj VARCHAR, chave VARCHAR, oper VARCHAR, emit VARCHAR, destino VARCHAR)")
    notas = [m[:-len(".json")] for m in glob.glob(os.path.join(glob.escape(partes_c100), "*.notas.parquet.json"))
             if de <= _competencia(m) <= ate]
    if notas:
        # todas as de saída do período: o LEFT JOIN por chave dá o mesmo que filtrar antes pelas chaves da saída
        con.execute(f"""
            INSERT INTO nota SELECT DISTINCT substr(CHV_NFE, 7, 14), CHV_NFE, IND_OPER, IND_EMIT, CNPJ_CPF_PART
            FROM read_parquet({_lista(notas)}) WHERE IND_OPER = '1'""")
    con.execute("CREATE TABLE desc_sai (n INTEGER, descricao VARCHAR)")
    filiais = [c for (c,) in con.execute("SELECT DISTINCT cnpj FROM liga ORDER BY 1").fetchall()] or [""]
    for ordem, filial in enumerate(filiais, 1):
        inicio = time.time()
        _saidas_da_filial(con, filial, criar=ordem == 1)
        log.info("saídas da filial", extra={
            "filial": filial, "ordem": f"{ordem}/{len(filiais)}",
            "linhas": con.execute("SELECT count(*) FROM linha_sai").fetchone()[0],
            "segundos": round(time.time() - inicio, 1)})
    con.execute("DROP TABLE crua")
    con.execute("DROP TABLE linha_sai")
    con.execute(f"""
        CREATE TABLE b_dev AS
        SELECT n, sum(q) FILTER (WHERE lado = 'compra') AS dev_compra, sum(q) FILTER (WHERE lado = 'venda') AS dev_venda,
               string_agg(DISTINCT cfop, ', ' ORDER BY cfop) FILTER (WHERE lado = 'compra') AS cfops_compra,
               string_agg(DISTINCT cfop, ', ' ORDER BY cfop) FILTER (WHERE lado = 'venda') AS cfops_venda
        FROM (SELECT l.n, 'compra' AS lado, m.cfop, m.quantidade::DOUBLE * l.fator_par * l.parte AS q
              FROM liga l JOIN mov m ON m.cnpj = l.cnpj AND m.codigo = l.compra AND m.operacao = 'saida'
              WHERE m.cfop IN {_cfops(DEVOLUCAO_DE_COMPRA)}
              UNION ALL
              SELECT n, 'venda', cfop, q_nota * fator FROM linha_ent e
              WHERE dev_venda AND compra = (SELECT codigo FROM alvo a WHERE a.n = e.n))
        GROUP BY n""")


def _saidas_da_filial(con: duckdb.DuckDBPyConnection, filial: str, criar: bool) -> None:
    """`crua` e `linha_sai` (sem a repetida, com quem emitiu a nota no C100) de uma filial; soma em `b_sai` e `desc_sai`."""
    cnpj = _sql(filial)
    # como na Ficha 3: o de-para leva para o código de venda todo o movimento do código de compra, inclusive a saída
    # (a perda lançada no código de compra, por exemplo). A saída do próprio código conta inteira.
    con.execute(f"""
        CREATE OR REPLACE TABLE crua AS
        SELECT l.n, l.cnpj, l.compra = l.codigo AS do_proprio, m.registro, m.chave, m.numero_item, m.cfop, m.cst_icms,
               m.unidade, m.modelo,
               m.quantidade::DOUBLE * CASE WHEN l.compra = l.codigo THEN 1 ELSE l.fator_par * l.parte END AS quantidade,
               m.valor::DOUBLE * CASE WHEN l.compra = l.codigo THEN 1 ELSE l.parte END AS valor,
               m.icms::DOUBLE * CASE WHEN l.compra = l.codigo THEN 1 ELSE l.parte END AS icms,
               any_value(m.data) AS data, any_value(m.descricao) AS descricao, count(*) AS vezes
        FROM liga l JOIN mov m ON m.cnpj = l.cnpj AND m.codigo = l.compra AND m.operacao = 'saida'
        WHERE l.cnpj = '{cnpj}' AND m.cnpj = '{cnpj}' GROUP BY ALL""")
    con.execute(f"""
        CREATE OR REPLACE TABLE linha_sai AS
        SELECT c.*, CASE WHEN c.numero_item IS NULL THEN c.vezes ELSE 1 END AS peso, {sql_natureza('c.cfop', 'c.modelo')} AS natureza,
               coalesce(t.oper = '1' AND t.emit = '0' AND substr(c.chave, 7, 14) = c.cnpj, false) AS propria,
               t.chave IS NULL AS sem_c100, t.destino
        FROM crua c LEFT JOIN nota t ON t.chave = c.chave""")
    con.execute("INSERT INTO desc_sai SELECT DISTINCT n, descricao FROM crua WHERE do_proprio AND registro = 'RELATORIO'")
    conta = f"natureza IN {BAIXA}"
    con.execute(f"""
        {'CREATE TABLE b_sai AS' if criar else 'INSERT INTO b_sai'}
        SELECT n, sum(quantidade * peso) FILTER (WHERE {conta})::DOUBLE AS quantidade,
               sum(valor * peso) FILTER (WHERE {conta})::DOUBLE AS valor,
               min(valor / quantidade) FILTER (WHERE {conta})::DOUBLE AS unit_min,
               max(valor / quantidade) FILTER (WHERE {conta})::DOUBLE AS unit_max,
               sum(valor * peso) FILTER (WHERE {conta} AND left(cfop, 1) = '6')::DOUBLE AS interestadual,
               sum(icms * peso) FILTER (WHERE {conta})::DOUBLE AS icms,
               min(icms / quantidade) FILTER (WHERE {conta})::DOUBLE AS icms_min,
               max(icms / quantidade) FILTER (WHERE {conta})::DOUBLE AS icms_max,
               min(data) FILTER (WHERE {conta}) AS data_min, max(data) FILTER (WHERE {conta}) AS data_max,
               string_agg(DISTINCT cfop, ', ' ORDER BY cfop) AS cfops,
               coalesce(arg_max(descricao, valor) FILTER (WHERE do_proprio), arg_max(descricao, valor)) AS descricao,
               arg_max(descricao, valor) FILTER (WHERE do_proprio AND {conta}) AS descricao_propria,
               count(DISTINCT unidade) FILTER (WHERE {conta} AND unidade <> '') AS unidades_n,
               -- o ST da saída que conta (a devolução ao fornecedor e o X.949 não dizem se o item é ST)
               bool_or({SQL_CST_ST.format(cst='cst_icms')}) FILTER (WHERE {conta}) AS st_cst,
               bool_or({SQL_CFOP_ST.format(cfop='cfop')}) FILTER (WHERE {conta}) AS st_cfop,
               count(DISTINCT chave) AS notas, count(DISTINCT chave) FILTER (WHERE propria) AS notas_proprias,
               count(DISTINCT chave) FILTER (WHERE NOT propria AND NOT sem_c100) AS notas_de_terceiro,
               count(DISTINCT chave) FILTER (WHERE sem_c100) AS notas_sem_c100,
               sum(valor * peso) FILTER (WHERE natureza = 'venda_cupom')::DOUBLE AS venda_cupom,
               sum(valor * peso) FILTER (WHERE natureza = 'venda_nfe')::DOUBLE AS venda_nfe,
               sum(valor * peso) FILTER (WHERE natureza = 'transferencia')::DOUBLE AS transferencia,
               sum(valor * peso) FILTER (WHERE natureza = 'perda')::DOUBLE AS perda,
               sum(valor * peso) FILTER (WHERE natureza = 'outras')::DOUBLE AS outras,
               sum(valor * peso) FILTER (WHERE natureza = 'devolucao')::DOUBLE AS devolucao,
               sum(valor * peso) FILTER (WHERE natureza = 'fora')::DOUBLE AS fora,
               sum(valor * peso) FILTER (WHERE natureza = 'cupom_5929')::DOUBLE AS cupom_5929,
               sum(vezes - peso)::BIGINT AS repetidas,
               arg_max(chave, data) FILTER (WHERE natureza LIKE 'venda%') AS chave_venda,
               arg_max(chave, data) FILTER (WHERE {conta}) AS chave_saida
        FROM linha_sai GROUP BY n""")


def _competencia(marca: str) -> str:
    with open(marca, encoding="utf-8") as f:
        return json.load(f)["competencia"]


def estoque_de_abertura(con: duckdb.DuckDBPyConnection, execucao: str) -> None:
    """`abertura`: o bloco H mais antigo, uma vez só (o de 31/12 vem na EFD de janeiro e de novo na de fevereiro)."""
    con.execute(f"""
        CREATE TABLE abertura AS
        WITH inv AS (SELECT * FROM read_parquet('{_sql(os.path.join(execucao, "inventario.parquet"))}')
                     WHERE data_inventario = (SELECT min(data_inventario) FROM
                         read_parquet('{_sql(os.path.join(execucao, "inventario.parquet"))}'))),
        f AS (SELECT cnpj, max(competencia) AS c FROM inv GROUP BY 1)
        SELECT i.cnpj, i.codigo, sum(i.quantidade)::DOUBLE AS q FROM inv i JOIN f ON f.cnpj = i.cnpj AND f.c = i.competencia
        GROUP BY ALL""")


def mes_anterior(competencia: str) -> str:
    """'2026-01' → '2025-12'."""
    ano, mes = (int(p) for p in competencia.split("-"))
    return f"{ano - 1}-12" if mes == 1 else f"{ano}-{mes - 1:02d}"


def ultima_compra_anterior(con: duckdb.DuckDBPyConnection, partes_c170: str, de: str) -> None:
    """`compra_anterior`: a última compra antes do período, do próprio código e de qualquer código ligado a ele.

    Os movimentos da execução começam poucos meses antes; o C170 por filial vai até 2020. É o que separa "mesmo código,
    comprado antes" de "sem par" quando a linha só tem saída.
    """
    con.execute("CREATE TABLE compra_anterior (n INTEGER, propria DATE, qualquer DATE)")
    try:
        efds = efds_do_c170(partes_c170, None, mes_anterior(de))
    except SystemExit:
        log.warning("sem C170 antes do período: a última compra fica vazia", extra={"partes": partes_c170, "de": de})
        return
    con.execute("CREATE TEMP TABLE dono_anterior (parte VARCHAR, cnpj VARCHAR)")
    con.executemany("INSERT INTO dono_anterior VALUES (?, ?)", [(e.parte, e.cnpj) for e in efds])
    con.execute(f"""
        INSERT INTO compra_anterior
        SELECT l.n, max(try_strptime(p.DT_DOC, '%d%m%Y')::DATE) FILTER (WHERE l.compra = l.codigo),
               max(try_strptime(p.DT_DOC, '%d%m%Y')::DATE)
        FROM read_parquet({_lista([os.path.join(partes_c170, e.parte) for e in efds])}, filename = true) p
        JOIN dono_anterior d ON d.parte = regexp_extract(replace(p.filename, chr(92), '/'), '([^/]+)$', 1)
        JOIN liga l ON l.cnpj = d.cnpj AND l.compra = p.COD_ITEM
        WHERE replace(p.CFOP, '.', '') NOT IN {_cfops(DEVOLUCAO_DE_VENDA | FORA_DA_FICHA)}
        GROUP BY 1""")
    log.info("última compra antes do período", extra={
        "partes": len(efds), "itens_com_compra": con.execute("SELECT count(*) FROM compra_anterior").fetchone()[0]})


# as tabelas de cada item, que a prova da saída não usa (ela só lê `mov`, `por_natureza` e `candidato`)
DEPOIS_DAS_LINHAS = ("liga", "linha_ent", "compra", "st", "b_ent", "nota", "desc_sai", "b_sai", "b_dev",
                     "abertura", "compra_anterior", "cad", "par", "par_unidade", "f0220", "alvo")


def liberar_memoria(con: duckdb.DuckDBPyConnection) -> None:
    """Solta as tabelas de cada item antes da prova da saída.

    A prova agrupa a saída da base toda por nota. Com essas tabelas ainda na memória, ela vai para o rascunho no disco
    USB e lê de volta a 10 MB/s: na versão completa da empresa 17 (18/12/2026) passou de 20 minutos.
    """
    for tabela in DEPOIS_DAS_LINHAS:
        con.execute(f"DROP TABLE IF EXISTS {tabela}")
    log.info("memória liberada para a prova da saída", extra={"tabelas": len(DEPOIS_DAS_LINHAS)})


def provar_saidas(con: duckdb.DuckDBPyConnection, execucao: str, partes_c100: str, partes_c170: str, efds: list,
                  de: str, ate: str) -> dict[str, list]:
    """A cadeia da EFD para a base toda: C100 (quem emitiu) → C190 → item → natureza da operação."""
    marcas = [m for m in glob.glob(os.path.join(glob.escape(partes_c100), "*.notas.parquet.json"))
              if de <= _competencia(m) <= ate]
    notas = [m[:-len(".json")] for m in marcas]
    c190 = [n.replace(".notas.parquet", ".c190.parquet") for n in notas]
    con.execute(f"""
        CREATE TABLE c100 AS
        SELECT replace(filename, '.notas.parquet', '') AS parte, LINHA, CHV_NFE AS chave, IND_OPER AS oper, IND_EMIT AS emit,
               COD_MOD AS modelo, CNPJ_CPF_PART AS destino, {_num('VL_DOC')} AS valor
        FROM read_parquet({_lista(notas)}, filename = true) WHERE length(CHV_NFE) = 44""")
    donos = {os.path.basename(m)[:-len(".notas.parquet.json")]: json.load(open(m, encoding="utf-8"))["cnpj"] for m in marcas}
    con.execute("CREATE TABLE dono (arquivo VARCHAR, cnpj VARCHAR)")
    con.executemany("INSERT INTO dono VALUES (?, ?)", list(donos.items()))
    con.execute("""CREATE TABLE c100_dono AS SELECT c.*, d.cnpj FROM c100 c
                   JOIN dono d ON d.arquivo = regexp_extract(replace(c.parte, chr(92), '/'), '([^/]+)$', 1)""")
    emissor = """CASE WHEN substr(chave, 7, 14) = cnpj THEN 'a própria filial'
                      WHEN substr(chave, 7, 8) = left(cnpj, 8) THEN 'outra filial do grupo' ELSE 'fornecedor' END"""
    con.execute("CREATE TABLE dono_c170 (parte VARCHAR, cnpj VARCHAR)")
    con.executemany("INSERT INTO dono_c170 VALUES (?, ?)", [(e.parte, e.cnpj) for e in efds])
    c170 = [os.path.join(partes_c170, e.parte) for e in efds]
    con.execute(f"""
        CREATE TABLE c100_entrada AS
        SELECT DISTINCT d.cnpj, p.CHV_NFE AS chave, p.COD_MOD AS modelo, {_num('p.VL_DOC')} AS valor
        FROM read_parquet({_lista(c170)}, filename = true) p
        JOIN dono_c170 d ON d.parte = regexp_extract(replace(p.filename, chr(92), '/'), '([^/]+)$', 1)
        WHERE length(p.CHV_NFE) = 44""")
    prova = {"c100": con.execute(f"""
        SELECT CASE oper WHEN '1' THEN 'C100 de saída' ELSE 'C100 de entrada sem C170' END,
               CASE emit WHEN '0' THEN '0 (própria)' ELSE '1 (terceiros)' END, {emissor}, modelo, count(*), round(sum(valor), 2)
        FROM c100_dono GROUP BY ALL
        UNION ALL
        SELECT 'C100 de entrada com C170', '1 (terceiros)', {emissor}, modelo, count(*), round(sum(valor), 2)
        FROM c100_entrada GROUP BY ALL ORDER BY 1 DESC, 6 DESC""").fetchall()}
    con.execute(f"""
        CREATE TABLE c190 AS SELECT DISTINCT n.chave, a.CFOP AS cfop
        FROM read_parquet({_lista(c190)}, filename = true) a
        JOIN c100 n ON n.parte = replace(a.filename, '.c190.parquet', '') AND n.LINHA = a.LINHA WHERE n.oper = '1'""")
    con.execute("CREATE TABLE item_cfop AS SELECT chave, cfop, count(*) AS itens, sum(valor)::DOUBLE AS valor FROM mov "
                "WHERE operacao = 'saida' GROUP BY ALL")
    prova["cadeia"] = con.execute("""
        WITH i AS (SELECT i.*, n.chave IS NOT NULL AS no_c100, coalesce(n.proprio, false) AS proprio, c.chave IS NOT NULL AS no_c190
                   FROM item_cfop i
                   LEFT JOIN (SELECT chave, bool_and(emit = '0' AND substr(chave, 7, 14) = cnpj) AS proprio FROM c100_dono
                              WHERE oper = '1' GROUP BY 1) n USING (chave)
                   LEFT JOIN c190 c ON c.chave = i.chave AND c.cfop = i.cfop)
        SELECT no_c100, proprio, no_c190, count(DISTINCT chave), sum(itens)::BIGINT, round(sum(valor), 2)
        FROM i GROUP BY ALL ORDER BY 5 DESC""").fetchall()
    con.execute(f"""CREATE TEMP TABLE fornecedor AS SELECT DISTINCT substr(chave, 7, 14) AS cnpj
        FROM read_parquet('{_sql(os.path.join(execucao, "movimentos.parquet"))}')
        WHERE operacao = 'entrada' AND length(chave) = 44 AND substr(chave, 7, 8) <> left(cnpj, 8)""")
    prova["devolucao"] = con.execute(f"""
        WITH d AS (SELECT DISTINCT chave FROM mov WHERE operacao = 'saida' AND cfop IN {_cfops(DEVOLUCAO_DE_COMPRA)})
        SELECT f.cnpj IS NOT NULL, count(DISTINCT chave), round(sum(valor), 2) FROM d JOIN c100 USING (chave)
        LEFT JOIN fornecedor f ON f.cnpj = c100.destino WHERE c100.oper = '1' GROUP BY 1 ORDER BY 1 DESC""").fetchall()
    prova["natureza"] = con.execute("SELECT natureza, count(DISTINCT codigo), round(sum(v), 2) FROM por_natureza "
                                    "GROUP BY 1 ORDER BY 3 DESC").fetchall()
    prova["situacao"] = con.execute("""
        SELECT situacao, count(*), count(*) FILTER (WHERE venda > 0),
               count(*) FILTER (WHERE venda = 0 AND transferencia > 0),
               count(*) FILTER (WHERE venda = 0 AND transferencia = 0 AND perda > 0),
               count(*) FILTER (WHERE venda = 0 AND transferencia = 0 AND perda = 0 AND devolucao > 0),
               count(*) FILTER (WHERE venda = 0 AND transferencia = 0 AND perda = 0 AND devolucao = 0)
        FROM candidato GROUP BY 1 ORDER BY 2 DESC""").fetchall()
    log.info("prova da saída", extra={"cadeia": prova["cadeia"], "devolucao": prova["devolucao"]})
    return prova


# ---------------------------------------------------------------------------
# As linhas
# ---------------------------------------------------------------------------
def diferenca(linha: dict, no_razao: set[tuple[str, str, str]]) -> tuple[float | None, str]:
    """(conta do estoque − saldo da Ficha 3, por que difere)."""
    if linha["saldo_ficha"] is None:
        return None, "fora da Ficha 3: sem saída com CST 60"
    conta, ficha = linha["estoque_calculado"], linha["saldo_ficha"]
    dif = round(conta - ficha, 3)
    if abs(dif) <= max(0.01, 0.001 * (linha["e_quantidade"] or 0)):
        return dif, "confere"
    motivos = []
    if abs((linha["abertura"] or 0) - (linha["f_abertura"] or 0)) > 0.01:
        motivos.append("a abertura da Ficha 3 não é o bloco H")
    if linha["s_repetidas"]:
        motivos.append("a Ficha 3 contou a linha repetida do relatório")
    pares = [p for p in linha["pares"] if p["compra"] != linha["codigo"]]
    if any((linha["cnpj"], p["compra"], linha["codigo"]) not in no_razao for p in pares):
        motivos.append("par posterior à Ficha 3")
    if any(p["parte"] < 0.999 for p in linha["pares"]):
        motivos.append("compra dividida entre códigos (a Ficha 3 não divide)")
    if linha["fator_difere"]:
        motivos.append("fator diferente do 0220")
    return dif, "; ".join(motivos) or "a conferir"


def venda_efetiva(linha: dict) -> str:
    if (linha["s_venda_cupom"] or 0) + (linha["s_venda_nfe"] or 0) > 0:
        return "sim"
    partes = [nome for campo, nome in (("s_transferencia", "transferência"), ("s_perda", "perda"), ("s_devolucao", "devolução"),
                                       ("s_outras", "outras saídas"), ("s_cupom_5929", "NF-e 5929"),
                                       ("s_fora", "fora da ficha")) if linha.get(campo)]
    return f"não: {', '.join(partes)}" if partes else ""


def mais_completa(descricoes: Iterable[str | None]) -> str | None:
    """A descrição com mais palavras; no empate, a mais longa (a abreviada perde para a escrita por extenso)."""
    limpas = sorted({" ".join(str(d).split()) for d in descricoes if d and str(d).strip()})
    return max(limpas, key=lambda d: (len(re.findall(r"\w+", d)), len(d)), default=None)


def descricao_do_item(tem_par: bool, da_saida: str | None, variantes: Iterable[str | None]) -> str | None:
    """Uma descrição por linha. Com par, a da saída: o produto da linha é o código de venda, e listar a descrição de
    cada código de compra punha dez nomes num item só. Sem par, a mais completa entre o 0200 e o relatório do ERP."""
    if tem_par and da_saida and da_saida.strip():
        return " ".join(da_saida.split())
    return mais_completa(variantes)


# a ordem em que as decisões aparecem no nome da situação
DECISOES_DO_PAR = (("aprovado", "aprovado"), ("sugestão", "sugerido"), ("pendente", "pendente"))


def situacao_no_depara(linha: dict) -> str:
    """'<o par>: <o que a linha tem>', sempre com as mesmas palavras.

    Sai dos pares que entram na conta e das próprias colunas de Entradas e Saídas, e não do texto do v13: o v13 é
    anterior aos pares aprovados depois dele e às sugestões, e chamava de "sem par: saída sem entrada" a linha que já
    tinha a compra do par somada.
    """
    outros = [p for p in linha["pares"] if p["compra"] != linha["codigo"]]
    contam = [p for p in outros if not p["de_fora"] and p["decisao"] != "recusado"]   # os mesmos da `liga`
    nomes = [nome for decisao, nome in DECISOES_DO_PAR if any(p["decisao"] == decisao for p in contam)]
    if nomes:
        par = "Par " + " + ".join(nomes)
    elif any(p["de_fora"] for p in outros):
        par = "Par com a compra em outra filial"
    elif outros:
        par = "Par recusado"
    elif (linha.get("e_quantidade_propria") or 0) > 0 or linha.get("compra_anterior_propria"):
        par = "Mesmo código"
    else:
        par = "Sem par"
    entrada, saida = (linha.get("e_quantidade") or 0) > 0, (linha.get("s_quantidade") or 0) > 0
    if entrada and saida:
        movimento = "entrada e saída"
    elif entrada:
        movimento = "só entrada"
    elif saida and linha.get("compra_anterior"):
        movimento = f"só saída, última compra em {linha['compra_anterior']:%m/%Y}"
    elif saida and (linha.get("abertura") or 0) > 0:
        movimento = "só saída, com estoque inicial"
    elif saida:
        movimento = "saída sem entrada"
    else:
        movimento = "sem movimento"
    return f"{par}: {movimento}"


def par_a_validar(outros: list[dict], descricao: Callable[[str], str | None]) -> str:
    """A descrição do código de compra só onde o par ainda não vale (sugerido, pendente ou recusado): é o que precisa
    ser comparado com a venda. O par aprovado já não precisa, e a linha fica com a descrição da saída."""
    falta = [p["compra"] for p in outros if p["decisao"] in ("sugestão", "pendente", "recusado")]
    if len(falta) == 1:
        return descricao(falta[0]) or ""
    return " | ".join(f"{c}: {descricao(c) or ''}" for c in falta)


def st_do_lado(tem_movimento: bool, pelo_cst: bool | None, pelo_cfop: bool | None,
               pela_base: bool | None = False) -> str | None:
    """Se o lado (entrada ou saída) tem ST, e por onde se sabe. Vazio quando o lado não tem movimento.

    Quem decide é o CFOP (observações do usuário de 20/12/2026: "CFOP de entrada sem ICMS ST e CFOP de saída sem ICMS
    ST não vai para a CAT"). O CST sozinho não basta: na empresa 17 há venda 5102 com CST 60 e o ICMS próprio destacado,
    que é tributação normal. "Só pelo CFOP" é, na saída, o 5405 com CST 00, e na entrada a compra 1403 escriturada sem o
    CST de ST. A base do ST do relatório de entradas só vale para a entrada: é valor de ST na nota, não código.
    Tudo o que começa com "Sim" conta como ST (`motivo_sem_st`).
    """
    if not tem_movimento:
        return None
    if pelo_cfop:
        return "Sim" if pelo_cst else "Sim, só pelo CFOP"
    if pela_base:
        return "Sim, pela base do ST"
    if pelo_cst:
        return "Não, só o CST"
    return "Não"


def marcar_st(linha: dict) -> None:
    """"ST na entrada" e "ST na saída", das marcas que a conta guardou de cada lado (CST, CFOP e base do ST)."""
    linha["st_entrada"] = st_do_lado((linha.get("e_quantidade") or 0) > 0, linha.get("e_st_cst"),
                                     linha.get("e_st_cfop"), linha.get("e_st_base"))
    linha["st_saida"] = st_do_lado((linha.get("s_quantidade") or 0) > 0, linha.get("s_st_cst"), linha.get("s_st_cfop"))


def motivo_sem_st(linha: dict) -> str | None:
    """Por que a linha não vai para a CAT (`SEM_ST`, pedidos do usuário de 18/12 e 20/12/2026); None se ela fica.

    Fica a que tem ST em algum lado com movimento: entrada e saída com ST em pelo menos um dos dois, só entrada com ST
    na entrada, só saída com ST na saída. Sem entrada nem saída no período não há ST a mostrar.
    """
    entrada, saida = linha.get("st_entrada"), linha.get("st_saida")
    com_st_na_entrada = entrada is not None and entrada.startswith("Sim")
    com_st_na_saida = saida is not None and saida.startswith("Sim")
    if entrada is not None and saida is not None:
        return None if com_st_na_entrada or com_st_na_saida else SEM_ST[0]
    if entrada is not None:
        return None if com_st_na_entrada else SEM_ST[1]
    if saida is not None:
        return None if com_st_na_saida else SEM_ST[2]
    return SEM_ST[3]


def montar_linhas(con: duckdb.DuckDBPyConnection, razao: str, lojas: dict[str, str], fornecedores: dict[str, str]) -> list[dict]:
    """Um dicionário por item da amostra, com tudo o que a planilha mostra."""
    cursor = con.execute("""
        SELECT a.n, a.grupo, a.cnpj, a.codigo, c.situacao AS situacao_v13, c.nao_participante, d.descricao AS descricao_0200,
               d.ean, d.ncm, d.cest, d.unidade,
               coalesce(d.aliquota, (SELECT max(aliquota) FROM cad x WHERE x.codigo = a.codigo)) AS aliquota,
               ca.propria AS compra_anterior_propria, ca.qualquer AS compra_anterior,
               h.q AS abertura, f.abertura_origem, f.abertura_quantidade::DOUBLE AS f_abertura, f.abertura_valor::DOUBLE AS f_abertura_valor,
               f.abertura_por_saldo_negativo::DOUBLE AS f_estouro, f.saldo_quantidade::DOUBLE AS f_saldo, f.ficou_negativo,
               v.dev_compra, v.dev_venda, v.cfops_compra, v.cfops_venda,
               e.* EXCLUDE (n) RENAME (quantidade AS e_quantidade, quantidade_propria AS e_quantidade_propria,
                   valor AS e_valor, unit_min AS e_unit_min,
                   unit_max AS e_unit_max, icms AS e_icms, icms_min AS e_icms_min, icms_max AS e_icms_max,
                   data_min AS e_data_min, data_max AS e_data_max, unidades_n AS e_unidades_n, cfops AS e_cfops,
                   st_cst AS e_st_cst, st_cfop AS e_st_cfop, st_base AS e_st_base, descricao AS e_descricao),
               s.* EXCLUDE (n) RENAME (quantidade AS s_quantidade, valor AS s_valor, unit_min AS s_unit_min,
                   unit_max AS s_unit_max, icms AS s_icms, icms_min AS s_icms_min, icms_max AS s_icms_max,
                   data_min AS s_data_min, data_max AS s_data_max, unidades_n AS s_unidades_n, cfops AS s_cfops,
                   st_cst AS s_st_cst, st_cfop AS s_st_cfop, descricao AS s_descricao,
                   descricao_propria AS s_descricao_propria,
                   interestadual AS s_interestadual, notas AS s_notas,
                   notas_proprias AS s_notas_proprias, notas_de_terceiro AS s_notas_de_terceiro,
                   notas_sem_c100 AS s_notas_sem_c100,
                   venda_cupom AS s_venda_cupom, venda_nfe AS s_venda_nfe, transferencia AS s_transferencia,
                   perda AS s_perda, outras AS s_outras, devolucao AS s_devolucao, fora AS s_fora, repetidas AS s_repetidas,
                   cupom_5929 AS s_cupom_5929)
        FROM alvo a LEFT JOIN candidato c ON c.cnpj = a.cnpj AND c.codigo = a.codigo
        LEFT JOIN cad d ON d.cnpj = a.cnpj AND d.codigo = a.codigo
        -- o bloco H do código de compra também vem para o de venda, como na Ficha 3
        LEFT JOIN (SELECT l.n, sum(h.q * CASE WHEN l.compra = l.codigo THEN 1 ELSE l.fator_par * l.parte END) AS q
                   FROM liga l JOIN abertura h ON h.cnpj = l.cnpj AND h.codigo = l.compra GROUP BY 1) h ON h.n = a.n
        LEFT JOIN fichas f ON f.cnpj = a.cnpj AND f.codigo = a.codigo
        LEFT JOIN compra_anterior ca ON ca.n = a.n
        LEFT JOIN b_dev v ON v.n = a.n LEFT JOIN b_ent e ON e.n = a.n LEFT JOIN b_sai s ON s.n = a.n ORDER BY a.n""")
    nomes = [c[0] for c in cursor.description]
    linhas = [dict(zip(nomes, valores)) for valores in cursor.fetchall()]

    cadastro = {k: (d, e) for k, d, e in con.execute(
        "SELECT codigo, any_value(descricao), max(ean) FROM cad GROUP BY 1").fetchall()}
    na_filial = {(c, k): d for c, k, d in con.execute("""
        SELECT d.cnpj, d.codigo, d.descricao FROM cad d
        JOIN (SELECT a.cnpj, p.compra FROM alvo a JOIN par p ON p.cnpj = a.cnpj AND p.venda = a.codigo) x
          ON x.cnpj = d.cnpj AND x.compra = d.codigo""").fetchall()}
    # as descrições do próprio código no relatório do ERP (a do C170 é a do fornecedor e fica de fora)
    variantes: dict[int, set[str]] = defaultdict(set)
    for n, descricao in con.execute("""
            SELECT n, descricao FROM linha_ent WHERE do_proprio AND registro = 'RELATORIO'
            UNION SELECT n, descricao FROM desc_sai""").fetchall():
        variantes[n].add(descricao)
    pares: dict[int, list[dict]] = defaultdict(list)
    for n, compra, parte, decisao, como, travas, fator_max, de_fora in con.execute("""
            SELECT a.n, p.compra, p.parte, p.decisao, p.como, p.travas, p.fator_max, p.de_fora
            FROM alvo a JOIN par p ON p.cnpj = a.cnpj AND p.venda = a.codigo
            WHERE p.decisao <> 'sugestão' OR a.grupo = 'Sugestão aguardando validação'
            ORDER BY a.n, p.compra""").fetchall():
        pares[n].append({"compra": compra, "parte": parte, "decisao": decisao, "como": como, "travas": travas or "",
                         "fator_max": fator_max, "de_fora": de_fora})
    unidades: dict[int, list[str]] = defaultdict(list)
    for n, compra, unidade, fator in con.execute(
            "SELECT DISTINCT n, compra, unidade, fator FROM compra WHERE registro = 'C170' ORDER BY ALL").fetchall():
        unidades[n].append((compra, unidade, fator))
    difere = {n for (n,) in con.execute("""
        SELECT DISTINCT c.n FROM compra c JOIN alvo a ON a.n = c.n LEFT JOIN f0220 f ON f.cnpj = a.cnpj AND f.codigo = c.compra
            AND f.unidade = c.unidade
        WHERE c.registro = 'C170' AND abs(c.fator - coalesce(f.fator, 1)) > 0.0001""").fetchall()}
    apurado: dict[tuple[str, str], dict[int, tuple]] = defaultdict(dict)
    for cnpj, codigo, enq, r, c, p in con.execute("SELECT e.* FROM enquadramento e JOIN (SELECT DISTINCT cnpj, codigo "
                                                  "FROM alvo) a USING (cnpj, codigo)").fetchall():
        apurado[(cnpj, codigo)][enq] = (r, c, p)
    no_razao = set(con.execute(f"SELECT cnpj, codigo_origem, codigo_destino FROM "
                               f"read_parquet('{_sql(os.path.join(razao, 'depara.parquet'))}')").fetchall())
    total, total_fora = con.execute("SELECT sum(v), sum(v_fora) FROM por_natureza WHERE natureza IN "
                                    f"{BAIXA}").fetchone()

    for x in linhas:
        do_codigo = cadastro.get(x["codigo"], ("", None))
        x["filial"] = lojas.get(x["cnpj"], "")
        x["ean"] = x["ean"] or do_codigo[1]
        x["pares"] = pares[x["n"]]
        outros = [p for p in x["pares"] if p["compra"] != x["codigo"]]
        x["descricao"] = descricao_do_item(
            any(p["decisao"] != "recusado" for p in outros), x["s_descricao_propria"],
            [x["descricao_0200"] or do_codigo[0], x["s_descricao_propria"], *variantes[x["n"]]])
        x["situacao"] = situacao_no_depara(x)
        marcar_st(x)
        x["par_codigo"] = ", ".join(p["compra"] for p in outros)
        x["par_a_validar"] = par_a_validar(
            outros, lambda c, cnpj=x["cnpj"]: na_filial.get((cnpj, c)) or cadastro.get(c, ("", ""))[0])
        x["par_ean"] = ", ".join(str(cadastro.get(p["compra"], ("", ""))[1] or "—") for p in outros)
        x["par_como"] = " | ".join(sorted({p["como"] for p in outros if p["como"]}))
        x["par_decisao"] = ", ".join(sorted({p["decisao"] for p in outros})) or ("mesmo código" if x["e_quantidade"] else "")
        x["par_parte"] = min((p["parte"] for p in x["pares"]), default=None) if any(
            p["parte"] < 0.999 for p in x["pares"]) else None
        x["par_trava"] = "; ".join(sorted({p["travas"] for p in x["pares"] if p["travas"]}))
        if any(p["de_fora"] for p in outros):
            x["par_trava"] = "; ".join(t for t in (x["par_trava"], "a compra foi em outra filial") if t)
        prefixo = len({c for c, _, _ in unidades[x["n"]]}) > 1
        x["fatores"] = "; ".join(f"{f'{c}: ' if prefixo else ''}1 {u} = {f:g}" for c, u, f in unidades[x["n"]])
        x["fator"] = max((f for _, _, f in unidades[x["n"]]), default=None)
        x["fator_difere"] = x["n"] in difere
        x["fornecedores_texto"] = _alguns(x.pop("fornecedores") or [])
        x.pop("unidades", None)
        x["fornecedor_exemplo"] = fornecedores.get((x["chave_exemplo"] or "")[6:20], "")
        x["e_medio"] = _divide(x["e_valor"], x["e_quantidade"])
        x["e_icms_medio"] = _divide(x["e_icms"], x["e_quantidade"])
        x["s_medio"] = _divide(x["s_valor"], x["s_quantidade"])
        x["s_icms_medio"] = _divide(x["s_icms"], x["s_quantidade"])
        x["base_sobre_venda"] = _divide(x["bcst_medio"], x["s_medio"])
        x["dev_compra"] = -x["dev_compra"] if x["dev_compra"] else None
        x["e_cfops"] = _junta(x["e_cfops"], x["cfops_compra"])
        x["s_cfops"] = _junta(x["s_cfops"], x["cfops_venda"], menos=x["cfops_compra"])
        x["relevancia"] = _divide(x["s_valor"], total)
        x["relevancia_fora"] = _divide(x["s_interestadual"], total_fora)
        for enq in (2, 3, 4):
            r, c, _ = apurado[(x["cnpj"], x["codigo"])].get(enq, (0, 0, 0))
            x[f"r{enq}"], x[f"c{enq}"], x[f"l{enq}"] = (r, c, r - c) if enq in apurado[(x["cnpj"], x["codigo"])] else (None,) * 3
        valores = apurado[(x["cnpj"], x["codigo"])].values()
        x["proprio"] = sum(v[2] for v in valores) if valores else None
        x["r_total"] = sum(v[0] for v in valores) if valores else None
        x["c_total"] = sum(v[1] for v in valores) if valores else None
        x["l_total"] = x["r_total"] - x["c_total"] if valores else None
        tem_ficha = x["f_saldo"] is not None
        x["estoque_ajustado"] = x["f_abertura"] + x["f_estouro"] if tem_ficha else None
        x["estoque_unitario"] = _divide(x["f_abertura_valor"], x["f_abertura"])
        x["saldo_ficha"] = x["f_saldo"] - x["f_estouro"] if tem_ficha else None
        x["estoque_calculado"] = round((x["abertura"] or 0) + (x["e_quantidade"] or 0) + (x["dev_compra"] or 0)
                                       - (x["s_quantidade"] or 0) + (x["dev_venda"] or 0), 4)
        x["diferenca"], x["por_que_difere"] = diferenca(x, no_razao)
        x["venda_efetiva"] = venda_efetiva(x)
        x["unidades_diversas"] = "Sim" if (x["e_unidades_n"] or 0) > 1 else "Não"
    return linhas


def so_com_st(linhas: list[dict]) -> tuple[list[dict], Counter]:
    """As linhas que vão para a CAT, renumeradas, e quantas saíram por motivo (`motivo_sem_st`)."""
    fora: Counter = Counter()
    ficam = []
    so_o_cst: Counter = Counter()
    for x in linhas:
        motivo = motivo_sem_st(x)
        if motivo:
            fora[motivo] += 1
            # o que a regra de 18/12 (CST ou CFOP) ainda deixava ficar
            so_o_cst[motivo] += "Não, só o CST" in (x.get("st_entrada"), x.get("st_saida"))
        else:
            ficam.append(x)
    for i, x in enumerate(ficam, start=1):
        x["n"] = i
    log.info("filtro de ST", extra={"ficam": len(ficam), "saem": dict(fora),
                                    "saem_com_cst_de_st_e_cfop_sem": dict(so_o_cst),
                                    "st_na_entrada": dict(Counter(x["st_entrada"] for x in ficam)),
                                    "st_na_saida": dict(Counter(x["st_saida"] for x in ficam))})
    return ficam, fora


def filtrar_guardadas(linhas: list[dict], fora_antes: Counter | None) -> tuple[list[dict], Counter | None]:
    """O filtro de ST sobre a conta guardada, com a regra de hoje (`--so-planilha`).

    A conta guardada antes de 20/12/2026 não tem as marcas de ST (amostra) ou já veio filtrada pela regra antiga
    (completo, com `fora_antes`): as marcas são refeitas e o que sair agora soma ao que já tinha saído. Sem as marcas não
    há como filtrar, e a planilha sai como está.
    """
    if not linhas or "e_st_cfop" not in linhas[0]:
        log.warning("conta guardada sem as marcas de ST: a planilha sai sem o filtro", extra={"linhas": len(linhas)})
        return linhas, fora_antes
    for x in linhas:
        marcar_st(x)
    ficam, fora = so_com_st(linhas)
    return ficam, fora + Counter(fora_antes or {})


def _divide(a: float | None, b: float | None) -> float | None:
    return a / b if a is not None and b else None


def _junta(*textos: str | None, menos: str | None = None) -> str:
    fora = set((menos or "").split(", "))
    return ", ".join(sorted({c for t in textos if t for c in t.split(", ") if c not in fora}))


def _alguns(valores: list[str], limite: int = 8) -> str:
    valores = sorted(v for v in valores if v)
    return ", ".join(valores[:limite]) + (f" (+{len(valores) - limite})" if len(valores) > limite else "")


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("planilha")
    for nome in ("trabalho", "execucao", "razao", "depara", "fatores", "partes-c100", "partes-c170", "de", "ate"):
        parser.add_argument(f"--{nome}", required=True)
    parser.add_argument("--sugestoes", action="append", default=[], help="planilha de sugestões em validação; repetível")
    parser.add_argument("--itens", type=int, default=1000)
    parser.add_argument("--empresa", default="", help="nome no topo da planilha (vem do lançador, nunca do código)")
    parser.add_argument("--cnpj", default="", help="CNPJ ou raiz no topo da planilha")
    parser.add_argument("--memoria", default="6GB")
    parser.add_argument("--so-planilha", action="store_true", help="regrava a planilha com a conta já guardada")
    parser.add_argument("--completo", action="store_true",
                        help="todo item do de-para em vez da amostra (as duas só com o que tem ST: `motivo_sem_st`)")
    args = parser.parse_args(argv)
    configurar()
    inicio = time.time()
    os.makedirs(args.trabalho, exist_ok=True)
    guardado = os.path.join(args.trabalho, "completo.pkl" if args.completo else "amostra.pkl")
    situacoes = (*SITUACOES, Situacao(DEMAIS, 0, "", "")) if args.completo else SITUACOES
    if args.so_planilha:
        with open(guardado, "rb") as f:
            linhas, prova, *resto = pickle.load(f)
        linhas, fora = filtrar_guardadas(linhas, resto[0] if resto else None)
        gravar_planilha(args.planilha, linhas, situacoes, prova, args.empresa, args.cnpj, args.de, args.ate,
                        fora=fora, completo=args.completo)
        log.info("planilha regravada", extra={"planilha": args.planilha, "itens": len(linhas),
                                              "saem": dict(fora or {})})
        return 0
    con = conexao(args.trabalho, args.memoria)
    efds = efds_do_c170(args.partes_c170, args.de, args.ate)
    lojas = {e.cnpj: e.fantasia or e.nome for e in efds}
    fornecedores = dict(con.execute(
        f"SELECT CNPJ_CPF_FORN, any_value(FORNECEDOR) FROM read_parquet("
        f"{_lista([os.path.join(args.partes_c170, e.parte) for e in efds])}) GROUP BY 1").fetchall())
    carregar_movimentos(con, args.execucao, args.de, args.ate)
    carregar_pares(con, args.fatores, args.execucao, ler_sugestoes(args.sugestoes))
    montar_candidatos(con, args.depara, args.execucao, args.razao)
    estoque_de_abertura(con, args.execucao)
    quantos = todos_os_itens(con) if args.completo else escolher_amostra(con, args.itens)
    log.info("itens escolhidos", extra={"completo": args.completo, "itens": sum(quantos.values()),
                                        "por_situacao": dict(quantos)})
    detalhar_entradas(con, args.execucao)
    log.info("entradas detalhadas", extra={"minutos": round((time.time() - inicio) / 60, 1)})
    ultima_compra_anterior(con, args.partes_c170, args.de)
    detalhar_saidas(con, args.partes_c100, args.de, args.ate)
    log.info("saídas detalhadas", extra={"minutos": round((time.time() - inicio) / 60, 1)})
    linhas = montar_linhas(con, args.razao, lojas, fornecedores)
    liberar_memoria(con)
    prova = provar_saidas(con, args.execucao, args.partes_c100, args.partes_c170, efds, args.de, args.ate)
    # a conta vai inteira, sem o filtro: a regra do que vai para a CAT pode mudar e `--so-planilha` a reaplica
    with open(guardado, "wb") as f:
        pickle.dump((linhas, prova, Counter()), f)
    linhas, fora = so_com_st(linhas)
    os.makedirs(os.path.dirname(os.path.abspath(args.planilha)), exist_ok=True)
    gravar_planilha(args.planilha, linhas, situacoes, prova, args.empresa, args.cnpj, args.de, args.ate, fora=fora,
                    completo=args.completo)
    log.info("concluído", extra={"planilha": args.planilha, "itens": len(linhas),
                                 "filiais": len({x["cnpj"] for x in linhas}), "codigos": len({x["codigo"] for x in linhas}),
                                 "estoque": dict(Counter(x["por_que_difere"] for x in linhas)),
                                 "venda_efetiva": dict(Counter(x["venda_efetiva"].split(":")[0] for x in linhas)),
                                 "notas_de_fornecedor_na_saida": sum(x["s_notas_de_terceiro"] or 0 for x in linhas),
                                 "minutos": round((time.time() - inicio) / 60, 1)})
    return 0


if __name__ == "__main__":
    raise SystemExit(principal())
