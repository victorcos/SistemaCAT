"""Fator de conversão por CNPJ: o julgamento da nota, o fator do par e a planilha de ponta a ponta."""
import json

import duckdb
import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tools import fator_conversao_por_filial as fator


def test_partir_unidade():
    assert fator.partir_unidade("CX12") == ("CX", 12.0)
    assert fator.partir_unidade("KG4.5") == ("KG", 4.5)
    assert fator.partir_unidade("L 1") == ("L", 1.0)
    assert fator.partir_unidade("UN") == ("UN", None)
    assert fator.partir_unidade(None) == ("", None)


def test_medida_de_venda_trata_caixa_como_unidade():
    assert fator.medida_de_venda("KG1") == "KG"
    assert fator.medida_de_venda("CX12") == "UN"
    assert fator.medida_de_venda("LI1") == "L"
    # sem cadastro, o fim da descrição diz que é pesado
    assert fator.medida_de_venda(None, "SALAME X FAT(FRIOS)KG") == "KG"
    assert fator.medida_de_venda(None, "SALAME X 100G") == "UN"


def test_conteudo_da_descricao():
    assert fator.conteudo("PRESUNTO COZ.FAT.180G", "KG") == pytest.approx(0.18)
    assert fator.conteudo("MIST.P/BRIOCHE (PAD) 2KG", "KG") == 2
    assert fator.conteudo("LEITE 1L INTEGRAL", "L") == 1
    assert fator.conteudo("SALAME KG", "KG") is None


# ---- o julgamento da nota ------------------------------------------------------------------------
CANDIDATOS = {1.0: "lançada por unidade", 6.0: "0220 do produto", 12.0: "0220 do produto", 24.0: "arquivo de fator do cliente"}


def test_caixa_lancada_como_unidade():
    veredito, f, motivo = fator.julgar(84.5, 1, 14.5, 13.3, CANDIDATOS)
    assert (veredito, f) == (fator.ERRADO, 6.0)
    assert "0220 do produto" in motivo


def test_unidade_lancada_como_caixa():
    assert fator.julgar(35.89, 12, 35.88, 38.89, CANDIDATOS)[:2] == (fator.ERRADO, 1.0)


def test_o_preco_de_venda_vale_mais_que_a_rede():
    """Se a maioria das filiais lançou a caixa como unidade, é a rede que está errada."""
    candidatos = {1.0: "lançada por unidade", 10.0: "0220 do produto"}
    veredito, f, _ = fator.julgar(99.75, 10, 104.37, 10.22, candidatos)
    assert (veredito, f) == (fator.OK, None)
    # e a nota da maioria, que bate com a rede mas custa 10x o preço, é a que está errada
    assert fator.julgar(104.37, 1, 104.37, 10.22, candidatos)[:2] == (fator.ERRADO, 10.0)
    # 2x o preço pode ser liquidação: confere-se
    assert fator.julgar(20.4, 1, 20.4, 10.22, {1.0: "un", 2.0: "0220"})[:2] == (fator.CONFERIR, 2.0)


def test_descricao_da_nota_que_confirma_o_declarado_pede_conferencia():
    veredito, f, motivo = fator.julgar(184.32, 12, 8.11, 10.3, CANDIDATOS, "SABONETE LUX REFIL 12X900ML")
    assert (veredito, f) == (fator.CONFERIR, 24.0)
    assert "a descrição da nota diz 12" in motivo


def test_o_xml_da_propria_nota_desempata():
    assert fator.julgar(184.32, 12, 8.11, 10.3, CANDIDATOS, "LUX 12X900ML", 24)[:2] == (fator.ERRADO, 24.0)
    veredito, _, motivo = fator.julgar(184.32, 12, 8.11, 10.3, CANDIDATOS, None, 12)
    assert veredito == fator.CONFERIR and "o XML desta nota diz 12" in motivo


def test_fator_que_nenhuma_fonte_traz_e_calculado_pelo_custo():
    veredito, f, motivo = fator.julgar(57.2, 20, 14.3, 15.5, {1.0: "un", 20.0: "0220"})
    assert (veredito, f) == (fator.CONFERIR, 4.0)
    assert "calculado pelo custo" in motivo
    # item pesado varia de preço: não se calcula fator por isso
    assert fator.julgar(8.0, 1, 4.0, 5.0, {1.0: "un"}, medida="KG")[0] == fator.PRECO


