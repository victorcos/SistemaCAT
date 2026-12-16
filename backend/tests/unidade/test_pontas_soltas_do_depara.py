"""O que faltava no de-para com fator: os itens com CFOP de ST e a outra ponta das compras sem venda."""
import duckdb
import pytest

from cat.aplicacao.casos_de_uso.depara_do_trabalho import ENTRADA_SEM_SAIDA
from tools import depara_formato_do_sistema as sistema
from tools import fator_conversao_por_filial as fator
from tools import item_provavel as provavel
from tools import pontas_soltas_provaveis as pontas

A, B = "11111111000111", "11111111000222"


@pytest.fixture
def execucao(tmp_path):
    con = duckdb.connect(str(tmp_path / "relatorio_v5.duckdb"))
    con.execute("CREATE TABLE base (cnpj VARCHAR, codigo VARCHAR, operacao VARCHAR, cfop VARCHAR, cst_icms VARCHAR, "
                "data DATE, valor DOUBLE, qtd DOUBLE, devolucao BOOLEAN)")
    con.executemany("INSERT INTO base VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [
        (A, "10", "saida", "5405", "60", "2026-01-05", 10, 1, False),       # já está no de-para
        (A, "70", "saida", "5405", "00", "2026-01-05", 10, 1, False),       # CFOP de ST com CST 00
        (A, "70", "saida", "5405", "00", "2026-03-31", 10, 1, False),
        (A, "70", "saida", "5102", "00", "2026-04-01", 10, 1, False),       # saiu da ST em abril
        (A, "80", "saida", "5102", "00", "2026-01-05", 10, 1, False),       # nunca foi de ST
        (A, "81", "saida", "5411", "00", "2026-01-05", 10, 1, True),        # devolução não é venda
        (A, "82", "entrada", "1403", "090", "2026-01-05", 10, 1, False),
        (A, "71", "saida", "5405", "00", "2026-02-05", 10, 1, False),
        (A, "72", "saida", "5405", "00", "2026-02-05", 10, 1, False)])
    nomes = "quantidade DOUBLE, valor DOUBLE, unit_min DOUBLE, unit_max DOUBLE"
    for t in ("sai", "ent"):
        con.execute(f"CREATE TABLE {t} (cnpj VARCHAR, codigo VARCHAR, descricao VARCHAR, unidades VARCHAR[], "
                    f"conversoes VARCHAR[], ncms VARCHAR[], {nomes})")
    for codigo in ("70", "71", "72"):
        con.execute("INSERT INTO sai VALUES (?, ?, 'PAPEL X', ['UN1'], [], ['48181000'], 3, 30, 9, 11)", [A, codigo])
    con.execute("INSERT INTO ent VALUES (?, '70', 'PAPEL X', ['UN1'], ['CX8 x8'], ['48181000'], 8, 48, 6, 6)", [A])
    con.execute("CREATE TABLE estoque (cnpj VARCHAR, codigo VARCHAR, quantidade DOUBLE)")
    con.execute("INSERT INTO estoque VALUES (?, '71', 5)", [A])
    con.close()
    con = duckdb.connect()
    con.execute("CREATE TABLE universo (cnpj VARCHAR, codigo VARCHAR, de_onde VARCHAR, situacao VARCHAR)")
    con.execute("INSERT INTO universo VALUES (?, '10', 'COD_ITEM', 'x')", [A])
    con.execute("CREATE TABLE linha (cnpj VARCHAR, codigo VARCHAR, na_janela BOOLEAN)")
    con.execute("INSERT INTO linha VALUES (?, '70', true), (?, '72', true)", [A, B])
    con.execute(f"ATTACH '{(tmp_path / 'relatorio_v5.duckdb').as_posix()}' AS v5 (READ_ONLY)")
    fator.incluir_cfop_de_st(con)
    con.execute("DETACH v5")
    return con, str(tmp_path)


def test_entra_o_que_vendeu_com_cfop_de_st_e_estava_fora(execucao):
    con, _ = execucao
    assert con.execute("SELECT codigo, cfops, csts, de, ate, valor FROM cfop_de_st ORDER BY 1").fetchall() == [
        ("70", "5405", "00", "2026-01", "2026-03", 20), ("71", "5405", "00", "2026-02", "2026-02", 10),
        ("72", "5405", "00", "2026-02", "2026-02", 10)]
    # o fator deles também é conferido, então entram no universo
    assert con.execute("SELECT count(*) FROM universo WHERE de_onde = 'venda com CFOP de ST'").fetchone()[0] == 3


