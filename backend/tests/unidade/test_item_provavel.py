"""Item provável da saída sem entrada, com dados sintéticos.

Guarda o que `tools/item_provavel.py` promete: o fatiado acha a peça comprada com
outro código; marca diferente não vira candidato; pacote fechado não vira item
pesado; o EAN só aparece se for um GTIN de verdade; e o que não tem candidato sai
com as células de compra vazias.
"""

from __future__ import annotations

import os

import duckdb
import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tools import item_provavel as ip
from tools import saida_sem_entrada_outros_anos as ss

CNPJ, OUTRA = "11222333000181", "11222333000262"
JANELA = ("2025-01", "2026-08")
EAN_PECA, EAN_MASSA = "7891000100103", "7891000053508"


class TestEan:
    def test_so_vale_gtin_com_digito_certo(self):
        assert ip.ean_valido("7891000100103") == "7891000100103"
        assert ip.ean_valido("7891000100103,00") == "7891000100103"          # o relatório do ERP traz decimais
        assert ip.ean_valido("00007891000100103") == "7891000100103"         # a CAT 42 completa com zeros
        assert ip.ean_valido("7891000100104") == ""                          # dígito verificador errado
        assert ip.ean_valido("SEM GTIN") == ip.ean_valido(None) == ip.ean_valido("0000000000000") == ""

    def test_codigo_interno_de_balanca_nao_e_ean(self):
        assert ip.ean_valido("2000000000008") == ""

    def test_ean_da_caixa_e_do_mesmo_produto(self):
        assert ip.comparar_ean("7891000100103", "7891000100103") == "sim"
        assert ip.comparar_ean("7891000100103", "17891000100100") == "sim (DUN da caixa)"
        assert ip.comparar_ean("7891000100103", "7891000053508") == "não"
        assert ip.comparar_ean("", "7891000053508") == "—"


class TestDescricao:
    def test_forma_de_venda_nao_diz_o_produto(self):
        a, b = ip.nucleo("PRESUNTO S/GORD.SADIA FAT.KG"), ip.nucleo("PRESUNTO S/GORD.SADIA PECA KG")
        assert a == b and ip.comparar_nucleos(a, b) == ("mesma", 1.0)

    def test_marca_diferente_nunca_e_candidata(self):
        assert ip.comparar_nucleos(ip.nucleo("PRESUNTO COZIDO SADIA FAT.KG"),
                                   ip.nucleo("PRESUNTO COZIDO SEARA PECA KG")) == ("", 0.0)

    def test_palavra_a_mais_de_um_lado_so(self):
        classe, _ = ip.comparar_nucleos(ip.nucleo("MORTADELA DEFUMADA CERATTI KG"),
                                        ip.nucleo("MORTADELA DEFUMADA CERATTI TRADICIONAL PECA KG"))
        assert classe == "contida"

    def test_padaria_entra_cru_e_sai_assado(self):
        assert ip.nucleo("MP SALGADO COQUETEL CRU CONG (PAD) KG") == ip.nucleo("SALGADO COQUETEL ASSADO/FRITO (PAD) KG")
        assert ip.nucleo("PRESUNTO CRU KG") != ip.nucleo("PRESUNTO KG")       # fora da padaria, cru é outro produto

    def test_com_e_sem_nao_sao_o_mesmo_produto(self):
        assert ip.contradiz("PRESUNTO C/GORD.SADIA PECA KG", "PRESUNTO S/GORD.SADIA PECA KG")
        assert ip.contradiz("PRESUNTO DEF.SEARA KG", "APRESUNTADO SEARA PECA KG")
        assert not ip.contradiz("PRESUNTO S/GORD.SADIA FAT.KG", "PRESUNTO S/ GORDURA SADIA PECA KG")
        assert not ip.contradiz("PRESUNTO SADIA FAT.KG", "PRESUNTO S/GORD.SADIA PECA KG")

    def test_tipo_do_item(self):
        assert ip.tipo_do_item("PRESUNTO SADIA FAT.KG") == "fatiado na loja"
        assert ip.tipo_do_item("QUEIJO PRATO RAL.KG") == "ralado na loja"
        assert ip.tipo_do_item("PAO FRANCES (PAD)") == "padaria"
        assert ip.tipo_do_item("MACARRAO 500G") == ip.tipo_do_item("PRESUNTO SADIA FAT.180G") == "outros"


def _item(cnpj, cod, descr, ncm, unid, qtd, preco, ean="") -> dict:
    return {"cnpj": cnpj, "cod": cod, "situacao": "sem par: saída sem entrada", "ean": ean, "descricao": descr,
            "ncm": ncm, "cfops": "5102", "qtd": qtd, "unid": unid, "valor": qtd * preco, "preco": preco}


COLUNAS = ["COD_ITEM", "DESCR_ITEM", "DESCR_COMPL", "COD_BARRA", "NCM", "QTD", "UNID", "VL_ITEM", "CFOP", "CST_ICMS"]


