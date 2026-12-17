"""Saídas consolidadas por registro, com EFD, relatório e CAT 42 sintéticos.

Guarda o que `tools/saidas_consolidadas.py` promete: o C870 é do estabelecimento do C010 e usa o cadastro do 0140 dele;
a quantidade do C870 só vem do cupom (modelo 59) da CAT 42 e só aparece quando cobre a linha; a linha que o relatório
trouxe duas vezes conta uma, e o mesmo produto em dois itens do cupom conta duas; toda linha diz a origem; e o campo
que a origem não traz fica vazio.
"""
from __future__ import annotations

import datetime as dt
import zipfile

import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tools import c100_sem_item_por_filial as c100
from tools import saidas_consolidadas as s
from tools.c170_entradas_por_filial import Arquivo

LOJA_1 = "11222333000181"
LOJA_2 = "11222333000262"
CHAVE_SAT = f"352501{LOJA_1}590007713158490251496"
CHAVE_NFE = f"352501{LOJA_1}550010000000091000000096"


def _contribuicoes() -> bytes:
    linhas = [
        f"|0000|006|0|||01012025|31012025|EMPRESA TESTE LTDA|{LOJA_1}|SP|3525904||00|2|",
        f"|0140|1|EMPRESA TESTE LTDA|{LOJA_1}|SP|111|3525904|||",
        "|0200|100|SABÃO EM PÓ 1KG|7891111111111||UN1|00|34022000||34||18|",
        "|0200|200|PAO FRANCES KG|||KG1|00|19059090||19||18|",
        "|0200|999|SO COMPRADO|||UN1|00|19059090||19||18|",
        f"|0140|2|EMPRESA TESTE LTDA|{LOJA_2}|SP|222|3525904|||",
        "|0200|100|SABAO PO 1KG|7891111111111||UN1|00|34022000||34||18|",
        f"|C010|{LOJA_1}|1|",
        "|C860|59|000077131|02012025|1|9|",
        "|C870|100|5405|10,8|0,8|04|0|0|0|04|0|0|0|3|",
        "|C870|100|5405|10,00|0|04|0|0|0|04|0|0|0|3|",
        "|C870|200|5102|7,79|0|06|0|0|0|06|0|0|0|3|",
        f"|C010|{LOJA_2}|1|",
        "|C860|59|000077132|02012025|1|9|",
        "|C870|100|5405|30,00|0|04|0|0|0|04|0|0|0|3|",
        "|9900|C860|2|", "|9900|C870|4|", "|9999|20|",
    ]
    return "\r\n".join(linhas).encode("cp1252") + b"\r\n"


def _cat42(quantidades: dict[str, str], cnpj: str = LOJA_1) -> bytes:
    linhas = [f"0000|012025|EMPRESA TESTE LTDA|{cnpj}|111|3525904|01|00"]
    linhas += [f"1100|{CHAVE_SAT}|02012025|001|1|{c}|5405|{q}|||0" for c, q in quantidades.items()]
    linhas.append(f"1100|{CHAVE_NFE}|02012025|001|1|100|5405|500,000|||0")        # NF-e: não é do cupom
    linhas.append(f"1100|{CHAVE_SAT}|02012025|002|0|100|5405|900,000|||0")        # entrada: não conta
    return "\r\n".join(linhas).encode("cp1252") + b"\r\n"


def _efd(cnpj: str) -> bytes:
    linhas = [
        f"|0000|019|0|01012025|31012025|EMPRESA TESTE LTDA|{cnpj}||SP|111111111111|3550308|||A|0|",
        f"|0005|LOJA {cnpj[-3]}|01001000|RUA A|1||CENTRO|||x@y.z|",
        f"|C100|1|0||55|00|1|9|{CHAVE_NFE}|02012025|02012025|500,00||0|0|500,00|9|0|0|0|0|0|0|0|0|0|0|0|0|",
        "|C190|060|5405|0|500,00|0|0|0|0|0|0||",
        f"|C800|59|00|584902|02012025|27,79|0,29|1,34||77131|{CHAVE_SAT}|5|27,79|0|1,4|0|0|",
        "|C850|060|5405|0|20,00|0|0||",
        "|C850|000|5102|18|7,79|7,79|1,4||",
        "|C990|9|", "|9999|10|",
    ]
    return "\r\n".join(linhas).encode("cp1252") + b"\r\n"


