"""Série de versões da planilha de de-para (`tools/depara_serie.py`), com estado sintético.

Guarda o que a série promete: o estado faz ida e volta pelo disco e pelo xlsx
sem perder nada; coluna nova vai para o fim, com o título da versão; a
validação acusa linha que entrou, saiu ou mudou, coluna por coluna; e o passo
só grava a planilha se a validação bater com o que ele disse que fez.
"""

from __future__ import annotations

import datetime as dt

import openpyxl

from tools import depara_serie as serie
from tools import depara_serie_passos as passos
from tools.relatorio_cat42_filial_planilha import CAB_DADOS, FAIXAS


def _estado() -> serie.Estado:
    faixa_de = {j: nome for ini, fim, nome in FAIXAS for j in range(ini, fim)}
    colunas = [{"id": f"c{j:02d}", "titulo": t, "faixa": faixa_de[j], "versao": ""} for j, t in enumerate(CAB_DADOS)]
    linhas = []
    for k, (cnpj, codigo) in enumerate([("11222333000181", "100"), ("11222333000181", "200"),
                                        ("11222333000262", "100")]):
        linha = {f"c{j:02d}": None for j in range(len(CAB_DADOS))}
        linha.update({"c00": cnpj, "c01": codigo, "c03": f"PRODUTO {codigo}", "c07": "sem par: saída sem entrada",
                      "c23": 10.5 if k else None, "c31": dt.date(2026, 1, 5 + k), "c08": 2,
                      "_cor": "", "_bloco": 0, "_seq": k})
        linhas.append(linha)
    abas = [{"nome": "Sem par", "cabecalho": ["CNPJ da filial", "COD_ITEM", "Observação"],
             "linhas": [["11222333000181", "100", None]], "amarelas": {2}, "versao": ""},
            {"nome": "Resumo por filial", "cabecalho": ["CNPJ da filial", "Itens no relatório"],
             "linhas": [["11222333000181", 2], ["11222333000262", 1], ["TODAS", 3]], "amarelas": set(),
             "versao": ""}]
    titulos = {"titulo": "CAT 42 - teste", "linhas": [(0, 0, "CAT 42 - teste"), (2, 0, "empresa 99 (CAT 42)")]}
    return serie.Estado("v5", colunas, linhas, abas, titulos,
                        [{"versao": "v5", "data": "01/01/2026", "texto": "leia-me da base"}])


def test_estado_faz_ida_e_volta_pelo_disco(tmp_path):
    v5 = _estado()
    v5.gravar(str(tmp_path))
    lido = serie.Estado.ler(str(tmp_path), "v5")
    assert lido.linhas == v5.linhas
    assert [a["linhas"] for a in lido.abas] == [a["linhas"] for a in v5.abas]
    assert lido.leia_me == v5.leia_me
    rel = serie.comparar(v5, lido)
    assert (rel["entraram"], rel["sairam"], rel["linhas_que_mudaram"]) == (0, 0, 0)


def test_estado_faz_ida_e_volta_pelo_xlsx(tmp_path):
    v5 = _estado()
    saida = tmp_path / "v5.xlsx"
    serie.gravar_xlsx(v5, str(saida))
    volta = serie.importar_v5(str(saida), str(tmp_path / "volta"))
    rel = serie.comparar(v5, volta)
    assert (rel["entraram"], rel["sairam"], rel["linhas_que_mudaram"]) == (0, 0, 0)
    assert [a["linhas"] for a in volta.abas] == [a["linhas"] for a in v5.abas]


def test_coluna_nova_vai_para_o_fim_com_a_versao(tmp_path):
    v6 = _estado().copiar("v6")
    novo = v6.nova_coluna("v6: ORIGEM", "v6")
    j = v6.coluna_na_aba("Sem par", "v6: ORIGEM DA LINHA", "v6")
    assert v6.colunas[-1] == {"id": novo, "titulo": "v6: ORIGEM", "faixa": "v6", "versao": "v6"}
    assert j == 3 and v6.aba("Sem par")["linhas"][0][j] is None
    v6.leia_me.insert(0, {"versao": "v6", "data": "02/01/2026", "texto": "o que mudou"})
    saida = tmp_path / "v6.xlsx"
    serie.gravar_xlsx(v6, str(saida))
    livro = openpyxl.load_workbook(saida, read_only=True)
    cab = next(livro["Dados"].iter_rows(min_row=serie.LINHA_TITULOS + 1, max_row=serie.LINHA_TITULOS + 1,
                                        values_only=True))
    assert cab[len(CAB_DADOS)] == "v6: ORIGEM"
    faixas = next(livro["Dados"].iter_rows(min_row=serie.LINHA_FAIXAS + 1, max_row=serie.LINHA_FAIXAS + 1,
                                           values_only=True))
    assert faixas[0] == "Filial" and faixas[19] == "ENTRADAS (compras)" and faixas[len(CAB_DADOS)] == "v6"
    assert next(livro["Sem par"].iter_rows(max_row=1, values_only=True))[3] == "v6: ORIGEM DA LINHA"
    leia = [r[0] for r in livro["Leia-me"].iter_rows(values_only=True) if r and r[0]]
    assert leia[0].startswith("NESTA VERSÃO (v6") and "LEIA-ME DA v5 (a base da série)" in leia