def _compra(cod, descr, ncm, unid, qtd, valor, ean="", cfop="1102") -> dict:
    return dict(zip(COLUNAS, (cod, descr, f"{descr} NOTA", ean, ncm, str(qtd), unid, f"{valor:.2f}".replace(".", ","),
                              cfop, "060")))


@pytest.fixture
def provavel(tmp_path):
    compras = {
        (CNPJ, "2025-11"): [
            _compra("900", "PRESUNTO S/GORD.SADIA PECA KG", "16024900", "KG", 100, 2000, EAN_PECA),
            _compra("901", "PRESUNTO S/GORD.SEARA PECA KG", "16024900", "KG", 100, 1900),
            _compra("902", "PRESUNTO S/GORD.SADIA FAT.180G", "16024900", "UN", 10, 100),
            _compra("601", "MASSA SEMOLA 500G", "19021900", "UN", 50, 150, EAN_MASSA),
            _compra("301", "COX.(PAD) 110G", "19022000", "CX30", 2, 270, EAN_PECA),
            _compra("302", "ESFIHA CRUA LANCHE CX 30 UND", "19012090", "CX30", 1, 120),
            _compra("800", "PRESUNTO S/GORD.SADIA USO KG", "16024900", "KG", 1, 1, cfop="1556")],   # uso e consumo
        (OUTRA, "2026-02"): [_compra("950", "QUEIJO PRATO TIROLEZ PECA KG", "04069020", "KG", 30, 900)],
    }
    partes = []
    for (cnpj, comp), linhas in compras.items():
        caminho = str(tmp_path / f"{cnpj}-{comp}.parquet").replace("\\", "/")
        pq.write_table(pa.table({c: [r[c] for r in linhas] for c in COLUNAS}), caminho)
        partes.append({"caminho": caminho, "cnpj": cnpj, "competencia": comp})
    execucao = tmp_path / "execucao"
    execucao.mkdir()
    con = duckdb.connect(str(execucao / "relatorio_v5.duckdb"))
    con.execute("CREATE TABLE cad (cnpj VARCHAR, codigo VARCHAR, descricao VARCHAR, codigo_barras VARCHAR)")
    con.execute("CREATE TABLE ent (cnpj VARCHAR, codigo VARCHAR, quantidade DOUBLE, valor DOUBLE, descricao VARCHAR)")
    con.execute("CREATE TABLE sai (cnpj VARCHAR, codigo VARCHAR, quantidade DOUBLE)")
    con.execute("INSERT INTO cad VALUES (?, '900', 'PRESUNTO S/GORD.SADIA PECA KG', ''), (?, '600', 'MACARRAO', ?)",
                [CNPJ, OUTRA, EAN_MASSA])
    con.execute("INSERT INTO ent VALUES (?, '900', 100, 2000, 'PRESUNTO'), (?, '301', 60, 270, 'COXINHA CRUA LANCHE CX 30'),"
                " (?, '302', 30, 120, 'ESFIHA CRUA LANCHE CX 30')", [CNPJ] * 3)
    con.execute("INSERT INTO sai VALUES (?, '900', 8)", [CNPJ])
    con.close()
    itens = [_item(CNPJ, "500", "PRESUNTO S/GORD.SADIA FAT.KG", "16024900", "KG1", 60.0, 40.0),
             _item(OUTRA, "500", "PRESUNTO S/GORD.SADIA FAT.KG", "16024900", "KG1", 10.0, 40.0),
             _item(CNPJ, "600", "MASSA SEMOLA ESPAGUETE 500G", "19021900", "UN", 5.0, 5.0),
             _item(CNPJ, "510", "QUEIJO PRATO TIROLEZ FAT.KG", "04069020", "KG1", 5.0, 60.0),
             _item(CNPJ, "300", "SALGADO GRANDE (PAD) 80G", "19059090", "UN1", 70.0, 8.0),
             _item(CNPJ, "700", "VELA ANIVERSARIO AZUL", "34060000", "UN", 1.0, 5.0)]
    textos = {(i["cnpj"], i["cod"]): [i["descricao"]] for i in itens}
    familias = tmp_path / "familias.json"
    familias.write_text('[{"codigos": ["300"], "nome": "SALGADOS CRUS", "compra": "LANCHE CX 30"}]', encoding="utf-8")
    return ip.apurar(itens, textos, partes, {CNPJ: "LOJA 1", OUTRA: "LOJA 2"}, str(execucao), JANELA, str(tmp_path),
                     None, str(familias))


def test_ean_diferente_derruba_o_produto_de_fabrica():
    par = {"pacote": False, "medidas": "iguais", "classe": "mesma", "mesmo_ean": False, "mesmo_capitulo": True}
    assert ip.confianca(par, "nesta filial", 1.5, 1.0, "outros") == "baixa"            # biscoito de outro sabor
    assert ip.confianca(par, "nesta filial", 1.5, 1.0, "fatiado na loja") == "média"


def test_acerto_entre_lojas_nao_explica_a_venda():
    par = {"pacote": False, "medidas": "—", "classe": "mesma", "mesmo_ean": False, "mesmo_capitulo": True}
    assert ip.confianca(par, "nesta filial", 1.5, 0.8) == "alta"
    assert ip.confianca(par, "nesta filial", 1.5, 0.002) == "baixa"          # comprou 0,2 kg, vendeu 100
    assert ip.confianca(par, "nesta filial", 1.5, None) == "alta"            # unidades que não se comparam


