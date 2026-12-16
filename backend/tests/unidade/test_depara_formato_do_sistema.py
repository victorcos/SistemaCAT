"""O de-para com o fator conferido, no leiaute do relatório De-para do sistema."""
import duckdb
import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from cat.infraestrutura.planilhas.depara import COLUNAS_DEPARA, ENTRADA, SAIDA
from tools import depara_formato_do_sistema as sistema
from tools import fator_conversao_por_filial as fator

A, B = "11111111000111", "11111111000222"
ESTADOS = {"confirmado": fator.S_CONFIRMADO, "com_notas": fator.S_COM_NOTAS, "errado": fator.S_ERRADO,
           "conferir": fator.S_CONFERIR, "so_0220": fator.S_SO_0220}


def test_conta_mostra_a_conversao_na_unidade_da_venda():
    assert sistema.conta(10, "CX12", 12, "UN1") == "10 CX12 × 12 = 120 UN1"
    assert sistema.conta(1250.5, "KG1", 1, "KG1") == "1.250,5 KG1 × 1 = 1.250,5 KG1"
    # a compra foi de outra filial: só a equivalência
    assert sistema.conta(None, "CX12", 12, "UN1") == "1 CX12 = 12 UN1"
    assert sistema.conta(None, "UN1", None, "KG1") == "1 UN1 = ? KG1"


def test_descricao_sem_a_anotacao_da_planilha():
    assert sistema.limpar("compra jan-set/2025: CERV X 750ML") == "CERV X 750ML"
    assert sistema.limpar("rateio do código 817523: LINGUICA") == "LINGUICA"
    assert sistema.limpar("REFRIG.CLASH\x92D") == "REFRIG.CLASH’D"
    assert sistema.limpar(None) == ""


def test_unidade_de_caixa_na_venda_e_so_rotulo():
    assert sistema.unidade_para_ler("UN1", "UN") == "UN1"
    assert sistema.unidade_para_ler("CX12", "UN") == "UN"
    assert sistema.unidade_para_ler(None, "KG") == "KG"


def test_trava_diz_as_notas_e_nao_fala_de_aba():
    notas = [{"Nº da nota": n, "FATOR PROVÁVEL": 12} for n in range(1, 8)]
    trava = sistema.trava_do_fator(fator.S_ERRADO, 1, 12, "x: ver a aba 'Notas a corrigir'", notas, ESTADOS)
    assert trava == "a sigla da nota dá 1, mas o custo indica 12: notas 1, 2, 3, 4, 5 e mais 2"
    assert "aba" not in sistema.trava_do_fator(fator.S_CONFERIR, 1, None, "custo fora: ver a aba 'Notas a corrigir'", [], ESTADOS)
    assert sistema.trava_do_fator(fator.S_CONFIRMADO, 12, 12, "", [], ESTADOS) == ""


def test_aviso_diz_a_nota_que_puxou_o_extremo():
    assert sistema.aviso_dos_extremos((9, 10, 12), ("1", "2")) == ""
    assert sistema.aviso_dos_extremos((0.9, 9.9, 12.9), ("101", "2")) == "valor mínimo muito abaixo do médio: nota 101"
    assert sistema.aviso_dos_extremos((6, 6.4, 87.6), ("1", "202")) == "valor máximo muito acima do médio: nota 202"
    assert sistema.aviso_dos_extremos((None, None, None), (None, None)) == ""


def _fator(cnpj, codigo, descricao, unidade, cad, declarado, sugerido, estado, q, valor, preco):
    return dict(zip(fator.CAB_FATOR, [
        cnpj, "F", codigo, "COD_ITEM", descricao, estado, None, None, unidade, cad, declarado, sugerido, "", None, None,
        "arquivo do cliente, preço de venda", 1, q, q * declarado, valor, valor / q / declarado, None, preco]
        + [None] * 7))


