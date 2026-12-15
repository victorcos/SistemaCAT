"""Entrada sem saída × vendas do mesmo código na CAT 42 transmitida, com dados sintéticos.

Guarda o que `tools/entrada_sem_saida_outros_anos.py` promete: lê a CAT 42 de
dentro de zip (e de zip dentro de zip), com o mês de um dígito no nome; só conta
a saída (IND_OPER 1) do código-alvo da mesma filial; devolução de compra não é
venda; a descrição da venda é a do 0200 do mês; a triagem separa o mesmo
produto do código reaproveitado; o saldo vem do 1050 do mês pedido; e a leitura
dos TXT é reaproveitada quando nada mudou.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import zipfile

import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tools import entrada_sem_saida_outros_anos as es

CNPJ = "11222333000181"
OUTRA = "11222333000262"
TITULOS = ["CNPJ da filial", "COD_ITEM", "Situação do item", "EAN", *es.T_ENTRADA.values()]
OUTRAS = ["CNPJ da filial", "COD_ITEM", "Lado", "Fonte", "Texto", "Linhas", "Valor Total", "Data Mínima",
          "Data Máxima"]


def _depara(raiz) -> str:
    pasta = raiz / "serie" / "v13"
    pasta.mkdir(parents=True)
    so_entrada = "só entrada na base (sem saída no período)"
    linhas = [
        [CNPJ, "0100", so_entrada, "7891000100103", "ARROZ TIO JOAO 5 KG", "10063021", "1403", 40.0, "UN", 800.0,
         20.0, dt.date(2025, 1, 10), dt.date(2026, 3, 1), "060"],
        [CNPJ, "0200", "fora do v5 — " + so_entrada, "", "MACARRAO 500G", "19021900", "1403", 10.0, "UN", 50.0, 5.0,
         dt.date(2025, 11, 1), dt.date(2025, 11, 1), "060"],
        [OUTRA, "0100", "não precisa: compra e venda no mesmo código", "", "ARROZ", "10063021", "1403", 1.0, "UN",
         20.0, 20.0, dt.date(2026, 1, 5), dt.date(2026, 1, 5), "060"],
    ]
    ids = [f"c{i:02d}" for i in range(len(TITULOS))]
    pq.write_table(pa.table({i: [r[n] for r in linhas] for n, i in enumerate(ids)}), pasta / "dados.parquet")
    outras = [[CNPJ, "0100", "compra", "nota", "ARROZ T JOAO TP1 5KG", 3.0, 90.0, None, None]]
    pq.write_table(pa.table({f"a{n:02d}": [r[n] for r in outras] for n in range(len(OUTRAS))}),
                   pasta / "aba_09.parquet")
    meta = {"versao": "v13", "colunas": [{"id": i, "titulo": t} for i, t in zip(ids, TITULOS)],
            "abas": [{"nome": "Outras descrições", "cabecalho": OUTRAS, "arquivo": "aba_09.parquet"}]}
    (pasta / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return str(raiz / "serie")


def _cat(cnpj: str, mmaaaa: str, linhas: list[str]) -> bytes:
    corpo = [f"0000|{mmaaaa}|EMPRESA TESTE|{cnpj}|111|3550308|01|00", "0150|F1|FORNECEDOR|1058|44555666000172||1|1",
             *linhas]
    return ("\r\n".join(corpo) + "\r\n").encode("cp1252")


def _zips(raiz) -> str:
    janeiro = _cat(CNPJ, "012025", [
        "0200|0100|ARROZ TIO JOAO TIPO1 5KG|07891000100103|UN|10063021|7,00|",
        "0200|0300|OUTRO|1|UN|1|18,00|",
        "1050|0100|10,000|1,00|4,000|0,40",
        "1100|C1|15012025|001|1|0100|5405|3,000|||0",
        "1100|C1|15012025|002|1|0100|5405|2,000|||0",             # mesmo cupom: um documento
        "1100|C0|05012025|001|1|0100|5102|1,000|||0",             # antes da 1ª entrada da base
        "1100|C2|20012025|001|1|0100|5202|1,000|||0",             # devolução de compra: fora
        "1100|C3|21012025|001|0|0100|1403|50,000|||0",            # entrada: fora
        "1100|C4|22012025|001|1|0300|5405|9,000|||0",             # código fora do alvo
    ])
    dezembro = _cat(CNPJ, "122025", [
        "0200|0100|FEIJAO CARIOCA 1KG|07890000000001|UN|07133319|7,00|",
        "1050|0100|4,000|0,40|7,000|0,70",
        "1100|C9|10122025|001|1|0100|5405|2,000|||0",
    ])
    outra = _cat(OUTRA, "012025", ["0200|0100|ARROZ|1|UN|10063021|7,00|", "1100|C5|15012025|001|1|0100|5405|8,000|||0"])
    interno = io.BytesIO()
    with zipfile.ZipFile(interno, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"pasta/CAT5_SP_{CNPJ}_12_2025.txt", dezembro)
    caminho = raiz / "cat42.zip"
    with zipfile.ZipFile(caminho, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"CAT5_SP_{CNPJ}_1_2025.txt", janeiro)                # mês de um dígito
        z.writestr(f"CAT5_SP_{OUTRA}_01_2025.txt", outra)
        z.writestr("dezembro.zip", interno.getvalue())                  # zip dentro de zip
        z.writestr("leia.txt", b"nao e CAT")
    return str(caminho)


@pytest.fixture
def gerada(tmp_path):
    destino = tmp_path / "saida"
    codigo = es.principal([str(destino), "--depara", _depara(tmp_path), "--versao", "v13",
                           "--cat42", _zips(tmp_path), "--saldo-cat42", "2025-12", "--processos", "1",
                           "--periodo-entrada", "jan/2025 a mar/2026", "--periodo-venda", "jan-ago/2026"])
    assert codigo == 0
    livro = openpyxl.load_workbook(destino / "Entrada sem saída - vendas do mesmo código em outros anos (v13).xlsx")
    with open(destino / "_controle_entrada_sem_saida.json", encoding="utf-8") as f:
        return livro, json.load(f), destino


class TestEntradaSemSaida:
    def test_abas_e_cabecalho(self, gerada):
        livro, _, _ = gerada
        assert livro.sheetnames == ["Descrição aproximada", "Descrição divergente", "Leia-me"]
        cab = [c.value for c in livro["Descrição aproximada"][3]]
        assert len(cab) == 35 and cab[5] == "VALIDAÇÃO" and cab[34] == "Saldo final da CAT 42 de dez/2025 (qtd)"

    def test_venda_do_mesmo_produto(self, gerada):
        livro, _, _ = gerada
        linhas = [[c.value for c in r] for r in livro["Descrição aproximada"].iter_rows(min_row=4)]
        assert len(linhas) == 1
        r = linhas[0]
        assert r[0] == CNPJ and r[2] == "0100" and r[5] is None
        assert r[6] == "ARROZ TIO JOAO TIPO1 5KG" and r[8] == "5102, 5405" and r[9] == "2025"
        assert r[10] == dt.datetime(2025, 1, 5) and r[11] == dt.datetime(2025, 1, 15)
        assert r[12] == 2 and r[13] == 6 and r[15] == 5                   # sem devolução, entrada e outro código
        assert r[16] == "ARROZ TIO JOAO 5 KG" and r[22] == 800
        assert r[34] == 7                                                   # 1050 de dez/2025

    def test_codigo_reaproveitado_e_totais(self, gerada):
        livro, controle, _ = gerada
        linhas = [[c.value for c in r] for r in livro["Descrição divergente"].iter_rows(min_row=4)]
        assert len(linhas) == 1 and linhas[0][6] == "FEIJAO CARIOCA 1KG"
        assert linhas[0][31] == "outra medida e descrição diferente"
        t = controle["totais"]
        assert t["itens_alvo"] == 2 and t["nas_duas"] == 1 and t["sem_venda_em_outros_anos"] == 1
        assert t["compra_sem_venda_em_outros_anos"] == 50
        assert controle["cat42"]["arquivos"] == 3 and controle["cat42"]["de"] == "2025-01"
        assert controle["cat42"]["filiais_por_ano"] == {"2025": 2}

    def test_leitura_reaproveitada(self, gerada, monkeypatch, tmp_path):
        _, controle, destino = gerada

        def nao_le(_):
            raise AssertionError("leu de novo")

        monkeypatch.setattr(es, "ler_txt", nao_le)
        membros = es.membros_da_cat42([str(tmp_path / "cat42.zip")], str(destino / "_trabalho" / "zips_internos"))
        alvo = {CNPJ: ["0100", "0200"]}
        assert es.ler_cat42(membros, alvo, str(destino / "_trabalho"), 1)["arquivos"] == 3

    def test_leia_me(self, gerada):
        livro, _, _ = gerada
        texto = "\n".join(str(r[0].value) for r in livro["Leia-me"].iter_rows() if r[0].value)
        assert "na CAT 42 que o cliente transmitiu: jan/2025 a dez/2025" in texto
        assert "Aproximada: 1 linhas, 1 itens" in texto