def _movimento(**campos) -> dict:
    base = {"cnpj": LOJA_1, "competencia": dt.date(2026, 1, 1), "modelo": "65", "chave": "K1", "numero_item": 1,
            "operacao": "saida", "registro": "RELATORIO", "codigo": "100", "cfop": "5405", "cst_icms": "060",
            "unidade": "UN", "quantidade": 1.0, "valor": 12.0, "desconto": None, "bc_icms": 0.0, "valor_icms": 0.0,
            "data": dt.date(2026, 1, 20), "descricao": "SABAO EM PO 1KG", "descricao_relatorio": "SABAO", "codigo_barras": "7891111111111",
            "gtin_relatorio": None, "ncm": "34022000", "ncm_relatorio": "34022000"}
    return {**base, **campos}


@pytest.fixture()
def base(tmp_path):
    partes = tmp_path / "partes"
    partes.mkdir()
    for cnpj in (LOJA_1, LOJA_2):
        nome = f"{cnpj}-1-20250101-20250131-0-X-SPED-EFD.txt"
        (tmp_path / nome).write_bytes(_efd(cnpj))
        estado = (tmp_path / nome).stat()
        c100.extrair_parte(Arquivo(str(tmp_path / nome), nome, estado.st_size, estado.st_mtime, 0), str(partes))
    contrib = tmp_path / "contrib"
    contrib.mkdir()
    (contrib / "PISCOFINS_202501.txt").write_bytes(_contribuicoes())
    movimentos = [
        _movimento(),
        _movimento(),                                                     # a mesma linha exportada duas vezes
        _movimento(numero_item=2),                                        # o mesmo produto em outro item do cupom
        _movimento(cnpj=LOJA_2, chave="K2", cst_icms="60", quantidade=2.0, valor=30.0),
        _movimento(codigo="300", chave="K3", codigo_barras="", gtin_relatorio="7892222222222,00", cfop="5102",
                   cst_icms="00", desconto=1.5, valor=10.0, bc_icms=10.0, valor_icms=1.8, unidade="CX"),
        _movimento(chave="K4", operacao="entrada", cfop="1403"),          # entrada não entra
    ]
    arquivo = tmp_path / "movimentos.parquet"
    pq.write_table(pa.Table.from_pylist(movimentos), arquivo)
    cat = tmp_path / "cat.zip"
    with zipfile.ZipFile(cat, "w") as z:
        z.writestr(f"CAT5_SP_{LOJA_1}_01_2025.txt", _cat42({"100": "4,000"}))
        z.writestr(f"CAT5_SP_{LOJA_2}_01_2025.txt", _cat42({"100": "6,000"}, LOJA_2))
    return {"partes": str(partes), "contrib": str(contrib), "movimentos": str(arquivo), "cat": str(cat),
            "trabalho": str(tmp_path / "trabalho"), "planilha": str(tmp_path / "saida.xlsx")}


def _rodar(base: dict, *mais: str) -> dict[str, list[dict]]:
    assert s.principal([base["planilha"], "--trabalho", base["trabalho"], "--partes-efd", base["partes"],
                        "--contribuicoes", base["contrib"], "--movimentos", base["movimentos"],
                        "--leitores", "1", "--memoria", "1GB", *mais]) == 0
    livro = openpyxl.load_workbook(base["planilha"], read_only=True)
    abas = {}
    for aba in livro.sheetnames[1:]:
        linhas = list(livro[aba].iter_rows(values_only=True))
        abas[aba] = [dict(zip(linhas[0], linha)) for linha in linhas[1:]]
    return abas


def test_c870_usa_o_estabelecimento_e_o_cadastro_dele(tmp_path):
    caminho = tmp_path / "c.txt"
    caminho.write_bytes(_contribuicoes())
    leitura, somas, cadastro = s.ler_contribuicoes(str(caminho))
    assert (leitura.c870, leitura.c870_no_9900, leitura.c860, leitura.tem_9999) == (4, 4, 2, True)
    assert leitura.competencia == "2025-01"
    chave = (LOJA_1.encode(), b"100", b"5405", b"04")
    assert somas[chave][0] == 2 and somas[chave][1] == pytest.approx(20.8) and somas[chave][2] == pytest.approx(0.8)
    assert cadastro[(LOJA_2.encode(), b"100")][0] == b"SABAO PO 1KG"


def test_espiar_le_a_competencia_e_o_total_declarado(tmp_path):
    caminho = tmp_path / "c.txt"
    caminho.write_bytes(_contribuicoes())
    assert s.espiar(str(caminho)) == ("2025-01", 4)


