"""Entradas consolidadas, com EFD e relatório sintéticos.

Guarda o que `tools/entradas_consolidadas.py` promete: o valor do item é líquido do desconto; a nota com C170 e a sem
C170 não se misturam (nem no C190, nem no relatório); quem diz a filial da linha do relatório é a EFD, pela chave; a
nota que nenhuma EFD tem vai para a aba própria; e a caixa não se mistura com a unidade.
"""
from __future__ import annotations

from decimal import Decimal

import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tools import c100_sem_item_por_filial as sem_item
from tools import c170_entradas_por_filial as c170
from tools import entradas_consolidadas as e

LOJA_1 = "11222333000181"
LOJA_2 = "11222333000262"
FORNECEDOR = "44555666000172"


def _chave(numero: int, emitente: str = FORNECEDOR, modelo: str = "55", mes: str = "2601") -> str:
    return f"35{mes}{emitente}{modelo}001{numero:09d}1{numero:08d}0"


COMPRA_1, COMPRA_2, PROPRIA, FORA, FRETE = (_chave(1), _chave(2), _chave(3, LOJA_1), _chave(4), _chave(5, modelo="57"))


def _c100(chave: str, valor: str, emitente: str = "1", operacao: str = "0") -> str:
    return (f"|C100|{operacao}|{emitente}|F1|55|00|1|1|{chave}|10012026|10012026|{valor}||0|0|{valor}|9|0|0|0|0|0|0|0|0|"
            "0|0|0|0|")


def _efd(cnpj: str, *documentos: str) -> bytes:
    linhas = [
        f"|0000|019|0|01012026|31012026|EMPRESA TESTE LTDA|{cnpj}||SP|111111111111|3550308|||A|0|",
        f"|0005|LOJA {cnpj[-3]}|01001000|RUA A|1||CENTRO|||x@y.z|",
        f"|0150|F1|FORNECEDOR UM SA|01058|{FORNECEDOR}||222|3550308||RUA B|2||BAIRRO|",
        "|0200|100|SABAO EM PO 1KG|7891111111111||UN1|00|34022000||34||18||",
        "|C001|0|", *documentos, "|C990|9|", "|9999|10|",
    ]
    return "\r\n".join(linhas).encode("cp1252") + b"\r\n"


def _c170(codigo: str, qtd: str, unidade: str, valor: str, desconto: str = "0") -> str:
    return (f"|C170|1|{codigo}|SABAO X|{qtd}|{unidade}|{valor}|{desconto}|0|060|1403|001|0|0|0|0|0|0|0|||0|0|0|50|0|0|0|"
            "0|0|50|0|0|0|0|0||0|")


def _linha(chave: str, **campos) -> dict:
    base = {"chave": chave, "arquivo": "LOJA 01.txt", "numero_item": 1, "codigo": "100", "gtin": "7891111111111,00",
            "descricao": "SABAO", "ncm": "34022000", "cfop": "1403", "unidade": "CX", "quantidade": Decimal("2"),
            "valor": Decimal("90.00"), "cst_icms": "060", "bc_icms": Decimal("0"), "aliq_icms": Decimal("0"),
            "valor_icms": Decimal("0"), "bc_st": Decimal("120.00"), "valor_st": Decimal("21.60")}
    return {**base, **campos}


