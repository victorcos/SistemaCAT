"""Notas sem item por filial, com EFD ICMS/IPI sintética.

Guarda o que `tools/c100_sem_item_por_filial.py` promete: a entrada com item
fica de fora (está na planilha do C170) e a sem item entra; toda saída entra,
com o resumo dos C190 dela; o cupom e o SAT são contados e não viram linha; a
última nota de um arquivo cortado não se perde; e a planilha, o CSV de chaves e
o resumo saem com as mesmas contagens da leitura.
"""

from __future__ import annotations

import csv
import datetime as dt
import os

import openpyxl
import pytest

from tools import c100_sem_item_por_filial as c100

CNPJ = "11222333000181"
ASSINATURA = bytes(range(256)) * 20
CHAVE_ENTRADA = f"3525{CNPJ}550010000000551000000550"
CHAVE_SAIDA_55 = f"3525{CNPJ}550010000000091000000090"
CHAVE_SAIDA_65 = f"3525{CNPJ}650010000000071000000070"
CHAVE_SAT_ST = f"3525{CNPJ}590000771315849025149689"
CHAVE_SAT = f"3525{CNPJ}590000771315849033096874"


def _efd(competencia: str = "202501", cod_fin: str = "0", fim: bool = True) -> bytes:
    ano, mes = competencia[:4], competencia[4:]
    d = f"10{mes}{ano}"
    linhas = [
        f"|0000|019|{cod_fin}|01{mes}{ano}|28{mes}{ano}|EMPRESA TESTE LTDA|{CNPJ}||SP|111111111111|3550308|||A|0|",
        "|0005|07 - LOJA TESTE|01001000|RUA A|1||CENTRO|||x@y.z|",
        "|0150|F1|FORNECEDOR UM SA|01058|44555666000172||222222222222|3550308||RUA B|2||BAIRRO|",
        "|0150|C1|CLIENTE PJ LTDA|01058|77888999000155||444|3550308||RUA D|4||BAIRRO|",
        "|C001|0|",
        # entrada de terceiro com item: fica de fora
        f"|C100|0|1|F1|55|00|1|123|3525{CNPJ}550010000001231000001230|{d}|{d}|1000,00||0|0|1000,00|9|0|0|0|1000,00|180,00|0|0|0|0|0|0|0|",
        "|C170|1|100|ARROZ|10|UN|1000,00|0|0|000|1102|001|1000,00|18,00|180,00|0|0|0|0|||0|0|0|50|0|0|0|0|0|50|0|0|0|0|0||0|",
        "|C190|000|1102|18,00|1000,00|1000,00|180,00|0|0|0|0||",
        # entrada própria sem item, dois analíticos
        f"|C100|0|0|F1|55|00|1|55|{CHAVE_ENTRADA}|{d}|{d}|300,00||0|0|300,00|9|0|0|0|100,00|18,00|0|0|0|0|0|0|0|",
        "|C110|X|INFORMACAO|",
        "|C190|000|1949|18,00|100,00|100,00|18,00|0|0|0|0||",
        "|C190|060|1411|0|200,00|0|0|0|0|0|0||",
        # saída modelo 55 com ST
        f"|C100|1|0|C1|55|00|1|9|{CHAVE_SAIDA_55}|{d}|{d}|500,00||0|0|500,00|9|0|0|0|0|0|0|0|0|0|0|0|0|",
        "|C190|060|5405|0|500,00|0|0|0|0|0|0||",
        # NFC-e sem participante
        f"|C100|1|0||65|00|1|7|{CHAVE_SAIDA_65}|{d}||25,50||0|0|25,50|9|0|0|0|25,50|4,59|0|0|0|0|0|0|0|",
        "|C190|000|5102|18,00|25,50|25,50|4,59|0|0|0|0||",
        # saída cancelada, sem analítico e sem chave
        "|C100|1|0||65|02|1|8||||||||||||||||||||",
        # dois cupons SAT: um com item em ST, outro sem; um C855 no meio não atrapalha
        f"|C800|59|00|584902|{d}|81,4|0,29|1,34||77131|{CHAVE_SAT_ST}|5|81,4|0|1,4|0|0|",
        "|C850|060|5405|0|73,61|0|0||",
        "|C850|000|5102|18|7,79|7,79|1,4||",
        "|C855|X|",
        f"|C800|59|00|584903|{d}|10,00|0|0|12345678909|77131|{CHAVE_SAT}|0|10,00|0|1,8|0|0|",
        "|C850|000|5102|18|10,00|10,00|1,8||",
        "|C860|59|900|10012025|1|5|",
    ]
    if fim:
        linhas += ["|C990|20|", "|9999|30|"]
    conteudo = ("\r\n".join(linhas) + "\r\n").encode("cp1252")
    return conteudo + ASSINATURA if fim else conteudo