def test_item_de_uma_unidade_so_e_sem_venda_nao_tem_o_que_converter():
    assert fator.julgar(790.0, 1, 20.0, None, {1.0: "un"})[0] == fator.OK


def test_preco_da_epoca_nao_vira_fator():
    # tomate a 1,7x a rede: CX20 não explica, é preço
    assert fator.julgar(8.41, 1, 4.96, 4.0, {1.0: "un", 20.0: "0220"}, medida="KG")[0] == fator.PRECO
    # banana em CX15 ou CX17 não se distingue pelo custo
    assert fator.julgar(42.0, 15, 6.0, 2.0, {1.0: "un", 17.0: "0220"})[0] == fator.PRECO


def test_fator_que_afasta_o_custo_da_rede_nao_e_dado_como_certo():
    # garrafa cara: 1.060 contra 606 da rede; em caixa de 6 daria 177, mais longe ainda
    veredito, f, motivo = fator.julgar(1060.84, 1, 606.65, 340.02, {1: "0220", 6: "arquivo de fator do cliente"})
    assert (veredito, f) == (fator.CONFERIR, 6)
    assert "mais longe da rede" in motivo
    # a rede também errou (caixa lançada como unidade em toda parte): continua valendo o preço
    assert fator.julgar(244.08, 1, 244.08, 25.0, {1: "0220", 12: "XML do fornecedor"})[:2] == (fator.ERRADO, 12)


def test_sem_preco_de_venda_a_rede_decide():
    assert fator.julgar(748.5, 1, 29.94, None, {1.0: "un", 25.0: "arquivo de fator do cliente"})[:2] == (fator.ERRADO, 25.0)


# ---- o fator do par ------------------------------------------------------------------------------
def test_fator_do_par():
    assert fator.fator_do_par("KG", "KG", "PRESUNTO PECA KG", "PRESUNTO FAT.KG", 21, 29)[0] == 1
    assert fator.fator_do_par("UN", "UN", "COXINHA 110G", "SALGADO", 4.7, 7)[::2] == (1.0, False)
    # peso diferente só é dúvida quando o custo de uma unidade não cabe no preço
    assert fator.fator_do_par("UN", "UN", "PAO X 390G", "PAO X 500G", 4.7, 7)[::2] == (1.0, False)
    assert fator.fator_do_par("UN", "UN", "REQUEIJAO 400G", "REQUEIJAO 200G", 11.6, 5)[::2] == (1.0, True)
    assert fator.fator_do_par("UN", "UN", "PAO X 390G", "PAO X 500G", None, 7)[::2] == (1.0, True)
    # caixa cadastrada como unidade: compra a caixa de 15, vende a lata (e o contrário)
    assert fator.fator_do_par("UN", "UN", "CERV.X LT 350ML CX15", "CERV.X LT 350ML", 57.3, 3.5)[::2] == (15.0, True)
    assert fator.fator_do_par("UN", "UN", "CERV.X LT 269ML", "CERV.X LT 269ML CX C/15 UN", 3.5, 50)[::2] == (1 / 15, True)
    assert fator.fator_do_par("UN", "UN", "CERV.X LT 350ML CX15", "CERV.X LT 350ML CX15", 45, 50)[::2] == (1.0, False)
    assert fator.fator_do_par("UN", "KG", "PRESUNTO FAT.180G", "PRESUNTO KG", 8, 32)[0] == pytest.approx(0.18)
    # sem peso na descrição, mas a unidade custa como um quilo: é KG com a sigla de UN
    assert fator.fator_do_par("UN", "KG", "MANICARETTI", "MANICARETI KG", 37.7, 40)[::2] == (1.0, True)
    # as duas descrições por KG: um dos cadastros é que está com a unidade errada
    assert fator.fator_do_par("UN", "KG", "MANICARETTI KG.", "MANICARETI KG", 37.7, 40)[::2] == (1.0, False)
    assert fator.fator_do_par("KG", "UN", "LING.X KG", "LING.X (E) KG", 18.9, 26)[::2] == (1.0, False)


