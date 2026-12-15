"""C100 + C170 de entrada por filial, recortado pelo de-para, com EFD sintética.

Guarda o que `tools/c100_c170_depara_por_filial.py` promete: as 80 colunas na
ordem e com os nomes do leiaute do projeto 1; só entra o código que está no
de-para da mesma filial (colunas B, C e J); a saída fica de fora; data, valor,
quantidade e CFOP saem tipados e o código com zero à esquerda continua texto;
campo vazio fica vazio; a ordem é competência + linha do arquivo; e rodar de
novo não refaz a planilha pronta.
"""

from __future__ import annotations

import datetime as dt
import json
import os

import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tools import c100_c170_depara_por_filial as cc

CNPJ = "11222333000181"
OUTRA = "11222333000262"
ASSINATURA = bytes(range(256)) * 20

# o cabeçalho das planilhas do projeto 1, como está nelas
CABECALHO_DO_PROJETO_1 = [
    "CNPJ", "PERIODO", "0150_COD_PART", "0150_NOME", "0150_CNPJ", "0150_CPF", "0150_IE", "0150_COD_MUN",
    "C100_REG", "C100_IND_OPER", "C100_IND_EMIT", "C100_COD_PART", "C100_COD_MOD", "C100_COD_SIT",
    "C100_SER", "C100_NUM_DOC", "C100_CHV_NFE", "C100_DT_DOC", "C100_DT_E_S", "C100_VL_DOC",
    "C100_IND_PGTO", "C100_VL_DESC", "C100_VL_ABAT_NT", "C100_VL_MERC", "C100_IND_FRT", "C100_VL_FRT",
    "C100_VL_SEG", "C100_VL_OUT_DA", "C100_VL_BC_ICMS", "C100_VL_ICMS", "C100_VL_BC_ICMS_ST",
    "C100_VL_ICMS_ST", "C100_VL_IPI", "C100_VL_PIS", "C100_VL_COFINS", "C100_VL_PIS_ST",
    "C100_VL_COFINS_ST", "C170_REG", "C170_NUM_ITEM", "C170_COD_ITEM", "0200_COD_ITEM  C170",
    "0200_DESCR_ITEM  C170", "C170_DESCR_COMPL", "0200_COD_BARRA  C170", "0200_COD_NCM  C170",
    "C170_QTD", "C170_UNID", "C170_VL_ITEM", "C170_VL_DESC", "C170_IND_MOV", "C170_CST_ICMS",
    "C170_CFOP", "C170_COD_NAT", "C170_VL_BC_ICMS", "C170_ALIQ_ICMS", "C170_VL_ICMS",
    "C170_VL_BC_ICMS_ST", "C170_ALIQ_ST", "C170_VL_ICMS_ST", "C170_IND_APUR", "C170_CST_IPI",
    "C170_COD_ENQ", "C170_VL_BC_IPI", "C170_ALIQ_IPI", "C170_VL_IPI", "C170_CST_PIS", "C170_VL_BC_PIS",
    "C170_ALIQ_PIS", "C170_QUANT_BC_PIS", "C170_ALIQ_PIS_QUANT", "C170_VL_PIS", "C170_CST_COFINS",
    "C170_VL_BC_COFINS", "C170_ALIQ_COFINS", "C170_QUANT_BC_COFINS", "C170_ALIQ_COFINS_QUANT",
    "C170_VL_COFINS", "C170_COD_CTA", "PI", "PF",
]


def _c170(n: int, cod: str, qtd: str, vl: str, cfop: str = "1403", cst: str = "060") -> str:
    campos = ["C170", str(n), cod, f"COMPL {cod}", qtd, "UN", vl, "0", "0", cst, cfop, "001",
              "0", "0", "0", "0", "0", "0",                  # BC, alíquota e ICMS; BC, alíquota e ST
              "", "", "", "0", "0", "0",                     # IND_APUR, CST_IPI, COD_ENQ, IPI
              "", "0", "", "", "", "",                       # PIS
              "", "0", "", "", "", "",                       # COFINS
              "115010001", "0"]                              # COD_CTA, VL_ABAT_NT
    return "|" + "|".join(campos) + "|"


def _efd(cnpj: str, competencia: str, itens: list[str], fim: bool = True) -> bytes:
    ano, mes = competencia[:4], competencia[4:]
    d = f"10{mes}{ano}"
    linhas = [
        f"|0000|019|0|01{mes}{ano}|28{mes}{ano}|EMPRESA TESTE LTDA|{cnpj}||SP|111|3550308|||A|0|",
        "|0005|07 - LOJA TESTE|01001000|RUA A|1||CENTRO|||x@y.z|",
        "|0150|F1|FORNECEDOR UM SA|01058|44555666000172||222222222222|3550308||RUA B|2||BAIRRO|",
        "|0200|0100|ARROZ 5KG|7891000100103||UN|00|10063021||||0||",
        "|0200|200|FEIJAO 1KG|7891000200209||UN|00|07133319||||0||",
        "|C001|0|",
        f"|C100|0|1|F1|55|00|003|123|3525{cnpj}550030000001231000001230|{d}|{d}|1000,00|1|0|0|"
        f"1000,00|9||0|0|0|0|0|0|0|0|0|0|0|",
        *itens,
        # saída com C170 (não acontece em EFD de varejo, mas não pode entrar)
        f"|C100|1|0|F1|55|00|1|9||{d}|{d}|10,00||0|0|10,00|9|0|0|0|0|0|0|0|0|0|0|0|0|",
        _c170(1, "0100", "1", "10,00", "5102", "000"),
        "|C990|9|",
        "|D001|1|",
        "|E001|0|",
    ]
    corpo = "\r\n".join(linhas) + "\r\n"
    if fim:
        corpo += "|9999|20|\r\n"
    return corpo.encode("cp1252") + (ASSINATURA if fim else b"")