def test_itens_com_a_origem_e_a_quantidade_do_cupom(base):
    itens = _rodar(base, "--cat42", base["cat"])["Itens"]
    sat = {i["COD_ITEM"]: i for i in itens if i["ORIGEM"] == s.ORIGEM_C870}
    # 20,80 na loja 1 (o VL_DESC não se abate) e 30,00 na loja 2; 4 + 6 unidades do modelo 59 (a NF-e de 500 fica fora)
    assert sat["100"]["VALOR DO ITEM"] == 50.8 and sat["100"]["VL_DESC"] == 0.8
    assert sat["100"]["QUANTIDADE"] == 10
    assert sat["100"]["ORIGEM DA QUANTIDADE"] == s.ORIGEM_CAT42
    assert sat["100"]["VALOR UNITÁRIO MÉDIO"] == 5.08
    assert (sat["100"]["VALOR UNITÁRIO MÍNIMO"], sat["100"]["VALOR UNITÁRIO MÁXIMO"]) == (5, 5.2)
    assert sat["100"]["Nº DE FILIAIS"] == 2 and sat["100"]["EAN"] == "7891111111111"
    # produto fora da ST não está na CAT 42: sem quantidade e sem preço unitário, e não zero
    assert sat["200"]["QUANTIDADE"] is None and sat["200"]["VALOR UNITÁRIO MÉDIO"] is None
    assert sat["200"]["ORIGEM DA QUANTIDADE"] is None and sat["200"]["EAN"] is None
    assert sat["200"]["CST ICMS"] is None and sat["200"]["CST PIS/COFINS"] == "06"
    assert "999" not in sat


def test_quantidade_que_cobre_so_parte_da_linha_nao_aparece_mas_o_preco_sim(base):
    with zipfile.ZipFile(base["cat"], "w") as z:
        z.writestr(f"CAT5_SP_{LOJA_1}_01_2025.txt", _cat42({"100": "4,000"}))     # falta a loja 2
    itens = _rodar(base, "--cat42", base["cat"])["Itens"]
    sat = next(i for i in itens if i["ORIGEM"] == s.ORIGEM_C870 and i["COD_ITEM"] == "100")
    assert sat["QUANTIDADE"] is None and sat["VALOR UNITÁRIO MÉDIO"] == 5.2


def test_relatorio_tira_a_linha_exportada_duas_vezes(base):
    itens = _rodar(base)["Itens"]
    rel = {(i["COD_ITEM"], i["CFOP"]): i for i in itens if i["ORIGEM"] == s.ORIGEM_RELATORIO}
    # dois itens do cupom da loja 1 (a repetida sai) + a loja 2; "060" e "60" são a mesma CST
    assert rel[("100", "5405")]["VALOR DO ITEM"] == 54
    assert rel[("100", "5405")]["QUANTIDADE"] == 4 and rel[("100", "5405")]["LINHAS SOMADAS"] == 3
    assert rel[("100", "5405")]["CST ICMS"] == "60"
    assert rel[("100", "5405")]["VALOR UNITÁRIO MÍNIMO"] == 12 and rel[("100", "5405")]["VALOR UNITÁRIO MÁXIMO"] == 15
    assert rel[("300", "5102")]["EAN"] == "7892222222222" and rel[("300", "5102")]["UNIDADE"] == "CX"
    assert rel[("300", "5102")]["VL_DESC"] == 1.5 and rel[("300", "5102")]["ICMS"] == 1.8
    assert ("100", "1403") not in rel


def test_registros_da_efd_e_conferencia(base):
    abas = _rodar(base)
    assert {i["ORIGEM"] for i in abas["C190"]} == {s.ORIGEM_C190}
    assert [(i["CNPJ"], i["CFOP"], i["DOCUMENTOS"], i["VL_OPR"]) for i in abas["C190"]] == [
        (LOJA_1, "5405", 1, 500), (LOJA_2, "5405", 1, 500)]
    assert abas["C800"][0]["CUPONS"] == 1 and abas["C800"][0]["VL_CFE"] == 27.79
    assert [(i["CFOP"], i["VL_OPR"]) for i in abas["C850"] if i["CNPJ"] == LOJA_1] == [("5102", 7.79), ("5405", 20)]
    conferencia = {(i["CNPJ"], i["MÊS"]): i for i in abas["Conferência"]}
    assert conferencia[(LOJA_1, "2025-01")]["C870 − C850"] == 0.8
    assert conferencia[(LOJA_2, "2025-01")]["C870 − C850"] == 2.21
    assert conferencia[(LOJA_1, "2026-01")]["C190 NFC-e"] is None
    # o relatório não cobre 2025: a diferença fica vazia em vez de acusar falta
    assert conferencia[(LOJA_1, "2025-01")]["Relatório − C190 (NF-e)"] is None


def test_ean_limpa_o_decimal_do_excel_e_recusa_o_que_nao_e_ean():
    con = s.duckdb.connect()
    ler = lambda v: con.execute(f"SELECT {s._ean('v')} FROM (SELECT ?::VARCHAR AS v)", [v]).fetchone()[0]  # noqa: E731
    assert ler("7896620622387,00") == "7896620622387"
    assert ler("SEM GTIN") is None and ler("0") is None and ler("") is None and ler(None) is None