@pytest.fixture()
def abas(tmp_path):
    efds = {
        LOJA_1: _efd(LOJA_1, _c100(COMPRA_1, "100,00"), _c170("100", "2", "CX12", "100,00", "10,00"),
                     "|C190|060|1403|0|95,00|0|0|0|0|0|0||",
                     _c100(PROPRIA, "30,00", "0"), "|C190|060|1949|0|30,00|0|0|0|0|0|0||",
                     _c100(_chave(9, LOJA_1), "500,00", "0", "1"), "|C190|060|5405|0|500,00|0|0|0|0|0|0||"),
        LOJA_2: _efd(LOJA_2, _c100(COMPRA_2, "60,00"), _c170("100", "1", "CX12", "60,00"),
                     _c170("100", "5", "UN1", "20,00"), "|C190|060|1403|0|80,00|0|0|0|0|0|0||"),
    }
    partes = {m: tmp_path / m for m in ("c170", "sem")}
    for pasta in partes.values():
        pasta.mkdir()
    for cnpj, conteudo in efds.items():
        nome = f"{cnpj}-1-20260101-20260131-0-X-SPED-EFD.txt"
        (tmp_path / nome).write_bytes(conteudo)
        estado = (tmp_path / nome).stat()
        arquivo = c170.Arquivo(str(tmp_path / nome), nome, estado.st_size, estado.st_mtime, 0)
        c170.extrair_parte(arquivo, str(partes["c170"]))
        sem_item.extrair_parte(arquivo, str(partes["sem"]))
    linhas = [
        _linha(COMPRA_1), _linha(COMPRA_1, arquivo="LOJA 01 (2).txt"),       # a mesma linha em dois arquivos
        _linha(PROPRIA, codigo="200", cfop="1949", valor=Decimal("30.00"), quantidade=Decimal("3"), unidade="UN"),
        _linha(FORA, valor=Decimal("700.00")), _linha(FRETE, codigo="9", cfop="1353", valor=Decimal("50.00")),
        _linha(_chave(9, LOJA_1), cfop="5405"),                             # saída não entra
        _linha(_chave(8, mes="2602"), valor=Decimal("1.00")),               # emissão fora do período
    ]
    itens = tmp_path / "itens.parquet"
    pq.write_table(pa.Table.from_pylist(linhas), itens)
    planilha = tmp_path / "entrada.xlsx"
    assert e.principal([str(planilha), "--trabalho", str(tmp_path / "t"), "--partes-c170", str(partes["c170"]),
                        "--partes-sem-item", str(partes["sem"]), "--itens-do-relatorio", str(itens), "--de", "2026-01",
                        "--ate", "2026-01", "--leitores", "1", "--memoria", "1GB"]) == 0
    livro = openpyxl.load_workbook(planilha, read_only=True)
    lidas = {}
    for nome in livro.sheetnames[1:]:
        dados = list(livro[nome].iter_rows(values_only=True))
        lidas[nome] = [dict(zip(dados[0], x)) for x in dados[1:]]
    return lidas


def test_c170_liquido_do_desconto_e_por_unidade_de_compra(abas):
    itens = {i["UNIDADE"]: i for i in abas["Itens"] if i["ORIGEM"] == e.ORIGEM_C170}
    caixa = itens["CX12"]
    assert (caixa["QUANTIDADE"], caixa["VALOR DO ITEM"], caixa["VL_DESC (JÁ ABATIDO)"]) == (3, 150, 10)
    assert (caixa["VALOR UNITÁRIO MÍNIMO"], caixa["VALOR UNITÁRIO MÉDIO"], caixa["VALOR UNITÁRIO MÁXIMO"]) == (45, 50, 60)
    assert (caixa["Nº DE FILIAIS"], caixa["Nº DE FORNECEDORES"]) == (2, 1)
    assert caixa["FORNECEDOR PRINCIPAL"] == "FORNECEDOR UM SA" and caixa["DESCRIÇÃO"] == "SABAO EM PO 1KG"
    assert itens["UN1"]["VALOR UNITÁRIO MÉDIO"] == 4


def test_relatorio_separa_a_nota_com_e_sem_c170(abas):
    itens = {i["ORIGEM"]: i for i in abas["Itens"]}
    com, sem = itens[e.ORIGEM_REL_COM], itens[e.ORIGEM_REL_SEM]
    assert com["VALOR DO ITEM"] == 90 and com["LINHAS SOMADAS"] == 1 and com["ICMS ST"] == 21.6
    assert com["EAN"] == "7891111111111" and com["VL_DESC (JÁ ABATIDO)"] is None
    assert sem["COD_ITEM"] == "200" and sem["VALOR DO ITEM"] == 30 and sem["CFOP"] == "1949"


def test_c190_so_de_entrada_e_com_a_marca_do_c170(abas):
    assert [(i["CNPJ"], i["TEM C170?"], i["CFOP"], i["NOTAS"], i["VL_OPR"]) for i in abas["C190"]] == [
        (LOJA_1, "sim", "1403", 1, 95), (LOJA_1, "não", "1949", 1, 30), (LOJA_2, "sim", "1403", 1, 80)]


def test_conferencia_por_filial(abas):
    linhas = {i["CNPJ"]: i for i in abas["Conferência"]}
    um = linhas[LOJA_1]
    assert (um["NOTAS COM C170"], um["NOTAS SEM C170"]) == (1, 1)
    assert (um["C170"], um["C170 − C190"], um["Relatório − C170"]) == (90, -5, 0)
    assert um["Relatório − C190 (notas sem C170)"] == 0
    # o relatório não trouxe a nota da loja 2, no mês em que ele existe: a falta aparece
    assert linhas[LOJA_2]["Relatório − C170"] == -80


def test_nota_que_nao_esta_na_efd_vai_para_a_aba_propria(abas):
    assert [(i["MODELO"], i["CFOP"], i["NOTAS"], i["VALOR DO ITEM"]) for i in abas["Fora da EFD"]] == [
        ("55", "1403", 1, 700), ("57", "1353", 1, 50)]