def _arquivo(pasta, cnpj, competencia, itens) -> str:
    nome = f"{cnpj}-111-{competencia}01-{competencia}28-0-ABC-SPED-EFD.txt"
    caminho = os.path.join(pasta, nome)
    with open(caminho, "wb") as f:
        f.write(_efd(cnpj, competencia, itens))
    return caminho


def _depara(pasta) -> str:
    """Estado mínimo da série: meta.json e dados.parquet com as colunas A, B, C e J."""
    serie = os.path.join(pasta, "serie")
    v = os.path.join(serie, "v13")
    os.makedirs(v)
    colunas = [{"id": "c00", "titulo": "CNPJ da filial"}, {"id": "c01", "titulo": "COD_ITEM"},
               {"id": "c02", "titulo": "CÓDIGO ANTIGO (de entrada, unificado neste código)"},
               {"id": "c09", "titulo": "MESMO PRODUTO com outro código: código"}]
    with open(os.path.join(v, "meta.json"), "w", encoding="utf-8") as f:
        json.dump({"versao": "v13", "colunas": colunas}, f)
    linhas = [  # (filial, B, C, J)
        (CNPJ, "0100", None, None),        # o próprio código, com zero à esquerda
        (CNPJ, "300", "301", None),        # código antigo unificado
        (CNPJ, "400", None, "401"),        # código de compra ligado pelo de-para
        (OUTRA, "200", None, None),        # o 200 está no de-para de OUTRA filial
    ]
    pq.write_table(pa.table({"c00": [x[0] for x in linhas], "c01": [x[1] for x in linhas],
                             "c02": [x[2] for x in linhas], "c09": [x[3] for x in linhas]}),
                   os.path.join(v, "dados.parquet"))
    return serie


@pytest.fixture()
def cenario(tmp_path):
    origem = tmp_path / "efd"
    origem.mkdir()
    _arquivo(str(origem), CNPJ, "202502", [
        _c170(1, "0100", "10", "100,50"),
        _c170(2, "200", "5", "50,00"),           # não está no de-para desta filial
        _c170(3, "301", "2,5", "30,00", "1409"),
        _c170(4, "999", "1", "1,00"),            # fora do de-para
    ])
    _arquivo(str(origem), CNPJ, "202501", [
        _c170(1, "401", "1", "9,90", "2403", "010"),
    ])
    _arquivo(str(origem), OUTRA, "202501", [_c170(1, "200", "3", "15,00")])
    return {"origem": str(origem), "serie": _depara(str(tmp_path)),
            "destino": str(tmp_path / "entrega"), "trabalho": str(tmp_path / "trabalho")}


def _rodar(c, *extra) -> int:
    return cc.principal([c["destino"], "--origem", c["origem"], "--depara", c["serie"],
                         "--versao", "v13", "--trabalho", c["trabalho"], "--prefixo", "EMPRESA_X",
                         "--leitores", "1", "--escritores", "1", *extra])


def _linhas(caminho: str) -> tuple[list, list[list]]:
    wb = openpyxl.load_workbook(caminho, read_only=True)
    abas = wb.sheetnames
    linhas = []
    for nome in abas:
        it = wb[nome].iter_rows(values_only=True)
        cab = list(next(it))
        assert cab == CABECALHO_DO_PROJETO_1
        linhas += [list(r) for r in it]
    return abas, linhas


class TestLeitura:
    def test_entrada_com_nota_fornecedor_e_cadastro(self, tmp_path):
        caminho = _arquivo(str(tmp_path), CNPJ, "202502", [_c170(1, "0100", "10", "100,50")])
        leitura, colunas = cc.ler_arquivo(caminho)
        assert (leitura.cnpj, leitura.competencia, leitura.dt_ini, leitura.dt_fin) == \
            (CNPJ, "2025-02", "01022025", "28022025")
        assert leitura.c170_entrada == 1 and leitura.c170_de_saida == 1 and leitura.tem_9999
        assert colunas["P0150_NOME"] == ["FORNECEDOR UM SA"]
        assert colunas["C100_SER"] == ["003"] and colunas["C100_VL_FRT"] == [""]
        assert colunas["C170_COD_ITEM"] == ["0100"] and colunas["C170_COD_CTA"] == ["115010001"]
        assert colunas["P0200_DESCR_ITEM"] == ["ARROZ 5KG"]
        assert colunas["P0200_COD_NCM"] == ["10063021"]

    def test_colunas_do_leiaute(self):
        assert list(cc.COLUNAS) == CABECALHO_DO_PROJETO_1
        assert len(cc.COLUNAS) == 80