def _gravar(pasta, nome: str, conteudo: bytes) -> str:
    os.makedirs(pasta, exist_ok=True)
    caminho = os.path.join(pasta, nome)
    with open(caminho, "wb") as f:
        f.write(conteudo)
    return caminho


def _nome(competencia: str, sufixo: str = "0-AAAA") -> str:
    return f"{CNPJ}-111111111111-{competencia}01-{competencia}28-{sufixo}-SPED-EFD.txt"


def _ler(tmp_path, conteudo: bytes, com_sat: bool = False):
    import pyarrow.parquet as pq
    caminho = _gravar(tmp_path / "efd", _nome("202501"), conteudo)
    destinos = c100.Destinos.da_parte(str(tmp_path / "x.notas.parquet"))
    leitura = c100.ler_arquivo(caminho, destinos)
    lidos = [pq.read_table(p).to_pydict() for p in destinos.todos()]
    return (leitura, *lidos) if com_sat else (leitura, *lidos[:2])


class TestLeitura:
    def test_entrada_com_item_fica_de_fora_e_sem_item_entra(self, tmp_path):
        leitura, notas, _ = _ler(tmp_path, _efd())
        assert leitura.c100_entrada == 2
        assert leitura.c100_entrada_com_item == 1
        assert leitura.c100_entrada_sem_item == 1
        assert notas["TIPO"].count(c100.ENTRADA) == 1
        assert notas["NUM_DOC"][0] == "55"
        assert notas["PARTICIPANTE"][0] == "FORNECEDOR UM SA"

    def test_toda_saida_entra_com_o_participante_quando_ha(self, tmp_path):
        leitura, notas, _ = _ler(tmp_path, _efd())
        assert leitura.c100_saida == 3
        assert notas["TIPO"].count(c100.SAIDA) == 3
        assert notas["CNPJ_CPF_PART"][1:] == ["77888999000155", "", ""]
        assert notas["CHV_NFE"][1:] == [CHAVE_SAIDA_55, CHAVE_SAIDA_65, ""]
        assert leitura.nota_sem_0150 == 0

    def test_c190_vai_com_a_linha_da_nota_e_o_da_entrada_com_item_nao(self, tmp_path):
        leitura, notas, c190 = _ler(tmp_path, _efd())
        assert leitura.c190_gravado == 4
        assert "1102" not in c190["CFOP"]
        assert c190["LINHA"][:2] == [notas["LINHA"][0]] * 2

    def test_cupom_sat_vira_linha_propria_com_o_resumo_do_c850(self, tmp_path):
        leitura, notas, _, sat, c850 = _ler(tmp_path, _efd(), com_sat=True)
        assert (leitura.c800, leitura.c850, leitura.c860) == (2, 3, 1)
        assert len(notas["TIPO"]) == 4  # o cupom não vira nota
        assert sat["CHV_CFE"] == [CHAVE_SAT_ST, CHAVE_SAT]
        assert sat["CFOPS"] == ["5102 / 5405", "5102"]
        assert sat["CSTS_ICMS"] == ["000 / 060", "000"]
        assert sat["INDICIO_ST"] == ["sim", ""]
        assert sat["QTD_C850"] == ["2", "1"]
        assert sat["CNPJ_CPF"][1] == "12345678909"
        assert leitura.c800_com_st == 1
        linha = c850["CFOP"].index("5102")
        assert c850["QTD_C850"][linha] == 2
        assert c850["VL_OPR"][linha] == pytest.approx(17.79)
        assert c850["VL_ICMS"][linha] == pytest.approx(3.2)

    def test_c850_sem_cupom_e_contado(self, tmp_path):
        conteudo = _efd().replace(b"|C001|0|", b"|C001|0|\r\n|C850|000|5102|18|1|1|0,18||")
        leitura, *_ = _ler(tmp_path, conteudo)
        assert leitura.c850_sem_c800 == 1

    def test_arquivo_cortado_nao_perde_a_ultima_nota(self, tmp_path):
        leitura, notas, _ = _ler(tmp_path, _efd(fim=False))
        assert not leitura.tem_9999
        assert len(notas["TIPO"]) == 4


