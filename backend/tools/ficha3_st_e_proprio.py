"""Ficha 3: o ICMS suportado das entradas separado em ST retido e ICMS próprio do substituto.

Na compra de mercadoria com ST, o ICMS suportado da Ficha 3 é o imposto inteiro sobre a base de retenção: a operação
própria do substituto mais o retido (coluna 12 da Ficha 3 oficial). A Ficha 3 guarda só o total. Esta ferramenta
volta a cada entrada dela e diz quanto daquele total é ST retido e quanto é ICMS próprio do substituto, e por onde se
soube.

Como cada linha de entrada se separa (`METODOS`):

- **BC ST × alíquota**: o suportado foi calculado pela base do ST. O ST retido é o que o relatório do fornecedor informa
  para a nota e o código (`retido_informado.parquet`), rateado pelo suportado quando o código aparece em mais de um item
  da nota. O próprio é a diferença.
- **Destacado na nota**: o suportado é o ICMS próprio mais o ST da nota. O próprio é o ICMS destacado.
- **Só o retido informado**: a nota não traz base do ST, e a Ficha 3 ficou só com o retido. O próprio dessas entradas
  não está na Ficha 3.
- **Proporção**: a transferência recebida e a devolução ao fornecedor são valoradas pela própria razão, a partir de
  outras entradas. Separam-se pela proporção ST/próprio das entradas de separação direta do mesmo código: na filial de
  onde veio o valor (`filial_do_destaque`), ou na própria filial, ou, sem nenhuma delas, na rede.

**O calculado na Ficha 3** (`calcular`, pedido de 21/12/2026). A Ficha 3 baixa o suportado na saída pelo custo médio
do saldo. Com custo médio, a saída leva ST e próprio na mesma proporção em que eles estão no saldo naquela hora: a
proporção só muda na entrada. Por isso basta seguir, ficha a ficha e na ordem das linhas, quanto do saldo é ST depois
de cada entrada (`fracoes`); cada saída usa a da última entrada antes dela, e o saldo final, a da última de todas.
Ao lado vão o ICMS efetivo (o próprio da saída, que a Ficha 3 calcula nos enquadramentos 2, 3 e 4), o ressarcimento e
o complemento. Entradas − saídas − saldo final só não fecha onde a Ficha 3 zera o saldo (devolução ao fornecedor maior
que o estoque), e a aba "Ficha 3 calculada" mostra quanto.

Abas: "Leia-me", "Resumo das entradas" (como entrou × como se separou), "Ficha 3 calculada" (entradas, saídas por
enquadramento e saldo final), "Filial e mês" e "Item" (filial + código da ficha).

Uso:
    ficha3_st_e_proprio.py <planilha.xlsx> --razao <pasta da razão> --suportado <pasta da apuração do suportado>
        --trabalho <pasta> [--partes-c170 <partes de c170_entradas_por_filial>] [--empresa "..."] [--memoria 5GB]
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import time

import duckdb
import pyarrow as pa
import xlsxwriter

from cat.dominio.icms.cat42.enquadramento import CFOP_TRANSFERENCIA_RECEBIDA
from cat.log import configurar, obter_log
from tools.c170_entradas_por_filial import OPCOES_XLSX
from tools.entradas_consolidadas import efds_do_c170
from tools.saidas_consolidadas import COR_DO_CABECALHO, _sql, conexao

log = obter_log(__name__)

COMPRA, TRANSFERENCIA, DEVOLUCAO = "Compra e outras entradas", "Transferência recebida", "Devolução ao fornecedor"
COMO_ENTROU = (COMPRA, TRANSFERENCIA, DEVOLUCAO)

BASE = "BC ST × alíquota, menos o retido informado"
BASE_SEM_RETIDO = "BC ST × alíquota, sem retido informado"
DOCUMENTO = "ICMS próprio e ST destacados na nota"
INFORMADO = "Só o retido informado"
REMETENTE = "Proporção das entradas da filial que mandou"
PROPRIA = "Proporção das entradas da própria filial"
REDE = "Proporção das entradas do código na rede"
NAO_SEPARADO = "Não separado"
SEM_VALOR = "Sem ICMS suportado"

DIRETOS = (BASE, DOCUMENTO, INFORMADO)
METODOS = {
    BASE: "O suportado é BC ST × alíquota. ST = o retido que o relatório do fornecedor informa; próprio = a diferença.",
    DOCUMENTO: "O suportado é o ICMS próprio mais o ST da nota. Próprio = o ICMS destacado; ST = o resto.",
    INFORMADO: "A nota não traz base do ST: a Ficha 3 ficou só com o retido. O próprio dessas entradas não está nela.",
    REMETENTE: "Transferência valorada pela entrada de outra filial: a proporção ST/próprio das entradas dela no código.",
    PROPRIA: "Valorada pela entrada da própria filial: a proporção ST/próprio das entradas dela no código.",
    REDE: "Sem entrada de separação direta na filial: a proporção ST/próprio do código nas outras filiais.",
    BASE_SEM_RETIDO: "Calculada pela base do ST, mas sem retido informado para separar.",
    NAO_SEPARADO: "Valorada pela razão, sem nenhuma entrada do código com separação direta.",
    SEM_VALOR: "A entrada está na Ficha 3 sem ICMS suportado.",
}


def _texto(valores) -> str:
    return ", ".join(f"'{_sql(v)}'" for v in sorted(valores))


def separar(con: duckdb.DuckDBPyConnection, razao: str, suportado: str) -> int:
    """A tabela `linha`: uma por entrada da Ficha 3, com `st`, `proprio` e `nao_separado` somando o suportado."""
    ficha3 = _sql(os.path.join(razao, "ficha3.parquet"))
    con.execute(f"""
        CREATE OR REPLACE TABLE ent AS
        SELECT row_number() OVER () AS id, cnpj, codigo, coalesce(codigo_original, codigo) AS codigo_compra,
               descricao, ncm, unidade_estoque AS unidade, strftime(data, '%Y-%m') AS mes,
               replace(cfop, '.', '') AS cfop, origem, devolucao, chave, numero_item,
               numero, coalesce(saldo_valor, 0)::DOUBLE AS sv,
               coalesce(quantidade, 0)::DOUBLE AS q, coalesce(icms_suportado, 0)::DOUBLE AS t,
               criterio_do_suportado AS criterio, filial_do_destaque AS destaque,
               CASE WHEN devolucao THEN '{DEVOLUCAO}'
                    WHEN replace(cfop, '.', '') IN ({_texto(CFOP_TRANSFERENCIA_RECEBIDA)}) THEN '{TRANSFERENCIA}'
                    ELSE '{COMPRA}' END AS como_entrou
        FROM read_parquet('{ficha3}') WHERE especie = 'entrada'""")
    # o retido da nota e do código, rateado pelo suportado quando o código aparece em mais de um item
    con.execute(f"""
        CREATE OR REPLACE TABLE sup AS
        SELECT s.cnpj, s.chave, s.numero_item, s.codigo, s.fonte, s.suportado::DOUBLE AS sup,
               coalesce(s.icms_proprio, 0)::DOUBLE AS prop,
               CASE WHEN s.fonte = 'base_e_aliquota' THEN r.informado::DOUBLE * s.suportado::DOUBLE / nullif(sum(
                   CASE WHEN s.fonte = 'base_e_aliquota' THEN s.suportado::DOUBLE END)
                   OVER (PARTITION BY s.chave, s.codigo), 0) END AS retido
        FROM read_parquet('{_sql(os.path.join(suportado, "suportado.parquet"))}') s
        LEFT JOIN read_parquet('{_sql(os.path.join(suportado, "retido_informado.parquet"))}') r
          ON r.chave = s.chave AND r.codigo = s.codigo
        WHERE s.fonte IN ('base_e_aliquota', 'documento', 'informado_pelo_fornecedor')""")
    con.execute(f"""
        CREATE OR REPLACE TABLE direta AS
        SELECT e.id, s.fonte,
               CASE WHEN e.t = 0 THEN '{SEM_VALOR}'
                    WHEN s.fonte = 'base_e_aliquota' AND s.retido IS NOT NULL THEN '{BASE}'
                    WHEN s.fonte = 'base_e_aliquota' THEN '{BASE_SEM_RETIDO}'
                    WHEN s.fonte = 'documento' THEN '{DOCUMENTO}'
                    WHEN s.fonte = 'informado_pelo_fornecedor' THEN '{INFORMADO}' END AS metodo,
               CASE WHEN e.t = 0 THEN NULL
                    WHEN s.fonte = 'base_e_aliquota' THEN s.retido * e.t / nullif(s.sup, 0)
                    WHEN s.fonte = 'documento' THEN e.t - s.prop * e.t / nullif(s.sup, 0)
                    WHEN s.fonte = 'informado_pelo_fornecedor' THEN e.t END AS st
        FROM ent e
        LEFT JOIN sup s ON e.origem = 'efd' AND s.cnpj = e.cnpj AND s.chave = e.chave
                       AND s.numero_item = e.numero_item AND s.codigo = e.codigo_compra""")
    entradas, juntadas = con.execute("SELECT (SELECT count(*) FROM ent), (SELECT count(*) FROM direta)").fetchone()
    if entradas != juntadas:
        raise SystemExit(f"o suportado repetiu entradas da Ficha 3: {entradas} entradas, {juntadas} depois da junção")
    # a proporção ST/próprio das entradas de separação direta, por filial e código da ficha, e na rede
    con.execute(f"""
        CREATE OR REPLACE TABLE fracao AS
        SELECT e.cnpj, e.codigo, sum(d.st) / nullif(sum(e.t), 0) AS f
        FROM ent e JOIN direta d USING (id)
        WHERE d.metodo IN ({_texto(DIRETOS)}) AND e.t > 0 AND NOT e.devolucao GROUP BY ALL""")
    con.execute(f"""
        CREATE OR REPLACE TABLE fracao_rede AS
        SELECT e.codigo, sum(d.st) / nullif(sum(e.t), 0) AS f
        FROM ent e JOIN direta d USING (id)
        WHERE d.metodo IN ({_texto(DIRETOS)}) AND e.t > 0 AND NOT e.devolucao GROUP BY ALL""")
    con.execute(f"""
        CREATE OR REPLACE TABLE linha AS
        WITH m AS (
            SELECT e.*, d.fonte, coalesce(d.metodo, CASE
                       WHEN pf.f IS NOT NULL AND coalesce(e.destaque, e.cnpj) <> e.cnpj THEN '{REMETENTE}'
                       WHEN pf.f IS NOT NULL THEN '{PROPRIA}'
                       WHEN pr.f IS NOT NULL THEN '{REDE}'
                       ELSE '{NAO_SEPARADO}' END) AS metodo,
                   coalesce(d.st, CASE WHEN d.metodo IS NULL THEN e.t * coalesce(pf.f, pr.f) END) AS st0
            FROM ent e JOIN direta d USING (id)
            LEFT JOIN fracao pf ON pf.cnpj = coalesce(e.destaque, e.cnpj) AND pf.codigo = e.codigo
            LEFT JOIN fracao_rede pr ON pr.codigo = e.codigo)
        SELECT * EXCLUDE (st0),
               CASE WHEN metodo = '{SEM_VALOR}' THEN 0 ELSE st0 END AS st,
               CASE WHEN metodo = '{SEM_VALOR}' THEN 0 WHEN st0 IS NOT NULL THEN t - st0 END AS proprio,
               CASE WHEN st0 IS NULL AND metodo <> '{SEM_VALOR}' THEN t ELSE 0 END AS nao_separado
        FROM m""")
    total = con.execute("SELECT count(*) FROM linha").fetchone()[0]
    log.info("entradas da Ficha 3 separadas", extra={"linhas": total, "por_metodo": dict(con.execute(
        "SELECT metodo, round(sum(t), 2) FROM linha GROUP BY 1").fetchall())})
    return total


# ---------------------------------------------------------------------------
# O calculado na Ficha 3: saídas e saldo final
# ---------------------------------------------------------------------------
SAIDA_DEVOLUCAO = "Devolução de venda (volta ao estoque)"
SAIDA_SEM_ENQUADRAMENTO = "Saída sem enquadramento"
ENQUADRAMENTOS = {0: "Saída - demais saídas (enq. 0)", 1: "Saída a consumidor final (enq. 1)",
                  2: "Saída - fato gerador não realizado (enq. 2)", 3: "Saída com isenção ou não incidência (enq. 3)",
                  4: "Saída para outro estado (enq. 4)"}
TIPOS_DE_SAIDA = (*ENQUADRAMENTOS.values(), SAIDA_SEM_ENQUADRAMENTO, SAIDA_DEVOLUCAO)


def fracoes(con: duckdb.DuckDBPyConnection) -> int:
    """A tabela `fracao_no_saldo`: depois de cada entrada, quanto do saldo da ficha é ST e quanto não foi separado.

    Custo médio: a saída tira ST e próprio na proporção do saldo, e a proporção só muda na entrada. O saldo antes da
    entrada é o de depois menos o suportado dela (a Ficha 3 anda assim linha a linha); a razão entre ele e o saldo da
    entrada anterior é o quanto as saídas do meio levaram. Onde a Ficha 3 zera o saldo, a proporção zera junto. O
    estoque inicial com valor, se houver, entra como não separado.
    """
    dados = con.execute("""
        SELECT cnpj, codigo, numero, t, sv, coalesce(st, 0) AS st, nao_separado
        FROM linha ORDER BY cnpj, codigo, numero""").to_arrow_table()
    colunas = {nome: dados.column(nome).to_pylist() for nome in dados.column_names}
    saida: dict[str, list] = {"cnpj": [], "codigo": [], "numero": [], "f_st": [], "f_u": []}
    ficha, st_saldo, u_saldo, v_saldo = None, 0.0, 0.0, 0.0
    for cnpj, codigo, numero, t, sv, st, u in zip(*colunas.values(), strict=True):
        if (cnpj, codigo) != ficha:
            ficha, st_saldo, u_saldo, v_saldo = (cnpj, codigo), 0.0, 0.0, 0.0
        antes = sv - t
        if v_saldo:
            fator = antes / v_saldo
            st_saldo, u_saldo = st_saldo * fator + st, u_saldo * fator + u
        else:
            st_saldo, u_saldo = st, u + antes
        v_saldo = sv
        if abs(sv) < 0.005:
            st_saldo = u_saldo = v_saldo = 0.0
        for nome, valor in (("cnpj", cnpj), ("codigo", codigo), ("numero", numero),
                            ("f_st", st_saldo / sv if v_saldo else None), ("f_u", u_saldo / sv if v_saldo else None)):
            saida[nome].append(valor)
    tabela = pa.table(saida, schema=pa.schema([("cnpj", pa.string()), ("codigo", pa.string()), ("numero", pa.int32()),
                                               ("f_st", pa.float64()), ("f_u", pa.float64())]))
    con.register("_fracoes", tabela)
    con.execute("CREATE OR REPLACE TABLE fracao_no_saldo AS SELECT * FROM _fracoes")
    con.unregister("_fracoes")
    return tabela.num_rows


def calcular(con: duckdb.DuckDBPyConnection, razao: str) -> None:
    """As tabelas `saida` (somada por filial, código, mês e tipo) e `saldo_final` (por ficha), com ST e próprio."""
    fracoes(con)
    ficha3 = _sql(os.path.join(razao, "ficha3.parquet"))
    # descrição, NCM e unidade de toda ficha: a que só tem saída, e a que só tem o estoque inicial (sem linha)
    con.execute(f"""
        CREATE OR REPLACE TABLE cadastro AS
        WITH m AS (
            SELECT cnpj, codigo, any_value(descricao) AS descricao, any_value(ncm) AS ncm,
                   any_value(unidade_estoque) AS unidade
            FROM read_parquet('{ficha3}') GROUP BY ALL)
        SELECT * FROM m
        UNION ALL
        SELECT f.cnpj, f.codigo, f.descricao, NULL, NULL
        FROM read_parquet('{_sql(os.path.join(razao, "fichas.parquet"))}') f ANTI JOIN m USING (cnpj, codigo)""")
    rotulo = " ".join(f"WHEN {k} THEN '{_sql(v)}'" for k, v in ENQUADRAMENTOS.items())
    con.execute(f"""
        CREATE OR REPLACE TABLE saida AS
        SELECT s.cnpj, s.codigo, strftime(s.data, '%Y-%m') AS mes,
               CASE WHEN s.devolucao THEN '{SAIDA_DEVOLUCAO}'
                    ELSE coalesce(CASE s.enquadramento {rotulo} END, '{SAIDA_SEM_ENQUADRAMENTO}') END AS tipo,
               count(*) AS linhas, -sum(s.quantidade::DOUBLE) AS q, -sum(s.icms_suportado::DOUBLE) AS t,
               -sum(s.icms_suportado::DOUBLE * f.f_st) AS st,
               -sum(CASE WHEN f.f_st IS NULL THEN s.icms_suportado::DOUBLE
                         ELSE s.icms_suportado::DOUBLE * f.f_u END) AS nao_separado,
               sum(s.icms_efetivo::DOUBLE) AS efetivo, sum(s.ressarcimento::DOUBLE) AS ressarcimento,
               sum(s.complemento::DOUBLE) AS complemento, sum(s.credito_operacao_propria::DOUBLE) AS credito_proprio
        FROM (SELECT cnpj, codigo, numero, data, devolucao, enquadramento, quantidade, icms_suportado, icms_efetivo,
                     ressarcimento, complemento, credito_operacao_propria
              FROM read_parquet('{ficha3}') WHERE especie = 'saida') s
        ASOF LEFT JOIN fracao_no_saldo f ON f.cnpj = s.cnpj AND f.codigo = s.codigo AND s.numero >= f.numero
        GROUP BY ALL""")
    con.execute("UPDATE saida SET st = coalesce(st, 0), nao_separado = coalesce(nao_separado, 0)")
    con.execute("ALTER TABLE saida ADD COLUMN proprio DOUBLE")
    con.execute("UPDATE saida SET proprio = t - st - nao_separado")
    con.execute(f"""
        CREATE OR REPLACE TABLE saldo_final AS
        WITH ultima AS (
            SELECT cnpj, codigo, f_st, f_u FROM fracao_no_saldo
            QUALIFY row_number() OVER (PARTITION BY cnpj, codigo ORDER BY numero DESC) = 1)
        SELECT f.cnpj, f.codigo, f.saldo_quantidade::DOUBLE AS q, f.saldo_valor::DOUBLE AS t,
               coalesce(f.saldo_valor::DOUBLE * u.f_st, 0) AS st,
               CASE WHEN u.f_st IS NULL THEN f.saldo_valor::DOUBLE ELSE f.saldo_valor::DOUBLE * u.f_u END AS nao_separado
        FROM read_parquet('{_sql(os.path.join(razao, "fichas.parquet"))}') f
        LEFT JOIN ultima u ON u.cnpj = f.cnpj AND u.codigo = f.codigo""")
    con.execute("ALTER TABLE saldo_final ADD COLUMN proprio DOUBLE")
    con.execute("UPDATE saldo_final SET proprio = t - st - nao_separado")
    entradas, saidas, saldo = con.execute("""
        SELECT (SELECT sum(t) FROM linha), (SELECT sum(t) FROM saida), (SELECT sum(t) FROM saldo_final)""").fetchone()
    log.info("Ficha 3 calculada", extra={
        "entradas": round(entradas or 0, 2), "saidas": round(saidas or 0, 2), "saldo_final": round(saldo or 0, 2),
        "saldo_zerado_pela_ficha": round((entradas or 0) - (saidas or 0) - (saldo or 0), 2),
        "por_tipo": dict(con.execute("SELECT tipo, round(sum(t), 2) FROM saida GROUP BY 1").fetchall())})


# ---------------------------------------------------------------------------
# Planilha
# ---------------------------------------------------------------------------
DINHEIRO, QUANTIDADE, INTEIRO, UNITARIO, PERCENTUAL = "#,##0.00", "#,##0.000", "#,##0", "#,##0.0000", "0.0%"

_SOMAS = ("sum(t)", "sum(st)", "sum(proprio)", "sum(nao_separado)",
          "sum(proprio) / nullif(sum(st) + sum(proprio), 0)")


def _cab_somas(prefixo: str = "") -> tuple:
    return ((f"{prefixo}ICMS SUPORTADO NA FICHA 3", DINHEIRO, 17), (f"{prefixo}ST RETIDO", DINHEIRO, 15),
            (f"{prefixo}ICMS PRÓPRIO DO SUBSTITUTO", DINHEIRO, 17), (f"{prefixo}NÃO SEPARADO", DINHEIRO, 14),
            (f"{prefixo}% PRÓPRIO NO SEPARADO", PERCENTUAL, 11))


_CAB_CALCULADO = (("EFETIVO NA SAÍDA (ICMS PRÓPRIO DA SAÍDA)", DINHEIRO, 17), ("RESSARCIMENTO", DINHEIRO, 15),
                  ("COMPLEMENTO", DINHEIRO, 15), ("CRÉDITO DA OPERAÇÃO PRÓPRIA (ART. 271)", DINHEIRO, 15))

CAB_RESUMO = (("COMO ENTROU", None, 26), ("COMO SE SEPAROU", None, 44), ("LINHAS", INTEIRO, 11),
              ("QUANTIDADE", QUANTIDADE, 16), *_cab_somas())

CAB_CALCULADA = (("MOVIMENTO", None, 44), ("LINHAS", INTEIRO, 11), ("QUANTIDADE", QUANTIDADE, 16), *_cab_somas(),
                 *_CAB_CALCULADO)

CAB_FILIAL_MES = (("CNPJ", None, 16), ("FILIAL", None, 24), ("MÊS", None, 9),
                  *((f"{c} - {t}", DINHEIRO, 15) for c in ("COMPRA", "TRANSFERÊNCIA", "DEVOLUÇÃO")
                    for t in ("ICMS SUPORTADO", "ST RETIDO", "ICMS PRÓPRIO")),
                  ("LINHAS DE ENTRADA", INTEIRO, 11), *_cab_somas("ENTRADAS - "),
                  ("LINHAS SEM ICMS SUPORTADO", INTEIRO, 12), ("LINHAS DE SAÍDA", INTEIRO, 11),
                  *_cab_somas("SAÍDAS - "), *_CAB_CALCULADO)

CAB_ITEM = (("CNPJ", None, 16), ("FILIAL", None, 24), ("CÓDIGO DA MERCADORIA", None, 12), ("DESCRIÇÃO", None, 40),
            ("NCM", None, 10), ("UNIDADE", None, 8), ("LINHAS DE ENTRADA", INTEIRO, 11),
            ("ENTRADAS - QUANTIDADE", QUANTIDADE, 14), *_cab_somas("ENTRADAS - "),
            ("ST RETIDO POR UNIDADE", UNITARIO, 12), ("ICMS PRÓPRIO POR UNIDADE", UNITARIO, 12),
            ("COMO SE SEPAROU", None, 44), ("SAÍDAS - QUANTIDADE", QUANTIDADE, 14), *_cab_somas("SAÍDAS - "),
            *_CAB_CALCULADO, ("SALDO FINAL - QUANTIDADE", QUANTIDADE, 14), *_cab_somas("SALDO FINAL - "))


def _ordem(coluna: str, valores) -> str:
    casos = " ".join(f"WHEN '{_sql(v)}' THEN {i}" for i, v in enumerate(valores))
    return f"CASE {coluna} {casos} ELSE 99 END"


def sql_resumo() -> str:
    metodos = (*DIRETOS, REMETENTE, PROPRIA, REDE, BASE_SEM_RETIDO, NAO_SEPARADO, SEM_VALOR)
    return f"""
        SELECT CASE WHEN grouping(como_entrou) = 1 THEN 'Total geral' ELSE como_entrou END,
               CASE WHEN grouping(metodo) = 1 THEN 'Total' ELSE metodo END,
               count(*), sum(q), {", ".join(_SOMAS)}
        FROM linha GROUP BY GROUPING SETS ((como_entrou, metodo), (como_entrou), ())
        ORDER BY grouping(como_entrou), {_ordem("como_entrou", COMO_ENTROU)}, grouping(metodo),
                 {_ordem("metodo", metodos)}"""


def sql_calculada() -> str:
    """Entradas, saídas por tipo e saldo final; a última linha é o que a Ficha 3 zerou (entradas − saídas − saldo)."""
    sem = "NULL, NULL, NULL, NULL"
    calc = "sum(efetivo), sum(ressarcimento), sum(complemento), sum(credito_proprio)"
    diferenca = ", ".join(f"(SELECT sum({c}) FROM linha) - (SELECT sum({c}) FROM saida) - (SELECT sum({c}) FROM "
                          f"saldo_final)" for c in ("t", "st", "proprio", "nao_separado"))
    return f"""
        SELECT * FROM (
            SELECT 0 AS o, 'Entradas', count(*), sum(q), {", ".join(_SOMAS)}, {sem} FROM linha
            UNION ALL
            SELECT 1 + {_ordem("tipo", TIPOS_DE_SAIDA)}, tipo, sum(linhas), sum(q), {", ".join(_SOMAS)}, {calc}
            FROM saida GROUP BY tipo
            UNION ALL
            SELECT 200, 'Saídas - total', sum(linhas), sum(q), {", ".join(_SOMAS)}, {calc} FROM saida
            UNION ALL
            SELECT 300, 'Saldo final', count(*), sum(q), {", ".join(_SOMAS)}, {sem} FROM saldo_final
            UNION ALL
            SELECT 400, 'Entradas − saídas − saldo final (saldo que a Ficha 3 zerou)', NULL, NULL, {diferenca}, NULL,
                   {sem})
        ORDER BY o"""


def sql_filial_mes() -> str:
    partes = ", ".join(f"sum({c}) FILTER (WHERE como_entrou = '{_sql(e)}')"
                       for e in COMO_ENTROU for c in ("t", "st", "proprio"))
    return f"""
        WITH e AS (
            SELECT cnpj, mes, {partes}, count(*) AS linhas,
                   {", ".join(f"{s} AS s{i}" for i, s in enumerate(_SOMAS))},
                   count(*) FILTER (WHERE metodo = '{SEM_VALOR}') AS sem_valor
            FROM linha GROUP BY ALL),
        s AS (
            SELECT cnpj, mes, sum(linhas) AS linhas, {", ".join(f"{x} AS s{i}" for i, x in enumerate(_SOMAS))},
                   sum(efetivo) AS efetivo, sum(ressarcimento) AS ressarcimento, sum(complemento) AS complemento,
                   sum(credito_proprio) AS credito_proprio
            FROM saida GROUP BY ALL)
        SELECT cnpj, j.nome, mes, e.* EXCLUDE (cnpj, mes), s.* EXCLUDE (cnpj, mes)
        FROM e FULL JOIN s USING (cnpj, mes) LEFT JOIN loja j USING (cnpj)
        ORDER BY cnpj, mes"""


def sql_item() -> str:
    return f"""
        WITH e AS (
            SELECT cnpj, codigo, count(*) AS linhas, sum(q) AS q,
                   {", ".join(f"{s} AS s{i}" for i, s in enumerate(_SOMAS))},
                   string_agg(DISTINCT metodo, '; ' ORDER BY metodo) AS metodos
            FROM linha GROUP BY ALL),
        s AS (
            SELECT cnpj, codigo, sum(q) AS q, {", ".join(f"{x} AS s{i}" for i, x in enumerate(_SOMAS))},
                   sum(efetivo) AS efetivo, sum(ressarcimento) AS ressarcimento, sum(complemento) AS complemento,
                   sum(credito_proprio) AS credito_proprio
            FROM saida GROUP BY ALL),
        f AS (SELECT cnpj, codigo, sum(q) AS q, {", ".join(f"{x} AS s{i}" for i, x in enumerate(_SOMAS))}
              FROM saldo_final GROUP BY ALL)
        SELECT c.cnpj, j.nome, c.codigo, c.descricao, c.ncm, c.unidade, e.linhas, e.q, e.s0, e.s1, e.s2, e.s3, e.s4,
               CASE WHEN e.q > 0 THEN e.s1 / e.q END, CASE WHEN e.q > 0 THEN e.s2 / e.q END, e.metodos,
               s.q, s.s0, s.s1, s.s2, s.s3, s.s4, s.efetivo, s.ressarcimento, s.complemento, s.credito_proprio,
               f.q, f.s0, f.s1, f.s2, f.s3, f.s4
        FROM cadastro c LEFT JOIN loja j USING (cnpj)
        LEFT JOIN e ON e.cnpj = c.cnpj AND e.codigo = c.codigo
        LEFT JOIN s ON s.cnpj = c.cnpj AND s.codigo = c.codigo
        LEFT JOIN f ON f.cnpj = c.cnpj AND f.codigo = c.codigo
        ORDER BY c.cnpj, e.s0 DESC NULLS LAST, s.s0 DESC NULLS LAST, c.codigo"""


def _aba(livro, nome: str, cabecalho, cursor, congelar: int = 0) -> int:
    """Uma aba com filtro e cabeçalho fixo. Quem chama garante que cabe no Excel."""
    topo = livro.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": COR_DO_CABECALHO, "text_wrap": True,
                             "valign": "vcenter"})
    aba = livro.add_worksheet(nome)
    for i, (_, mascara, largura) in enumerate(cabecalho):
        aba.set_column(i, i, largura, livro.add_format({"num_format": mascara}) if mascara else None)
    aba.set_row(0, 45)
    aba.write_row(0, 0, [c[0] for c in cabecalho], topo)
    aba.freeze_panes(1, congelar)
    n = 0
    while lote := cursor.fetchmany(50_000):
        for registro in lote:
            n += 1
            aba.write_row(n, 0, registro)
    aba.autofilter(0, 0, max(n, 1), len(cabecalho) - 1)
    return n


def _br(numero: float | None, casas: int) -> str:
    """Número no formato brasileiro: 1.234,56."""
    return f"{numero or 0:,.{casas}f}".replace(",", "#").replace(".", ",").replace("#", ".")


def _leia_me(livro, con: duckdb.DuckDBPyConnection, empresa: str | None, razao: str, suportado: str) -> None:
    aba = livro.add_worksheet("Leia-me")
    negrito = livro.add_format({"bold": True})
    topo = livro.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": COR_DO_CABECALHO, "text_wrap": True})
    quebra = livro.add_format({"text_wrap": True, "valign": "top"})
    dinheiro, inteiro = livro.add_format({"num_format": DINHEIRO}), livro.add_format({"num_format": INTEIRO})
    titulo = "Ficha 3 — ST retido e ICMS próprio do substituto: entradas, saídas e saldo final"
    aba.write(0, 0, f"{titulo}{f' — {empresa}' if empresa else ''}", livro.add_format({"bold": True, "font_size": 13}))
    de, ate = con.execute("SELECT min(mes), max(mes) FROM (SELECT mes FROM linha UNION ALL SELECT mes FROM saida)"
                          ).fetchone()
    for i, (rotulo, valor) in enumerate((
            ("Período", f"{de} a {ate}"), ("Ficha 3 (razão)", razao), ("ICMS suportado", suportado),
            ("Gerado em", dt.datetime.now().strftime("%d/%m/%Y %H:%M")))):
        aba.write(2 + i, 0, rotulo, negrito)
        aba.write(2 + i, 1, valor)
    linha = 7
    aba.write(linha, 0, "Como a entrada se separou", negrito)
    linha += 1
    for i, c in enumerate(("Como se separou", "O que quer dizer", "Linhas", "ICMS suportado", "ST retido",
                           "ICMS próprio", "Não separado")):
        aba.write(linha, i, c, topo)
    somas = {m: r for m, *r in con.execute(
        "SELECT metodo, count(*), sum(t), sum(st), sum(proprio), sum(nao_separado) FROM linha GROUP BY 1").fetchall()}
    for metodo, texto in METODOS.items():
        if metodo not in somas:
            continue
        linha += 1
        aba.write(linha, 0, metodo, quebra)
        aba.write(linha, 1, texto, quebra)
        for i, valor in enumerate(somas[metodo]):
            aba.write(linha, 2 + i, valor, inteiro if i == 0 else dinheiro)
    abertura = con.execute(f"""
        SELECT count(*) FILTER (WHERE abertura_quantidade > 0), sum(abertura_quantidade)::DOUBLE,
               coalesce(sum(abertura_valor), 0)::DOUBLE
        FROM read_parquet('{_sql(os.path.join(razao, "fichas.parquet"))}')""").fetchone()
    notas = (
        "Entradas: compra, transferência recebida e devolução ao fornecedor (negativa), separadas como na tabela acima.",
        "Saídas e saldo final (o calculado na Ficha 3): a Ficha 3 baixa o suportado pelo custo médio do saldo. Com custo "
        "médio, a saída leva ST e próprio na proporção em que estão no saldo naquela hora, e essa proporção só muda na "
        "entrada. Cada saída usa a do saldo depois da última entrada antes dela; o saldo final, a da última entrada.",
        "Efetivo na saída = o ICMS próprio da operação de saída, que a Ficha 3 calcula só nos enquadramentos 2, 3 e 4. "
        "Na saída de enquadramento 0 ela não calcula efetivo nem ressarcimento.",
        "Em cada linha, ST retido + ICMS próprio + não separado = ICMS suportado da Ficha 3.",
        "\"% próprio no separado\" = ICMS próprio ÷ (ST retido + ICMS próprio), sem o não separado.",
        "\"Só o retido informado\": o próprio dessas entradas não está na Ficha 3. Fica zero aqui porque a Ficha 3 não "
        "o tem, não porque não exista.",
        "Quantidade na unidade da ficha. Saída em valor positivo (o que saiu do estoque); devolução de venda e devolução "
        "ao fornecedor, negativas.",
        "Entradas − saídas − saldo final só não fecha onde a Ficha 3 zera o saldo (devolução ao fornecedor maior que o "
        "estoque). A última linha da aba \"Ficha 3 calculada\" mostra quanto.",
        f"Estoque inicial: {_br(abertura[0], 0)} fichas abriram com {_br(abertura[1], 0)} unidades e "
        f"R$ {_br(abertura[2], 2)} de ICMS suportado.",
    )
    linha += 2
    aba.write(linha, 0, "Para ler", negrito)
    for i, nota in enumerate(notas, start=1):
        aba.write(linha + i, 0, nota)
    aba.set_column(0, 0, 44)
    aba.set_column(1, 1, 90)
    aba.set_column(2, 6, 16)


def gravar_planilha(con: duckdb.DuckDBPyConnection, destino: str, trabalho: str, razao: str, suportado: str,
                    empresa: str | None) -> dict[str, int]:
    """A planilha inteira; o nome final só aparece quando fechou."""
    itens = con.execute("SELECT count(*) FROM cadastro").fetchone()[0]
    if itens >= 1_048_575:
        raise SystemExit(f"{itens} itens não cabem numa aba do Excel")
    provisorio = destino + ".tmp.xlsx"
    livro = xlsxwriter.Workbook(provisorio, {**OPCOES_XLSX, "tmpdir": trabalho})
    livro.use_zip64()
    _leia_me(livro, con, empresa, razao, suportado)
    contagem = {
        "Resumo das entradas": _aba(livro, "Resumo das entradas", CAB_RESUMO, con.execute(sql_resumo())),
        "Ficha 3 calculada": _aba(livro, "Ficha 3 calculada", CAB_CALCULADA,
                                  con.execute(f"SELECT * EXCLUDE (o) FROM ({sql_calculada()})")),
        "Filial e mês": _aba(livro, "Filial e mês", CAB_FILIAL_MES, con.execute(sql_filial_mes()), 3),
        "Item": _aba(livro, "Item", CAB_ITEM, con.execute(sql_item()), 4)}
    livro.close()
    os.replace(provisorio, destino)
    return contagem


def carregar_lojas(con: duckdb.DuckDBPyConnection, partes_c170: str | None) -> None:
    """O nome de cada filial, do 0005 da EFD que `c170_entradas_por_filial.py` já leu; sem ele, a coluna fica vazia."""
    nomes = {e.cnpj: e.fantasia or e.nome for e in efds_do_c170(partes_c170, None, None)} if partes_c170 else {}
    con.execute("CREATE OR REPLACE TABLE loja (cnpj VARCHAR, nome VARCHAR)")
    if nomes:
        con.executemany("INSERT INTO loja VALUES (?, ?)", sorted(nomes.items()))


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("planilha")
    parser.add_argument("--razao", required=True, help="pasta da execução da razão (ficha3.parquet, fichas.parquet)")
    parser.add_argument("--suportado", required=True,
                        help="pasta da apuração do suportado (suportado.parquet, retido_informado.parquet)")
    parser.add_argument("--trabalho", required=True)
    parser.add_argument("--partes-c170", help="pasta `partes` de c170_entradas_por_filial.py, para o nome das filiais")
    parser.add_argument("--empresa")
    parser.add_argument("--memoria", default="5GB")
    args = parser.parse_args(argv)
    configurar()
    inicio = time.time()
    os.makedirs(args.trabalho, exist_ok=True)
    con = conexao(args.trabalho, args.memoria)
    carregar_lojas(con, args.partes_c170)
    linhas = separar(con, args.razao, args.suportado)
    calcular(con, args.razao)
    os.makedirs(os.path.dirname(os.path.abspath(args.planilha)), exist_ok=True)
    contagem = gravar_planilha(con, args.planilha, args.trabalho, args.razao, args.suportado, args.empresa)
    t, st, proprio, nao = con.execute(
        "SELECT round(sum(t), 2), round(sum(st), 2), round(sum(proprio), 2), round(sum(nao_separado), 2) FROM linha"
    ).fetchone()
    log.info("concluído", extra={"planilha": args.planilha, "entradas": linhas, "abas": contagem, "suportado": t,
                                 "st": st, "proprio": proprio, "nao_separado": nao,
                                 "mb": round(os.path.getsize(args.planilha) / 1e6, 1),
                                 "minutos": round((time.time() - inicio) / 60, 1)})
    return 0


if __name__ == "__main__":
    raise SystemExit(principal())
