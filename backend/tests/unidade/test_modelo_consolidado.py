"""Amostra no modelo "consolidado por produto", com movimentos sintéticos.

Guarda o que `tools/modelo_consolidado.py` promete: a natureza da saída sai do CFOP e do modelo; a amostra enche as
cotas sem repetir código e revezando filiais; a compra do C170 vai para a unidade da venda e a do relatório não (ele já
conta unidade); o código de compra que abastece dois de venda é dividido pela venda; a devolução ao fornecedor abate a
entrada e a do cliente fica na saída; e a planilha mantém as colunas do modelo na ordem dele.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tools import modelo_consolidado as m
from tools import modelo_consolidado_planilha as planilha

LOJA = "11222333000181"
FORNECEDOR = "44555666000172"


def _chave(numero: int, emitente: str = FORNECEDOR, modelo: str = "55") -> str:
    return f"352601{emitente}{modelo}001{numero:09d}1{numero:08d}0"


def _mov(chave, operacao, registro, item, codigo, qtd, unidade, valor, cfop, modelo="55", cst="060", icms=0):
    return {"cnpj": LOJA, "competencia": date(2026, 1, 1), "chave": chave, "modelo": modelo, "situacao": "00",
            "data": date(2026, 1, 10), "operacao": operacao, "registro": registro, "numero_item": item, "codigo": codigo,
            "quantidade": Decimal(str(qtd)), "unidade": unidade, "valor": Decimal(str(valor)), "desconto": Decimal("0"),
            "cfop": cfop, "cst_icms": cst, "valor_icms": Decimal(str(icms)), "descricao_relatorio": None,
            "descricao_complementar": None, "descricao": f"PRODUTO {codigo}"}


@pytest.fixture()
def base(tmp_path):
    """Uma loja: o código 10 vende e compra em CX12; o 20 (ENT) abastece o 10 e o 30; há devolução nos dois sentidos."""
    linhas = [
        _mov(_chave(1), "entrada", "C170", 1, "10", 2, "CX12", 240, "1403"),             # 24 UN
        _mov(_chave(2, LOJA), "entrada", "RELATORIO", 1, "10", 6, "CX", 60, "1102"),      # relatório: já em UN
        _mov(_chave(3), "entrada", "C170", 1, "20", 10, "KG1", 100, "1403"),              # ENT, 10 kg
        _mov(_chave(4, LOJA), "entrada", "RELATORIO", 1, "10", 1, "UN", 10, "1411"),      # devolução do cliente
        _mov(_chave(5, LOJA, "65"), "saida", "RELATORIO", 1, "10", 20, "UN", 300, "5405", "65"),
        _mov(_chave(5, LOJA, "65"), "saida", "RELATORIO", 1, "10", 20, "UN", 300, "5405", "65"),  # repetida
        _mov(_chave(6, LOJA), "saida", "RELATORIO", 1, "10", 2, "UN", 20, "5411"),        # devolução ao fornecedor
        _mov(_chave(7, LOJA, "65"), "saida", "RELATORIO", 1, "30", 6, "KG", 120, "5102", "65"),
        _mov(_chave(8, LOJA, "65"), "saida", "RELATORIO", 1, "10", 1, "UN", 15, "5927"),  # perda
        _mov(_chave(9, LOJA), "saida", "RELATORIO", 1, "20", 4.7, "KG", 47, "5927"),     # perda no código de compra
    ]
    pq.write_table(pa.Table.from_pylist(linhas), tmp_path / "movimentos.parquet")
    pq.write_table(pa.Table.from_pylist([{"cnpj": LOJA, "codigo": "10", "unidade": "CX12",
                                          "fator": Decimal("12"), "competencia": date(2026, 1, 1)}]),
                   tmp_path / "conversoes.parquet")
    pares = [{"cnpj": LOJA, "casamento": "casado", "codigo_entrada": "10", "codigo_saida": "10", "fator": Decimal("12"),
              "como_casou": "mesmo código", "situacao_do_par": "não precisa", "confianca": "alta", "travas": "",
              "avisos": "unidade: CX12 × UN1"},
             {"cnpj": LOJA, "casamento": "casado", "codigo_entrada": "20", "codigo_saida": "10", "fator": Decimal("1"),
              "como_casou": "mesmo produto pelos dois revisores", "situacao_do_par": "aprovado", "confianca": "alta",
              "travas": "", "avisos": "unidade: KG1 × KG1"},
             {"cnpj": LOJA, "casamento": "casado", "codigo_entrada": "20", "codigo_saida": "30", "fator": Decimal("1"),
              "como_casou": "mesmo produto pelos dois revisores", "situacao_do_par": "aprovado", "confianca": "alta",
              "travas": "", "avisos": "unidade: KG1 × KG1"}]
    pq.write_table(pa.Table.from_pylist(pares), tmp_path / "formato.parquet")
    pq.write_table(pa.Table.from_pylist([{"chave": _chave(1), "codigo": "10", "valor": Decimal("228"),
                                          "bc_st": Decimal("300"), "valor_st": Decimal("12")}]),
                   tmp_path / "itens_do_relatorio.parquet")
    con = duckdb.connect()
    m.carregar_movimentos(con, str(tmp_path), "2026-01", "2026-01")
    m.carregar_pares(con, str(tmp_path / "formato.parquet"), str(tmp_path), [])
    con.execute("CREATE TABLE alvo (n INTEGER, grupo VARCHAR, cnpj VARCHAR, codigo VARCHAR)")
    con.execute(f"INSERT INTO alvo VALUES (1, 'teste', '{LOJA}', '10'), (2, 'teste', '{LOJA}', '30')")
    m.detalhar_entradas(con, str(tmp_path))
    return con


def test_natureza_pelo_cfop_e_pelo_modelo():
    con = duckdb.connect()
    casos = [("5405", "65", "venda_cupom"), ("5102", "55", "venda_nfe"), ("5152", "55", "transferencia"),
             ("5927", "55", "perda"), ("5411", "55", "devolucao"), ("5929", "55", "cupom_5929"), ("5949", "55", "fora"),
             ("5557", "55", "fora"), ("5905", "55", "outras"), ("1102", "55", "cfop_de_entrada")]
    for cfop, modelo, esperado in casos:
        assert con.execute(f"SELECT {m.sql_natureza(repr(cfop), repr(modelo))}").fetchone()[0] == esperado, cfop


def test_amostra_enche_a_cota_sem_repetir_codigo_e_revezando_filiais():
    candidatos = {"A": [("f1", "1"), ("f1", "2"), ("f1", "3"), ("f2", "1"), ("f2", "4")],
                  "B": [("f1", "1"), ("f2", "5")]}
    escolhidos = m.escolher(candidatos, {"A": 3, "B": 2})
    a = [c for g, c in escolhidos if g == "A"]
    assert a[:2] == [("f1", "1"), ("f2", "4")]                  # uma de cada filial antes de repetir filial
    assert len({c for _, c in escolhidos}) == len(escolhidos) == 5     # filial + código nunca se repete
    assert [c for g, c in escolhidos if g == "B"] == [("f2", "5")]     # o ("f1", "1") já foi do A
    assert a[-1] == ("f1", "3")                                         # a vaga que sobrou no B volta para o A


def test_amostra_passa_a_sobra_para_as_ultimas_situacoes():
    escolhidos = m.escolher({"A": [("f1", "1")], "B": [("f1", str(i)) for i in range(2, 9)]}, {"A": 3, "B": 2})
    assert len(escolhidos) == 5 and sum(g == "B" for g, _ in escolhidos) == 4


def test_compra_do_c170_vai_para_a_unidade_da_venda_e_a_do_relatorio_nao(base):
    linhas = dict(base.execute("SELECT registro, sum(q) FROM compra WHERE n = 1 AND compra = '10' GROUP BY 1").fetchall())
    assert linhas == {"C170": 24, "RELATORIO": 6}


def test_codigo_de_compra_de_dois_codigos_de_venda_e_dividido_pela_venda(base):
    # o 10 vendeu 40 (com a repetida, que só sai depois) + 1 de perda; o 30 vendeu 6: a compra do 20 se divide assim
    parte = dict(base.execute("SELECT venda, parte FROM par WHERE compra = '20'").fetchall())
    assert parte["10"] == pytest.approx(41 / 47) and parte["30"] == pytest.approx(6 / 47)
    assert base.execute("SELECT sum(q) FROM compra WHERE n = 2").fetchone()[0] == pytest.approx(10 * 6 / 47)


def test_devolucao_ao_fornecedor_abate_a_entrada_e_a_do_cliente_fica_na_saida(base, tmp_path):
    m.detalhar_saidas(base, str(tmp_path / "sem_partes"), "2026-01", "2026-01")
    dev = base.execute("SELECT dev_compra, dev_venda, cfops_compra, cfops_venda FROM b_dev WHERE n = 1").fetchone()
    assert dev == (2, 1, "5411", "1411")
    saida = base.execute("SELECT quantidade, repetidas, perda, devolucao FROM b_sai WHERE n = 1").fetchone()
    # a repetida sai; a perda conta, também a do código de compra (na parte que cabe ao 10); a devolução não
    assert saida[0] == pytest.approx(21 + 4.7 * 41 / 47) and saida[1] == 1
    assert saida[2] == pytest.approx(15 + 47 * 41 / 47) and saida[3] == 20


def test_st_vem_do_relatorio_de_entradas(base):
    assert base.execute("SELECT bcst_medio FROM b_ent WHERE n = 1").fetchone()[0] == pytest.approx(300 / 24)


def test_por_que_o_estoque_difere():
    linha = {"saldo_ficha": 10.0, "estoque_calculado": 12.0, "e_quantidade": 30.0, "s_repetidas": 2, "cnpj": LOJA,
             "abertura": 4.0, "f_abertura": 4.0,
             "codigo": "10", "pares": [{"compra": "20", "parte": 0.5}], "fator_difere": False}
    dif, motivo = m.diferenca(linha, set())
    assert dif == 2 and motivo == ("a Ficha 3 contou a linha repetida do relatório; par posterior à Ficha 3; "
                                   "compra dividida entre códigos (a Ficha 3 não divide)")
    assert m.diferenca({**linha, "estoque_calculado": 10.0}, set())[1] == "confere"
    assert m.diferenca({**linha, "abertura": None}, set())[1].startswith("a abertura da Ficha 3 não é o bloco H; ")
    assert m.diferenca({**linha, "saldo_ficha": None}, set())[1] == "fora da Ficha 3: sem saída com CST 60"


def test_venda_efetiva():
    vazio = {k: None for k in ("s_venda_cupom", "s_venda_nfe", "s_transferencia", "s_perda", "s_devolucao", "s_outras",
                               "s_fora")}
    assert m.venda_efetiva({**vazio, "s_venda_cupom": 1.0}) == "sim"
    assert m.venda_efetiva({**vazio, "s_perda": 3.0, "s_devolucao": 1.0}) == "não: perda, devolução"


def test_colunas_do_modelo_na_ordem_dele():
    titulos = [(c.faixa, c.titulo) for c in planilha.COLUNAS]
    modelo = [(planilha.ITEM, "RELEVÂNCIA Interestadual"), (planilha.ITEM, "RELEVÂNCIA"), (planilha.ITEM, "COD_ITEM"),
              (planilha.ITEM, "DESC. PRODUTO"), (planilha.ITEM, "Alíquota ICMS"), (planilha.ENTRADAS, "CNPJs"),
              (planilha.ENTRADAS, "NFs sem ST"), (planilha.SAIDAS, "NCM"), (planilha.SAIDAS, "Relação Base do ST / Venda"),
              (planilha.INTERNO, "Ressarcimento"), (planilha.INTERESTADUAL, "ICMS Próprio"),
              (planilha.TOTAL, "Ressarcimento Ajustado Líquido - Enq 2"), (planilha.ESTOQUE_INICIAL, "Unidade"),
              (planilha.ESTOQUE_FINAL, "Não-participante")]
    posicoes = [titulos.index(t) for t in modelo]
    assert posicoes == sorted(posicoes)
    assert sum(1 for c in planilha.COLUNAS if c.faixa == planilha.ENTRADAS) == 24
    assert sum(1 for c in planilha.COLUNAS if c.faixa == planilha.SAIDAS) == 21


def test_planilha_com_o_topo_e_os_titulos_do_modelo(tmp_path):
    import openpyxl

    linha = {c.campo: None for c in planilha.COLUNAS if c.campo}
    linha.update({"n": 1, "grupo": m.SITUACOES[0].nome, "cnpj": LOJA, "codigo": "10", "e_quantidade": Decimal("24"),
                  "e_data_min": date(2026, 1, 10), "aliquota": Decimal("18"), "f_saldo": 5.0, "f_estouro": 2.0,
                  "ficou_negativo": False, "nao_participante": False, "unidades_diversas": "Não", "relevancia": 0.0021,
                  "saldo_ficha": 3.0})
    prova = {"c100": [("C100 de saída", "0 (própria)", "a própria filial", "65", 3, 10.0)],
             "cadeia": [(True, True, True, 3, 5, 10.0)], "devolucao": [(True, 1, 2.0)],
             "natureza": [("venda_cupom", 1, 10.0)], "situacao": [("só entrada", 1, 0, 0, 0, 0, 1)]}
    destino = tmp_path / "amostra.xlsx"
    planilha.gravar_planilha(str(destino), [linha], m.SITUACOES, prova, "empresa NN", "00.000.000", "2026-01", "2026-08")
    aba = openpyxl.load_workbook(destino)["Dados"]
    titulos = [c.value for c in aba[13]]
    assert aba["C3"].value == "empresa NN" and aba["C8"].value == "PERÍODO ANALISADO: 01/01/2026 a 31/08/2026"
    assert titulos[:len(planilha.COLUNAS)] == [c.titulo for c in planilha.COLUNAS]
    dados = {(c.faixa, c.titulo): v.value for c, v in zip(planilha.COLUNAS, aba[14])}
    assert dados[(planilha.ENTRADAS, "Quantidade")] == 24 and dados[(planilha.SAIDAS, "Quantidade")] is None
    assert dados[(planilha.ITEM, "Alíquota ICMS")] == pytest.approx(0.18)
    estoque_final = [v.value for c, v in zip(planilha.COLUNAS, aba[14]) if c.faixa == planilha.ESTOQUE_FINAL]
    assert estoque_final == [None, 5, 3, "Sim", "Não", "Não", "Não"]   # Ajustado 5, Real 5 − 2 de estouro
    # a cara do modelo: título e faixas mesclados, Arial 10 com borda, só o cabeçalho parado
    mescladas = {str(r) for r in aba.merged_cells.ranges}
    assert {"A1:K1", "C3:K4", "A12:E12", "F12:G12", "H12:K12"} <= mescladas
    assert aba.freeze_panes == "A14" and aba.sheet_view.showGridLines is False
    assert aba["D14"].font.name == "Arial" and aba["D14"].font.sz == 10 and aba["D14"].border.left.style == "thin"


def test_titulo_longo_ganha_linhas_e_faixas_se_juntam():
    assert planilha.linhas_do_titulo("CST ICMS\nCSOSN", 9) == 2
    assert planilha.linhas_do_titulo("Valor Unitário do ICMS - Mínimo", 12) == 4
    assert max(planilha.linhas_do_titulo(c.titulo, c.largura) for c in planilha.COLUNAS) <= 4
    assert planilha.faixas()[:3] == [(planilha.CONTROLE, 0, 4), (planilha.FILIAL, 5, 6), (planilha.ITEM, 7, 10)]


def test_candidato_sabe_se_esta_na_ficha_e_se_o_par_trouxe_compra(base, tmp_path):
    pq.write_table(pa.Table.from_pylist([
        {"cnpj": LOJA, "codigo": c, "descricao": f"PRODUTO {c}", "codigo_barras": "7891234567895", "ncm": "22021000",
         "cest": "0300700", "unidade": "UN", "aliq_icms": Decimal("18"), "competencia": date(2026, 1, 1)}
        for c in ("10", "20", "30")]), tmp_path / "itens.parquet")
    razao = tmp_path / "razao"
    razao.mkdir()
    pq.write_table(pa.Table.from_pylist([{"cnpj": LOJA, "codigo": "10", "enquadramento": 2, "ressarcimento": Decimal("1"),
                                          "complemento": Decimal("0"), "credito_operacao_propria": Decimal("0")}]),
                   razao / "ficha3.parquet")
    pq.write_table(pa.Table.from_pylist([{"cnpj": LOJA, "codigo": "10", "ficou_negativo": False}]), razao / "fichas.parquet")
    pq.write_table(pa.Table.from_pylist([{"c00": LOJA, "c01": "10", "c07": "não precisa: compra e venda no mesmo código"},
                                         {"c00": LOJA, "c01": "30", "c07": "fora do v5 — saída sem entrada"}]),
                   tmp_path / "dados.parquet")
    m.montar_candidatos(base, str(tmp_path / "dados.parquet"), str(tmp_path), str(razao))
    linhas = {r[0]: r[1:] for r in base.execute(
        "SELECT codigo, na_ficha, compra_par, situacao, ressarc_2 FROM candidato ORDER BY codigo").fetchall()}
    assert linhas["10"] == (True, 100, "não precisa: compra e venda no mesmo código", 1)
    assert linhas["30"] == (False, 100, "saída sem entrada", 0)


def _par(compra: str, decisao: str = "aprovado", de_fora: bool = False) -> dict:
    return {"compra": compra, "parte": 1.0, "decisao": decisao, "como": "", "travas": "", "fator_max": 1.0,
            "de_fora": de_fora}


def _linha(pares=(), entrada=0.0, propria=0.0, saida=0.0, abertura=None, anterior=None, anterior_propria=None) -> dict:
    return {"codigo": "10", "pares": list(pares), "e_quantidade": entrada, "e_quantidade_propria": propria,
            "s_quantidade": saida, "abertura": abertura, "compra_anterior": anterior,
            "compra_anterior_propria": anterior_propria}


def test_situacao_sai_do_que_a_linha_mostra_e_nao_do_v13():
    # o caso do folhado: o v13 dizia "sem par: saída sem entrada", mas a compra do par aprovado já estava somada
    assert m.situacao_no_depara(_linha([_par("20")], entrada=5, saida=3)) == "Par aprovado: entrada e saída"
    assert m.situacao_no_depara(_linha([_par("20"), _par("21", "sugestão")], entrada=5, saida=3)) == \
        "Par aprovado + sugerido: entrada e saída"
    assert m.situacao_no_depara(_linha(entrada=5, propria=5, saida=3)) == "Mesmo código: entrada e saída"
    assert m.situacao_no_depara(_linha(entrada=5, propria=5)) == "Mesmo código: só entrada"
    assert m.situacao_no_depara(_linha(saida=3, anterior=date(2025, 11, 4), anterior_propria=date(2025, 11, 4))) == \
        "Mesmo código: só saída, última compra em 11/2025"
    assert m.situacao_no_depara(_linha(saida=3, abertura=8)) == "Sem par: só saída, com estoque inicial"
    assert m.situacao_no_depara(_linha(saida=3)) == "Sem par: saída sem entrada"
    assert m.situacao_no_depara(_linha([_par("20", "recusado")], saida=3)) == "Par recusado: saída sem entrada"
    assert m.situacao_no_depara(_linha([_par("20", de_fora=True)], saida=3)) == \
        "Par com a compra em outra filial: saída sem entrada"
    assert m.situacao_no_depara(_linha()) == "Sem par: sem movimento"


def test_uma_descricao_por_linha():
    # com par, a da saída, mesmo que outra seja mais longa; sem par, a mais completa
    assert m.descricao_do_item(True, "SALGADO GDE ASSADO  80G", ["FOLHADO FGO C/AZEIT.QUALY (PAD) 100G"]) == \
        "SALGADO GDE ASSADO 80G"
    assert m.descricao_do_item(False, "CHOC SUFLAIR 80G", ["CHOC SUFLAIR 80G", "CHOC.NESTLE SUFLAIR 80G AO LEITE", None]) \
        == "CHOC.NESTLE SUFLAIR 80G AO LEITE"
    assert m.descricao_do_item(True, None, ["PAO KG", "PAO FRANCES KG"]) == "PAO FRANCES KG"
    assert m.mais_completa(["LEITE  UHT 1L", "LEITE UHT 1L", ""]) == "LEITE UHT 1L"
    assert m.mais_completa([None, " "]) is None


def test_descricao_do_codigo_de_compra_so_no_par_que_falta_validar():
    nomes = {"20": "FOLHADO FGO 100G", "21": "QUICHE 100G"}.get
    assert m.par_a_validar([_par("20"), _par("21", "sugestão")], nomes) == "QUICHE 100G"
    assert m.par_a_validar([_par("20", "pendente"), _par("21", "recusado")], nomes) == \
        "20: FOLHADO FGO 100G | 21: QUICHE 100G"
    assert m.par_a_validar([_par("20")], nomes) == ""


def test_ultima_compra_antes_do_periodo_pelo_c170(base, tmp_path):
    import json

    partes = tmp_path / "partes"
    partes.mkdir()

    def parte(competencia: str, itens: list[tuple[str, str, str]]) -> None:
        nome = f"{LOJA}-{competencia}.parquet"
        pq.write_table(pa.Table.from_pylist([{"DT_DOC": d, "COD_ITEM": c, "CFOP": f} for d, c, f in itens]), partes / nome)
        (partes / f"{nome}.json").write_text(json.dumps({
            "arquivo": nome, "caminho": nome, "origem": 3, "tamanho": 1, "modificado": 1.0, "parte": nome, "cnpj": LOJA,
            "competencia": competencia}), encoding="utf-8")

    parte("2025-11", [("15112025", "10", "1403"), ("20122025", "20", "1.102"), ("26122025", "10", "1411")])
    parte("2026-01", [("10012026", "10", "1403")])   # já é o período: fica de fora
    m.ultima_compra_anterior(base, str(partes), "2026-01")
    compras = {n: (p, q) for n, p, q in base.execute("SELECT * FROM compra_anterior").fetchall()}
    # a devolução do cliente (1411) não é compra; o código 20 é o de compra dos dois
    assert compras == {1: (date(2025, 11, 15), date(2025, 12, 20)), 2: (None, date(2025, 12, 20))}
    assert m.mes_anterior("2026-01") == "2025-12" and m.mes_anterior("2026-08") == "2026-07"
