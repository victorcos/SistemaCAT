"""Saída sem entrada × compras do mesmo código em outros anos, com dados sintéticos.

Guarda o que `tools/saida_sem_entrada_outros_anos.py` promete: só entra o item
"saída sem entrada" do de-para, e só a compra da MESMA filial e do MESMO código
fora da janela da base; devolução de venda não é compra; a triagem separa a
compra do mesmo produto da do código reaproveitado; a coluna F (VALIDAÇÃO) vem
vazia; e o bloco H soma só o motivo 01 e a mercadoria do próprio informante.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os

import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tools import c170_entradas_por_filial as c170
from tools import saida_sem_entrada_outros_anos as ss

CNPJ = "11222333000181"
OUTRA = "11222333000262"


class TestTriagem:
    def test_medida_na_unidade_menor_e_contagem_multiplica(self):
        assert ss.medidas("ARROZ 5KG") == [5000.0]
        assert ss.medidas("OLEO 900 ML") == [900.0]
        assert ss.comparar_medidas("CHOC 74,3G", "CHOC 75G") == "iguais"           # 5% de tolerância
        assert ss.comparar_medidas("CHICLETE 8G C/10", "CHICLETE 80G") == "iguais"
        assert ss.comparar_medidas("OLEO 900ML", "OLEO 500ML") == "diferentes"
        assert ss.comparar_medidas("OLEO", "OLEO 500ML") == "—"

    def test_medida_que_perdeu_a_virgula(self):
        # a CAT 42 transmitida vem sem pontuação: "1,5L" chega como "15L"
        assert ss.comparar_medidas("SUCO FRUITZ 15L LARANJA", "SUCO LARANJA FRUITZ PET 1,5 L") == "iguais"
        assert ss.comparar_medidas("SUCO 15L", "SUCO 15L GARRAFA 2L") == "iguais"
        assert ss.comparar_medidas("PAO 430G", "PAO 400G") == "diferentes"
        assert ss.casa("#15000|15|0|1000", "#1500|15|1|1000") == 1.0

    def test_abreviacao_conta(self):
        assert ss.casa("HID", "HIDRATANTE") == 1.0
        assert ss.casa("TART", "ANTITARTARO") == 1.0
        assert ss.casa("FGO", "FRANGO") == 0.8
        assert ss.casa("ARROZ", "FEIJAO") == 0.0

    def test_texto_colado_compara_letra_a_letra(self):
        assert ss.semelhanca("SHAMPOODOVERECONSTRUCAO200ML", "SHAMPOO DOVE RECONSTRUCAO 200ML") >= 0.9

    def test_aproximada_divergente_e_o_motivo(self):
        t = ss.triar("ARROZ TIO JOAO TIPO 1 5 KG", ["ARROZ T.JOAO 5KG (+2 outras)"], "10063021", "10063021")
        assert t["aproximada"] and t["texto"] == "ARROZ T.JOAO 5KG"        # o "(+N outras)" sai
        assert t["medidas"] == "iguais" and t["ncm_igual"] == "sim"
        t = ss.triar("OLEO SOJA LIZA 900ML", ["OLEO SOJA LIZA 500ML"], "15079011", "15079011")
        assert not t["aproximada"] and t["motivo"] == "mesmo produto com OUTRA MEDIDA/tamanho"
        t = ss.triar("FEIJAO CARIOCA 1KG", ["ARROZ TIO JOAO 5KG"], "07133319", "10063021")
        assert not t["aproximada"] and t["motivo"] == "outra medida e descrição diferente"
        t = ss.triar("QUALQUER", [], "1", "1")
        assert not t["aproximada"] and t["semelhanca"] is None

    def test_fica_com_o_texto_de_venda_mais_parecido(self):
        t = ss.triar("BISC RECH BAUDUCCO CHOC 140G", ["BISCOITO WAFER", "BISCOITO RECHEADO BAUDUCCO CHOCOLATE 140G"],
                     "19053100", "19053100")
        assert t["texto"] == "BISCOITO RECHEADO BAUDUCCO CHOCOLATE 140G" and t["aproximada"]

    def test_limites_conhecidos_da_triagem(self):
        """Os dois casos em que a regra refeita não bate com a planilha de referência (1.357 de 1.359).

        Lá a pessoa aceitou o produto a granel pelo nome e leu "2 50ML" como 250 ml;
        aqui a regra não vê o suficiente. Mudar isso mexe na calibração inteira.
        """
        assert not ss.triar("TEKITOS CG SC 2,5 KG", ["TEKITOS SEARA GRANEL kg"], "16010000", "16010000")["aproximada"]
        assert not ss.triar("AGUA MINERAL SAN PELLEGRINO 250ML C/GAS", ["AGUA MINERAL SAN PELLEGRINO C/GAS 2 50ML"],
                            "22011000", "22011000")["aproximada"]

    def test_periodo_da_compra(self):
        assert ss.periodo_da_compra(True, False, "2025-01", "2026-08") == "antes de 2025"
        assert ss.periodo_da_compra(False, True, "2025-01", "2026-08") == "depois de ago/2026"
        assert ss.periodo_da_compra(True, True, "2025-01", "2026-08") == "antes de 2025 e depois de ago/2026"


# ---------------------------------------------------------------------------
# montagem, ponta a ponta
# ---------------------------------------------------------------------------
TITULOS = ["CNPJ da filial", "COD_ITEM", "Situação do item", "EAN",
           "DESCRIÇÃO NA SAÍDA (como saiu na venda: cupom / NF-e)", "SAÍDA - NCM", "SAÍDA - CFOPs",
           "SAÍDA - Quantidade", "SAÍDA - Unidade", "SAÍDA - Valor Total", "SAÍDA - Valor Unitário Médio"]
OUTRAS = ["CNPJ da filial", "COD_ITEM", "Lado", "Fonte", "Texto", "Linhas", "Valor Total", "Data Mínima",
          "Data Máxima"]


def _depara(raiz) -> str:
    serie = raiz / "serie"
    pasta = serie / "v13"
    pasta.mkdir(parents=True)
    linhas = [
        [CNPJ, "0100", "sem par: saída sem entrada", "7891000100103", "ARROZ TIO JOAO 5KG", "10063021", "5102",
         10.0, "UN", 300.0, 30.0],
        [CNPJ, "0200", "fora do v5 — saída sem entrada", "", "MACARRAO 500G", "19021900", "5102", 5.0, "UN",
         25.0, 5.0],
        [OUTRA, "0100", "não precisa: compra e venda no mesmo código", "", "ARROZ TIO JOAO 5KG", "10063021",
         "5102", 1.0, "UN", 30.0, 30.0],
    ]
    ids = [f"c{i:02d}" for i in range(len(TITULOS))]
    pq.write_table(pa.table({i: [r[n] for r in linhas] for n, i in enumerate(ids)}), pasta / "dados.parquet")
    outras = [[CNPJ, "0100", "venda", "relatório do ERP", "ARROZ T JOAO TP1 5KG", 3.0, 90.0, None, None],
              [CNPJ, "0100", "compra", "nota", "FEIJAO", 1.0, 1.0, None, None]]
    pq.write_table(pa.table({f"a{n:02d}": [r[n] for r in outras] for n in range(len(OUTRAS))}),
                   pasta / "aba_09.parquet")
    meta = {"versao": "v13", "colunas": [{"id": i, "titulo": t} for i, t in zip(ids, TITULOS)],
            "abas": [{"nome": "Outras descrições", "cabecalho": OUTRAS, "arquivo": "aba_09.parquet"}]}
    (pasta / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return str(serie)


COLUNAS_C170 = ["COD_PART", "CNPJ_CPF_FORN", "SER", "NUM_DOC", "CHV_NFE", "DT_DOC", "DT_E_S", "COD_ITEM",
                "DESCR_ITEM", "DESCR_COMPL", "COD_BARRA", "NCM", "QTD", "UNID", "VL_ITEM", "CST_ICMS", "CFOP",
                "VL_ICMS_ST", "LINHA"]


def _parte(pasta, cnpj: str, comp: str, itens: list[dict]) -> None:
    nome = f"{cnpj}-1-{comp.replace('-', '')}01-{comp.replace('-', '')}28-0-X-SPED-EFD.txt"
    parte = nome + "__1.parquet"
    linhas = [{"COD_PART": "F1", "CNPJ_CPF_FORN": "44555666000172", "SER": "1", "CHV_NFE": "",
               "DT_DOC": f"10{comp[5:]}{comp[:4]}", "DT_E_S": f"10{comp[5:]}{comp[:4]}", "CST_ICMS": "060",
               "CFOP": "1403", "VL_ICMS_ST": "", "UNID": "UN", "DESCR_COMPL": "", **it, "LINHA": str(n + 10)}
              for n, it in enumerate(itens)]
    pq.write_table(pa.table({c: [r.get(c, "") for r in linhas] for c in COLUNAS_C170}), os.path.join(pasta, parte))
    leitura = c170.Leitura(arquivo=nome, caminho=nome, origem=0, tamanho=1, modificado=1.0, parte=parte,
                           cnpj=cnpj, competencia=comp, fantasia="07 - LOJA TESTE" if cnpj == CNPJ else "OUTRA")
    with open(os.path.join(pasta, parte + ".json"), "w", encoding="utf-8") as f:
        json.dump(dataclasses.asdict(leitura), f)


def _partes(raiz) -> str:
    pasta = raiz / "partes"
    pasta.mkdir()
    arroz = {"COD_ITEM": "0100", "DESCR_ITEM": "ARROZ 5KG", "NCM": "10063021"}
    _parte(pasta, CNPJ, "2023-05", [
        {**arroz, "NUM_DOC": "1", "DESCR_COMPL": "ARROZ TIO JOAO 5 KG", "QTD": "10", "VL_ITEM": "200,00"},
        {**arroz, "NUM_DOC": "1", "DESCR_COMPL": "ARROZ TIO JOAO 5 KG", "QTD": "2", "VL_ITEM": "40,00",
         "CFOP": "1202"},                                                    # devolução de venda: fora
        {"COD_ITEM": "0300", "DESCR_ITEM": "OUTRO", "NUM_DOC": "1", "QTD": "1", "VL_ITEM": "1,00"},
    ])
    _parte(pasta, CNPJ, "2024-02", [
        {"COD_ITEM": "0100", "DESCR_ITEM": "FEIJAO 1KG", "NCM": "07133319", "NUM_DOC": "7",
         "DESCR_COMPL": "FEIJAO CARIOCA 1KG", "QTD": "4", "VL_ITEM": "32,00", "CNPJ_CPF_FORN": "99888777000166"},
    ])
    _parte(pasta, CNPJ, "2025-03", [                                         # dentro da janela: fora
        {**arroz, "NUM_DOC": "9", "DESCR_COMPL": "ARROZ TIO JOAO 5 KG", "QTD": "100", "VL_ITEM": "999,00"},
    ])
    _parte(pasta, CNPJ, "2026-09", [
        {**arroz, "NUM_DOC": "12", "DESCR_COMPL": "arroz tio joao 5 kg ", "QTD": "5", "VL_ITEM": "130,00"},
    ])
    _parte(pasta, OUTRA, "2023-05", [                                        # outra filial: fora
        {**arroz, "NUM_DOC": "3", "DESCR_COMPL": "ARROZ TIO JOAO 5 KG", "QTD": "1", "VL_ITEM": "20,00"},
    ])
    return str(pasta)


def _efd_com_inventario(pasta, cnpj: str, comp: str, h005: str, h010: list[str]) -> None:
    linhas = [f"|0000|019|0|01{comp[4:]}{comp[:4]}|28{comp[4:]}{comp[:4]}|EMPRESA|{cnpj}||SP|1|1|||A|0|",
              "|C001|1|", "|C990|2|", "|H001|0|", h005, *h010, "|H990|9|", "|K001|1|", "|9999|10|"]
    nome = f"{cnpj}-1-{comp}01-{comp}28-0-X-SPED-EFD.txt"
    with open(os.path.join(pasta, nome), "wb") as f:
        f.write(("\r\n".join(linhas) + "\r\n").encode("cp1252"))


def _efds(raiz) -> str:
    pasta = raiz / "efd"
    pasta.mkdir()
    # janeiro traz um inventário de motivo 02 da mesma data: não é o do fim do ano
    _efd_com_inventario(pasta, CNPJ, "202501", "|H005|31122024|10,00|02|", ["|H010|0100|UN|99|1|99|0|||1|99|"])
    _efd_com_inventario(pasta, CNPJ, "202502", "|H005|31122024|100,00|01|", [
        "|H010|0100|UN|5|10|50|0|||1|50|",
        "|H010|0100|UN|2,5|10|25|1|F1||1|25|",
        "|H010|0100|UN|3|10|30|2|F1||1|30|",                                 # de terceiro em nosso poder: fora
    ])
    # a outra filial declarou o inventário zerado: H005 sem nenhum H010
    _efd_com_inventario(pasta, OUTRA, "202502", "|H005|31122024|0|01|", [])
    return str(pasta)


@pytest.fixture
def gerada(tmp_path):
    destino = tmp_path / "saida"
    codigo = ss.principal([str(destino), "--depara", _depara(tmp_path), "--versao", "v13",
                           "--c170", _partes(tmp_path), "--janela", "2025-01:2026-08",
                           "--inventario", "2024-12-31", "--inventario", "2025-12-31",
                           "--origem", _efds(tmp_path), "--rotulo-venda", "jan-ago/2026"])
    assert codigo == 0
    caminho = destino / "Saída sem entrada - compras do mesmo código em outros anos (v13).xlsx"
    with open(destino / "_controle_saida_sem_entrada.json", encoding="utf-8") as f:
        controle = json.load(f)
    return openpyxl.load_workbook(caminho), controle


class TestMontagem:
    def test_abas_e_cabecalho(self, gerada):
        livro, _ = gerada
        assert livro.sheetnames == ["Descrição aproximada", "Descrição divergente", "Leia-me"]
        cab = [c.value for c in livro["Descrição aproximada"][3]]
        assert len(cab) == 37 and cab[5] == "VALIDAÇÃO" and cab[3] == "Situação na v13"
        assert cab[25] == "Qtd vendida jan-ago/2026"
        assert cab[35:] == ["Bloco H 31/12/2024 (qtd)", "Bloco H 31/12/2025 (qtd)"]
        assert livro["Descrição aproximada"]["A2"].value == "ITEM"

    def test_compra_do_mesmo_produto(self, gerada):
        livro, _ = gerada
        aba = livro["Descrição aproximada"]
        linhas = [[c.value for c in r] for r in aba.iter_rows(min_row=4)]
        assert len(linhas) == 1
        r = linhas[0]
        assert r[0] == CNPJ and r[1] == "07 - LOJA TESTE" and r[2] == "0100"
        assert r[5] is None                                                   # VALIDAÇÃO vazia
        assert r[10] == "antes de 2025 e depois de ago/2026" and r[11] == "2023, 2026"
        assert r[12] == dt.datetime(2023, 5, 10) and r[13] == dt.datetime(2026, 9, 10)
        assert r[14] == 2 and r[16] == 15 and r[18] == 330                    # sem a devolução, sem 2025
        assert r[20] == pytest.approx(22.0)
        assert r[22] is None                                                  # sem a base, sem o 0200 de 2026
        assert r[35] == 7.5 and r[36] is None                                 # motivo 01, sem o de terceiro

    def test_codigo_reaproveitado_e_totais(self, gerada):
        livro, controle = gerada
        linhas = [[c.value for c in r] for r in livro["Descrição divergente"].iter_rows(min_row=4)]
        assert len(linhas) == 1
        assert linhas[0][6] == "FEIJAO CARIOCA 1KG" and linhas[0][33] == "outra medida e descrição diferente"
        assert linhas[0][15] == "99888777000166"
        t = controle["totais"]
        # o 0100 entrou como arroz e como feijão: está nas duas abas
        assert t["itens_alvo"] == 2 and t["nas_duas"] == 1 and t["sem_compra_em_outros_anos"] == 1
        assert t["aproximada"]["linhas"] == 1 and t["divergente"]["linhas"] == 1
        assert controle["inventario_achado_em"] == {f"{CNPJ}|2024-12-31": f"{CNPJ}-1-20250201-20250228-0-X-SPED-EFD.txt",
                                                    f"{OUTRA}|2024-12-31": f"{OUTRA}-1-20250201-20250228-0-X-SPED-EFD.txt"}
        assert controle["inventario_zerado"] == [f"{OUTRA}|2024-12-31"]

    def test_leia_me_traz_os_totais(self, gerada):
        livro, _ = gerada
        texto = "\n".join(str(r[0].value) for r in livro["Leia-me"].iter_rows() if r[0].value)
        assert "Aproximada: 1 linhas, 1 itens" in texto
        assert "nos outros anos que a EFD tem: 2023 a 2024 e de set/2026 a set/2026" in texto
        assert "bloco H (motivo 01) de 31/12/2024 e 31/12/2025" in texto
        assert ("Inventário de 31/12/2024: achado em 2 filiais, 1 delas com o inventário zerado (H005 sem item): "
                "OUTRA.") in texto
        assert "Inventário de 31/12/2025: achado em 0 filiais." in texto