def test_item_com_cfop_de_st_vem_com_as_colunas_do_depara_e_o_motivo(execucao):
    con, pasta = execucao
    itens = {d["codigo"]: d for d in sistema.itens_com_cfop_de_st(con, pasta, "v13")}
    assert itens["70"]["situacao"] == "não precisa: compra e venda no mesmo código"
    assert (itens["70"]["entrou"], itens["70"]["saiu"], itens["70"]["s_medio"]) == (8, 3, 10)
    assert itens["70"]["aviso"] == "não estava no de-para v13: venda com CFOP 5405 e CST 00 de 01/2026 a 03/2026"
    assert itens["71"]["situacao"] == "não precisa: saída coberta pelo estoque inicial"
    assert itens["71"]["aviso"].endswith("em 02/2026")
    assert (itens["72"]["situacao"], itens["72"]["outras_filiais"]) == ("sem par: saída sem entrada", 1)


def test_so_procura_par_para_o_que_o_periodo_nao_explica():
    assert pontas.precisa_de_par("2026-05", None, False)
    assert pontas.precisa_de_par("2026-05", "2025-12", False)           # voltou a comprar depois da última venda
    assert not pontas.precisa_de_par("2025-10", "2025-11", False)       # comprou e vendeu ainda em 2025
    assert not pontas.precisa_de_par(None, None, False)                 # só estoque inicial
    assert not pontas.precisa_de_par("2026-05", None, True)             # uso e consumo


def test_compra_propria_do_codigo_de_venda_tira_a_confianca_alta():
    par = {"classe": "mesma", "mesmo_ean": False, "pacote": False, "medidas": "—", "mesmo_capitulo": True}
    assert pontas.nivel(par, 1.5, False, "", 0.0) == provavel.ALTA
    assert pontas.nivel(par, 1.5, False, "", 1.1) == provavel.MEDIA
    assert pontas.nivel(par, 1.5, True, "", 1.1) == provavel.ALTA       # o analista já aprovou este par
    assert pontas.nivel(par, 30.0, True, "", 0.0) == provavel.MEDIA     # mas o preço não fecha
    assert pontas.nivel(par, 30.0, False, "", 0.0) == provavel.BAIXA


def _dados(aprovados=frozenset()):
    def solta(codigo, descricao, q, custo):
        return {"cnpj": A, "casamento": ENTRADA_SEM_SAIDA, "codigo_entrada": codigo, "descricao_entrada": descricao,
                "ncm_entrada": "16024900", "quantidade_entrada": q, "estoque_entrada": None, "fator": 5,
                "valor_min_entrada": custo, "valor_medio_entrada": custo, "valor_max_entrada": custo, "avisos": "unidade: KG5 × KG1"}

    def venda(codigo, descricao, cnpj=A):
        return {"cnpj": cnpj, "cod": codigo, "descr": descricao, "ncm": "16024900", "ean": None, "nota": None, "unid": "KG1",
                "qtd": 50.0, "valor": 1500.0, "menor": 29.0, "maior": 31.0, "ultima": "2026-08", "na_janela": True}

    vendas = [venda("21", "PRESUNTO BOM SADIA FAT.KG"), venda("22", "PRESUNTO BOM SEARA FAT.KG"), venda("91", "CRUDO TIPO PARMA KG"),
              venda("31", "SALAME ITALIANO SADIA FAT.KG", B)]
    return {"soltas": [solta("20", "PRESUNTO BOM SADIA PECA KG", 100, 20.0), solta("30", "SALAME ITALIANO SADIA PECA KG", 10, 20.0),
                       solta("90", "PERNIL CURADO KG", 10, 20.0)],
            "aprovados": set(aprovados), "ultima_compra": {(A, c): "2026-05" for c in ("20", "30", "90")}, "ultima_saida": {},
            "cad": [(v["cnpj"], v["cod"], v["descr"], None) for v in vendas], "unidade": {(A, c): "KG1" for c in ("20", "30", "90")},
            "vendas": vendas, "comprado": {}, "no_depara": {(A, "21")}, "f0220": {}}


def test_a_venda_provavel_e_da_mesma_filial_e_da_mesma_marca():
    achadas, contagem = pontas.vendas_provaveis(_dados())
    assert [c["cod"] for c in achadas[(A, "20")]] == ["21"]
    assert achadas[(A, "20")][0]["confianca"] == provavel.ALTA
    assert achadas[(A, "30")] == []                                     # só a outra filial vende o fatiado
    assert (contagem[provavel.ALTA], contagem["sem candidato"]) == (1, 2)


def test_o_par_aprovado_em_outra_filial_vale_mesmo_sem_descricao_parecida():
    achadas, _ = pontas.vendas_provaveis(_dados({("90", "91")}))
    c = achadas[(A, "90")][0]
    assert (c["cod"], c["como"], c["confianca"]) == ("91", pontas.JA_APROVADO, provavel.ALTA)


