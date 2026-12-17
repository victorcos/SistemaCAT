"""Segunda busca: matéria-prima, "(DEV)", vários sabores num código e o motivo de quem fica sem par."""
import pytest

from tools import item_provavel as provavel
from tools import pontas_soltas_restantes as restantes

A, B = "11111111000111", "11111111000222"


@pytest.mark.parametrize("venda, compra, esperado", [
    ("MP MORTADELA (PAD) KG", "MORTADELA DEF.SADIA PECA KG", restantes.TODAS_AS_PALAVRAS),
    ("MP AZEITE (ACOUGUE) L", "AZEITE GRE.X 0,5% EX.VIR.500ML", restantes.TODAS_AS_PALAVRAS),
    ("MP PAES RUSTICOS P/TORRAR (PAD) KG", "TORRADA PAO RUSTICO (PAD) KG", restantes.TODAS_AS_PALAVRAS),
    ("MACARON PARTIE CHOC.PISTACHE 15G", "MACARON PARTIE SABORES 15G", restantes.VARIOS_SABORES),
    ("LEITE FERM.CHAMYTO 480G MORANGO", "L.FERMENTADO CHAMYTO BOX 480G (DEV) MORANGO", restantes.QUASE_IGUAL),
    # sem o "(DEV)", a palavra diferente de cada lado é o sabor
    ("RAVIOLI MASSA FRESCA ROMENA 400G CARNE", "RAVIOLI MASSA FRESCA ROMENA 400G FRANGO", ""),
    ("MP COPA DEFUMADO (FRIOS) KG", "LING.FGO.COPACOL COZ.DEF.500G", ""),
    ("ROSBIFE X KG", "", "")])
def test_a_ligacao_entre_as_descricoes(venda, compra, esperado):
    assert restantes.ligacao(venda, compra)[0] == esperado


@pytest.mark.parametrize("venda, compra, sim", [
    ("MP DAMASCO (PAD) KG", "DAMASCO TURCO 150G", True), ("MP DAMASCO (PAD) KG", "GELEIA X DAMASCO 320G", False),
    ("MP ATUM (PAD) KG", "FILE ATUM X 110G", True), ("MP ATUM (PAD) KG", "RACAO GATO X 85G ATUM", False)])
def test_o_primeiro_nome_da_compra_e_o_produto(venda, compra, sim):
    assert restantes.e_o_produto(venda, compra) is sim


def test_a_confianca_da_materia_prima_vem_do_preco_da_baixa():
    c = restantes.confianca
    todas = restantes.TODAS_AS_PALAVRAS
    assert c(todas, 1.02, True, True) == provavel.MEDIA
    assert c(todas, 1.6, True, True) == ""                          # a baixa é ao custo: 1,6x é outro produto
    assert c(todas, None, True, True) == ""
    assert c(todas, 1.0, False, True, e_produto=False) == ""
    assert c(todas, 1.0, True, True, e_produto=False) == provavel.BAIXA
    assert c(todas, 1.6, True, False) == provavel.MEDIA             # o item de venda tem margem
    assert c(todas, 1.6, True, False, duvida=True) == provavel.BAIXA
    assert c(restantes.QUASE_IGUAL, 1.6, True, False) == provavel.BAIXA
    assert c(todas, 9.0, True, False) == ""


def test_a_medida_da_materia_prima_vem_da_descricao():
    assert restantes._medida("UN1", "MP ATUM ENLATADO (ROT) KG") == "KG"
    assert restantes._medida("UN1", "MP AZEITE (ACOUGUE) L") == "L"
    assert restantes._medida("UN1", "ATUM X 170G") == "UN"


def _mov(**x):
    return {"comprado": 10.0, "devolvido": 0.0, "baixado": 0.0, "transferido": 0.0, "vendido": 0.0, "estoque": 0.0,
            "data_do_estoque": "", "outras_filiais": 0, "compram": {}, **x}


def test_o_motivo_da_entrada_diz_o_que_aconteceu_com_a_compra():
    m = restantes.motivo_da_entrada
    assert m(_mov(devolvido=10.0), "2026-08", "2026-08") == "devolvido ao fornecedor: não precisa de par"
    assert m(_mov(), "2026-01", "2026-08", "NF DESPESA X").startswith("despesa")
    parte = m(_mov(devolvido=4.0, estoque=6.0, data_do_estoque="31/12/2025"), "2025-12", "2026-08")
    assert parte == "devolveu 4 de 10; tinha 6 no inventário de 31/12/2025"
    assert m(_mov(), "2026-07", "2026-08") == "compra recente (07/2026), ainda sem venda"
    assert m(_mov(), "2026-01", "2026-08") == "sem venda, devolução nem estoque deste código"


