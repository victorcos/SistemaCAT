"""ST retido e ICMS próprio do substituto na Ficha 3, com razão e suportado sintéticos.

Guarda o que `tools/ficha3_st_e_proprio.py` promete:

- nas entradas, ST + próprio + não separado = suportado da Ficha 3; a compra por BC ST × alíquota tira o ST do retido
  informado (rateado entre itens do mesmo código na nota); a nota com destaque separa pelo ICMS próprio; a
  transferência e a devolução vão pela proporção da filial de onde veio o valor, da própria filial ou da rede;
- no calculado, a saída leva ST e próprio na proporção do saldo depois da última entrada antes dela (custo médio), e
  entradas − saídas − saldo final só não fecha onde a Ficha 3 zera o saldo.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import duckdb
import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tools import ficha3_st_e_proprio as f3

LOJA_1, LOJA_2, LOJA_3 = "11222333000181", "11222333000262", "11222333000343"
JAN, FEV = dt.date(2026, 1, 10), dt.date(2026, 2, 10)

ESQUEMA_FICHA3 = pa.schema([
    ("cnpj", pa.string()), ("codigo", pa.string()), ("codigo_original", pa.string()), ("descricao", pa.string()),
    ("ncm", pa.string()), ("unidade_estoque", pa.string()), ("numero", pa.int32()), ("data", pa.date32()),
    ("cfop", pa.string()), ("especie", pa.string()), ("origem", pa.string()), ("devolucao", pa.bool_()),
    ("enquadramento", pa.int8()), ("chave", pa.string()), ("numero_item", pa.int32()),
    ("quantidade", pa.decimal128(24, 6)), ("icms_suportado", pa.decimal128(30, 15)),
    ("icms_efetivo", pa.decimal128(24, 6)), ("saldo_valor", pa.decimal128(30, 15)),
    ("ressarcimento", pa.decimal128(30, 15)), ("complemento", pa.decimal128(30, 15)),
    ("credito_operacao_propria", pa.decimal128(30, 15)),
    ("criterio_do_suportado", pa.string()), ("filial_do_destaque", pa.string())])


def _linha(cnpj, codigo, numero, cfop, chave, quantidade, suportado, saldo, *, especie="entrada", origem="efd",
           devolucao=False, criterio=None, destaque=None, data=JAN, enquadramento=None, efetivo=None,
           ressarcimento="0", item=1):
    d = Decimal
    return {"cnpj": cnpj, "codigo": codigo, "codigo_original": None, "descricao": f"ITEM {codigo}", "ncm": "22030000",
            "unidade_estoque": "UN", "numero": numero, "data": data, "cfop": cfop, "especie": especie,
            "origem": origem, "devolucao": devolucao, "enquadramento": enquadramento, "chave": chave,
            "numero_item": item, "quantidade": d(quantidade), "icms_suportado": d(suportado),
            "icms_efetivo": None if efetivo is None else d(efetivo), "saldo_valor": d(saldo),
            "ressarcimento": d(ressarcimento), "complemento": d(0), "credito_operacao_propria": d(0),
            "criterio_do_suportado": criterio, "filial_do_destaque": destaque}


@pytest.fixture
def pastas(tmp_path):
    razao, suportado = tmp_path / "razao", tmp_path / "suportado"
    razao.mkdir()
    suportado.mkdir()
    linhas = [
        # loja 1, código A: duas compras por base, dois itens do mesmo código na mesma nota (retido 16 rateado)
        _linha(LOJA_1, "A", 1, "1403", "N1", "10", "30", "30", item=1),
        _linha(LOJA_1, "A", 2, "1403", "N1", "10", "10", "40", item=2),
        # venda de enquadramento 0: metade do saldo, ST 40% dele
        _linha(LOJA_1, "A", 3, "5405", "S1", "-10", "-20", "20", especie="saida", origem="relatorio", enquadramento=0),
        # devolução ao fornecedor: proporção da própria filial (40%)
        _linha(LOJA_1, "A", 4, "5411", "D1", "-1", "-4", "16", origem="relatorio", devolucao=True, data=FEV),
        # saída de enquadramento 2, com efetivo e ressarcimento
        _linha(LOJA_1, "A", 5, "5927", "S2", "-5", "-8", "8", especie="saida", origem="relatorio", enquadramento=2,
               efetivo="3", ressarcimento="5", data=FEV),
        # loja 1, código B: saída antes de qualquer entrada (estoque sem valor) e nota com destaque (próprio 2 em 5)
        _linha(LOJA_1, "B", 1, "5405", "S3", "-1", "0", "0", especie="saida", origem="relatorio", enquadramento=0),
        _linha(LOJA_1, "B", 2, "1102", "N2", "5", "5", "5"),
        # loja 1, código C: só o retido informado e uma entrada sem suportado
        _linha(LOJA_1, "C", 1, "1403", "N3", "3", "3", "3"),
        _linha(LOJA_1, "C", 2, "1403", "N4", "4", "0", "3"),
        # loja 2 recebe A da loja 1 (40%) e vende um quarto
        _linha(LOJA_2, "A", 1, "1409", "T1", "5", "20", "20", criterio="remetente_anterior", destaque=LOJA_1),
        _linha(LOJA_2, "A", 2, "5405", "S4", "-1", "-5", "15", especie="saida", origem="relatorio", enquadramento=0),
        # loja 3 recebe A de filial sem compra separada (rede) e devolve mais do que tem: a Ficha 3 zera o saldo
        _linha(LOJA_3, "A", 1, "1409", "T2", "2", "8", "8", criterio="remetente_anterior", destaque=LOJA_2),
        _linha(LOJA_3, "A", 2, "5411", "D2", "-3", "-10", "0", origem="relatorio", devolucao=True),
        # loja 3, código Z: transferência sem nenhuma compra separada do código, vendida inteira
        _linha(LOJA_3, "Z", 1, "1409", "T3", "1", "7", "7", criterio="remetente_anterior", destaque=LOJA_2),
        _linha(LOJA_3, "Z", 2, "5405", "S5", "-1", "-7", "0", especie="saida", origem="relatorio", enquadramento=0),
    ]
    pq.write_table(pa.Table.from_pylist(linhas, schema=ESQUEMA_FICHA3), razao / "ficha3.parquet")
    fichas = [(LOJA_1, "A", "5", "8"), (LOJA_1, "B", "4", "5"), (LOJA_1, "C", "7", "3"), (LOJA_2, "A", "4", "15"),
              (LOJA_3, "A", "0", "0"), (LOJA_3, "Z", "0", "0"),
              (LOJA_2, "Q", "3", "0")]  # só o estoque inicial, sem nenhuma linha na Ficha 3
    pq.write_table(pa.table({
        "cnpj": [f[0] for f in fichas], "codigo": [f[1] for f in fichas], "descricao": [f"ITEM {f[1]}" for f in fichas],
        "saldo_quantidade": pa.array([Decimal(f[2]) for f in fichas], pa.decimal128(24, 6)),
        "saldo_valor": pa.array([Decimal(f[3]) for f in fichas], pa.decimal128(30, 15)),
        "abertura_quantidade": pa.array([Decimal(1) if f[1] == "B" else Decimal(0) for f in fichas],
                                        pa.decimal128(24, 6)),
        "abertura_valor": pa.array([Decimal(0)] * len(fichas), pa.decimal128(30, 15))}), razao / "fichas.parquet")
    sup = [  # (cnpj, chave, item, codigo, fonte, suportado, icms_proprio)
        (LOJA_1, "N1", 1, "A", "base_e_aliquota", "30", "0"),
        (LOJA_1, "N1", 2, "A", "base_e_aliquota", "10", "0"),
        (LOJA_1, "N2", 1, "B", "documento", "5", "2"),
        (LOJA_1, "N3", 1, "C", "informado_pelo_fornecedor", "3", "0"),
        (LOJA_1, "N4", 1, "C", "nao_apuravel", "0", "0"),
        (LOJA_2, "T1", 1, "A", "nao_apuravel", "0", "0"),
    ]
    dec = pa.decimal128(18, 6)
    pq.write_table(pa.table({
        "cnpj": [s[0] for s in sup], "chave": [s[1] for s in sup], "numero_item": pa.array([s[2] for s in sup], pa.int32()),
        "codigo": [s[3] for s in sup], "fonte": [s[4] for s in sup],
        "suportado": pa.array([Decimal(s[5]) for s in sup], dec), "icms_proprio": pa.array([Decimal(s[6]) for s in sup], dec),
        "bc_st": pa.array([Decimal(0)] * len(sup), dec)}), suportado / "suportado.parquet")
    pq.write_table(pa.table({"chave": ["N1"], "codigo": ["A"], "informado": pa.array([Decimal(16)], dec),
                             "base": pa.array([Decimal(100)], dec)}), suportado / "retido_informado.parquet")
    return str(razao), str(suportado)


def _entradas(con) -> dict[tuple, tuple]:
    return {(c, k, ch, i): (m, round(st, 4), round(p, 4), round(n, 4)) for c, k, ch, i, m, st, p, n in con.execute(
        "SELECT cnpj, codigo, chave, numero_item, metodo, coalesce(st, 0), coalesce(proprio, 0), nao_separado "
        "FROM linha").fetchall()}


def test_separa_cada_entrada_e_a_soma_fecha(pastas):
    razao, suportado = pastas
    con = duckdb.connect()
    assert f3.separar(con, razao, suportado) == 10  # as saídas não entram aqui
    linhas = _entradas(con)
    # o retido 16 rateado pelo suportado: 12 no item de 30 e 4 no de 10
    assert linhas[(LOJA_1, "A", "N1", 1)] == (f3.BASE, 12, 18, 0)
    assert linhas[(LOJA_1, "A", "N1", 2)] == (f3.BASE, 4, 6, 0)
    assert linhas[(LOJA_1, "B", "N2", 1)] == (f3.DOCUMENTO, 3, 2, 0)
    assert linhas[(LOJA_1, "C", "N3", 1)] == (f3.INFORMADO, 3, 0, 0)
    # proporção da loja 1 no código A: 16 de 40
    assert linhas[(LOJA_2, "A", "T1", 1)] == (f3.REMETENTE, 8, 12, 0)
    assert linhas[(LOJA_1, "A", "D1", 1)] == (f3.PROPRIA, -1.6, -2.4, 0)
    # a loja 2 não tem compra separada de A: vai a proporção da rede (a mesma da loja 1 aqui)
    assert linhas[(LOJA_3, "A", "T2", 1)] == (f3.REDE, 3.2, 4.8, 0)
    assert linhas[(LOJA_3, "Z", "T3", 1)] == (f3.NAO_SEPARADO, 0, 0, 7)
    assert linhas[(LOJA_1, "C", "N4", 1)] == (f3.SEM_VALOR, 0, 0, 0)
    fecha = con.execute("SELECT count(*) FROM linha WHERE abs(coalesce(st, 0) + coalesce(proprio, 0) "
                        "+ nao_separado - t) > 1e-9").fetchone()[0]
    assert fecha == 0


def _calculado(con, tabela: str) -> dict[tuple, tuple]:
    chave = "cnpj, codigo, tipo" if tabela == "saida" else "cnpj, codigo"
    return {tuple(r[:-4]): tuple(round(x, 4) for x in r[-4:]) for r in con.execute(
        f"SELECT {chave}, sum(t), sum(st), sum(proprio), sum(nao_separado) FROM {tabela} GROUP BY ALL").fetchall()}


def test_saida_e_saldo_seguem_o_custo_medio(pastas):
    razao, suportado = pastas
    con = duckdb.connect()
    f3.separar(con, razao, suportado)
    f3.calcular(con, razao)
    saidas, saldo = _calculado(con, "saida"), _calculado(con, "saldo_final")
    enq0, enq2 = f3.ENQUADRAMENTOS[0], f3.ENQUADRAMENTOS[2]
    # ficha A da loja 1: saldo 40 com 16 de ST; a venda leva metade (8 de ST)
    assert saidas[(LOJA_1, "A", enq0)] == (20, 8, 12, 0)
    # depois da devolução o saldo é 16 com 6,4 de ST (40%); a saída de enquadramento 2 leva 8 (3,2 de ST)
    assert saidas[(LOJA_1, "A", enq2)] == (8, 3.2, 4.8, 0)
    assert saldo[(LOJA_1, "A")] == (8, 3.2, 4.8, 0)
    assert con.execute(f"SELECT efetivo, ressarcimento FROM saida WHERE cnpj = '{LOJA_1}' AND codigo = 'A' "
                       f"AND tipo = '{enq2}'").fetchone() == (3, 5)
    # saída antes de qualquer entrada: sem valor, nada a separar
    assert saidas[(LOJA_1, "B", enq0)] == (0, 0, 0, 0)
    assert saldo[(LOJA_1, "B")] == (5, 3, 2, 0)
    assert saidas[(LOJA_2, "A", enq0)] == (5, 2, 3, 0)
    assert saldo[(LOJA_2, "A")] == (15, 6, 9, 0)
    # o não separado da entrada segue não separado na saída
    assert saidas[(LOJA_3, "Z", enq0)] == (7, 0, 0, 7)
    # a loja 3 devolveu 10 tendo 8: a Ficha 3 zerou o saldo, e a diferença aparece no fechamento
    assert saldo[(LOJA_3, "A")] == (0, 0, 0, 0)
    entradas, saidas_t, final = con.execute(
        "SELECT (SELECT sum(t) FROM linha), (SELECT sum(t) FROM saida), (SELECT sum(t) FROM saldo_final)").fetchone()
    assert entradas - saidas_t - final == pytest.approx(-2)


def test_planilha(pastas, tmp_path):
    razao, suportado = pastas
    con = duckdb.connect()
    f3.carregar_lojas(con, None)
    f3.separar(con, razao, suportado)
    f3.calcular(con, razao)
    destino = str(tmp_path / "saida.xlsx")
    contagem = f3.gravar_planilha(con, destino, str(tmp_path), razao, suportado, "empresa 99")
    assert contagem == {"Resumo das entradas": 5 + 4 + 3 + 1, "Ficha 3 calculada": 1 + 2 + 1 + 1 + 1,
                        "Filial e mês": 4, "Item": 7}
    livro = openpyxl.load_workbook(destino, read_only=True)
    assert livro.sheetnames == ["Leia-me", "Resumo das entradas", "Ficha 3 calculada", "Filial e mês", "Item"]
    resumo = list(livro["Resumo das entradas"].iter_rows(values_only=True))
    total = resumo[-1]
    assert total[:2] == ("Total geral", "Total")
    assert total[4] == pytest.approx(30 + 10 + 5 + 3 + 20 - 4 + 8 - 10 + 7)
    calculada = {r[0]: r for r in list(livro["Ficha 3 calculada"].iter_rows(values_only=True))[1:]}
    assert calculada["Saídas - total"][3] == pytest.approx(20 + 8 + 0 + 5 + 7)
    assert calculada["Saídas - total"][8] == pytest.approx(3)  # efetivo
    assert calculada["Saldo final"][3] == pytest.approx(8 + 5 + 3 + 15)
    assert calculada["Entradas − saídas − saldo final (saldo que a Ficha 3 zerou)"][3] == pytest.approx(-2)
    item = {(r[0], r[2]): r for r in list(livro["Item"].iter_rows(values_only=True))[1:]}
    a = item[(LOJA_1, "A")]
    assert a[8] == pytest.approx(36) and a[9] == pytest.approx(14.4) and a[10] == pytest.approx(21.6)
    assert a[13] == pytest.approx(14.4 / 19)
    assert a[17] == pytest.approx(28) and a[18] == pytest.approx(11.2)  # saídas: suportado e ST
    assert a[23] == pytest.approx(5)  # ressarcimento
    assert a[27] == pytest.approx(8) and a[28] == pytest.approx(3.2)  # saldo final: suportado e ST
    assert item[(LOJA_2, "Q")][3] == "ITEM Q" and item[(LOJA_2, "Q")][26] == pytest.approx(3)
    leia = [r[0] for r in livro["Leia-me"].iter_rows(values_only=True) if r[0]]
    assert leia[0].endswith("— empresa 99")
    assert any(t.startswith("Estoque inicial: 1 fichas abriram com 1 unidades") for t in leia)


# ---------------------------------------------------------------------------
# O mesmo cálculo no modelo da rede (tools/ficha3_st_e_proprio_rede.py)
# ---------------------------------------------------------------------------
def _apuracao(pasta) -> str:
    """Um `apuracao.parquet` do sistema, só com as colunas que o modelo da rede lê."""
    pasta.mkdir()
    linhas = [(LOJA_1, "2026-01", "0", "28", False, "estoque_negativo,sem_inventario"),
              (LOJA_1, "2026-02", "28", "16", True, ""),
              (LOJA_2, "2026-01", "0", "15", False, "diverge_do_inventario"),
              (LOJA_3, "2026-01", "0", "0", False, "sem_inventario")]
    dec = pa.decimal128(24, 2)
    pq.write_table(pa.table({
        "cnpj": [r[0] for r in linhas], "competencia": [r[1] for r in linhas],
        "saldo_inicial_icms": pa.array([Decimal(r[2]) for r in linhas], dec),
        "saldo_final_icms": pa.array([Decimal(r[3]) for r in linhas], dec),
        "apta": [r[4] for r in linhas], "motivos": [r[5] for r in linhas]}), pasta / "apuracao.parquet")
    return str(pasta)


def test_modelo_da_rede(pastas, tmp_path):
    from tools import ficha3_st_e_proprio_rede as rede

    razao, suportado = pastas
    con = duckdb.connect()
    assert rede.carregar_apuracao(con, razao, _apuracao(tmp_path / "apuracao")) is False  # já existia: não roda
    f3.carregar_lojas(con, None)
    f3.separar(con, razao, suportado)
    f3.calcular(con, razao)
    rede.preparar(con, razao)
    destino = str(tmp_path / "rede.xlsx")
    contagem = rede.gravar_planilha(con, destino, str(tmp_path), razao, suportado, empresa="empresa 99",
                                    rotulo_ficha="Ficha 3 de teste", apuracao_rodada=False)
    assert contagem == {"Resumo": 3, "Por filial e mês": 4, "Por enquadramento": 4, "Entradas": 8}
    livro = openpyxl.load_workbook(destino)
    assert livro.sheetnames == ["Resumo", "Por filial e mês", "Por enquadramento", "Entradas", "Leia-me"]

    resumo = livro["Resumo"]
    assert resumo["A1"].value == "ST e ICMS próprio da Ficha 3 - por filial"
    assert resumo["A2"].value == "empresa 99 · Ficha 3 de teste · 2026-01 a 2026-02"
    assert [c.value for c in resumo[5]][:3] == [
        "CNPJ da filial", "Loja", "(12) ICMS suportado nas entradas (compras e transferências)"]
    assert resumo["U5"].value == "(24) Saldo de ICMS suportado no fim de 2026-02"
    assert resumo.freeze_panes == "C6" and resumo.auto_filter.ref == "A5:AG8"
    cab = [c.value for c in resumo[5]]
    loja = {r[0]: dict(zip(cab, r)) for r in resumo.iter_rows(min_row=6, max_row=8, values_only=True)}
    l1, l3 = loja[LOJA_1], loja[LOJA_3]
    assert l1[cab[2]] == pytest.approx(48)       # (12): 30 + 10 + 5 + 3 + 0
    assert l1[cab[3]] == pytest.approx(2) and l1[cab[4]] == pytest.approx(3)  # próprio e ST destacados
    assert l1[cab[5]] == pytest.approx(3)        # retido informado
    assert l1[cab[7]] == pytest.approx(40)       # base × alíquota
    assert l1[cab[11]] == pytest.approx(8)       # (16) enq. 2
    assert l1[cab[14]] == pytest.approx(20)      # (19) enq. 0
    assert l1[cab[16]] == pytest.approx(3) and l1[cab[17]] == pytest.approx(5)  # (21) e (25)
    assert l1[cab[20]] == pytest.approx(16)      # (24): 8 + 5 + 3
    assert (l1[cab[21]], l1[cab[22]]) == (2, 1)  # competências e aptas
    assert l1[cab[23]] == pytest.approx(-4)      # devolução ao fornecedor
    # entradas líquidas divididas: ST 12 + 4 + 3 + 3 − 1,6; próprio 18 + 6 + 2 − 2,4
    assert (l1[cab[24]], l1[cab[25]], l1[cab[26]]) == (pytest.approx(20.4), pytest.approx(23.6), 0)
    assert (l1[cab[30]], l1[cab[31]]) == (pytest.approx(3.2 + 3 + 3), pytest.approx(4.8 + 2))  # saldo final
    assert l3[cab[6]] == pytest.approx(15) and l3[cab[23]] == pytest.approx(-10)  # transferência; devolução
    total = [c.value for c in resumo[9]]
    assert total[0] == "Total" and total[2] == "=SUBTOTAL(9,C6:C8)"

    mes = livro["Por filial e mês"]
    assert mes.freeze_panes == "C5"
    cab = [c.value for c in mes[4]]
    linhas = {(r[0], r[2]): dict(zip(cab, r)) for r in mes.iter_rows(min_row=5, max_row=8, values_only=True)}
    jan = linhas[(LOJA_1, "2026-01")]
    assert jan["Apta para o arquivo digital"] == "Não"
    assert jan["O que trava"] == ("Ficha aberta para cobrir estoque negativo; "
                                  "Sem inventário no mês para conferir o saldo")
    assert jan["(24) Saldo de ICMS suportado no fim do mês"] == pytest.approx(28)
    # o saldo do fim do mês dividido: A 20 (8 de ST), B 5 (3), C 3 (3)
    assert jan["(24) Saldo no fim do mês: ST retido"] == pytest.approx(14)
    assert jan["Entradas: suportado estimado na transferência (sem divisão)"] is None  # campo vazio, não zero
    fev = linhas[(LOJA_1, "2026-02")]
    assert fev["Apta para o arquivo digital"] == "Sim" and fev["O que trava"] is None

    enq = list(livro["Por enquadramento"].iter_rows(min_row=5, max_row=8, values_only=True))
    assert [r[2] for r in enq[:2]] == ["0 - Demais saídas (venda, transferência)",
                                       "2 - Fato gerador não realizado (perda 5927)"]
    assert enq[1][5:8] == (pytest.approx(8), pytest.approx(3), pytest.approx(5))
    assert enq[1][10:12] == (pytest.approx(3.2), pytest.approx(4.8))

    entradas = {(r[0], r[2], r[3]): r for r in livro["Entradas"].iter_rows(min_row=5, max_row=12, values_only=True)}
    t1 = entradas[(LOJA_2, rede.TRANSFERENCIA, "Transferência: do remetente, entrada anterior")]
    assert t1[4:] == (1, pytest.approx(20), 0, 0, pytest.approx(20), pytest.approx(8), pytest.approx(12), 0)
    assert entradas[(LOJA_1, rede.INFORMADO, None)][7] == pytest.approx(3)
    assert entradas[(LOJA_1, rede.SEM_FONTE, None)][5] == 0
    assert entradas[(LOJA_1, rede.DEVOLUCAO_FORNECEDOR, None)][5] == pytest.approx(-4)

    leia = [r[0] for r in livro["Leia-me"].iter_rows(values_only=True) if r[0]]
    assert leia[1] == "empresa 99 · 3 filiais · competências 2026-01 a 2026-02"
    assert any(t.startswith("Fonte: Ficha 3 de teste.") for t in leia)
    assert any("R$ -2,00" in t for t in leia)  # o que a Ficha 3 zerou