def test_descricao_por_quilo():
    assert fator.por_quilo("LING.X(E)KG") and fator.por_quilo("MANICARETTI KG.") and fator.por_quilo("SALAME RAL.KG")
    assert not fator.por_quilo("ARROZ 5KG") and not fator.por_quilo("ARROZ 5 KG") and not fator.por_quilo("PAO 50G")
    assert fator.fator_do_par("UN", "KG", "QUEIJO PECA", "QUEIJO KG", 300, 40)[0] is None
    assert fator.fator_do_par("KG", "UN", "MASSA KG", "PAO 50G", 10, 1)[0] == pytest.approx(20)


# ---- fontes --------------------------------------------------------------------------------------
def test_calibre_nao_e_peso():
    assert fator.conteudo("AZEIT.PRETA X 90/110 KG", "KG") is None
    assert fator.por_quilo("AZEIT.PRETA X 90/110 KG") and fator.por_quilo("AZEIT.VERDE X 16/20 (E) KG")
    assert fator.conteudo("MARG. 75/80% (PAD) 15KG", "KG") == 15
    # um dos cadastros diz UN, mas os dois lados são pesados
    assert fator.fator_do_par("KG", "UN", "AZEIT.VERDE X 16/20 KG", "AZEIT.VERDE X 16/20 (E) KG", 30, 55)[0] == 1


def test_fator_do_cliente(tmp_path):
    arq = tmp_path / "fator.txt"
    arq.write_bytes("10;CAFÉ 500G;99;CX-20\n10;CAFÉ 500G;99;UN-1\n11;FLÔR;98;L -1\n12;TORTA;97;CX\n\n".encode("cp1252"))
    assert fator.ler_fator_do_cliente(str(arq)) == [("10", "CX", 20.0), ("10", "UN", 1.0), ("11", "L", 1.0)]
    assert fator.ler_fator_do_cliente(None) == []


def test_unidades_no_xml():
    assert fator.unidades_no_xml("CX", 5, "UN", 60) == 60
    assert fator.unidades_no_xml("UN", 24, "UN", 24) == 24
    assert fator.unidades_no_xml("CX", 5, "CX", 5) is None      # não diz quantas unidades há
    assert fator.unidades_no_xml("CX", 5, "KG", 18) is None     # peso não é unidade
    assert fator.unidades_no_xml("PC", 3, "PC", 3) is None      # o 'pacote' pode ser a caixa


# ---- de ponta a ponta ----------------------------------------------------------------------------
A, B, C = "11111111000101", "11111111000202", "11111111000303"


def _efd(pasta, cnpj, itens):
    """EFD com o bloco 0: itens = [(código, descrição, unidade, {unidade da nota: fator})]."""
    linhas = [f"|0000|019|0|01012026|31012026|X|{cnpj}||SP|"]
    for codigo, descricao, unidade, fatores in itens:
        linhas.append(f"|0200|{codigo}|{descricao}|||{unidade}|00|04012010||||18|")
        linhas += [f"|0220|{u}|{f}|" for u, f in fatores.items()]
    arq = pasta / f"{cnpj}.txt"
    arq.write_text("\n".join([*linhas, "|0990|9|", "|0200|FORA|NAO LER|||UN1|"]), encoding="cp1252")
    return arq


def _parte(pasta, efd, cnpj, fantasia, notas):
    from tools import c170_entradas_por_filial as c170

    base = dict.fromkeys(c170.COLUNAS, "") if hasattr(c170, "COLUNAS") else {}
    linhas = []
    for i, (codigo, unidade, qtd, valor, descricao) in enumerate(notas, 1):
        linhas.append({**base, "COD_ITEM": codigo, "UNID": unidade, "QTD": str(qtd), "VL_ITEM": str(valor), "VL_DESC": "0",
                       "CFOP": "1102", "COD_SIT": "00", "CHV_NFE": f"{cnpj}{i}".zfill(44), "NUM_DOC": str(i), "NUM_ITEM": "1",
                       "DT_E_S": "10012026", "DT_DOC": "10012026", "FORNECEDOR": "F", "CNPJ_CPF_FORN": "9",
                       "DESCR_ITEM": descricao, "DESCR_COMPL": ""})
    nome = f"{cnpj}.parquet"
    pq.write_table(pa.Table.from_pylist(linhas), pasta / nome)
    campos = {"arquivo": efd.name, "caminho": str(efd), "origem": 0, "tamanho": 1, "modificado": 1.0, "parte": nome,
              "cnpj": cnpj, "competencia": "2026-01", "cod_fin": "0", "nome": "REDE", "fantasia": fantasia}
    import dataclasses
    obrigatorios = {c.name for c in dataclasses.fields(c170.Leitura)}
    (pasta / f"{nome}.json").write_text(json.dumps({k: v for k, v in campos.items() if k in obrigatorios}), encoding="utf-8")


