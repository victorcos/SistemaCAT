"""Os itens sem par no leiaute de validação do de-para (o da "Saída sem entrada - EAN das duas pontas")."""
import openpyxl

from tools import item_provavel as provavel
from tools import pontas_soltas_para_validar as validar

A, B = "11111111000111", "11111111000222"


def _linha(**x):
    vazia = dict.fromkeys(("codigo_entrada", "descricao_entrada", "ean_entrada", "ncm_entrada", "codigo_saida",
                           "descricao_saida", "ean_saida", "ncm_saida", "como_casou", "confianca", "situacao_do_par",
                           "travas", "avisos", "motivo"), "")
    return {**vazia, "cnpj": A, "quantidade_saida": None, "valor_medio_saida": None, "valor_medio_entrada": None, **x}


SAIDA = _linha(casamento="saída sem entrada", codigo_saida="90", descricao_saida="MP MORTADELA (PAD) KG", ncm_saida="16010000",
               quantidade_saida=10, valor_medio_saida=15.0, codigo_entrada="1", descricao_entrada="MORTADELA X 400G",
               ncm_entrada="16010000", valor_medio_entrada=14.0, como_casou="a compra tem todas as palavras da venda",
               confianca="média", situacao_do_par="pendente", motivo="só saiu como perda",
               avisos="unidade da nota: CX15; outra opção: 2 MORTADELA Y PECA KG; outra opção: 3 MORTADELA Z KG")
SEM = _linha(casamento="saída sem entrada", codigo_saida="91", descricao_saida="BUQUE X", quantidade_saida=1,
             valor_medio_saida=50.0, motivo="vendeu, e nenhuma filial comprou este código")
REVER = {**SAIDA, "casamento": "casado", "codigo_saida": "92", "avisos": "aprovado hoje: 77 LING.X; unidade da nota: CX15"}
ENTRADA = _linha(casamento="entrada sem saída", codigo_entrada="10", descricao_entrada="QUICHE X (PAD) 100G",
                 ncm_entrada="19022000", valor_medio_entrada=5.9, codigo_saida="99", descricao_saida="SALGADO GDE (PAD) 80G",
                 valor_medio_saida=7.1, como_casou="mesma família do produto vendido", confianca="média",
                 situacao_do_par="pendente")
PROPRIO = {**ENTRADA, "codigo_entrada": "11", "codigo_saida": "11", "confianca": "alta", "situacao_do_par": "não precisa",
           "como_casou": "mesmo código, vendido nesta filial antes do período", "motivo": "vendeu 4 de 01/2025 a 11/2025"}
DEVOLVIDO = {**ENTRADA, "codigo_entrada": "12", "codigo_saida": "", "confianca": "", "situacao_do_par": "não precisa",
             "motivo": "devolvido ao fornecedor: não precisa de par"}


def _fontes():
    compra = {"descr": "x", "ean": "", "nota": "NOTA X", "unid": "CX15", "qtd": 2.0, "valor": 168.0, "primeira": "2026-01",
              "ultima": "2026-05", "cfops": "1403", "csts": "060", "na_janela": True}
    compras = [{**compra, "cnpj": A, "cod": "1"}, {**compra, "cnpj": A, "cod": "10"}]
    fontes = {"compras": compras, "ent": {(A, "1"): (30.0, 168.0, "x")}, "sai": {(A, "1"): 4.0}}
    return validar.Fontes(fontes, {A: "LOJA 1", B: "LOJA 2"}, [
        {"cnpj": A, "cod": "99", "unid": "UN", "qtd": 100.0, "valor": 710.0}])


