"""A planilha única dos itens sem par: de onde vem a outra ponta e o que ainda espera o analista."""
import json

import duckdb
import pytest

from tools import depara_formato_do_sistema as sistema
from tools import item_provavel as provavel
from tools import pontas_soltas_restantes as segunda
from tools import pontas_soltas_todas as todas

A, B, C = "11111111000111", "11111111000222", "11111111000333"


def _venda(cnpj, cod="10", valor=100.0, **x):
    return {"cnpj": cnpj, "cod": cod, "nome": "ITEM X 200G", "descr": "ITEM X 200G", "ncm": "19022000", "unid": "UN1",
            "qtd": 10.0, "valor": valor, "menor": 9.0, "maior": 11.0, "de": "2025-01", "ate": "2025-11", **x}


def test_a_ordem_das_provas():
    v = _venda
    cheio = [{(A, "10"): v(A)}, {(A, "10"): v(A)}, {"10": [v(B)]}, {"10": [v(B)]}, v(A, "99"), {"10": [v(B, "88")]}]
    esperado = [todas.VENDEU_AQUI, todas.TRANSFERIU, segunda.MESMO_CODIGO, todas.VENDEU_FORA, todas.DA_FAMILIA,
                todas.PAR_DE_OUTRA, ""]
    for n, prova in enumerate(esperado):
        fontes = [{} if k < n else f for k, f in enumerate(cheio)]
        assert todas.outra_ponta(A, "10", *fontes)[0] == prova


def test_a_venda_da_propria_filial_nao_vale_como_de_outra():
    assert todas.outra_ponta(A, "10", {}, {}, {"10": [_venda(A)]}, {}, None, {}) == ("", None)
    achada = todas.outra_ponta(A, "10", {}, {}, {"10": [_venda(A, valor=900), _venda(B, valor=1), _venda(C, valor=5)]},
                               {}, None, {})[1]
    assert achada["cnpj"] == C


@pytest.mark.parametrize("prova, motivo, esperado", [
    (todas.VENDEU_AQUI, "", sistema.NAO_PRECISA), (segunda.MESMO_CODIGO, "", sistema.NAO_PRECISA),
    (todas.DA_FAMILIA, "", sistema.PENDENTE), (todas.PAR_DE_OUTRA, "", sistema.PENDENTE),
    ("", "devolvido ao fornecedor: não precisa de par", sistema.NAO_PRECISA), ("", "compra recente (08/2026)", "")])
def test_so_codigo_diferente_espera_o_analista(prova, motivo, esperado):
    assert todas.decisao(prova, motivo) == esperado


def _linha(**x):
    vazia = {c.campo: None for c in segunda.COLUNAS}
    return {**vazia, "cnpj": A, "casamento": "entrada sem saída", "codigo_entrada": "10",
            "descricao_entrada": "QUICHE (PAD) 100G", "ncm_entrada": "19022000", "quantidade_entrada": 60, "valor_medio_entrada": 5.9, "fator": 30, "avisos": "", **x}


def test_o_proprio_codigo_fecha_a_linha_com_o_fator_da_nota():
    x = todas.linha_da_entrada(_linha(), "sem venda, devolução nem estoque deste código", todas.VENDEU_AQUI,
                               _venda(A, valor=42.0), {}, {"10": "789"})
    assert (x["codigo_saida"], x["fator"], x["confianca"]) == ("10", 30, provavel.ALTA)
    assert x["situacao_do_par"] == sistema.NAO_PRECISA
    assert x["motivo"] == "vendeu 42 de 01/2025 a 11/2025; nada depois"
    assert x["quantidade_saida"] is None and x["ean_saida"] == "789"


def test_o_preco_de_outra_filial_que_nao_cabe_no_custo_vira_trava():
    caro = todas.linha_da_entrada(_linha(valor_medio_entrada=455.0), "x", segunda.MESMO_CODIGO, _venda(B), {}, {})
    certo = todas.linha_da_entrada(_linha(), "x", segunda.MESMO_CODIGO, _venda(B), {}, {})
    assert caro["travas"] and not certo["travas"]
    assert f"o preço é o da filial {B}" in certo["avisos"]


def test_a_familia_sai_pendente_com_o_fator_da_caixa():
    x = todas.linha_da_entrada(_linha(), "", todas.DA_FAMILIA, _venda(A, "99", 71.0, nome="SALGADO GDE (PAD) 100G"), {}, {})
    assert (x["codigo_saida"], float(x["fator"]), x["situacao_do_par"]) == ("99", 30.0, sistema.PENDENTE)
    assert x["confianca"] == provavel.MEDIA and "filial" not in x["avisos"]


def test_a_familia_casa_pela_descricao_do_fornecedor(tmp_path):
    con = duckdb.connect(str(tmp_path / "relatorio_v5.duckdb"))
    con.execute("CREATE TABLE ent (cnpj VARCHAR, codigo VARCHAR, descricao VARCHAR, quantidade DOUBLE)")
    con.executemany("INSERT INTO ent VALUES (?, ?, ?, ?)", [
        (A, "10", "Quiche de frango caixa 3 pct x 10 und", 5), (A, "11", "QUICHE X 200G", 5),
        (B, "10", "QUICHE DE FRANGO CAIXA 3 PCT X 10 UND", 5)])
    con.execute("CREATE TABLE cad (codigo VARCHAR, descricao VARCHAR)")
    con.execute("INSERT INTO cad VALUES ('99', 'SALGADO GDE')")
    con.close()
    regra = tmp_path / "familias.json"
    regra.write_text(json.dumps([{"codigos": ["99"], "nome": "x", "compra": "QUICHE.* CAIXA 3 PCT"}]), encoding="utf-8")
    achadas = todas.vendas_da_familia(str(regra), str(tmp_path), [_venda(A, "99")])
    assert set(achadas) == {(A, "10")} and achadas[(A, "10")]["nome"] == "SALGADO GDE"     # B não vende o 99
    assert todas.vendas_da_familia(None, str(tmp_path), []) == {}


def test_transferencia_e_devolucao_nao_sao_venda(tmp_path):
    caminho = str(tmp_path / "cat42_saidas.parquet")
    duckdb.connect().execute(f"""COPY (SELECT * FROM (VALUES
        ('{A}', '2025-03', '1', '5405', 5.0), ('{A}', '2025-04', '2', '5409', 7.0), ('{A}', '2025-04', '3', '5411', 7.0),
        ('{A}', '2025-04', '4', '5927', 7.0)) t(cnpj, competencia, cod, cfop, qtd)) TO '{caminho}' (FORMAT parquet)""")
    vendas, transferencias, na_rede = todas.saidas_anteriores(caminho)
    assert set(vendas) == {(A, "1")} and set(transferencias) == {(A, "2")} and set(na_rede) == {"1"}


def test_o_motivo_do_insumo_e_do_estoque_parado():
    mov = {"comprado": 0.0, "devolvido": 0.0, "baixado": 0.0, "transferido": 0.0, "vendido": 0.0, "estoque": 4.0,
           "data_do_estoque": "31/12/2025", "outras_filiais": 0, "compram": {}}
    x = _linha(descricao_entrada="CALABRESA (ROT) KG")
    assert todas.motivo_da_compra(mov, None, "2026-08", x, "").endswith("tinha 4 no inventário de 31/12/2025")
    assert todas.motivo_da_compra({**mov, "comprado": 9.0, "estoque": 0.0}, "2026-01", "2026-08", x, "") == todas._INSUMO