@pytest.fixture
def cenario(tmp_path):
    partes, efds = tmp_path / "partes", tmp_path / "efd"
    partes.mkdir()
    efds.mkdir()
    itens = [("10", "CERVEJA X 500ML", "UN1", {"CX6": 6}), ("20", "PRESUNTO X PECA KG", "KG1", {}),
             ("30", "RARO", "UN1", {"CX2": 2})]
    notas = {A: [("10", "CX6", 10, 600, "CERVEJA X 500ML"), ("20", "KG1", 100, 2000, "PRESUNTO X PECA KG")],
             B: [("10", "CX6", 5, 300, "CERVEJA X 500ML"), ("20", "KG1", 50, 1000, "PRESUNTO X PECA KG")],
             # a filial C lançou a caixa de 6 como unidade
             C: [("10", "UN1", 5, 300, "CERVEJA X 500ML"), ("30", "CX2", 1, 50, "RARO")]}
    for cnpj, nome in ((A, "01 - A"), (B, "02 - B"), (C, "03 - C")):
        _parte(partes, _efd(efds, cnpj, itens), cnpj, nome, notas[cnpj])

    serie = tmp_path / "serie" / "v13"
    serie.mkdir(parents=True)
    dep = [(cnpj, codigo) for cnpj in (A, B, C) for codigo in ("10", "20", "30")]
    pq.write_table(pa.table({"c00": [d[0] for d in dep], "c01": [d[1] for d in dep], "c02": [""] * 9, "c07": ["x"] * 9,
                             "c09": [""] * 9}), serie / "dados.parquet")

    execucao = tmp_path / "execucao"
    execucao.mkdir()
    con = duckdb.connect(str(execucao / "relatorio_v5.duckdb"))
    con.execute("CREATE TABLE sai (cnpj VARCHAR, codigo VARCHAR, quantidade DOUBLE, valor DOUBLE, unidades VARCHAR[])")
    con.executemany("INSERT INTO sai VALUES (?, ?, ?, ?, ?)",
                    [(c, "10", 10, 140, ["UN"]) for c in (A, B, C)] + [(C, "21", 10, 290, ["KG"])])
    con.execute("""CREATE TABLE base AS SELECT '10' AS codigo, 'saida' AS operacao, 'UN' AS unidade_nota, 140.0 AS valor,
                   10.0 AS qtd, 1.0 AS fator_0220, false AS devolucao
                   UNION ALL SELECT '10', 'saida', 'CX', 120.0, 12.0, 1.0, false""")
    con.close()

    cliente = tmp_path / "fator.txt"
    cliente.write_bytes(b"10;CERVEJA X;1;CX-6\n10;CERVEJA X;1;UN-1\n")

    aprovados = tmp_path / "aprovados.xlsx"
    livro = openpyxl.Workbook()
    aba = livro.active
    aba.title = "Item provável"
    cab = ["CNPJ da filial", "Filial", "COD_ITEM", "Descrição de venda", "Unid. de venda", "Qtd vendida", "VALOR DE VENDA (R$)",
           "Preço médio unit. (R$)", "CÓDIGO PROVÁVEL (compra)", "Descrição do provável (cadastro)", "Onde comprou",
           "Filial que comprou", "Confiança"]
    aba.append(["título"])
    aba.append(["ITEM"])
    aba.append(cab)
    aba.append([C, "03 - C", "21", "PRESUNTO X FAT.KG", "KG1", 10, 290, 29, "20", "PRESUNTO X PECA KG", "outra filial",
                "01 - A", "alta"])
    aba.append([C, "03 - C", "23", "CERVEJA X 500ML GELADA", "UN1", 10, 140, 14, "10", "CERVEJA X 500ML", "esta filial",
                "03 - C", "alta"])
    aba.append([C, "03 - C", "22", "SEM COMPRA", "KG1", 10, 290, 29, None, None, None, None, None])
    livro.save(aprovados)

    destino = tmp_path / "saida"
    assert fator.principal([str(destino), "--depara", str(tmp_path / "serie"), "--versao", "v13", "--c170", str(partes),
                            "--execucao", str(execucao), "--janela", "2026-01:2026-01", "--fator-cliente", str(cliente),
                            "--aprovados", str(aprovados)]) == 0
    return openpyxl.load_workbook(destino / fator.NOME.format(versao="v13"))


