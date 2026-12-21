"""ST retido e ICMS próprio do substituto nas entradas da Ficha 3, com razão e suportado sintéticos.

Guarda o que `tools/ficha3_st_e_proprio.py` promete: em toda linha, ST + próprio + não separado = suportado da Ficha 3;
a compra por BC ST × alíquota tira o ST do retido informado (rateado entre itens do mesmo código na nota); a nota com
destaque separa pelo ICMS próprio; a transferência e a devolução vão pela proporção da filial de onde veio o valor, da
própria filial ou da rede; a saída não entra.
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
DIA = dt.date(2026, 1, 10)


def _ficha3_linha(cnpj, codigo, cfop, chave, item, quantidade, suportado, *, especie="entrada", origem="efd",
                  devolucao=False, criterio=None, destaque=None, codigo_original=None):
    return {"cnpj": cnpj, "codigo": codigo, "codigo_original": codigo_original, "descricao": f"ITEM {codigo}",
            "ncm": "22030000", "unidade_estoque": "UN", "data": DIA, "cfop": cfop, "especie": especie, "origem": origem,
            "devolucao": devolucao, "chave": chave, "numero_item": item, "quantidade": Decimal(quantidade),
            "icms_suportado": Decimal(suportado), "criterio_do_suportado": criterio, "filial_do_destaque": destaque}


ESQUEMA_FICHA3 = pa.schema([
    ("cnpj", pa.string()), ("codigo", pa.string()), ("codigo_original", pa.string()), ("descricao", pa.string()),
    ("ncm", pa.string()), ("unidade_estoque", pa.string()), ("data", pa.date32()), ("cfop", pa.string()),
    ("especie", pa.string()), ("origem", pa.string()), ("devolucao", pa.bool_()), ("chave", pa.string()),
    ("numero_item", pa.int32()), ("quantidade", pa.decimal128(24, 6)), ("icms_suportado", pa.decimal128(30, 15)),
    ("criterio_do_suportado", pa.string()), ("filial_do_destaque", pa.string())])


@pytest.fixture
def pastas(tmp_path):
    razao, suportado = tmp_path / "razao", tmp_path / "suportado"
    razao.mkdir()
    suportado.mkdir()
    linhas = [
        # loja 1, código A: duas compras por base, dois itens do mesmo código na mesma nota (retido rateado)
        _ficha3_linha(LOJA_1, "A", "1403", "N1", 1, "10", "30"),
        _ficha3_linha(LOJA_1, "A", "1403", "N1", 2, "10", "10"),
        # loja 1, código B: nota com destaque (próprio 2 em 5)
        _ficha3_linha(LOJA_1, "B", "1102", "N2", 1, "5", "5"),
        # loja 1, código C: só o retido informado
        _ficha3_linha(LOJA_1, "C", "1403", "N3", 1, "3", "3"),
        # loja 2 recebe A da loja 1: proporção da loja 1 (ST 16 em 40 = 40%)
        _ficha3_linha(LOJA_2, "A", "1409", "T1", 1, "5", "20", criterio="remetente_anterior", destaque=LOJA_1),
        # loja 1 devolve A ao fornecedor: proporção da própria filial
        _ficha3_linha(LOJA_1, "A", "5411", "D1", 1, "-1", "-4", origem="relatorio", devolucao=True),
        # loja 3 recebe A de uma filial sem compra separada: proporção da rede
        _ficha3_linha(LOJA_3, "A", "1409", "T2", 1, "2", "8", criterio="remetente_anterior", destaque=LOJA_2),
        # loja 3, código Z: transferência sem nenhuma compra separada do código
        _ficha3_linha(LOJA_3, "Z", "1409", "T3", 1, "1", "7", criterio="remetente_anterior", destaque=LOJA_2),
        # entrada sem suportado e uma saída, que não entra
        _ficha3_linha(LOJA_1, "C", "1403", "N4", 1, "4", "0"),
        _ficha3_linha(LOJA_1, "A", "5405", "S1", 1, "-3", "-9", especie="saida", origem="relatorio"),
    ]
    pq.write_table(pa.Table.from_pylist(linhas, schema=ESQUEMA_FICHA3), razao / "ficha3.parquet")
    pq.write_table(pa.table({"cnpj": [LOJA_1, LOJA_3], "codigo": ["A", "Z"],
                             "ressarcimento": pa.array([Decimal("1.5"), Decimal(0)], pa.decimal128(30, 15)),
                             "complemento": pa.array([Decimal(0), Decimal("0.5")], pa.decimal128(30, 15)),
                             "abertura_quantidade": pa.array([Decimal(7), Decimal(0)], pa.decimal128(24, 6)),
                             "abertura_valor": pa.array([Decimal(0), Decimal(0)], pa.decimal128(30, 15))}),
                   razao / "fichas.parquet")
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


def _linhas(con) -> dict[tuple, tuple]:
    return {(c, k, ch, i): (m, round(st, 4), round(p, 4), round(n, 4)) for c, k, ch, i, m, st, p, n in con.execute(
        "SELECT cnpj, codigo, chave, numero_item, metodo, coalesce(st, 0), coalesce(proprio, 0), nao_separado "
        "FROM linha").fetchall()}


def test_separa_cada_entrada_e_a_soma_fecha(pastas):
    razao, suportado = pastas
    con = duckdb.connect()
    assert f3.separar(con, razao, suportado) == 9  # a saída não entra
    linhas = _linhas(con)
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


def test_planilha(pastas, tmp_path):
    razao, suportado = pastas
    con = duckdb.connect()
    f3.carregar_lojas(con, None)
    f3.separar(con, razao, suportado)
    destino = str(tmp_path / "saida.xlsx")
    contagem = f3.gravar_planilha(con, destino, str(tmp_path), razao, suportado, "empresa 99")
    assert contagem == {"Resumo": 5 + 4 + 2 + 1, "Filial e mês": 3, "Item": 6}
    livro = openpyxl.load_workbook(destino, read_only=True)
    assert livro.sheetnames == ["Leia-me", "Resumo", "Filial e mês", "Item"]
    resumo = list(livro["Resumo"].iter_rows(values_only=True))
    total = resumo[-1]
    assert total[:2] == ("Total geral", "Total")
    assert total[4] == pytest.approx(30 + 10 + 5 + 3 + 20 - 4 + 8 + 7)
    assert total[5] + total[6] + total[7] == pytest.approx(total[4])
    item = {(r[0], r[2]): r for r in list(livro["Item"].iter_rows(values_only=True))[1:]}
    a = item[(LOJA_1, "A")]
    assert a[8] == pytest.approx(36) and a[9] == pytest.approx(14.4) and a[10] == pytest.approx(21.6)
    assert a[13] == pytest.approx(14.4 / 19) and a[16] == pytest.approx(1.5)
    leia = [r[0] for r in livro["Leia-me"].iter_rows(values_only=True) if r[0]]
    assert leia[0].endswith("— empresa 99")
    assert any(t.startswith("Estoque inicial: 1 fichas abriram com 7 unidades") for t in leia)
