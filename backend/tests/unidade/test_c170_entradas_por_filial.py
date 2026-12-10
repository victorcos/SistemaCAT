"""C170 de entradas por filial, com EFD ICMS/IPI sintética.

Guarda o que a ferramenta promete no topo de `tools/c170_entradas_por_filial.py`:
o item sai com a nota, o fornecedor e o cadastro **do próprio arquivo**; C170 de
nota de saída não entra; a leitura para no `|9999|` (a assinatura vem depois);
a retificadora vence a original; e a aba quebra antes do limite do Excel.
"""

from __future__ import annotations

import datetime as dt
import os

import openpyxl
import pytest

from tools import c170_entradas_por_filial as c170

CNPJ = "11222333000181"
ASSINATURA = bytes(range(256)) * 20


def _efd(competencia: str = "202501", cod_fin: str = "0", descricao: str = "ARROZ TIPO 1 5KG",
         fantasia: str = "07 - LOJA TESTE", itens_saida: int = 1) -> bytes:
    ano, mes = competencia[:4], competencia[4:]
    linhas = [
        f"|0000|019|{cod_fin}|01{mes}{ano}|28{mes}{ano}|EMPRESA TESTE LTDA|{CNPJ}||SP|111111111111|3550308|||A|0|",
        f"|0005|{fantasia}|01001000|RUA A|1||CENTRO|||x@y.z|",
        "|0150|F1|FORNECEDOR UM SA|01058|44555666000172||222222222222|3550308||RUA B|2||BAIRRO|",
        "|0150|F2|PRODUTOR PESSOA|01058||12345678909|333|3550308||RUA C|3||BAIRRO|",
        f"|0200|100|{descricao}|7891234567895||UN|00|10063021||||18,00|1234567|",
        "|0200|200|=FEIJAO (E) KG|||KG|00|07133399||||0||",
        # entrada com dois itens
        f"|C100|0|1|F1|55|00|1|123|3525{CNPJ}550010000001231000001230|10{'01'}{ano}|12{'01'}{ano}|1000,00||0|0|1000,00|9|0|0|0|1000,00|180,00|0|0|0|0|0|0|0|",
        "|C170|1|100|ARROZ FORN|10|UN|500,00|0|0|000|1102|001|500,00|18,00|90,00|0|0|0|0|||0|0|0|50|0|0|0|0|0|50|0|0|0|0|0|1.1.1|0|",
        "|C170|2|200|FEIJAO FORN|2,5|KG|500,00|1,50|0|060|1403|001|0|0|0|0|0|0|0|||0|0|0|50|0|0|0|0|0|50|0|0|0|0|0|1.1.1|0|",
        "|C190|000|1102|18,00|500,00|500,00|90,00|0|0|0|0||",
        # saída própria com item: não é entrada
        f"|C100|1|0|F2|55|00|1|9|3525{CNPJ}550010000000091000000090|15{mes}{ano}|15{mes}{ano}|50,00||0|0|50,00|9|0|0|0|0|0|0|0|0|0|0|0|0|",
        *[f"|C170|{i}|100|X|1|UN|50,00|0|0|000|5102|001|0|0|0|0|0|0|0|||0|0|0|01|0|0|0|0|0|01|0|0|0|0|0||0|"
          for i in range(1, itens_saida + 1)],
        # entrada de produtor, fornecedor por CPF, item sem 0200
        f"|C100|0|0|F2|55|00|1|77|3525{CNPJ}550010000000771000000770|20{mes}{ano}|20{mes}{ano}|30,00||0|0|30,00|9|0|0|0|0|0|0|0|0|0|0|0|0|",
        "|C170|1|999|SEM CADASTRO|1|UN|30,00|0|0|041|1102|001|0|0|0|0|0|0|0|||0|0|0|70|0|0|0|0|0|70|0|0|0|0|0||0|",
        "|C990|14|",
        "|9999|20|",
    ]
    return ("\r\n".join(linhas) + "\r\n").encode("cp1252") + ASSINATURA


def _gravar(pasta, nome: str, conteudo: bytes) -> str:
    os.makedirs(pasta, exist_ok=True)
    caminho = os.path.join(pasta, nome)
    with open(caminho, "wb") as f:
        f.write(conteudo)
    return caminho


def _nome(competencia: str, sufixo: str = "0-AAAA") -> str:
    return f"{CNPJ}-111111111111-{competencia}01-{competencia}28-{sufixo}-SPED-EFD.txt"