def _linha(provavel, cnpj, cod) -> dict:
    return next(dict(zip(ip.CAB_ITEM, r)) for r in provavel.por_item if r[0] == cnpj and r[2] == cod)


class TestBusca:
    def test_fatiado_acha_a_peca(self, provavel):
        r = _linha(provavel, CNPJ, "500")
        assert r["CÓDIGO PROVÁVEL (compra)"] == "900" and r["Confiança"] == "alta"
        assert r["EAN DA COMPRA"] == EAN_PECA and r["EAN DA VENDA"] == "" and r["EAN igual?"] == "—"
        assert r["Onde comprou"] == "nesta filial" and r["VALIDAÇÃO"] is None
        assert r["Sobra da compra (comprada - vendida)"] == 92
        assert r["Preço de venda ÷ custo de compra"] == pytest.approx(2.0)
        assert "901" not in str(r) and "800" not in str(r)                   # outra marca; uso e consumo
        assert r["2ª opção"].startswith("902") and r["2ª opção"].endswith("baixa")    # pacote fechado

    def test_compra_so_em_outra_filial_desce_para_media(self, provavel):
        r = _linha(provavel, OUTRA, "500")
        assert r["CÓDIGO PROVÁVEL (compra)"] == "900" and r["Onde comprou"] == "outra filial"
        assert r["Filial que comprou"] == "LOJA 1" and r["Confiança"] == "média"
        assert _linha(provavel, CNPJ, "510")["Confiança"] == "média"

    def test_mesmo_ean_com_outro_codigo(self, provavel):
        r = _linha(provavel, CNPJ, "600")
        assert r["CÓDIGO PROVÁVEL (compra)"] == "601" and r["EAN igual?"] == "sim" and r["Confiança"] == "alta"
        assert r["EAN DA VENDA"] == r["EAN DA COMPRA"] == EAN_MASSA
        assert r["De onde veio o EAN da venda"] == "cadastro 0200 de outra filial"

    def test_sem_candidato_fica_vazio(self, provavel):
        r = _linha(provavel, CNPJ, "700")
        assert all(r[c] is None for c in ip.CAB_ITEM[14:])
        assert provavel.totais["confianca"]["sem candidato"]["itens"] == 1

    def test_varios_comprados_para_um_vendido(self, provavel):
        r = _linha(provavel, CNPJ, "300")
        assert r["CÓDIGO PROVÁVEL (compra)"] == "vários" and r["Confiança"] == "média"
        assert r["Qtd comprada"] == 90 and r["VALOR DE COMPRA (R$)"] == 390 and r["NCM da compra"] == "19012090, 19022000"
        linhas = [dict(zip(ip.CAB_VARIOS, x)) for x in provavel.varios]
        assert [x["CÓDIGO DA COMPRA"] for x in linhas] == ["301", "302"]
        assert linhas[0]["EAN DA COMPRA"] == EAN_PECA and linhas[0]["Parte da quantidade da família"] == pytest.approx(2 / 3)

    def test_por_produto_junta_as_filiais(self, provavel):
        r = next(dict(zip(ip.CAB_PRODUTO, x)) for x in provavel.por_produto if x[0] == "500")
        assert r["Nº filiais sem entrada"] == r["Nº filiais com este provável"] == 2
        assert r["Qtd vendida"] == 70 and r["CÓDIGO PROVÁVEL (compra)"] == "900"
        assert r["Qtd comprada (filiais que compraram)"] == 100               # a mesma compra conta uma vez
        assert len(provavel.por_produto) == 5 and provavel.totais["itens"] == 6

    def test_abas_no_leiaute(self, provavel, tmp_path):
        import xlsxwriter
        caminho = os.path.join(tmp_path, "x.xlsx")
        with xlsxwriter.Workbook(caminho) as livro:
            for aba in provavel.abas("v13"):
                assert len(aba[2]) == len(aba[5]) and all(len(r) == len(aba[2]) for r in aba[3])
                ss._gravar_aba(livro, *aba)
        livro = openpyxl.load_workbook(caminho)
        assert livro.sheetnames == ["Por produto", "Item provável", "Vários para um"]
        assert livro["Por produto"]["F3"].value == livro["Item provável"]["F3"].value == "VALIDAÇÃO"
        texto = "\n".join(t for t, _ in ip.leia_me(provavel.totais, "jan-ago/2026", JANELA))
        assert "Confiança alta: 2 itens" in texto and "Sem candidato: 1 itens" in texto


def test_colunas_de_ean_nas_abas_de_outros_anos(provavel):
    assert provavel.colunas_de_ean((CNPJ, "600"), {"ean": EAN_MASSA}) == [EAN_MASSA, EAN_MASSA, "sim"]
    assert provavel.colunas_de_ean((CNPJ, "700"), {"ean": None}) == ["", "", "—"]