def _par(cnpj, venda, descricao, compra, descricao_compra, comprador, unidade, final, estado, conferir=""):
    r = dict.fromkeys(fator.CAB_PAR)
    r.update({"CNPJ da filial (venda)": cnpj, "COD_ITEM (venda)": venda, "Descrição de venda": descricao,
              "Medida da venda": "KG", "SITUAÇÃO DO FATOR": estado, "CÓDIGO DA COMPRA": compra,
              "Descrição da compra (cadastro)": descricao_compra, "CNPJ que comprou": comprador, "Filial que comprou": "01 - A",
              "Unidade na nota": unidade, "FATOR FINAL (1 unidade da nota = X de venda)": final, "O que conferir": conferir,
              "Como cheguei no fator do par": "compra e venda em KG", "Qtd na nota": 100, "Qtd vendida no período": 10,
              "VALOR DE VENDA (R$)": 290, "Custo na medida de venda (R$)": 20, "Custo ÷ preço": 0.69})
    return r


@pytest.fixture
def planilha(tmp_path):
    pasta = tmp_path / "serie" / "v13"
    pasta.mkdir(parents=True)
    numeros = ("c08", "c23", "c28", "c29", "c30", "c47", "c51", "c52", "c53")
    colunas = ["c00", "c01", "c02", "c03", "c04", "c05", "c07", "c09", "c10", "c12", "c14", "c20", "c25", "c43", "c44", "c49",
               *numeros]
    vazio = dict.fromkeys(colunas)
    itens = [
        {"c00": A, "c01": "10", "c03": "compra jan-set/2025: CERVEJA X", "c04": "CERVEJA X 500ML", "c05": "conferir — descrição diferente",
         "c07": "não precisa: compra e venda no mesmo código", "c20": "22030000", "c23": 60.0, "c47": 50.0, "c49": "UN1",
         "c51": 12.0, "c52": 15.0, "c53": 14.0},
        {"c00": A, "c01": "20", "c03": "PRESUNTO X PECA KG", "c07": "só entrada na base (sem saída no período)", "c23": 100.0,
         "c25": "KG1"},
        {"c00": A, "c01": "21", "c04": "PRESUNTO X FAT.KG", "c07": "sem par: saída sem entrada", "c47": 10.0, "c49": "KG1"},
        {"c00": A, "c01": "40", "c04": "SEM PAR", "c07": "sem par: saída sem entrada", "c08": 3.0, "c47": 1.0, "c49": "UN1"},
        {"c00": A, "c01": "51", "c04": "LINGUICA X (E) KG", "c07": "complemento v10: entra com outro código", "c09": "50",
         "c12": "o outro é comprado; este é vendido — fica com 98.5% da entrada", "c14": "mesmo produto: só muda o (E)",
         "c23": 30.0, "c47": 25.0, "c49": "KG1"},
        {"c00": B, "c01": "10", "c03": "CERVEJA X", "c04": "CERVEJA X 500ML", "c07": "não precisa: compra e venda no mesmo código",
         "c23": 5.0, "c47": 4.0, "c49": "UN1"},
        {"c00": B, "c01": "21", "c04": "PRESUNTO X FAT.KG", "c07": "sem par: saída sem entrada", "c47": 10.0, "c49": "KG1",
         "c51": 27.0, "c52": 31.0, "c53": 29.0},
        {"c00": B, "c01": "60", "c03": "SO NO RELATORIO", "c04": "SO NO RELATORIO", "c23": 24.0, "c43": "CX12 x12.000000000",
         "c28": 1.0, "c29": 3.0, "c30": 2.0,
         "c07": "não precisa: compra e venda no mesmo código", "c47": 2.0, "c49": "UN1"}]
    tipos = {c: pa.float64() if c in numeros else pa.string() for c in colunas}
    pq.write_table(pa.Table.from_pylist([{**vazio, **i} for i in itens], schema=pa.schema(list(tipos.items()))),
                   pasta / "dados.parquet")

    execucao = tmp_path / "execucao"
    execucao.mkdir()
    con = duckdb.connect(str(execucao / "relatorio_v5.duckdb"))
    con.execute("CREATE TABLE cad (cnpj VARCHAR, codigo VARCHAR, ncm VARCHAR, descricao VARCHAR)")
    con.executemany("INSERT INTO cad VALUES (?, ?, ?, ?)", [
        (A, "20", "16024900", "PRESUNTO X PECA KG"), (A, "50", "16010000", None), (A, "10", "", "CERVEJA X 500ML")])
    con.execute("CREATE TABLE estoque (cnpj VARCHAR, codigo VARCHAR, quantidade DOUBLE)")
    con.execute("INSERT INTO estoque VALUES (?, '10', 7)", [A])
    con.close()

    anteriores = tmp_path / "cat42_saidas.parquet"
    pq.write_table(pa.Table.from_pylist([
        {"cnpj": A, "cod": "20", "competencia": "2025-11", "cfop": "5405"},
        {"cnpj": A, "cod": "20", "competencia": "2025-12", "cfop": "5411"}]), anteriores)

    con = duckdb.connect()
    con.execute("CREATE TABLE cad (cnpj VARCHAR, codigo VARCHAR, unidade VARCHAR, descricao VARCHAR)")
    con.execute("INSERT INTO cad VALUES (?, '10', 'UN1', 'CERVEJA X 500ML'), (?, '10', 'UN1', 'CERVEJA ANTIGA')", [B, A])
    con.execute("CREATE TABLE venda (cnpj VARCHAR, codigo VARCHAR, preco DOUBLE)")
    con.execute("INSERT INTO venda VALUES (?, '51', 25)", [A])
    con.execute("CREATE TABLE aprovado AS SELECT '20' AS codigo")
    con.execute("CREATE TABLE linha (cnpj VARCHAR, codigo VARCHAR, unidade VARCHAR, comp VARCHAR, na_janela BOOLEAN, "
                "q DOUBLE, valor DOUBLE, custo_nota DOUBLE, numero VARCHAR)")
    con.executemany("INSERT INTO linha VALUES (?, ?, ?, ?, ?, ?, ?, ?, '77')", [
        (A, "20", "KG1", "2026-01", True, 60, 1080, 18), (A, "20", "KG1", "2026-02", True, 40, 920, 23),
        # compra antiga não entra no valor quando há compra no período
        (A, "20", "KG1", "2021-01", False, 10, 50, 5),
        (A, "10", "CX6", "2026-01", True, 4, 216, 54), (A, "10", "CX6", "2026-02", True, 6, 384, 64),
        (B, "10", "UN1", "2026-01", True, 5, 300, 60)])

    fatores = [
        _fator(A, "10", "CERVEJA X", "CX6", "UN1", 6, 6, fator.S_CONFIRMADO, 10, 600, 14),
        _fator(B, "10", "CERVEJA X", "UN1", "UN1", 1, 6, fator.S_ERRADO, 5, 300, 14),
        _fator(A, "20", "PRESUNTO X PECA KG", "KG1", "KG1", 1, 1, fator.S_CONFIRMADO, 100, 2000, None),
        _fator(A, "50", "LINGUICA X KG", "KG15", "UN1", 15, 15, fator.S_CONFIRMADO, 2, 540, None)]
    notas = [{"CNPJ da filial": B, "COD_ITEM": "10", "Unidade na nota": "UN1", "Nº da nota": "777", "FATOR PROVÁVEL": 6}]
    pares = [_par(A, "21", "PRESUNTO X FAT.KG", "20", "PRESUNTO X PECA KG", A, "KG1", 1.0, fator.S_CONFIRMADO),
             _par(B, "21", "PRESUNTO X FAT.KG", "20", "PRESUNTO X PECA KG", A, "KG1", 1.0, fator.S_CONFERIR, "custo de 3x")]
    aprovados = [{"CNPJ da filial": c, "COD_ITEM": "21", "Unid. de venda": "KG1", "NCM de venda": "16024900",
                  "Como achei": "mesma descrição"} for c in (A, B)]

    def gravar(recusados=frozenset()):
        destino = tmp_path / "saida.xlsx"
        contagem = sistema.gravar(
            con, str(destino), str(tmp_path), depara=str(tmp_path / "serie"), versao="v13", execucao=str(execucao),
            fatores=fatores, notas=notas, pares=pares, aprovados=aprovados, recusados=set(recusados),
            decidido_em="15/12/2026", estados=ESTADOS,
            fator_do_par=lambda c, v, dc, dv, custo, preco: fator.fator_do_par(
                fator.medida_de_venda(c, dc), fator.medida_de_venda(v, dv), dc, dv, custo, preco),
            saidas_anteriores=str(anteriores), periodo_saidas="jan-ago/2026")
        aba = openpyxl.load_workbook(destino)["De-para"]
        linhas = list(aba.iter_rows(values_only=True))
        campos = [c.campo for c in sistema.COLUNAS]
        return contagem, linhas[:2], [dict(zip(campos, r)) for r in linhas[2:]]
    return gravar