def test_comparar_acusa_entrada_saida_e_coluna_mudada():
    v5 = _estado()
    v6 = v5.copiar("v6")
    v6.linhas = v6.linhas[1:]                       # saiu a primeira
    v6.linhas[0]["c03"] = "PRODUTO 200 MUDADO"     # mudou a descrição na entrada
    nova = dict(v6.linhas[0], c01="300", _seq=9)
    v6.linhas.append(nova)                          # entrou uma
    rel = serie.comparar(v5, v6)
    assert (rel["entraram"], rel["sairam"], rel["linhas_que_mudaram"]) == (1, 1, 1)
    assert rel["colunas_que_mudaram"] == {CAB_DADOS[3]: 1}


def test_passo_so_grava_se_a_validacao_bate():
    rel = {"entraram": 2, "sairam": 0, "colunas_que_mudaram": {"Situação do item": 3}}
    assert passos.conferir_o_esperado(rel, {"entraram": 2, "sairam": 0, "colunas": {"Situação do item"}}) == []
    erros = passos.conferir_o_esperado(rel, {"entraram": 1, "sairam": 0, "colunas": set()})
    assert any("entraram" in e for e in erros) and any("não deviam mudar" in e for e in erros)


def test_rotulo_do_periodo_e_descricao_sem_outras():
    assert passos._rotulo_do_periodo("2025-01", "2025-09") == "jan-set/2025"
    assert passos._rotulo_do_periodo("2024-10", "2025-03") == "out/2024-mar/2025"
    assert passos._sem_outras("ARROZ 5KG (+2 outras)") == "ARROZ 5KG"
    assert passos._sem_outras("— sem venda nesta filial — cadastro: X") == ""


def test_fatores_do_0220_param_no_fim_do_bloco_0(tmp_path):
    efd = tmp_path / "efd.txt"
    efd.write_text("\n".join([
        "|0000|019|0|01032025|31032025|EMPRESA|11222333000181||SP|1|3550308|||A|0|",
        "|0200|100|ARROZ|||UN|00|10063021||||18,00||",
        "|0220|CX|12||",
        "|0200|200|FEIJAO|||KG|00|07133399||||0||",
        "|0990|6|",
        "|0220|FD|99||",                           # depois do bloco 0: não é lido
    ]), encoding="cp1252")
    assert passos.fatores_0220([str(efd)]) == [("11222333000181", "100", "CX", 12.0, "2025-03")]


def test_v13_deixa_vazio_o_que_nao_comprou_nem_vendeu(tmp_path):
    import duckdb

    execucao = tmp_path / "execucao"
    execucao.mkdir()
    con = duckdb.connect(str(execucao / "relatorio_v5.duckdb"))
    con.execute("CREATE TABLE cad AS SELECT * FROM (VALUES ('11222333000181', '100', 'PRODUTO CEM CADASTRO'),"
                " ('11222333000262', '100', 'PRODUTO CEM CADASTRO')) t(cnpj, codigo, descricao)")
    con.execute(f"""COPY (SELECT * FROM (VALUES ('11222333000181', '200', '2026-08', 'PRODUTO DUZENTOS',
                 NULL, NULL, NULL, NULL)) t(cnpj, codigo, competencia, descricao, codigo_barras, unidade, ncm, cest))
                 TO '{(execucao / "itens.parquet").as_posix()}' (FORMAT parquet)""")
    con.close()
    v12 = _estado().copiar("v12")
    v12.linhas[0]["c03"] = "— sem compra nesta filial — cadastro: PRODUTO CEM CADASTRO"
    v12.linhas[0]["c04"] = "PRODUTO 100 NA VENDA"
    v12.linhas[1]["c04"] = "— sem venda nesta filial — cadastro: "
    v12.abas.append({"nome": "Entrada sem saída", "cabecalho": ["CNPJ da filial", "COD_ITEM", "DESCRIÇÃO NA ENTRADA"],
                     "linhas": [["11222333000181", "200", "— sem compra nesta filial — cadastro: X"]],
                     "amarelas": set(), "versao": ""})
    v13, numeros = passos.passo_v13(v12, str(execucao), None)
    assert v13.linhas[0]["c03"] is None and v13.linhas[0]["c04"] == "PRODUTO 100 NA VENDA"
    assert v13.linhas[1]["c04"] is None and v13.linhas[1]["c03"] == "PRODUTO 200"
    nova = v13.colunas[-1]["id"]
    assert v13.colunas[-1]["titulo"] == "v13: DESCRIÇÃO NO CADASTRO (0200)"
    # a descrição do cadastro: a da própria filial; sem 0200 na filial, a de outra filial
    assert [r[nova] for r in v13.linhas] == ["PRODUTO CEM CADASTRO", None, "PRODUTO CEM CADASTRO"]
    assert v13.aba("Entrada sem saída")["linhas"][0][2] is None
    rel = serie.comparar(v12, v13)
    assert passos.conferir_o_esperado(rel, numeros["esperado"]) == []