def test_a_sugestao_sai_pendente_no_leiaute_com_ean_e_validacao():
    d = _dados()
    achadas, _ = pontas.vendas_provaveis(d)
    linha, = pontas.linhas_da_entrada(d, achadas, {(A, "20"): "7893000446366"}, {})
    assert (linha["codigo_entrada"], linha["codigo_saida"], float(linha["fator"])) == ("20", "21", 5)
    assert linha["situacao_do_par"] == sistema.PENDENTE and linha["decidido_por"] == pontas.SUGERIDO_POR
    assert linha["ean_entrada"] == "7893000446366"
    assert linha["explicacao"] == (
        "1 unidade da nota vira 5 de venda (5 pela unidade da nota × 1 entre os códigos): compra e venda em KG; "
        "preço de venda é 1,50x o custo")
    titulos = [c.titulo for c in pontas.COLUNAS]
    assert titulos.count("EAN") == 2 and titulos[-1] == "VALIDAÇÃO"


def test_calibre_diferente_e_outro_produto_e_o_marcador_da_balanca_nao():
    assert pontas.proximidade("AZEIT.VERDE X 16/20 KG", "AZEIT.VERDE X 16/20 (E) KG") == 0
    assert pontas.proximidade("AZEIT.VERDE X FAT.KG", "AZEIT.VERDE X 16/20 (E) KG") == 1
    assert pontas.proximidade("AZEIT.PRETA X 90/110 KG", "AZEIT.PRETA X 28/32 (E) KG") == 2
    par = {"classe": "mesma", "mesmo_ean": False, "pacote": False, "medidas": "—", "mesmo_capitulo": True}
    assert pontas.nivel(par, 1.5, False, "", 0.0, 1.0, 2) == provavel.BAIXA


def test_venda_pequena_demais_nao_explica_a_compra():
    par = {"classe": "mesma", "mesmo_ean": False, "pacote": False, "medidas": "—", "mesmo_capitulo": True}
    assert pontas.nivel(par, 1.5, False, "", 0.0, 0.02) == provavel.BAIXA
    assert pontas.nivel(par, 1.5, False, "", 0.0, 0.8) == provavel.ALTA
    assert pontas.nivel(par, 1.5, True, "", 0.0, 0.02) == provavel.ALTA     # par aprovado não depende disso


def test_codigo_de_insumo_da_loja():
    assert sistema.e_insumo("LING.CALABRESA X (ROT) KG") and sistema.e_insumo("MASSA PIZZA X(P.FRIOS)130G")
    assert sistema.e_insumo("MP MOLHO TARE L")
    assert not sistema.e_insumo("PRESUNTO X (E) KG") and not sistema.e_insumo("COMPOTA X 500G")


def test_so_a_categoria_igual_nao_liga_dois_produtos():
    cadastro = {str(n): f"BISC.RECH.MARCA{n} CHOCOLATE {n}G" for n in range(40)}
    cadastro |= {"900": "BISC.CHOCOTAL C&D (PAD) KG", "901": "LING.TOSCANA XIS (E) KG", "902": "LING.TOSCANA XIS 500G CEBOLA"}
    v = pontas.Vocabulario(cadastro)
    muitos = v.produtos_parecidos("BISC.RECH.MARCA1 80G CHOC.", "BISC.CHOCOTAL C&D (PAD) KG")
    assert muitos == 41 and not pontas.e_do_produto(muitos, "BISC.CHOCOTAL C&D (PAD) KG", 1.5)
    poucos = v.produtos_parecidos("LING.TOSCANA XIS 500G CEBOLA", "LING.TOSCANA XIS (E) KG")
    assert poucos == 2 and pontas.e_do_produto(poucos, "LING.TOSCANA XIS (E) KG", 1.5)
    assert v.produtos_parecidos("PAO DE MEL", "MORTADELA KG") is None and not pontas.e_do_produto(None, "X", 1.5)


def test_materia_prima_tem_nome_generico_mas_sai_pelo_custo():
    assert pontas.e_do_produto(43, "MP LINGUICA CALABRESA (PAD) KG", 0.92)
    assert not pontas.e_do_produto(43, "MP LINGUICA CALABRESA (PAD) KG", 1.9)
    assert not pontas.e_do_produto(43, "MP LINGUICA CALABRESA (PAD) KG", None)
    assert not pontas.e_do_produto(43, "LINGUICA CALABRESA (PAD) KG", 0.92)


def test_a_explicacao_fecha_com_o_fator_da_linha():
    assert pontas.explicar(2.0, 1.0, "por KG").startswith("1 unidade da nota vira 2 de venda (2 pela unidade da nota × 1 entre")
    assert pontas.explicar(1.0, 12.0, "caixa de 12") == "1 unidade da nota vira 12 de venda: caixa de 12"
    assert pontas.explicar(1.0, None, "falta o peso") == "falta o peso"