def test_e_o_leiaute_do_sistema_com_os_valores_em_cada_bloco(planilha):
    _, cabecalho, _ = planilha()
    valores = ["Valor unitário mínimo", "Valor unitário médio", "Valor unitário máximo"]
    assert [t for t in cabecalho[1] if t not in valores] == [c.titulo for c in COLUNAS_DEPARA]
    assert [x for x in cabecalho[0] if x] == ["Entrada", "Saída", "Como se ligaram"]
    for bloco in (ENTRADA, SAIDA):
        assert [c.titulo for c in sistema.COLUNAS if c.bloco == bloco][-3:] == valores


def test_valor_da_entrada_sai_na_unidade_da_venda(planilha):
    _, _, linhas = planilha()
    x = next(r for r in linhas if (r["cnpj"], r["codigo_saida"]) == (A, "10"))
    assert [x[f"valor_{c}_entrada"] for c in ("min", "medio", "max")] == pytest.approx([9, 10, 64 / 6])
    assert [x[f"valor_{c}_saida"] for c in ("min", "medio", "max")] == [12, 14, 15]
    # com a sigla errada, o valor já sai pelo fator sugerido
    y = next(r for r in linhas if (r["cnpj"], r["codigo_saida"]) == (B, "10"))
    assert (y["fator"], y["valor_medio_entrada"]) == (6, 10)
    # par com a compra de outra filial: o custo é o de quem comprou, só do período
    z = next(r for r in linhas if (r["cnpj"], r["codigo_saida"]) == (B, "21"))
    assert [z[f"valor_{c}_entrada"] for c in ("min", "medio", "max")] == [18, 20, 23]
    assert z["valor_medio_saida"] == 29
    # sem nota no C170, vale o que o de-para já trazia
    w = next(r for r in linhas if r["codigo_saida"] == "60")
    assert [w[f"valor_{c}_entrada"] for c in ("min", "medio", "max")] == [1, 2, 3]