def test_o_motivo_da_saida_separa_baixa_de_venda():
    assert "é baixa de estoque, não venda" in restantes.motivo_da_saida(_mov(baixado=3.0), 0)
    assert restantes.motivo_da_saida(_mov(vendido=3.0), 0) == "vendeu, e nenhuma filial comprou este código"
    assert restantes.motivo_da_saida(_mov(vendido=3.0), 4) == "só 4 outra(s) filial(is) compra(m) este código"


def _compra(cnpj, cod, descr, custo, unid="KG1", ncm="16010000"):
    return {"cnpj": cnpj, "cod": cod, "descr": descr, "ncm": ncm, "unid": unid, "qtd": 10.0, "valor": custo * 10,
            "custo": custo, "primeira": "2026-01", "ultima": "2026-05", "ean": ""}


def _saida(cnpj, cod, descr, preco):
    return {"cnpj": cnpj, "codigo_saida": cod, "descricao_saida": descr, "ncm_saida": "16010000",
            "valor_medio_saida": preco, "avisos": "", "descricao_entrada": "COXINHA X 900G EMPANADA"}


def test_par_reaberto_prefere_o_proprio_codigo_comprado_por_outra_filial():
    d = {"cad": [], "unidade": {}, "f0220": {}}
    compras = {(B, "50"): _compra(B, "50", "MEIO DA ASA EMPANADO KG", 18.0),
               (A, "77"): _compra(A, "77", "MEIO ASA X EMPANADO 400G", 20.0)}
    linhas, contagem = restantes.linhas_da_saida(
        [_saida(A, "50", "MEIO DA ASA EMPANADO KG", 27.0)], d, {(A, "50"): _mov()}, {}, compras,
        {(A, "50"): {"77": "MEIO ASA X EMPANADO 400G"}})
    x = linhas[0]
    assert (x["codigo_entrada"], x["como_casou"], x["casamento"]) == ("50", restantes.MESMO_CODIGO, "casado")
    assert x["motivo"] == restantes.PAR_REABERTO
    assert "aprovado hoje: 77 MEIO ASA X EMPANADO 400G" in x["avisos"] and f"a compra é da filial {B}" in x["avisos"]
    assert x["quantidade_entrada"] is None                          # a quantidade é da outra loja
    assert contagem == {"reaberto: " + restantes.MESMO_CODIGO: 1}


def test_materia_prima_fica_com_a_compra_de_custo_mais_proximo():
    d = {"cad": [], "unidade": {}, "f0220": {}}
    compras = {(A, "1"): _compra(A, "1", "MORTADELA SADIA PECA KG", 15.2),
               (A, "2"): _compra(A, "2", "MORTADELA PERDIGAO OURO PECA KG", 18.7),
               (A, "3"): _compra(A, "3", "MORTADELA ITALIANA PECA KG", 60.0)}
    linhas, _ = restantes.linhas_da_saida([_saida(A, "90", "MP MORTADELA (PAD) KG", 18.6)], d,
                                          {(A, "90"): _mov(baixado=2.0)}, {}, compras, {})
    x = linhas[0]
    assert (x["codigo_entrada"], x["confianca"], float(x["fator"])) == ("2", provavel.MEDIA, 1.0)
    assert "3 MORTADELA ITALIANA" not in x["avisos"]


def test_a_compra_que_parou_antes_do_periodo_vem_depois():
    d = {"cad": [], "unidade": {}, "f0220": {}}
    compras = {(A, "1"): {**_compra(A, "1", "MORTADELA SEARA PECA KG", 15.0), "antiga": True},
               (A, "2"): _compra(A, "2", "MORTADELA SADIA PECA KG", 16.8)}
    achados = restantes.compras_provaveis({"cnpj": A, "cod": "90", "ncm": "16010000", "unid": "KG1", "preco": 15.0,
                                           "descricao": "MP MORTADELA (PAD) KG"}, compras, d["unidade"])
    assert [(c["cod"], c["confianca"]) for c in achados] == [("2", provavel.MEDIA), ("1", provavel.BAIXA)]


def test_sem_candidato_a_linha_sai_com_o_motivo_e_sem_confianca():
    d = {"cad": [], "unidade": {}, "f0220": {}}
    linhas, contagem = restantes.linhas_da_saida([_saida(A, "90", "BUQUE X", 50.0)], d,
                                                 {(A, "90"): _mov(vendido=1.0)}, {}, {}, {})
    x = linhas[0]
    assert (x["codigo_entrada"], x["confianca"], x["situacao_do_par"]) == ("", "", "")
    assert x["motivo"] == "vendeu, e nenhuma filial comprou este código"
    assert contagem == {"sem candidato": 1}


def test_comeco_de_marca_nao_e_a_marca():
    assert provavel._marcas(("COPA", "SADIA")) == {"SADIA"}
    assert provavel._marcas(("PRES", "QUEIJO")) == set()
    assert provavel._marcas(("CERATT",)) == {"CERATTI"}
    assert not restantes.casa("COPA", "COPACOL") and restantes.casa("CONF", "CONFEITADO")