class TestLeitura:
    def test_item_de_entrada_sai_com_nota_fornecedor_e_cadastro(self, tmp_path):
        caminho = _gravar(tmp_path, _nome("202501"), _efd())
        leitura, colunas = c170.ler_arquivo(caminho)
        assert leitura.cnpj == CNPJ
        assert leitura.competencia == "2025-01"
        assert leitura.fantasia == "07 - LOJA TESTE"
        assert leitura.tem_9999
        assert leitura.c170_entrada == 3
        assert colunas["COD_ITEM"] == ["100", "200", "999"]
        assert colunas["NUM_DOC"] == ["123", "123", "77"]
        assert colunas["FORNECEDOR"][0] == "FORNECEDOR UM SA"
        assert colunas["CNPJ_CPF_FORN"] == ["44555666000172", "44555666000172", "12345678909"]
        assert colunas["DESCR_ITEM"][:2] == ["ARROZ TIPO 1 5KG", "=FEIJAO (E) KG"]
        assert colunas["COD_BARRA"][0] == "7891234567895"
        assert colunas["NCM"][0] == "10063021"
        assert colunas["CEST"][0] == "1234567"
        assert colunas["DESCR_COMPL"][1] == "FEIJAO FORN"
        assert colunas["VL_DESC"][1] == "1,50"
        assert colunas["CFOP"] == ["1102", "1403", "1102"]
        assert colunas["C100_VL_ICMS"][0] == "180,00"
        assert colunas["COD_CTA"][0] == "1.1.1"

    def test_saida_nao_entra_e_e_contada(self, tmp_path):
        caminho = _gravar(tmp_path, _nome("202501"), _efd(itens_saida=4))
        leitura, colunas = c170.ler_arquivo(caminho)
        assert leitura.c100_saida == 1
        assert leitura.c170_de_saida == 4
        assert "5102" not in colunas["CFOP"]

    def test_item_sem_cadastro_fica_com_descricao_vazia_e_contado(self, tmp_path):
        caminho = _gravar(tmp_path, _nome("202501"), _efd())
        leitura, colunas = c170.ler_arquivo(caminho)
        assert leitura.item_sem_0200 == 1
        assert colunas["DESCR_ITEM"][2] == ""

    def test_para_no_9999_e_nao_le_a_assinatura(self, tmp_path):
        caminho = _gravar(tmp_path, _nome("202501"), _efd())
        leitura, _ = c170.ler_arquivo(caminho)
        assert leitura.linhas_tortas == 0

    def test_arquivo_cortado_avisa_sem_9999(self, tmp_path):
        cortado = _efd().split(b"|9999|")[0]
        caminho = _gravar(tmp_path, _nome("202501"), cortado)
        leitura, colunas = c170.ler_arquivo(caminho)
        assert not leitura.tem_9999
        assert len(colunas["COD_ITEM"]) == 3


class TestVersoes:
    def test_retificadora_vence_a_original(self):
        original = c170.Leitura("a.txt", "a", 0, 1, 100.0, cnpj=CNPJ, competencia="2025-01", cod_fin="0")
        retif = c170.Leitura("b.txt", "b", 0, 1, 50.0, cnpj=CNPJ, competencia="2025-01", cod_fin="1")
        escolhidas, descartadas = c170.escolher_versoes([original, retif])
        assert [x.arquivo for x in escolhidas] == ["b.txt"]
        assert descartadas[0][0].arquivo == "a.txt"
        assert "b.txt" in descartadas[0][1]

    def test_sem_0000_e_descartado_com_motivo(self):
        torto = c170.Leitura("x.txt", "x", 0, 1, 1.0)
        escolhidas, descartadas = c170.escolher_versoes([torto])
        assert not escolhidas
        assert descartadas[0][1] == "sem 0000 legível"


