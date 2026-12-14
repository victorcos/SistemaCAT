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
        "|C800|59|00|123|10012025|10,00|0|0||900|CHAVE|0|10,00|0|0|0|0|",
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


def _ler(tmp_path, conteudo: bytes):
    import pyarrow.parquet as pq
    caminho = _gravar(tmp_path / "efd", _nome("202501"), conteudo)
    notas, c190 = str(tmp_path / "n.parquet"), str(tmp_path / "g.parquet")
    leitura = c100.ler_arquivo(caminho, notas, c190)
    return leitura, pq.read_table(notas).to_pydict(), pq.read_table(c190).to_pydict()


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

    def test_cupom_e_sat_sao_contados_e_nao_viram_nota(self, tmp_path):
        leitura, notas, _ = _ler(tmp_path, _efd())
        assert (leitura.c800, leitura.c860) == (1, 1)
        assert len(notas["TIPO"]) == 4

    def test_arquivo_cortado_nao_perde_a_ultima_nota(self, tmp_path):
        leitura, notas, _ = _ler(tmp_path, _efd(fim=False))
        assert not leitura.tem_9999
        assert len(notas["TIPO"]) == 4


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

        resumo = openpyxl.load_workbook(destino / c100.NOME_DO_RESUMO, read_only=True)
        controle = list(resumo["Controle_Arquivos"].iter_rows(values_only=True))
        assert controle[1][3:6] == (2, 6, 6)
        arquivos = list(resumo["Arquivos_EFD"].iter_rows(values_only=True))
        situacoes = sorted(r[-1] for r in arquivos[1:])
        assert situacoes[0].startswith("outra EFD")
        assert situacoes[1:] == ["usado", "usado"]
        cfop = [r for r in resumo["Loja_Mes_CFOP_CST_C190"].iter_rows(values_only=True)][1:]
        assert ("1102" not in {r[4] for r in cfop})
        assert sum(r[6] for r in cfop if r[4] == "5405") == 2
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