class TestMontagem:
    def test_so_os_codigos_do_depara_da_filial(self, cenario):
        assert _rodar(cenario) == 0
        nomes = sorted(os.listdir(cenario["destino"]))
        assert nomes == [f"EMPRESA_X_C100_C170_DEPARA_{CNPJ} - 07 - LOJA TESTE.xlsx",
                         f"EMPRESA_X_C100_C170_DEPARA_{OUTRA} - 07 - LOJA TESTE.xlsx"]
        abas, linhas = _linhas(os.path.join(cenario["destino"], nomes[0]))
        assert abas == ["Planilha1"]
        i = CABECALHO_DO_PROJETO_1.index
        # B (0100), C (301) e J (401); nem o 200 (de-para de outra filial) nem o 999
        assert [r[i("C170_COD_ITEM")] for r in linhas] == ["401", "0100", "301"]
        # competência antes, linha do arquivo depois
        assert [r[i("PI")] for r in linhas] == ["202501", "202502", "202502"]
        _, da_outra = _linhas(os.path.join(cenario["destino"], nomes[1]))
        assert [r[i("C170_COD_ITEM")] for r in da_outra] == ["200"]

    def test_tipos_como_no_projeto_1(self, cenario):
        assert _rodar(cenario) == 0
        nome = f"EMPRESA_X_C100_C170_DEPARA_{CNPJ} - 07 - LOJA TESTE.xlsx"
        _, linhas = _linhas(os.path.join(cenario["destino"], nome))
        i = CABECALHO_DO_PROJETO_1.index
        r = linhas[1]
        assert r[i("CNPJ")] == CNPJ
        assert r[i("PERIODO")] == dt.datetime(2025, 2, 1)
        assert r[i("C100_DT_DOC")] == dt.datetime(2025, 2, 10)
        assert r[i("C100_SER")] == "003" and r[i("C100_IND_OPER")] == "0"
        assert r[i("C100_VL_DOC")] == 1000 and r[i("C100_VL_FRT")] is None
        assert r[i("C170_QTD")] == 10 and r[i("C170_VL_ITEM")] == 100.5
        assert r[i("C170_CFOP")] == 1403 and isinstance(r[i("C170_CFOP")], int)
        assert r[i("C170_CST_ICMS")] == "060" and r[i("C170_COD_ITEM")] == "0100"
        assert r[i("0200_DESCR_ITEM  C170")] == "ARROZ 5KG"
        assert r[i("0150_CNPJ")] == "44555666000172" and r[i("0150_CPF")] is None
        assert r[i("C170_IND_APUR")] is None and r[i("C170_COD_CTA")] == "115010001"
        assert (r[i("PI")], r[i("PF")]) == ("202502", "202502")
        assert linhas[2][i("C170_QTD")] == 2.5

    def test_controle_e_retomada(self, cenario):
        assert _rodar(cenario) == 0
        nome = os.path.join(cenario["destino"], f"EMPRESA_X_C100_C170_DEPARA_{CNPJ} - 07 - LOJA TESTE.xlsx")
        antes = os.path.getmtime(nome)
        with open(os.path.join(cenario["trabalho"], cc.NOME_DO_CONTROLE), encoding="utf-8") as f:
            controle = json.load(f)
        assert (controle["linhas_esperadas"], controle["linhas_gravadas"]) == (4, 4)
        por_filial = {f["cnpj"]: f for f in controle["filiais"]}
        assert por_filial[CNPJ]["codigos_no_depara"] == 5          # 0100, 300, 301, 400, 401
        assert por_filial[CNPJ]["codigos_com_entrada"] == 3
        # a pasta de entrega só tem as planilhas
        assert all(n.endswith(".xlsx") for n in os.listdir(cenario["destino"]))
        assert _rodar(cenario) == 0
        assert os.path.getmtime(nome) == antes

    def test_quebra_em_planilha2(self, cenario, monkeypatch):
        monkeypatch.setattr(cc, "LINHAS_POR_ABA", 2)
        assert _rodar(cenario) == 0
        nome = f"EMPRESA_X_C100_C170_DEPARA_{CNPJ} - 07 - LOJA TESTE.xlsx"
        abas, linhas = _linhas(os.path.join(cenario["destino"], nome))
        assert abas == ["Planilha1", "Planilha2"] and len(linhas) == 3

    def test_periodo(self, cenario):
        assert _rodar(cenario, "--de", "2025-02") == 0
        nome = f"EMPRESA_X_C100_C170_DEPARA_{CNPJ} - 07 - LOJA TESTE.xlsx"
        _, linhas = _linhas(os.path.join(cenario["destino"], nome))
        assert len(linhas) == 2
        # a outra filial só tem 01/2025: sem EFD no período, sem planilha
        assert len(os.listdir(cenario["destino"])) == 1
