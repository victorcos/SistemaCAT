"""Amostra no modelo "consolidado por produto", com movimentos sintéticos.

Guarda o que `tools/modelo_consolidado.py` promete: a natureza da saída sai do CFOP e do modelo; a amostra enche as
cotas sem repetir código e revezando filiais; a compra do C170 vai para a unidade da venda e a do relatório não (ele já
conta unidade); o código de compra que abastece dois de venda é dividido pela venda; a devolução ao fornecedor abate a
entrada e a do cliente fica na saída; e a planilha mantém as colunas do modelo na ordem dele.
"""
from __future__ import annotations

from collections import Counter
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
    return _base(tmp_path)


def _base(tmp_path, extras: list[dict] = (), alvos: list[tuple] = ()):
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
        *extras,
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
    for alvo in alvos:
        con.execute("INSERT INTO alvo VALUES (?, ?, ?, ?)", alvo)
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
    assert {"A1:K1", "C3:K4", "A12:E12", "F12:G12", "H12:M12"} <= mescladas
    assert aba.freeze_panes == "A14" and aba.sheet_view.showGridLines is False
    assert aba["D14"].font.name == "Arial" and aba["D14"].font.sz == 10 and aba["D14"].border.left.style == "thin"


def test_titulo_longo_ganha_linhas_e_faixas_se_juntam():
    assert planilha.linhas_do_titulo("CST ICMS\nCSOSN", 9) == 2
    assert planilha.linhas_do_titulo("Valor Unitário do ICMS - Mínimo", 12) == 4
    assert max(planilha.linhas_do_titulo(c.titulo, c.largura) for c in planilha.COLUNAS) <= 4
    assert planilha.faixas()[:3] == [(planilha.CONTROLE, 0, 4), (planilha.FILIAL, 5, 6), (planilha.ITEM, 7, 12)]


def _candidatos(base, tmp_path) -> None:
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


def test_candidato_sabe_se_esta_na_ficha_e_se_o_par_trouxe_compra(base, tmp_path):
    _candidatos(base, tmp_path)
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


def test_versao_completa_leva_todo_item_na_primeira_situacao_que_se_encaixa(base, tmp_path):
    _candidatos(base, tmp_path)
    base.execute("DROP TABLE alvo")
    quantos = m.todos_os_itens(base)
    # o 10 tem a linha repetida da loja (é a 2ª situação da lista); o 30 não está na Ficha 3 nem tem compra própria
    assert base.execute("SELECT n, grupo, codigo FROM alvo ORDER BY n").fetchall() == [
        (1, "Linha repetida no relatório de saída", "10"), (2, m.DEMAIS, "30")]
    assert quantos == {"Linha repetida no relatório de saída": 1, m.DEMAIS: 1}


def test_regra_de_st_e_a_da_serie_do_de_para():
    con = duckdb.connect()

    def st(cst: str, cfop: str) -> tuple[bool, bool]:
        return con.execute(f"SELECT {m.SQL_CST_ST.format(cst=repr(cst))}, "
                           f"{m.SQL_CFOP_ST.format(cfop=repr(cfop))}").fetchone()

    assert st("060", "5405") == (True, True)
    assert st("000", "5.405") == (False, True)     # o 5405 com CST 00: ST só pelo CFOP
    assert st("500", "5102") == (True, False)      # CSOSN do Simples
    assert st("020", "1102") == (False, False)
    assert st("010", "1652") == (True, True)       # combustível


def test_st_de_cada_lado_vem_da_saida_que_conta(base, tmp_path):
    m.detalhar_saidas(base, str(tmp_path / "sem_partes"), "2026-01", "2026-01")
    # o 10 compra 1403/060 e vende 5405/060; o 30 só tem a compra do par (1403) e vende 5102 com CST 060
    assert base.execute("SELECT n, st_cst, st_cfop FROM b_ent ORDER BY n").fetchall() == [(1, True, True), (2, True, True)]
    assert base.execute("SELECT n, st_cst, st_cfop FROM b_sai ORDER BY n").fetchall() == [(1, True, True),
                                                                                         (2, True, False)]