class TestPonta:
    def test_planilha_da_filial_e_resumo(self, tmp_path):
        local = tmp_path / "local"
        rede = tmp_path / "rede"
        _gravar(local, _nome("202501"), _efd("202501"))
        # o mesmo arquivo na rede é ignorado; o de fevereiro só existe lá
        _gravar(rede, _nome("202501"), _efd("202501"))
        _gravar(rede, _nome("202502"), _efd("202502", descricao="ARROZ NOVO 5KG",
                                            fantasia="07 - LOJA NOVA"))
        # pasta de certificado não é aberta
        _gravar(rede / "05 - CERTIFICADO", "nao_abrir.txt", b"|0000|segredo|")
        destino = tmp_path / "saida"
        codigo = c170.principal([str(destino), "--origem", str(local), "--origem", str(rede),
                                 "--leitores", "1", "--escritores", "1"])
        assert codigo == 0

        planilha = destino / c170.nome_da_planilha(CNPJ, "07 - LOJA NOVA")
        livro = openpyxl.load_workbook(planilha, read_only=True)
        aba = livro["C170_1"]
        linhas = list(aba.iter_rows(values_only=True))
        assert list(linhas[0]) == list(c170.COLUNAS)
        assert len(c170.COLUNAS) == 54
        dados = [dict(zip(c170.COLUNAS, r)) for r in linhas[1:]]
        assert len(dados) == 6
        assert [d["COMPETENCIA"] for d in dados] == ["2025-01"] * 3 + ["2025-02"] * 3
        # a descrição é a do arquivo de cada mês, não a mais recente
        assert dados[0]["DESCR_ITEM"] == "ARROZ TIPO 1 5KG"
        assert dados[3]["DESCR_ITEM"] == "ARROZ NOVO 5KG"
        # texto que começa com "=" continua texto
        assert dados[1]["DESCR_ITEM"] == "=FEIJAO (E) KG"
        assert dados[0]["LOJA"] == "07 - LOJA NOVA"
        assert dados[0]["DT_DOC"] == dt.datetime(2025, 1, 10)
        assert dados[1]["QTD"] == pytest.approx(2.5)
        assert dados[0]["VL_DOC"] == pytest.approx(1000.0)
        assert dados[1]["VL_DESC"] == pytest.approx(1.5)
        assert dados[0]["CST_IPI"] is None
        assert dados[0]["CFOP"] == "1102"
        assert dados[0]["ARQUIVO"] == _nome("202501")

        resumo = openpyxl.load_workbook(destino / c170.NOME_DO_RESUMO, read_only=True)
        assert resumo.sheetnames == ["Controle_Arquivos", "Arquivos_EFD", "Loja_Mes",
                                     "Loja_Mes_CFOP_CST", "Fornecedor", "NCM_CST_CFOP"]
        controle = list(resumo["Controle_Arquivos"].iter_rows(values_only=True))
        assert controle[1][:5] == (CNPJ, "07 - LOJA NOVA", 2, 6, 1)
        assert controle[1][6:] == ("2025-01", "2025-02")
        arquivos = list(resumo["Arquivos_EFD"].iter_rows(values_only=True))[1:]
        assert len(arquivos) == 2
        assert {a[4] for a in arquivos} == {str(local), str(rede)}
        loja_mes = list(resumo["Loja_Mes"].iter_rows(values_only=True))[1:]
        assert loja_mes[0][2:5] == ("2025-01", 3, pytest.approx(1030.0))

    def test_retomada_nao_le_de_novo(self, tmp_path):
        origem = tmp_path / "o"
        _gravar(origem, _nome("202501"), _efd())
        destino = tmp_path / "d"
        assert c170.principal([str(destino), "--origem", str(origem), "--leitores", "1",
                               "--escritores", "1"]) == 0
        parte = next((destino / "partes").glob("*.parquet"))
        antes = parte.stat().st_mtime_ns
        assert c170.principal([str(destino), "--origem", str(origem), "--leitores", "1",
                               "--escritores", "1"]) == 0
        assert parte.stat().st_mtime_ns == antes

    def test_planilha_pronta_nao_e_refeita(self, tmp_path):
        origem = tmp_path / "o"
        _gravar(origem, _nome("202501"), _efd())
        destino = tmp_path / "d"
        assert c170.principal([str(destino), "--origem", str(origem), "--leitores", "1",
                               "--escritores", "1"]) == 0
        planilha = destino / c170.nome_da_planilha(CNPJ, "07 - LOJA TESTE")
        antes = planilha.stat().st_mtime_ns
        assert c170.principal([str(destino), "--origem", str(origem), "--leitores", "1",
                               "--escritores", "1"]) == 0
        assert planilha.stat().st_mtime_ns == antes
        controle = list(openpyxl.load_workbook(destino / c170.NOME_DO_RESUMO, read_only=True)
                        ["Controle_Arquivos"].iter_rows(values_only=True))
        assert controle[1][3:5] == (3, 1)

    def test_quebra_em_abas_antes_do_limite(self, tmp_path, monkeypatch):
        monkeypatch.setattr(c170, "LINHAS_POR_ABA", 2)
        origem = tmp_path / "o"
        _gravar(origem, _nome("202501"), _efd())
        parte = c170.extrair_parte(c170.achar_arquivos([str(origem)])[0], str(tmp_path))
        resultado = c170.gravar_filial(CNPJ, "LOJA", [(str(tmp_path / parte.parte), parte.arquivo,
                                                      CNPJ, "2025-01")], str(tmp_path), str(tmp_path))
        assert resultado["abas"] == 2
        assert resultado["linhas"] == 3
        livro = openpyxl.load_workbook(tmp_path / resultado["arquivo"], read_only=True)
        assert livro.sheetnames == ["C170_1", "C170_2"]