class TestCriterioDeSt:
    @pytest.mark.parametrize("cst, cfop", [
        ("060", "5405"), ("000", "5102"), ("010", "5102"), ("500", "5102"), ("101", "5102"),
        ("000", "5.405"), ("090", "5656"), ("041", "5102"), ("", ""), ("070", "1411"),
    ])
    def test_python_e_sql_dao_a_mesma_resposta(self, cst, cfop):
        import duckdb
        sql = (f"SELECT {c100.SQL_CST_ST.format(cst='?')} OR "
               f"{c100.SQL_CFOP_ST.format(cfop='?')}")
        assert duckdb.execute(sql, [cst, cst, cfop]).fetchone()[0] == c100.tem_st(cst, cfop)


def _origem(tmp_path) -> str:
    pasta = tmp_path / "origem"
    _gravar(pasta, _nome("202501"), _efd("202501"))
    _gravar(pasta, _nome("202502"), _efd("202502"))
    # retificadora de fevereiro: vence a original
    _gravar(pasta / "retif", _nome("202502", "1-BBBB"), _efd("202502", cod_fin="1"))
    return str(pasta)


class TestMontagem:
    def test_planilha_chaves_e_resumo_batem_com_a_leitura(self, tmp_path):
        destino = tmp_path / "saida"
        assert c100.principal([str(destino), "--origem", _origem(tmp_path),
                               "--leitores", "1", "--escritores", "1"]) == 0
        planilha = destino / c100.nome_da_planilha(CNPJ, "07 - LOJA TESTE")
        livro = openpyxl.load_workbook(planilha, read_only=True)
        assert livro.sheetnames == ["ENTRADA_SEM_ITEM_1", "SAIDA_1"]
        entradas = list(livro["ENTRADA_SEM_ITEM_1"].iter_rows(values_only=True))
        cab = entradas[0]
        assert cab == c100.COLUNAS
        assert len(entradas) == 3  # duas competências, uma nota cada
        linha = dict(zip(cab, entradas[1]))
        assert linha["COMPETENCIA"] == "2025-01"
        assert linha["CFOPS"] == "1411 / 1949"
        assert linha["CSTS_ICMS"] == "000 / 060"
        assert linha["QTD_C190"] == 2
        assert linha["C190_VL_OPR"] == pytest.approx(300.0)
        assert linha["INDICIO_ST"] == "sim"
        assert linha["DT_DOC"] == dt.datetime(2025, 1, 10)
        saidas = [dict(zip(cab, r)) for r in list(livro["SAIDA_1"].iter_rows(values_only=True))[1:]]
        assert len(saidas) == 6
        nfce = next(s for s in saidas if s["COD_MOD"] == "65" and s["COD_SIT"] == "00")
        assert nfce["INDICIO_ST"] is None
        assert nfce["VL_ICMS"] == pytest.approx(4.59)
        cancelada = next(s for s in saidas if s["COD_SIT"] == "02")
        assert cancelada["QTD_C190"] == 0 and cancelada["CHV_NFE"] is None
        livro.close()

        csv_chaves = destino / c100.PASTA_DAS_CHAVES / (planilha.stem + "_chaves.csv")
        with open(csv_chaves, encoding="utf-8") as f:
            chaves = list(csv.DictReader(f, delimiter=";"))
        assert len(chaves) == 6  # 3 chaves por competência; a cancelada não tem
        assert {c["TIPO"] for c in chaves} == {"ENTRADA SEM ITEM", "SAIDA"}
        assert {c["INDICIO_ST"] for c in chaves if c["CHV_NFE"] == CHAVE_SAIDA_55} == {"sim"}

        csv_sat = destino / c100.PASTA_DAS_CHAVES / (planilha.stem + "_chaves_sat.csv")
        with open(csv_sat, encoding="utf-8") as f:
            sat = list(csv.DictReader(f, delimiter=";"))
        assert len(sat) == 4  # dois cupons por competência
        assert [c["INDICIO_ST"] for c in sat if c["CHV_CFE"] == CHAVE_SAT_ST] == ["sim", "sim"]
        assert {c["INDICIO_ST"] for c in sat if c["CHV_CFE"] == CHAVE_SAT} == {""}

        resumo = openpyxl.load_workbook(destino / c100.NOME_DO_RESUMO, read_only=True)
        controle = list(resumo["Controle_Arquivos"].iter_rows(values_only=True))
        assert controle[1][3:8] == (2, 6, 6, 4, 4)
        arquivos = list(resumo["Arquivos_EFD"].iter_rows(values_only=True))
        situacoes = sorted(r[-1] for r in arquivos[1:])
        assert situacoes[0].startswith("outra EFD")
        assert situacoes[1:] == ["usado", "usado"]
        cfop = [r for r in resumo["Loja_Mes_CFOP_CST"].iter_rows(values_only=True)][1:]
        assert "1102" not in {r[5] for r in cfop}
        assert sum(r[7] for r in cfop if r[5] == "5405" and r[4] == "C190") == 2
        assert sum(r[7] for r in cfop if r[5] == "5102" and r[4] == "C850") == 4
        modelo = [r for r in resumo["Loja_Mes_Tipo_Modelo"].iter_rows(values_only=True)][1:]
        sat_jan = next(r for r in modelo if r[2] == "2025-01" and r[3] == c100.SAIDA_SAT)
        assert sat_jan[4:9] == ("59", 2, 2, 0, 1)
        assert sat_jan[9] == pytest.approx(91.4)
        nfe_jan = next(r for r in modelo if r[2] == "2025-01" and r[3] == c100.SAIDA
                       and r[4] == "55")
        assert nfe_jan[8] == 1
        resumo.close()

    def test_rodar_de_novo_aproveita_as_partes_e_a_planilha(self, tmp_path):
        destino = tmp_path / "saida"
        origem = _origem(tmp_path)
        args = [str(destino), "--origem", origem, "--leitores", "1", "--escritores", "1"]
        assert c100.principal(args) == 0
        planilha = destino / c100.nome_da_planilha(CNPJ, "07 - LOJA TESTE")
        antes = os.path.getmtime(planilha)
        assert c100.principal(args) == 0
        assert os.path.getmtime(planilha) == antes

    def test_planilha_pronta_sem_csv_refaz_so_o_csv(self, tmp_path):
        # foi o caso real: a planilha fechou e o CSV de chaves caiu por memória
        destino = tmp_path / "saida"
        args = [str(destino), "--origem", _origem(tmp_path), "--leitores", "1",
                "--escritores", "1"]
        assert c100.principal(args) == 0
        planilha = destino / c100.nome_da_planilha(CNPJ, "07 - LOJA TESTE")
        csv_chaves = destino / c100.PASTA_DAS_CHAVES / (planilha.stem + "_chaves.csv")
        antes = os.path.getmtime(planilha)
        os.remove(csv_chaves)
        assert c100.principal(args) == 0
        assert os.path.getmtime(planilha) == antes
        with open(csv_chaves, encoding="utf-8") as f:
            assert sum(1 for _ in f) == 7  # cabeçalho + 6 chaves

    def test_aba_quebra_no_limite(self, tmp_path, monkeypatch):
        monkeypatch.setattr(c100, "LINHAS_POR_ABA", 4)
        destino = tmp_path / "saida"
        assert c100.principal([str(destino), "--origem", _origem(tmp_path),
                               "--leitores", "1", "--escritores", "1"]) == 0
        livro = openpyxl.load_workbook(destino / c100.nome_da_planilha(CNPJ, "07 - LOJA TESTE"),
                                       read_only=True)
        assert livro.sheetnames == ["ENTRADA_SEM_ITEM_1", "SAIDA_1", "SAIDA_2"]
        assert sum(1 for _ in livro["SAIDA_2"].iter_rows()) == 3  # cabeçalho + 2
        livro.close()