def test_saida_filial_por_filial_nao_mistura_filiais(tmp_path):
    # outra loja vende o mesmo código 10, sem o de-para da primeira (o 20 não abastece nada nela)
    outra = "11222333000262"
    extras = [{**_mov(_chave(11, outra, "65"), "saida", "RELATORIO", 1, "10", 7, "UN", 70, "5405", "65"),
               "cnpj": outra, "descricao_relatorio": "PRODUTO 10 DA OUTRA"},
              {**_mov(_chave(12, outra), "saida", "RELATORIO", 1, "20", 3, "KG", 30, "5927"), "cnpj": outra}]
    con = _base(tmp_path, extras, [(3, "teste", outra, "10")])
    m.detalhar_saidas(con, str(tmp_path / "sem_partes"), "2026-01", "2026-01")
    saida = dict(con.execute("SELECT n, quantidade FROM b_sai").fetchall())
    assert saida[1] == pytest.approx(21 + 4.7 * 41 / 47) and saida[3] == 7     # a perda do 20 da outra não entra
    assert con.execute("SELECT descricao FROM desc_sai WHERE n = 3").fetchall() == [("PRODUTO 10 DA OUTRA",)]
    assert {t for (t,) in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()} >= {"b_sai", "b_dev", "desc_sai"}
    assert not {"crua", "linha_sai"} & {t for (t,) in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}


def test_st_do_lado_se_decide_pelo_cfop():
    assert m.st_do_lado(False, True, True) is None          # sem movimento no lado: vazio
    assert m.st_do_lado(True, True, True) == "Sim"
    assert m.st_do_lado(True, False, True) == "Sim, só pelo CFOP"   # o 5405 com CST 00
    assert m.st_do_lado(True, False, False, True) == "Sim, pela base do ST"
    assert m.st_do_lado(True, True, False, True) == "Sim, pela base do ST"
    # a venda 5102 com CST 60 (e ICMS próprio destacado): o CST sozinho não faz o lado ter ST (20/12/2026)
    assert m.st_do_lado(True, True, False) == "Não, só o CST"
    assert m.st_do_lado(True, None, None) == "Não"


def test_filtro_de_st():
    def linha(entrada, saida):
        return {"st_entrada": entrada, "st_saida": saida}

    # fica: ST em algum lado com movimento
    assert m.motivo_sem_st(linha("Sim", "Não")) is None
    assert m.motivo_sem_st(linha("Não", "Sim, só pelo CFOP")) is None
    assert m.motivo_sem_st(linha("Sim, pela base do ST", None)) is None
    assert m.motivo_sem_st(linha(None, "Sim")) is None
    assert m.motivo_sem_st(linha("Sim", "Não, só o CST")) is None
    # sai: os três pedidos, e a linha sem movimento nenhum
    assert m.motivo_sem_st(linha("Não", "Não")) == "entrada e saída sem ST"
    assert m.motivo_sem_st(linha("Não, só o CST", "Não")) == "entrada e saída sem ST"
    assert m.motivo_sem_st(linha("Não", None)) == "só entrada, sem ST na entrada"
    assert m.motivo_sem_st(linha(None, "Não")) == "só saída, sem ST na saída"
    # o exemplo da linha 655 da amostra: só saída, 5102 com CST 60
    assert m.motivo_sem_st(linha(None, "Não, só o CST")) == "só saída, sem ST na saída"
    assert m.motivo_sem_st(linha(None, None)) == "sem entrada nem saída no período"
    ficam, fora = m.so_com_st([{"n": 7, **linha("Sim", "Sim")}, {"n": 8, **linha("Não", "Não")},
                               {"n": 9, **linha(None, "Sim")}])
    assert [x["n"] for x in ficam] == [1, 2] and fora == {"entrada e saída sem ST": 1}