def _linhas(livro, aba):
    linhas = list(livro[aba].iter_rows(min_row=3, values_only=True))
    return [dict(zip(linhas[0], r)) for r in linhas[1:]]


def test_planilha_de_ponta_a_ponta(cenario):
    todos = {(r["CNPJ da filial"], r["COD_ITEM"]): r for r in _linhas(cenario, "Fator por CNPJ")}
    assert len(todos) == 6
    certo = todos[(A, "10")]
    assert certo["SITUAÇÃO DO FATOR"] == fator.S_CONFIRMADO
    assert (certo["FATOR DECLARADO (0220)"], certo["Qtd convertida"]) == (6, 60)
    assert certo["Fator no arquivo do cliente"] == "confirma"

    errado = todos[(C, "10")]
    assert errado["SITUAÇÃO DO FATOR"] == fator.S_ERRADO
    assert errado["FATOR SUGERIDO"] == 6
    assert errado["Diferença na quantidade"] == 25
    assert todos[(C, "30")]["SITUAÇÃO DO FATOR"] == fator.S_SO_0220

    notas = _linhas(cenario, "Notas a corrigir")
    assert [(n["CNPJ da filial"], n["FATOR PROVÁVEL"], n["Qtd corrigida"]) for n in notas] == [(C, 6, 30)]
    assert len(notas[0]["Chave de acesso"]) == 44
    # o que é para o analista preencher vem vazio
    assert all(r["VALIDAÇÃO"] is None and r["FATOR CORRETO (preencher)"] is None for r in todos.values())


def test_par_aprovado_usa_a_compra_da_outra_filial(cenario):
    pares = _linhas(cenario, "Pares aprovados")
    assert len(pares) == 2
    p = next(x for x in pares if x["COD_ITEM (venda)"] == "21")
    assert (p["CNPJ da filial (venda)"], p["CNPJ que comprou"], p["CÓDIGO DA COMPRA"]) == (C, A, "20")
    assert (p["FATOR DO PAR (compra → venda)"], p["FATOR FINAL (1 unidade da nota = X de venda)"]) == (1, 1)
    assert p["SITUAÇÃO DO FATOR"] == fator.S_CONFIRMADO


def test_par_com_a_nota_errada_ja_sai_com_o_fator_sugerido(cenario):
    p = next(x for x in _linhas(cenario, "Pares aprovados") if x["COD_ITEM (venda)"] == "23")
    assert p["SITUAÇÃO DO FATOR"] == fator.S_ERRADO
    assert (p["FATOR DA NOTA (0220)"], p["FATOR FINAL (1 unidade da nota = X de venda)"]) == (1, 6)
    assert p["Custo na medida de venda (R$)"] == pytest.approx(10)
    assert "deve ser 6" in p["O que conferir"]


def test_resumo_fecha_com_a_aba_de_fatores(cenario):
    resumo = _linhas(cenario, "Resumo por CNPJ")
    total = resumo[-1]
    todos = _linhas(cenario, "Fator por CNPJ")
    assert total["CNPJ da filial"] == "TODAS"
    assert total["Fatores conferidos (item × unidade da nota)"] == len(todos)
    assert total["VALOR DE COMPRA (R$)"] == pytest.approx(sum(r["VALOR DE COMPRA (R$)"] for r in todos))
    assert total["Fator errado"] == 1
