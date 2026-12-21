"""Ficha 3 no modelo da rede: ST e ICMS próprio por filial e mês, com a divisão das entradas.

É o leiaute do relatório "Ficha 3 da rede - ST e ICMS próprio por filial e mês, com a divisão das entradas", que a
rede recebeu em 21/12/2026 para outra empresa do grupo: cinco abas (Resumo, Por filial e mês, Por enquadramento,
Entradas e Leia-me), as colunas oficiais da Ficha 3 entre parênteses, linha de total com SUBTOTAL. As colunas do
modelo vêm na mesma ordem e com o mesmo sentido, para as empresas se lerem lado a lado.

O modelo só divide o ICMS suportado onde a nota diz quanto é próprio e quanto é ST (nota com destaque) e deixa "sem
divisão" o calculado pela base do ST e o da transferência. Esta ferramenta divide tudo (`ficha3_st_e_proprio`: o
retido informado pelo fornecedor, a proporção do remetente, o custo médio da saída e do saldo). Essa divisão vai em
colunas a mais, no fim de cada aba, com o cabeçalho em outra cor:

- entradas líquidas = (12) + devoluções ao fornecedor;
- baixado líquido = (15) a (19) + devoluções de venda;
- saldo (24).

Entradas líquidas − baixado líquido − saldo final = o que a Ficha 3 zerou (devolução ao fornecedor maior que o
estoque), em ST e em próprio também.

De onde vem cada coisa:

- entradas, saídas e saldo: a Ficha 3 da razão (`ficha3.parquet`, `fichas.parquet`), somada; a fonte do suportado de
  cada entrada vem da apuração do suportado (`suportado.parquet`);
- apta, o que trava e os saldos do mês: a apuração do sistema (sexta etapa, `apuracao.parquet`). Se a pasta de
  `--apuracao` não tem o arquivo, ou ele é mais velho que a Ficha 3, a ferramenta roda a apuração do sistema
  (`cat.infraestrutura.analitico.apuracao.apurar`) sobre a razão e grava lá. Nada vai para o banco.

Uso:
    ficha3_st_e_proprio_rede.py <planilha.xlsx> --razao <pasta> --suportado <pasta> --trabalho <pasta>
        [--apuracao <pasta>] [--partes-c170 <pasta>] [--empresa "..."] [--rotulo-ficha "..."] [--memoria 5GB]
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import time

import duckdb
import xlsxwriter
from xlsxwriter.utility import xl_col_to_name

from cat.dominio.icms.cat42.apuracao import MotivoDeBloqueio
from cat.infraestrutura.analitico.apuracao import ARQUIVO_APURACAO, apurar
from cat.log import configurar, obter_log
from tools import ficha3_st_e_proprio as f3
from tools.c170_entradas_por_filial import OPCOES_XLSX
from tools.saidas_consolidadas import _sql, conexao

log = obter_log(__name__)

# ---------------------------------------------------------------------------
# Origem do ICMS suportado (aba Entradas), com os rótulos do modelo
# ---------------------------------------------------------------------------
TRANSFERENCIA = "Transferência entre filiais: suportado estimado de outra entrada"
INFORMADO = "CST 60: ST retido anteriormente, informado pelo fornecedor"
DESTACADO = "Nota com ST destacado: ICMS próprio + ST + FCP-ST"
BASE = "CST 60: base de retenção × alíquota interna (próprio do substituto + ST)"
A_ESTIMAR = "A estimar: sem retido nem destaque, suportado zero"
SEM_FONTE = "Sem fonte na apuração do suportado"
DEVOLUCAO_VENDA = "Devolução de venda (estorno do suportado da saída)"
DEVOLUCAO_FORNECEDOR = "Devolução ao fornecedor (estorno do suportado da entrada)"
CRITERIOS = {
    "remetente_anterior": "Transferência: do remetente, entrada anterior",
    "remetente_posterior": "Transferência: do remetente, entrada posterior",
    "mesma_filial_anterior": "Transferência: da própria filial, entrada anterior",
    "mesma_filial_posterior": "Transferência: da própria filial, entrada posterior",
    "outra_filial_anterior": "Transferência: de outra filial, entrada anterior",
    "outra_filial_posterior": "Transferência: de outra filial, entrada posterior",
}
PRECISA_ESTIMAR = "precisa_estimar"

# enquadramento da saída (aba Por enquadramento): rótulo do modelo e ordem
ENQUADRAMENTOS = {0: "0 - Demais saídas (venda, transferência)", 1: "1 - Consumidor final",
                  2: "2 - Fato gerador não realizado (perda 5927)", 3: "3 - Isenção ou não incidência",
                  4: "4 - Saída para outro estado"}
SEM_ENQUADRAMENTO = "Sem enquadramento"

# ---------------------------------------------------------------------------
# Colunas: (cabeçalho, tipo, largura). Tipo None é texto; a largura é a do modelo.
# ---------------------------------------------------------------------------
D, N = "dinheiro", "inteiro"
EXTRA = "extra"  # marca as colunas a mais (cabeçalho em outra cor)

_ENTRADAS_DO_MODELO = (
    ("(12) ICMS suportado nas entradas (compras e transferências)", D, 18),
    ("Entradas: ICMS próprio destacado na nota", D, 16),
    ("Entradas: ST + FCP-ST destacados na nota", D, 16),
    ("Entradas: ST retido anteriormente, informado (CST 60)", D, 16),
    ("Entradas: suportado estimado na transferência (sem divisão)", D, 16),
    ("Entradas: base × alíquota, CST 60 (sem divisão)", D, 14),
    ("ICMS suportado nas devoluções de venda", D, 16),
    ("Entradas com suportado a estimar (linhas)", N, 14),
)
_SAIDAS_DO_MODELO = (
    ("(15) Suportado baixado - enq. 1 consumidor final", D, 16),
    ("(16) Suportado baixado - enq. 2 perda/fato gerador não realizado", D, 18),
    ("(17) Suportado baixado - enq. 3 isenção", D, 14),
    ("(18) Suportado baixado - enq. 4 outro estado", D, 16),
    ("(19) Suportado baixado - enq. 0 demais saídas", D, 18),
    ("(20) ICMS próprio efetivo na saída (enq. 1 e 3)", D, 16),
    ("(21) ICMS próprio efetivo da entrada (enq. 2 e 4)", D, 16),
    ("(25) Ressarcimento de ST", D, 16),
    ("(26) Complemento de ST", D, 14),
    ("(27) Crédito do ICMS próprio (art. 271)", D, 16),
)


def _divisao(prefixo: str) -> tuple:
    return ((f"{prefixo}: ST retido", D, 16, EXTRA), (f"{prefixo}: ICMS próprio do substituto", D, 16, EXTRA),
            (f"{prefixo}: sem divisão", D, 16, EXTRA))


def _extras(saldo: str) -> tuple:
    return (("Devoluções ao fornecedor (estorno do suportado, fora do 12)", D, 18, EXTRA),
            *_divisao("Entradas líquidas"), *_divisao("Baixado líquido"), *_divisao(saldo))


def colunas_resumo(ate: str) -> tuple:
    return (("CNPJ da filial", None, 17), ("Loja", None, 24), *_ENTRADAS_DO_MODELO, *_SAIDAS_DO_MODELO,
            (f"(24) Saldo de ICMS suportado no fim de {ate}", D, 18), ("Competências", N, 12),
            ("Competências aptas para o arquivo", N, 14), *_extras(f"(24) Saldo no fim de {ate}"))


COLUNAS_FILIAL_MES = (
    ("CNPJ da filial", None, 17), ("Loja", None, 24), ("Competência", None, 11), *_ENTRADAS_DO_MODELO,
    *_SAIDAS_DO_MODELO, ("Saldo de ICMS suportado no início do mês", D, 16),
    ("(24) Saldo de ICMS suportado no fim do mês", D, 16), ("Apta para o arquivo digital", None, 11),
    ("O que trava", None, 60), *_extras("(24) Saldo no fim do mês"))

COLUNAS_ENQUADRAMENTO = (
    ("CNPJ da filial", None, 17), ("Loja", None, 24), ("Enquadramento", None, 34), ("Linhas de saída", N, 14),
    ("Quantidade", D, 16), ("(15)-(19) ICMS suportado baixado", D, 18),
    ("(20)/(21) ICMS próprio efetivo do confronto", D, 18), ("(25) Ressarcimento de ST", D, 16),
    ("(26) Complemento de ST", D, 14), ("(27) Crédito do ICMS próprio (art. 271)", D, 16), *_divisao("Baixado"))

COLUNAS_ENTRADAS = (
    ("CNPJ da filial", None, 17), ("Loja", None, 24), ("Origem do ICMS suportado", None, 52),
    ("De onde a transferência tirou o valor", None, 40), ("Linhas", N, 12), ("ICMS suportado", D, 18),
    ("ICMS próprio destacado na nota", D, 16), ("ST (retido, com o FCP-ST)", D, 16),
    ("Sem divisão entre próprio e ST", D, 16), *_divisao("Divisão completa"))

COR_DO_MODELO, COR_DAS_EXTRAS, CINZA = "#1F3864", "#375623", "#555555"


# ---------------------------------------------------------------------------
# Apuração do sistema (sexta etapa)
# ---------------------------------------------------------------------------
def carregar_apuracao(con: duckdb.DuckDBPyConnection, razao: str, pasta: str) -> bool:
    """A tabela `apuracao` (filial × competência). Devolve True quando a apuração foi rodada agora."""
    caminho = os.path.join(pasta, ARQUIVO_APURACAO)
    ficha3 = os.path.join(razao, "ficha3.parquet")
    rodou = False
    if not os.path.isfile(caminho) or os.path.getmtime(caminho) < os.path.getmtime(ficha3):
        os.makedirs(pasta, exist_ok=True)
        fichas = _sql(os.path.join(razao, "fichas.parquet"))
        ufs = dict(con.execute(f"SELECT cnpj, any_value(uf) FROM read_parquet('{fichas}') GROUP BY 1").fetchall())
        log.info("rodando a apuração do sistema sobre a razão", extra={"razao": razao, "destino": pasta,
                                                                       "filiais": len(ufs)})
        inicio = time.time()
        resumo = apurar(razao, pasta, uf_por_cnpj=ufs)
        log.info("apuração do sistema pronta", extra={"competencias": resumo.competencias, "aptas": resumo.aptas,
                                                      "minutos": round((time.time() - inicio) / 60, 1)})
        rodou = True
    rotulos = " ".join(f"WHEN '{m.value}' THEN '{_sql(m.rotulo)}'" for m in MotivoDeBloqueio)
    con.execute(f"""
        CREATE OR REPLACE TABLE apuracao AS
        SELECT cnpj, competencia AS mes, saldo_inicial_icms::DOUBLE AS saldo_inicio,
               saldo_final_icms::DOUBLE AS saldo_fim, apta,
               nullif(array_to_string(list_transform(string_split(coalesce(motivos, ''), ','),
                                                     x -> CASE trim(x) {rotulos} ELSE trim(x) END), '; '), '') AS travas
        FROM read_parquet('{_sql(caminho)}')""")
    return rodou


# ---------------------------------------------------------------------------
# Tabelas do modelo, sobre as de `ficha3_st_e_proprio` (linha, saida, saldo_final, fracao_no_saldo)
# ---------------------------------------------------------------------------
def preparar(con: duckdb.DuckDBPyConnection, razao: str) -> None:
    """`entrada_rede` (origem de cada entrada, como no modelo) e `saldo_mes_rede` (saldo do mês dividido)."""
    de_onde = " ".join(f"WHEN '{k}' THEN '{_sql(v)}'" for k, v in CRITERIOS.items())
    con.execute(f"""
        CREATE OR REPLACE TABLE entrada_rede AS
        WITH o AS (
            SELECT cnpj, mes, t, coalesce(st, 0) AS st, coalesce(proprio, 0) AS proprio, nao_separado,
                   CASE WHEN devolucao THEN '{_sql(DEVOLUCAO_FORNECEDOR)}'
                        WHEN criterio = '{PRECISA_ESTIMAR}' THEN '{_sql(A_ESTIMAR)}'
                        WHEN criterio IS NOT NULL THEN '{_sql(TRANSFERENCIA)}'
                        WHEN fonte = 'documento' THEN '{_sql(DESTACADO)}'
                        WHEN fonte = 'informado_pelo_fornecedor' THEN '{_sql(INFORMADO)}'
                        WHEN fonte = 'base_e_aliquota' THEN '{_sql(BASE)}'
                        ELSE '{_sql(SEM_FONTE)}' END AS origem,
                   CASE WHEN NOT devolucao AND criterio IS NOT NULL AND criterio <> '{PRECISA_ESTIMAR}'
                        THEN CASE criterio {de_onde} ELSE criterio END END AS de_onde
            FROM linha)
        SELECT *,
               CASE WHEN origem = '{_sql(DESTACADO)}' THEN proprio ELSE 0 END AS nota_proprio,
               CASE WHEN origem = '{_sql(DESTACADO)}' THEN st WHEN origem = '{_sql(INFORMADO)}' THEN t
                    ELSE 0 END AS nota_st
        FROM o""")
    con.execute("ALTER TABLE entrada_rede ADD COLUMN nota_sem DOUBLE")
    con.execute("UPDATE entrada_rede SET nota_sem = t - nota_proprio - nota_st")
    # o saldo do mês da apuração é o da última linha do mês de cada ficha que se moveu nele (registro 1050)
    con.execute(f"""
        CREATE OR REPLACE TABLE saldo_mes_rede AS
        WITH m AS (
            SELECT cnpj, codigo, strftime(data, '%Y-%m') AS mes, max(numero) AS numero,
                   arg_max(saldo_valor, numero)::DOUBLE AS sv
            FROM read_parquet('{_sql(os.path.join(razao, "ficha3.parquet"))}') GROUP BY ALL)
        SELECT m.cnpj, m.mes, m.sv AS t, coalesce(m.sv * f.f_st, 0) AS st,
               CASE WHEN f.f_st IS NULL THEN m.sv ELSE m.sv * f.f_u END AS nao_separado
        FROM m ASOF LEFT JOIN fracao_no_saldo f ON f.cnpj = m.cnpj AND f.codigo = m.codigo AND m.numero >= f.numero""")
    con.execute("ALTER TABLE saldo_mes_rede ADD COLUMN proprio DOUBLE")
    con.execute("UPDATE saldo_mes_rede SET proprio = t - st - nao_separado")
    log.info("tabelas do modelo da rede", extra={"por_origem": dict(con.execute(
        "SELECT origem, round(sum(t), 2) FROM entrada_rede GROUP BY 1").fetchall())})


def _tipo(enquadramento: int) -> str:
    return f"'{_sql(f3.ENQUADRAMENTOS[enquadramento])}'"


def _partes(chave: str) -> tuple[str, str]:
    """Os SELECT agregados de entradas e de saídas por `chave` (cnpj, ou cnpj e mes)."""
    entradas = f"""
        SELECT {chave},
               sum(t) FILTER (WHERE origem <> '{_sql(DEVOLUCAO_FORNECEDOR)}') AS c12,
               sum(nota_proprio) FILTER (WHERE origem = '{_sql(DESTACADO)}') AS proprio_nota,
               sum(nota_st) FILTER (WHERE origem = '{_sql(DESTACADO)}') AS st_nota,
               sum(t) FILTER (WHERE origem = '{_sql(INFORMADO)}') AS informado,
               sum(t) FILTER (WHERE origem = '{_sql(TRANSFERENCIA)}') AS transferencia,
               sum(t) FILTER (WHERE origem = '{_sql(BASE)}') AS base,
               nullif(count(*) FILTER (WHERE origem = '{_sql(A_ESTIMAR)}'), 0) AS a_estimar,
               sum(t) FILTER (WHERE origem = '{_sql(DEVOLUCAO_FORNECEDOR)}') AS devolucao_fornecedor,
               sum(st) AS e_st, sum(proprio) AS e_proprio, sum(nao_separado) AS e_sem
        FROM entrada_rede GROUP BY ALL"""
    saidas = f"""
        SELECT {chave},
               sum(t) FILTER (WHERE tipo = '{_sql(f3.SAIDA_DEVOLUCAO)}') AS devolucao_venda,
               sum(t) FILTER (WHERE tipo = {_tipo(1)}) AS enq1, sum(t) FILTER (WHERE tipo = {_tipo(2)}) AS enq2,
               sum(t) FILTER (WHERE tipo = {_tipo(3)}) AS enq3, sum(t) FILTER (WHERE tipo = {_tipo(4)}) AS enq4,
               sum(t) FILTER (WHERE tipo = {_tipo(0)}) AS enq0,
               sum(efetivo) FILTER (WHERE tipo IN ({_tipo(1)}, {_tipo(3)})) AS efetivo_saida,
               sum(efetivo) FILTER (WHERE tipo IN ({_tipo(2)}, {_tipo(4)})) AS efetivo_entrada,
               coalesce(sum(ressarcimento), 0) AS ressarcimento, coalesce(sum(complemento), 0) AS complemento,
               coalesce(sum(credito_proprio), 0) AS credito,
               sum(st) AS s_st, sum(proprio) AS s_proprio, sum(nao_separado) AS s_sem
        FROM saida GROUP BY ALL"""
    return entradas, saidas


_DO_MODELO_ENTRADAS = ("c12", "proprio_nota", "st_nota", "informado", "transferencia", "base", "devolucao_venda",
                       "a_estimar")
_DO_MODELO_SAIDAS = ("enq1", "enq2", "enq3", "enq4", "enq0", "efetivo_saida", "efetivo_entrada", "ressarcimento",
                     "complemento", "credito")
_EXTRAS = ("devolucao_fornecedor", "e_st", "e_proprio", "e_sem", "s_st", "s_proprio", "s_sem", "f_st", "f_proprio",
           "f_sem")


def sql_resumo() -> str:
    entradas, saidas = _partes("cnpj")
    valores = ", ".join(f"coalesce({c}, 0)" for c in (*_DO_MODELO_ENTRADAS, *_DO_MODELO_SAIDAS, "saldo",
                                                      "competencias", "aptas", *_EXTRAS))
    return f"""
        WITH e AS ({entradas}), s AS ({saidas}),
        f AS (SELECT cnpj, sum(t) AS saldo, sum(st) AS f_st, sum(proprio) AS f_proprio, sum(nao_separado) AS f_sem
              FROM saldo_final GROUP BY ALL),
        a AS (SELECT cnpj, count(*) AS competencias, count(*) FILTER (WHERE apta) AS aptas FROM apuracao GROUP BY ALL),
        todos AS (SELECT cnpj FROM e UNION SELECT cnpj FROM s UNION SELECT cnpj FROM f UNION SELECT cnpj FROM a)
        SELECT cnpj, j.nome, {valores}
        FROM todos LEFT JOIN e USING (cnpj) LEFT JOIN s USING (cnpj) LEFT JOIN f USING (cnpj) LEFT JOIN a USING (cnpj)
        LEFT JOIN loja j USING (cnpj)
        ORDER BY cnpj"""


def sql_filial_mes() -> str:
    entradas, saidas = _partes("cnpj, mes")
    return f"""
        WITH e AS ({entradas}), s AS ({saidas}),
        f AS (SELECT cnpj, mes, sum(st) AS f_st, sum(proprio) AS f_proprio, sum(nao_separado) AS f_sem
              FROM saldo_mes_rede GROUP BY ALL),
        todos AS (SELECT cnpj, mes FROM e UNION SELECT cnpj, mes FROM s UNION SELECT cnpj, mes FROM apuracao)
        SELECT cnpj, j.nome, mes, {", ".join(_DO_MODELO_ENTRADAS)},
               {", ".join(c if c.startswith("enq") or c.startswith("efetivo") else f"coalesce({c}, 0)"
                          for c in _DO_MODELO_SAIDAS)},
               a.saldo_inicio, a.saldo_fim, CASE WHEN a.apta THEN 'Sim' WHEN NOT a.apta THEN 'Não' END, a.travas,
               {", ".join(_EXTRAS)}
        FROM todos LEFT JOIN e USING (cnpj, mes) LEFT JOIN s USING (cnpj, mes) LEFT JOIN f USING (cnpj, mes)
        LEFT JOIN apuracao a USING (cnpj, mes) LEFT JOIN loja j USING (cnpj)
        ORDER BY cnpj, mes"""


def sql_enquadramento() -> str:
    rotulo = " ".join(f"WHEN '{_sql(f3.ENQUADRAMENTOS[k])}' THEN '{_sql(v)}'" for k, v in ENQUADRAMENTOS.items())
    ordem = " ".join(f"WHEN '{_sql(f3.ENQUADRAMENTOS[k])}' THEN {k}" for k in ENQUADRAMENTOS)
    return f"""
        SELECT cnpj, j.nome, CASE tipo {rotulo} ELSE '{SEM_ENQUADRAMENTO}' END,
               sum(linhas), sum(q), sum(t), sum(efetivo), coalesce(sum(ressarcimento), 0),
               coalesce(sum(complemento), 0), coalesce(sum(credito_proprio), 0),
               sum(st), sum(proprio), sum(nao_separado)
        FROM saida LEFT JOIN loja j USING (cnpj)
        WHERE tipo <> '{_sql(f3.SAIDA_DEVOLUCAO)}'
        GROUP BY cnpj, j.nome, tipo
        ORDER BY cnpj, CASE tipo {ordem} ELSE 99 END"""


def sql_entradas() -> str:
    return f"""
        SELECT * FROM (
            SELECT cnpj, j.nome, origem, de_onde, count(*), sum(t), sum(nota_proprio), sum(nota_st), sum(nota_sem),
                   sum(st), sum(proprio), sum(nao_separado)
            FROM entrada_rede LEFT JOIN loja j USING (cnpj) GROUP BY ALL
            UNION ALL
            SELECT cnpj, j.nome, '{_sql(DEVOLUCAO_VENDA)}', NULL, sum(linhas), sum(t), 0, 0, sum(t),
                   sum(st), sum(proprio), sum(nao_separado)
            FROM saida LEFT JOIN loja j USING (cnpj) WHERE tipo = '{_sql(f3.SAIDA_DEVOLUCAO)}' GROUP BY ALL) x
        ORDER BY 1, 6 DESC, 3, 4"""


# ---------------------------------------------------------------------------
# Planilha
# ---------------------------------------------------------------------------
def _formatos(livro) -> dict:
    cabecalho = {"bold": True, "font_color": "#FFFFFF", "text_wrap": True, "align": "center", "valign": "vcenter",
                 "border": 1}
    return {
        "titulo": livro.add_format({"bold": True, "font_size": 13}),
        "subtitulo": livro.add_format({"font_color": CINZA}),
        "cabecalho": livro.add_format({**cabecalho, "bg_color": COR_DO_MODELO}),
        "cabecalho_extra": livro.add_format({**cabecalho, "bg_color": COR_DAS_EXTRAS}),
        D: livro.add_format({"num_format": "#,##0.00"}),
        N: livro.add_format({"num_format": "#,##0"}),
        "total": livro.add_format({"bold": True, "top": 1}),
        f"total_{D}": livro.add_format({"bold": True, "top": 1, "num_format": "#,##0.00"}),
        f"total_{N}": livro.add_format({"bold": True, "top": 1, "num_format": "#,##0"}),
        "texto": livro.add_format({"text_wrap": True, "valign": "top"}),
        "secao": livro.add_format({"bold": True, "font_size": 13}),
        "cinza": livro.add_format({"font_color": CINZA}),
    }


def _aba(livro, fmt: dict, nome: str, titulo: str, subtitulo: str, colunas, cursor, nota: str | None = None) -> int:
    """Uma aba do modelo: título, subtítulo, cabeçalho fixo com filtro e a linha Total (SUBTOTAL) no fim."""
    aba = livro.add_worksheet(nome)
    for i, coluna in enumerate(colunas):
        aba.set_column(i, i, coluna[2])
    aba.write(0, 0, titulo, fmt["titulo"])
    aba.write(1, 0, subtitulo, fmt["subtitulo"])
    cabecalho = 3
    if nota:
        aba.write(2, 0, nota, fmt["subtitulo"])
        cabecalho = 4
    aba.set_row(cabecalho, 45)
    for i, coluna in enumerate(colunas):
        aba.write(cabecalho, i, coluna[0], fmt["cabecalho_extra" if len(coluna) > 3 else "cabecalho"])
    aba.freeze_panes(cabecalho + 1, 2)
    primeira, n = cabecalho + 1, 0
    somas = [0.0] * len(colunas)
    while lote := cursor.fetchmany(50_000):
        for registro in lote:
            linha = primeira + n
            for i, (valor, coluna) in enumerate(zip(registro, colunas, strict=True)):
                if valor is None:
                    continue
                if coluna[1] is None:
                    aba.write_string(linha, i, str(valor))
                else:
                    aba.write_number(linha, i, float(valor), fmt[coluna[1]])
                    somas[i] += float(valor)
            n += 1
    ultima = primeira + max(n, 1) - 1
    total = primeira + n
    aba.write(total, 0, "Total", fmt["total"])
    for i, coluna in enumerate(colunas):
        if coluna[1] is not None:
            letra = xl_col_to_name(i)
            aba.write_formula(total, i, f"=SUBTOTAL(9,{letra}{primeira + 1}:{letra}{ultima + 1})",
                              fmt[f"total_{coluna[1]}"], round(somas[i], 2))
    aba.autofilter(cabecalho, 0, ultima, len(colunas) - 1)
    return n


def _br(numero: float | None, casas: int = 2) -> str:
    return f3._br(numero, casas)


def _leia_me(livro, fmt: dict, con: duckdb.DuckDBPyConnection, *, cabeca: str, filiais: int, de: str, ate: str,
             rotulo_ficha: str, suportado: str, razao: str, apuracao_rodada: bool) -> None:
    aba = livro.add_worksheet("Leia-me")
    aba.set_column(0, 0, 130)
    n_linha = 0

    def escreve(texto: str, formato: str = "texto", pular: int = 1) -> None:
        nonlocal n_linha
        aba.write(n_linha, 0, texto, fmt[formato])
        n_linha += pular

    data_suportado = dt.datetime.fromtimestamp(os.path.getmtime(os.path.join(suportado, "suportado.parquet")))
    e = dict(con.execute("SELECT origem, sum(t) FROM entrada_rede GROUP BY 1").fetchall())
    a_estimar = con.execute(f"SELECT count(*) FROM entrada_rede WHERE origem = '{_sql(A_ESTIMAR)}'").fetchone()[0]
    enq = dict(con.execute("SELECT tipo, sum(linhas) FROM saida GROUP BY 1").fetchall())
    credito = con.execute("SELECT coalesce(sum(credito_proprio), 0) FROM saida").fetchone()[0]
    zerado = con.execute("""
        SELECT (SELECT sum(t) FROM linha) - (SELECT sum(t) FROM saida) - (SELECT sum(t) FROM saldo_final),
               (SELECT sum(coalesce(st, 0)) FROM linha) - (SELECT sum(st) FROM saida)
                   - (SELECT sum(st) FROM saldo_final),
               (SELECT sum(coalesce(proprio, 0)) FROM linha) - (SELECT sum(proprio) FROM saida)
                   - (SELECT sum(proprio) FROM saldo_final)""").fetchone()
    fichas = os.path.join(razao, "fichas.parquet")
    abertura = con.execute(f"""
        SELECT count(*) FILTER (WHERE abertura_quantidade > 0), coalesce(sum(abertura_quantidade), 0)::DOUBLE,
               coalesce(sum(abertura_valor), 0)::DOUBLE
        FROM read_parquet('{_sql(fichas)}')""").fetchone()
    colunas_fichas = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{_sql(fichas)}')").fetchall()}
    retiradas = con.execute(f"SELECT count(*) FILTER (WHERE retirada) FROM read_parquet('{_sql(fichas)}')"
                            ).fetchone()[0] if "retirada" in colunas_fichas else 0

    escreve("ST e ICMS próprio da Ficha 3", "titulo")
    escreve(f"{cabeca + ' · ' if cabeca else ''}{filiais} filiais · competências {de} a {ate}", "cinza", 2)
    escreve(f"Fonte: {rotulo_ficha}. Nada foi recalculado: as colunas do modelo são as colunas da própria Ficha 3, "
            "somadas.")
    escreve("A coluna por filial e mês (apta, o que trava, saldos) é a apuração do sistema, a sexta etapa da CAT 42"
            + (", rodada agora sobre esta mesma Ficha 3, sem gravar nada no banco." if apuracao_rodada else "."))
    escreve("As colunas de cabeçalho verde, no fim de cada aba, não estão no modelo: dividem todo o ICMS suportado em "
            "ST retido e ICMS próprio do substituto, inclusive o que o modelo deixa sem divisão.", pular=2)

    escreve("O que é cada valor", "secao")
    escreve("(12) ICMS suportado na entrada: base do ST × alíquota interna. É o ST com o ICMS da operação própria do "
            "fornecedor, como pede o manual. Na transferência entre filiais vem da entrada do remetente ou da própria "
            "filial (aba Entradas).")
    escreve("A divisão do (12) nas colunas do modelo segue a fonte que a apuração do suportado (etapa 4, "
            f"{data_suportado:%d/%m/%Y}) usou em cada item, casado pela chave da nota e pelo número do item:")
    escreve("  · nota com ST destacado: o suportado é o ICMS próprio destacado + o ST + o FCP-ST da nota. O próprio "
            f"vai numa coluna, o ST com o FCP-ST em outra (R$ {_br(e.get(DESTACADO))});")
    escreve("  · CST 60 com o retido informado pelo fornecedor: o suportado é só o retido (ST). O ICMS próprio do "
            f"substituto não vem na nota e não entra no suportado (R$ {_br(e.get(INFORMADO))});")
    escreve("  · CST 60 por base de retenção × alíquota interna: o valor já é o próprio do substituto + o ST; nas "
            f"colunas do modelo fica sem divisão (R$ {_br(e.get(BASE))});")
    escreve("  · transferência entre filiais: o suportado foi estimado de outra entrada do mesmo item (do remetente ou "
            "da própria filial). A nota de transferência não destaca nada; nas colunas do modelo fica sem divisão "
            f"(R$ {_br(e.get(TRANSFERENCIA))}).")
    escreve("(15) a (19) ICMS suportado baixado na saída, pelo custo médio da ficha, separado por enquadramento.")
    escreve("(20) e (21) ICMS próprio efetivo, o valor de confronto: na saída (enq. 1 e 3) e na entrada (enq. 2 e 4).")
    escreve("(25) Ressarcimento de ST: diferença positiva entre o suportado baixado e o confronto. É o que se pede.")
    escreve("(26) Complemento de ST: diferença negativa, só no enquadramento 1. É o que se recolhe. Não se compensa "
            "com o ressarcimento.")
    escreve("(27) Crédito do ICMS próprio (art. 271 do RICMS): o ICMS da operação própria nas saídas para outro estado "
            "(enq. 4).")
    escreve("ICMS suportado nas devoluções de venda: o que a devolução do cliente pôs de volta no estoque, com sinal "
            "negativo (é o estorno da baixa). Fica fora do (12), como no modelo.")
    escreve("Devoluções ao fornecedor (coluna a mais): o suportado que saiu do estoque com a devolução da compra, "
            f"negativo (R$ {_br(e.get(DEVOLUCAO_FORNECEDOR))}). Também fica fora do (12).", pular=2)

    escreve("A divisão completa (colunas de cabeçalho verde)", "secao")
    escreve("  · base de retenção × alíquota: o ST é o retido que o fornecedor informa para a nota e o código "
            "(rateado pelo suportado quando o código aparece em mais de um item da nota); o próprio do substituto é a "
            "diferença;")
    escreve("  · transferência e devolução ao fornecedor: pela proporção ST/próprio das entradas de divisão direta do "
            "mesmo código, na filial de onde veio o valor, ou na própria filial, ou, sem nenhuma delas, na rede. Sem "
            "nenhuma, fica sem divisão;")
    escreve("  · saída e saldo: a Ficha 3 baixa pelo custo médio. A saída leva ST e próprio na proporção do saldo "
            "depois da última entrada antes dela; o saldo, a da última entrada;")
    escreve("  · entradas líquidas = (12) + devoluções ao fornecedor; baixado líquido = (15) a (19) + devoluções de "
            "venda. Entradas líquidas − baixado líquido − saldo final = o que a Ficha 3 zerou onde a devolução ao "
            f"fornecedor passou do estoque: R$ {_br(zerado[0])} (ST R$ {_br(zerado[1])}, próprio R$ {_br(zerado[2])}).",
            pular=2)

    escreve("Como esta Ficha 3 enquadra as saídas", "secao")
    if not enq.get(f3.ENQUADRAMENTOS[1]):
        escreve("A Ficha 3 roda no modo 'demais saídas': a venda e a transferência caem no enquadramento 0 e só "
                "compõem o estoque. Geram ressarcimento a perda (CFOP 5927, enquadramento 2) e a saída para outro "
                "estado (enquadramento 4). Por isso o enquadramento 1 e o complemento ficam zerados.")
    if credito:
        escreve(f"A saída para outro estado (enquadramento 4) gera R$ {_br(credito)} de crédito do art. 271.")
    else:
        escreve("Nesta Ficha 3 não há saída para outro estado: o crédito do art. 271 é zero.")
    escreve(f"Entradas 'a estimar' ({_br(a_estimar, 0)} linhas) entram com ICMS suportado zero: o documento não traz "
            "retido nem destaque e não há entrada anterior para estimar. Elas baixam o custo médio da ficha e reduzem "
            "o ressarcimento até serem estimadas.")
    escreve(f"Estoque inicial: {_br(abertura[0], 0)} fichas abriram com {_br(abertura[1], 0)} unidades e "
            f"R$ {_br(abertura[2])} de ICMS suportado.")
    escreve("O saldo do mês (início e fim) é o da apuração do sistema: soma só as fichas que tiveram movimento no mês, "
            "como o registro 1050. O saldo do Resumo é o de todas as fichas no fim do período.")
    escreve("Nenhuma ficha foi retirada por estoque negativo." if not retiradas else
            f"{_br(retiradas, 0)} fichas foram retiradas por estoque negativo: estão nas somas desta planilha, mas a "
            "apuração do sistema as deixa fora do ressarcimento.", pular=2)
    escreve(f"Gerado em {dt.datetime.now():%d/%m/%Y %H:%M}.", "cinza")


def gravar_planilha(con: duckdb.DuckDBPyConnection, destino: str, trabalho: str, razao: str, suportado: str, *,
                    empresa: str | None, rotulo_ficha: str, apuracao_rodada: bool) -> dict[str, int]:
    """As cinco abas do modelo; o nome final só aparece quando fechou."""
    de, ate = con.execute("SELECT min(mes), max(mes) FROM (SELECT mes FROM linha UNION ALL SELECT mes FROM saida)"
                          ).fetchone()
    filiais = con.execute("SELECT count(DISTINCT cnpj) FROM saldo_final").fetchone()[0]
    subtitulo = " · ".join(p for p in (empresa, rotulo_ficha, f"{de} a {ate}") if p)
    provisorio = destino + ".tmp.xlsx"
    livro = xlsxwriter.Workbook(provisorio, {**OPCOES_XLSX, "tmpdir": trabalho})
    fmt = _formatos(livro)
    contagem = {
        "Resumo": _aba(livro, fmt, "Resumo", "ST e ICMS próprio da Ficha 3 - por filial", subtitulo,
                       colunas_resumo(ate), con.execute(sql_resumo()),
                       nota="Os números entre parênteses são as colunas oficiais da Ficha 3 (manual da CAT 42). "
                            "Detalhes no Leia-me."),
        "Por filial e mês": _aba(livro, fmt, "Por filial e mês",
                                 "ST e ICMS próprio da Ficha 3 - por filial e competência (apuração do sistema)",
                                 subtitulo, COLUNAS_FILIAL_MES, con.execute(sql_filial_mes())),
        "Por enquadramento": _aba(livro, fmt, "Por enquadramento", "Saídas da Ficha 3 por filial e enquadramento",
                                  subtitulo, COLUNAS_ENQUADRAMENTO, con.execute(sql_enquadramento())),
        "Entradas": _aba(livro, fmt, "Entradas", "Entradas da Ficha 3: de onde veio o ICMS suportado (coluna 12) e "
                         "quanto é ICMS próprio e quanto é ST", subtitulo, COLUNAS_ENTRADAS,
                         con.execute(sql_entradas())),
    }
    _leia_me(livro, fmt, con, cabeca=empresa or "", filiais=filiais, de=de, ate=ate, rotulo_ficha=rotulo_ficha,
             suportado=suportado, razao=razao, apuracao_rodada=apuracao_rodada)
    livro.close()
    os.replace(provisorio, destino)
    return contagem


def rotulo_padrao(razao: str) -> str:
    """"Ficha 3 de dd/mm/aaaa (execução N)", pela data do `ficha3.parquet` e pelo nome da pasta da razão."""
    data = dt.datetime.fromtimestamp(os.path.getmtime(os.path.join(razao, "ficha3.parquet")))
    numero = re.search(r"(\d+)$", os.path.basename(os.path.normpath(razao)))
    return f"Ficha 3 de {data:%d/%m/%Y}" + (f" (execução {numero.group(1)})" if numero else "")


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("planilha")
    parser.add_argument("--razao", required=True, help="pasta da execução da razão (ficha3.parquet, fichas.parquet)")
    parser.add_argument("--suportado", required=True,
                        help="pasta da apuração do suportado (suportado.parquet, retido_informado.parquet)")
    parser.add_argument("--trabalho", required=True)
    parser.add_argument("--apuracao", help="pasta do apuracao.parquet do sistema; sem ele, a apuração roda e grava lá "
                                           "(padrão: <trabalho>/apuracao)")
    parser.add_argument("--partes-c170", help="pasta `partes` de c170_entradas_por_filial.py, para o nome das filiais")
    parser.add_argument("--empresa", help="nome da empresa no subtítulo")
    parser.add_argument("--rotulo-ficha", help='como chamar a Ficha 3 no subtítulo (padrão: "Ficha 3 de <data> '
                                               '(execução N)")')
    parser.add_argument("--memoria", default="5GB")
    args = parser.parse_args(argv)
    configurar()
    inicio = time.time()
    os.makedirs(args.trabalho, exist_ok=True)
    con = conexao(args.trabalho, args.memoria)
    rodou = carregar_apuracao(con, args.razao, args.apuracao or os.path.join(args.trabalho, "apuracao"))
    f3.carregar_lojas(con, args.partes_c170)
    entradas = f3.separar(con, args.razao, args.suportado)
    f3.calcular(con, args.razao)
    preparar(con, args.razao)
    os.makedirs(os.path.dirname(os.path.abspath(args.planilha)), exist_ok=True)
    contagem = gravar_planilha(con, args.planilha, args.trabalho, args.razao, args.suportado, empresa=args.empresa,
                               rotulo_ficha=args.rotulo_ficha or rotulo_padrao(args.razao), apuracao_rodada=rodou)
    log.info("concluído", extra={"planilha": args.planilha, "entradas": entradas, "abas": contagem,
                                 "apuracao_rodada": rodou, "mb": round(os.path.getsize(args.planilha) / 1e6, 1),
                                 "minutos": round((time.time() - inicio) / 60, 1)})
    return 0


if __name__ == "__main__":
    raise SystemExit(principal())