def test_conta_guardada_recebe_a_regra_de_hoje():
    def linha(n, cst_saida, cfop_saida):
        return {"n": n, "e_quantidade": None, "e_st_cst": None, "e_st_cfop": None, "e_st_base": None,
                "s_quantidade": 4.0, "s_st_cst": cst_saida, "s_st_cfop": cfop_saida,
                "st_entrada": None, "st_saida": "Sim"}     # marcada pela regra antiga (o CST bastava)

    # o completo de 18/12 já tinha tirado 5; a venda 5102 com CST 60 sai agora e soma a elas
    ficam, fora = m.filtrar_guardadas([linha(1, True, True), linha(2, True, False)],
                                      Counter({"só saída, sem ST na saída": 5}))
    assert [(x["n"], x["st_saida"]) for x in ficam] == [(1, "Sim")]
    assert fora == {"só saída, sem ST na saída": 6}
    # a amostra guardada antes das marcas de ST não tem como ser filtrada: sai como está
    antiga = [{"n": 1, "e_quantidade": 3.0, "s_quantidade": 0}]
    assert m.filtrar_guardadas(antiga, None) == (antiga, None)


def test_planilha_completa_escrita_linha_a_linha(tmp_path):
    import openpyxl

    def linha(n, grupo, codigo):
        x = {c.campo: None for c in planilha.COLUNAS if c.campo}
        x.update({"n": n, "grupo": grupo, "cnpj": LOJA, "codigo": codigo, "st_entrada": "Sim", "st_saida": "Não",
                  "e_quantidade": 3.0, "nao_participante": False, "unidades_diversas": "Não"})
        return x

    linhas = [linha(1, m.SITUACOES[0].nome, "10"), linha(2, m.DEMAIS, "30")]
    prova = {"c100": [], "cadeia": [], "devolucao": [], "natureza": [], "situacao": []}
    fora = {"entrada e saída sem ST": 5, "só saída, sem ST na saída": 2}
    destino = tmp_path / "completo.xlsx"
    situacoes = (*m.SITUACOES, m.Situacao(m.DEMAIS, 0, "", ""))
    planilha.gravar_planilha(str(destino), linhas, situacoes, prova, "empresa NN", "", "2026-01", "2026-08",
                             fora=fora, memoria_constante=True)
    livro = openpyxl.load_workbook(destino)
    aba = livro["Dados"]
    assert aba["A1"].value == "CAT 42 - Ressarcimento consolidado por produto (completo, itens com ST)"
    assert aba["A12"].value == "Controle" and aba["B13"].value == "SITUAÇÃO"
    assert "7 sem ST ficaram de fora" in aba["C11"].value
    titulos = [c.value for c in aba[13]]
    assert [aba.cell(15, titulos.index(t) + 1).value for t in ("COD_ITEM", "ST na entrada", "ST na saída")] == \
        ["30", "Sim", "Não"]
    assert {"A1:K1", "C3:K4", "A12:E12"} <= {str(r) for r in aba.merged_cells.ranges}
    assert [r[0].value for r in livro["Situações"].iter_rows(min_row=2)][-1] == m.DEMAIS
    leia = [r[0].value for r in livro["Leia-me"].iter_rows()]
    assert "    entrada e saída sem ST: 5" in leia and "    só entrada, sem ST na entrada: 0" in leia

    # a amostra também passa pelo filtro, e continua amostra
    destino = tmp_path / "amostra.xlsx"
    planilha.gravar_planilha(str(destino), linhas[:1], m.SITUACOES, prova, "empresa NN", "", "2026-01", "2026-08",
                             fora=fora, completo=False)
    livro = openpyxl.load_workbook(destino)
    aba = livro["Dados"]
    assert aba["A1"].value == "CAT 42 - Ressarcimento consolidado por produto (amostra, itens com ST)"
    assert aba["A12"].value == "Amostra" and aba["B13"].value == "SITUAÇÃO NA AMOSTRA"
    assert "7 sem ST ficaram de fora" in aba["C11"].value
    leia = [r[0].value for r in livro["Leia-me"].iter_rows()]
    assert leia[0].endswith("SÓ OS ITENS QUE VÃO PARA A CAT") and "    entrada e saída sem ST: 5" in leia