def test_a_saida_sai_nas_colunas_ja_validadas_com_o_motivo_no_fim():
    abas, totais = validar.abas_da_saida([SAIDA, SEM, REVER, ENTRADA], _fontes(), "v13", {})
    assert [a[0] for a in abas] == ["Por produto", "Item provável", "Rever aprovados"]
    _, _, cab, linhas, *_ = abas[1]
    assert cab[:-1] == provavel.CAB_ITEM and cab[5] == "VALIDAÇÃO"
    x = dict(zip(cab, next(i for i in linhas if i[2] == "90")))
    assert (x["CÓDIGO PROVÁVEL (compra)"], x["Descrição na nota de compra"], x["Confiança"]) == ("1", "NOTA X", "média")
    assert (x["Qtd comprada"], x["Sobra da compra (comprada - vendida)"]) == (30.0, 26.0)
    assert round(x["Preço de venda ÷ custo de compra"], 2) == 1.07              # 15 ÷ 14, já na medida da venda
    assert x["2ª opção"] == "2 | MORTADELA Y PECA KG" and x[validar.POR_QUE] == "só saiu como perda"
    sem = dict(zip(cab, next(i for i in linhas if i[2] == "91")))
    assert sem["CÓDIGO PROVÁVEL (compra)"] is None and sem[validar.POR_QUE].startswith("vendeu")
    assert totais["itens"] == 2 and totais["rever"] == 1
    assert abas[2][3][0][-1] == "77 LING.X" and abas[2][2][-1] == validar.APROVADA


def test_a_entrada_separa_o_que_se_valida_do_proprio_codigo():
    abas, totais = validar.abas_da_entrada([ENTRADA, dict(ENTRADA), PROPRIO, DEVOLVIDO, SAIDA], _fontes(), "v13")
    por_nome = {a[0]: a for a in abas}
    assert [len(por_nome[n][3]) for n in ("Por produto", "Item provável", "Mesmo código", "Sem par")] == [1, 1, 1, 1]
    x = dict(zip(validar.CAB_ITEM_ENTRADA, por_nome["Item provável"][3][0]))
    assert (x["CÓDIGO PROVÁVEL (venda)"], x["Qtd comprada"], x["Qtd vendida"]) == ("99", 2.0, 100.0)
    assert x["Onde vendeu"] == "nesta filial" and x["VALIDAÇÃO"] is None
    p = dict(zip(validar.CAB_PRODUTO_ENTRADA, por_nome["Por produto"][3][0]))
    assert (p["COD_ITEM"], p["Nº filiais com este provável"], p["VALOR DE COMPRA (R$)"]) == ("10", 1, 168.0)
    assert por_nome["Sem par"][3][0][-1].startswith("devolvido")
    assert totais["itens"] == 3


def test_a_compra_fora_da_base_nao_tem_sobra():
    f = _fontes()
    f.ent = {}
    c = validar.compra_provavel(SAIDA, f)
    assert (c["qtd"], c["vendida"], c["sobra"]) == (2.0, None, None)
    assert validar.abas_da_saida([SAIDA], f, "v13", {})[1]["itens"] == 1


def test_a_filial_da_outra_ponta_sai_do_aviso():
    assert validar.filial_no_aviso(f"unidade: UN1; a compra é da filial {B}", A) == B
    assert validar.filial_no_aviso(f"o preço é o da filial {B}", A) == B
    assert validar.filial_no_aviso(f"unidade: KG1; a compra é da filial 12 - CENTRO ({B}); compra de 2022-01", A) == B
    assert validar.filial_no_aviso("unidade: UN1; a compra é da filial", A) == A


def test_toda_linha_tem_o_tamanho_do_cabecalho_e_a_planilha_abre(tmp_path):
    f = _fontes()
    abas = validar.abas_da_saida([SAIDA, SEM, REVER], f, "v13", {})[0] + validar.abas_da_entrada(
        [ENTRADA, PROPRIO, DEVOLVIDO], f, "v13")[0][2:]
    for nome, _, cab, linhas, grupos, larguras, _ in abas:
        assert all(len(x) == len(cab) for x in linhas), nome
        assert grupos[-1][2] == len(cab) - 1 and len(larguras) == len(cab), nome
    caminho = str(tmp_path / "x.xlsx")
    validar.gravar(caminho, abas, ["título", "texto"])
    livro = openpyxl.load_workbook(caminho, read_only=True)
    assert livro.sheetnames[-1] == "Leia-me" and livro["Por produto"]["F3"].value == "VALIDAÇÃO"
