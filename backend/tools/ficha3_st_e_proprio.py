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

A saída não entra: o pedido é o que a Ficha 3 tem de ST e de próprio nas entradas.

Abas: "Leia-me", "Resumo" (como entrou × como se separou), "Filial e mês" e "Item" (filial + código da ficha).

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
        SELECT e.id,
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
            SELECT e.*, coalesce(d.metodo, CASE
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
# Planilha
# ---------------------------------------------------------------------------
DINHEIRO, QUANTIDADE, INTEIRO, UNITARIO, PERCENTUAL = "#,##0.00", "#,##0.000", "#,##0", "#,##0.0000", "0.0%"

_SOMAS = ("sum(t)", "sum(st)", "sum(proprio)", "sum(nao_separado)",
          "sum(proprio) / nullif(sum(st) + sum(proprio), 0)")
_CAB_SOMAS = (("ICMS SUPORTADO NA FICHA 3", DINHEIRO, 17), ("ST RETIDO", DINHEIRO, 15),
              ("ICMS PRÓPRIO DO SUBSTITUTO", DINHEIRO, 17), ("NÃO SEPARADO", DINHEIRO, 14),
              ("% PRÓPRIO NO SEPARADO", PERCENTUAL, 11))

CAB_RESUMO = (("COMO ENTROU", None, 26), ("COMO SE SEPAROU", None, 44), ("LINHAS", INTEIRO, 11),
              ("QUANTIDADE", QUANTIDADE, 16), *_CAB_SOMAS)

CAB_FILIAL_MES = (("CNPJ", None, 16), ("FILIAL", None, 24), ("MÊS", None, 9),
                  *((f"{c} - {t}", DINHEIRO, 15) for c in ("COMPRA", "TRANSFERÊNCIA", "DEVOLUÇÃO")
                    for t in ("ICMS SUPORTADO", "ST RETIDO", "ICMS PRÓPRIO")),
                  ("LINHAS DE ENTRADA", INTEIRO, 11), *_CAB_SOMAS, ("LINHAS SEM ICMS SUPORTADO", INTEIRO, 12))

CAB_ITEM = (("CNPJ", None, 16), ("FILIAL", None, 24), ("CÓDIGO DA MERCADORIA", None, 12), ("DESCRIÇÃO", None, 40),
            ("NCM", None, 10), ("UNIDADE", None, 8), ("LINHAS DE ENTRADA", INTEIRO, 11),
            ("QUANTIDADE", QUANTIDADE, 14), *_CAB_SOMAS, ("ST RETIDO POR UNIDADE", UNITARIO, 12),
            ("ICMS PRÓPRIO POR UNIDADE", UNITARIO, 12), ("COMO SE SEPAROU", None, 44),
            ("RESSARCIMENTO DA FICHA", DINHEIRO, 15), ("COMPLEMENTO DA FICHA", DINHEIRO, 15))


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


def sql_filial_mes() -> str:
    partes = ", ".join(f"sum({c}) FILTER (WHERE como_entrou = '{_sql(e)}')"
                       for e in COMO_ENTROU for c in ("t", "st", "proprio"))
    return f"""
        SELECT l.cnpj, any_value(j.nome), l.mes, {partes}, count(*), {", ".join(_SOMAS)},
               count(*) FILTER (WHERE metodo = '{SEM_VALOR}')
        FROM linha l LEFT JOIN loja j USING (cnpj) GROUP BY l.cnpj, l.mes ORDER BY l.cnpj, l.mes"""


def sql_item(razao: str) -> str:
    fichas = _sql(os.path.join(razao, "fichas.parquet"))
    return f"""
        WITH i AS (
            SELECT cnpj, codigo, any_value(descricao) AS descricao, any_value(ncm) AS ncm, any_value(unidade) AS unidade,
                   count(*) AS linhas, sum(q) AS q, {", ".join(f"{s} AS s{i}" for i, s in enumerate(_SOMAS))},
                   string_agg(DISTINCT metodo, '; ' ORDER BY metodo) AS metodos
            FROM linha GROUP BY ALL)
        SELECT i.cnpj, j.nome, i.codigo, i.descricao, i.ncm, i.unidade, i.linhas, i.q, i.s0, i.s1, i.s2, i.s3, i.s4,
               CASE WHEN i.q > 0 THEN i.s1 / i.q END, CASE WHEN i.q > 0 THEN i.s2 / i.q END, i.metodos,
               f.ressarcimento::DOUBLE, f.complemento::DOUBLE
        FROM i LEFT JOIN loja j USING (cnpj)
        LEFT JOIN (SELECT cnpj, codigo, sum(ressarcimento) AS ressarcimento, sum(complemento) AS complemento
                   FROM read_parquet('{fichas}') GROUP BY ALL) f ON f.cnpj = i.cnpj AND f.codigo = i.codigo
        ORDER BY i.cnpj, i.s0 DESC, i.codigo"""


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
    titulo = "Ficha 3 — ST retido e ICMS próprio do substituto no ICMS suportado das entradas"
    aba.write(0, 0, f"{titulo}{f' — {empresa}' if empresa else ''}", livro.add_format({"bold": True, "font_size": 13}))
    de, ate = con.execute("SELECT min(mes), max(mes) FROM linha").fetchone()
    for i, (rotulo, valor) in enumerate((
            ("Período das entradas", f"{de} a {ate}"), ("Ficha 3 (razão)", razao), ("ICMS suportado", suportado),
            ("Gerado em", dt.datetime.now().strftime("%d/%m/%Y %H:%M")))):
        aba.write(2 + i, 0, rotulo, negrito)
        aba.write(2 + i, 1, valor)
    linha = 7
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
        "Só as entradas da Ficha 3: compra, transferência recebida e devolução ao fornecedor (negativa). A saída não "
        "entra.",
        "Em cada linha, ST retido + ICMS próprio + não separado = ICMS suportado da Ficha 3.",
        "\"% próprio no separado\" = ICMS próprio ÷ (ST retido + ICMS próprio), sem o não separado.",
        "\"Só o retido informado\": o próprio dessas entradas não está na Ficha 3. Fica zero aqui porque a Ficha 3 não "
        "o tem, não porque não exista.",
        "Quantidade na unidade da ficha. Na devolução ao fornecedor, quantidade e valores são negativos.",
        f"Estoque inicial: {_br(abertura[0], 0)} fichas abriram com {_br(abertura[1], 0)} unidades e "
        f"R$ {_br(abertura[2], 2)} de ICMS suportado. Ele não é entrada e não está nas abas.",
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
    itens = con.execute("SELECT count(DISTINCT (cnpj, codigo)) FROM linha").fetchone()[0]
    if itens >= 1_048_575:
        raise SystemExit(f"{itens} itens não cabem numa aba do Excel")
    provisorio = destino + ".tmp.xlsx"
    livro = xlsxwriter.Workbook(provisorio, {**OPCOES_XLSX, "tmpdir": trabalho})
    livro.use_zip64()
    _leia_me(livro, con, empresa, razao, suportado)
    contagem = {"Resumo": _aba(livro, "Resumo", CAB_RESUMO, con.execute(sql_resumo())),
                "Filial e mês": _aba(livro, "Filial e mês", CAB_FILIAL_MES, con.execute(sql_filial_mes()), 3),
                "Item": _aba(livro, "Item", CAB_ITEM, con.execute(sql_item(razao)), 4)}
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