def test_o_fator_leva_a_unidade_da_nota_para_a_da_venda(planilha):
    _, _, linhas = planilha()
    x = next(r for r in linhas if (r["cnpj"], r["codigo_saida"]) == (A, "10"))
    assert (x["casamento"], x["fator"], x["quantidade_entrada"], x["estoque_entrada"]) == ("casado", 6, 60, 7)
    assert (x["situacao_do_par"], x["vale_sozinho"], x["confianca"]) == ("não precisa", "sim", "alta")
    assert x["explicacao"].startswith("10 CX6 × 6 = 60 UN1, a R$ 10,00 (0,71 do preço de venda); confirmado por arquivo")
    # o mesmo código tem o mesmo texto dos dois lados: o do cadastro; o da nota vai para os avisos
    assert (x["descricao_entrada"], x["descricao_saida"]) == ("CERVEJA X 500ML", "CERVEJA X 500ML")
    assert x["avisos"] == "unidade: CX6 × UN1; na nota do fornecedor: 'CERVEJA X' (conferir — descrição diferente)"


def test_nota_com_a_sigla_errada_fica_pendente_com_o_fator_sugerido(planilha):
    _, _, linhas = planilha()
    x = next(r for r in linhas if (r["cnpj"], r["codigo_saida"]) == (B, "10"))
    assert (x["fator"], x["situacao_do_par"], x["vale_sozinho"]) == (6, "pendente", None)
    assert x["travas"] == "a sigla da nota dá 1, mas o custo indica 6: nota 777"


def test_em_cada_cnpj_os_casados_pelo_codigo_e_as_pontas_soltas_no_fim(planilha):
    _, _, linhas = planilha({(A, "20")})
    assert [(r["casamento"], r["codigo_saida"] or r["codigo_entrada"]) for r in linhas if r["cnpj"] == A] == [
        ("casado", "10"), ("casado", "21"), ("casado", "51"), ("entrada sem saída", "20"), ("saída sem entrada", "40")]


def test_entrada_sem_saida_diz_por_que_esta_so(planilha):
    contagem, _, linhas = planilha({(A, "20")})
    x = next(r for r in linhas if r["casamento"] == "entrada sem saída")
    assert x["explicacao"].endswith("; sem saída em jan-ago/2026")
    # a devolução de compra de 12/2025 não é venda
    assert x["avisos"] == "unidade: KG1 × KG1; última compra em 02/2026; teve saída até 11/2025, antes do período das saídas"
    assert contagem["entrada_sem_saida_que_ja_saiu"] == 1


def test_situacao_sem_a_versao_de_onde_o_item_veio():
    assert sistema.sem_jargao("fora do v5 — saída sem entrada") == "saída sem entrada"
    assert (sistema.sem_jargao("sem par"), sistema.sem_jargao(None), sistema.mes("2025-10"), sistema.mes(None)) == (
        "sem par", "", "10/2025", "")


def test_par_aprovado_casa_as_duas_pontas_soltas(planilha):
    contagem, _, linhas = planilha()
    x = next(r for r in linhas if (r["cnpj"], r["codigo_saida"]) == (A, "21"))
    assert (x["casamento"], x["codigo_entrada"], x["ficha_do_codigo"], x["fator"]) == ("casado", "20", "21", 1)
    assert (x["situacao_do_par"], x["decidido_por"], x["decidido_em"]) == ("aprovado", "item provável v13", "15/12/2026")
    # a peça que era 'entrada sem saída' deixa de ser ponta solta
    assert not [r for r in linhas if r["cnpj"] == A and r["casamento"] == "entrada sem saída"]
    # comprado por outra filial: a quantidade dela não é entrada deste CNPJ
    y = next(r for r in linhas if (r["cnpj"], r["codigo_saida"]) == (B, "21"))
    assert (y["quantidade_entrada"], y["situacao_do_par"], y["travas"]) == (None, "pendente", "custo de 3x")
    assert "a compra é da filial 01 - A" in y["avisos"]
    assert contagem["situacao"]["saída sem entrada"] == 1


def test_o_que_o_analista_recusou_volta_a_ser_ponta_solta(planilha):
    _, _, linhas = planilha({(A, "20")})
    assert {r["situacao_do_par"] for r in linhas if r["codigo_saida"] == "21"} == {"recusado"}
    assert [r["codigo_entrada"] for r in linhas if r["cnpj"] == A and r["casamento"] == "entrada sem saída"] == ["20"]


def test_par_revisado_converte_os_dois_cadastros_por_quilo(planilha):
    _, _, linhas = planilha()
    x = next(r for r in linhas if r["codigo_saida"] == "51")
    assert (x["codigo_entrada"], x["fator"], x["quantidade_entrada"]) == ("50", 15, 30)
    assert (x["situacao_do_par"], x["como_casou"], x["ncm_entrada"]) == ("aprovado", "mesmo produto", "16010000")
    assert "fica com 98,5%" in x["avisos"]


def test_compra_sem_nota_no_c170_usa_a_conversao_do_depara(planilha):
    _, _, linhas = planilha()
    x = next(r for r in linhas if r["codigo_saida"] == "60")
    assert (x["fator"], x["quantidade_entrada"], x["vale_sozinho"]) == (12, 24, None)
    assert x["explicacao"].startswith("2 CX12 × 12 = 24 UN1")
    assert "relatório do cliente" in x["avisos"]
