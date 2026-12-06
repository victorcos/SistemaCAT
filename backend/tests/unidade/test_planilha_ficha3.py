"""A Ficha 3 no leiaute do papel de trabalho, e o cabeçalho padrão do projeto.

O leiaute é o que o cliente confere contra a entrega de outro escritório: faixa
por bloco, título e o número do campo da CAT 42 embaixo. O cabeçalho azul com
Arial 10 branco vale para **todas** as planilhas do projeto (pedido do Victor,
18/09/2026), e por isso o teste do estilo olha uma planilha comum, não só esta.
"""

import csv
from datetime import date
from decimal import Decimal

import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from cat.infraestrutura.analitico.razao import ESQUEMA_FICHA3, ESQUEMA_FICHAS
from cat.infraestrutura.planilhas.conferencia import (
    ALTURA_DO_CABECALHO,
    AZUL_DO_CABECALHO,
    Coluna,
    _faixas,
)
from cat.infraestrutura.planilhas.razao import COLUNAS_FICHA3, gerar_ficha3, gerar_fichas


def d(v) -> Decimal:
    return Decimal(str(v))


def _linha(**campos) -> dict:
    base = {
        "cnpj": "11111111000191", "codigo": "X", "descricao": "Refrigerante cola 2L",
        "ncm": "22021000", "unidade_estoque": "UN", "numero": 1, "data": date(2021, 1, 5),
        "especie": "entrada", "devolucao": False, "cfop": "1403", "cst_icms": "060",
        "documento": "4" * 44, "origem": "efd", "enquadramento": None,
        "enquadramento_indefinido": False, "ficha_retirada": False, "corrigida": False,
        "unidade_origem": "UN",
        "fator_conversao": d(1), "unidade_sem_fator": False, "quantidade": d(10),
        "valor_item": d(100), "icms_suportado": d(20), "valor_unitario_usado": d(2),
        "icms_efetivo": None, "aliquota": None, "aliquota_documento": None,
        "aliquota_origem": None, "reducao_base": None,
        "saldo_quantidade": d(10), "saldo_unitario": d(2), "saldo_valor": d(20),
        "ressarcimento": d(0), "complemento": d(0), "chave": "4" * 44, "numero_item": 1,
        "modelo": "55", "participante": "F1", "numero_documento": "1", "serie": "1",
        "codigo_original": None, "credito_operacao_propria": d(0),
        "criterio_do_suportado": None, "filial_do_destaque": None, "suportado_a_estimar": False,
        "criterio_do_efetivo": None,
    }
    base.update(campos)
    return base


@pytest.fixture
def ficha3(tmp_path):
    """Uma entrada, uma venda a consumidor e uma saída para outro estado."""
    linhas = [
        _linha(),
        _linha(numero=2, data=date(2021, 1, 6), especie="saida", cfop="5405", cst_icms="560",
               enquadramento=1, quantidade=d(-2), valor_item=d(30), icms_suportado=d(-4),
               icms_efetivo=d("2.88"), aliquota=d(18), aliquota_documento=d(18), reducao_base=d(52),
               saldo_quantidade=d(8), saldo_valor=d(16), complemento=d(0), ressarcimento=d("1.12")),
        _linha(numero=3, data=date(2021, 2, 8), especie="saida", cfop="6102", cst_icms="500",
               enquadramento=4, quantidade=d(-1), valor_item=d(9), icms_suportado=d(-2),
               icms_efetivo=d("0.63"), aliquota_documento=d(4), saldo_quantidade=d(-1), saldo_valor=d(14),
               ressarcimento=d("1.37"), credito_operacao_propria=d("0.63")),
    ]
    caminho = tmp_path / "ficha3.parquet"
    pq.write_table(pa.Table.from_pydict(
        {c: [l[c] for l in linhas] for c in ESQUEMA_FICHA3.names}, schema=ESQUEMA_FICHA3),
        str(caminho))
    return caminho


@pytest.fixture
def planilha(ficha3, tmp_path):
    caminho = tmp_path / "ficha3.xlsx"
    assert gerar_ficha3(str(ficha3), str(caminho)) == 3
    return openpyxl.load_workbook(str(caminho)).active


def _coluna(aba, titulo: str) -> int:
    titulos = [c.value for c in aba[2]]
    return titulos.index(titulo) + 1


class TestCabecalhoEmBlocos:
    def test_tres_linhas_faixa_titulo_e_numero(self, planilha):
        assert planilha.cell(row=1, column=1).value == "Dados Gerais"
        assert planilha.cell(row=2, column=1).value == "Período"
        assert planilha.cell(row=3, column=_coluna(planilha, "Data")).value == "(2)"
        assert planilha.cell(row=3, column=_coluna(planilha, "Chave")).value == "(3)"
        # o dado começa depois das três linhas, e o painel congela ali
        assert planilha.cell(row=4, column=_coluna(planilha, "Código da Mercadoria")).value == "X"
        assert planilha.freeze_panes == "A4"

    def test_a_faixa_cobre_o_bloco_inteiro(self, planilha):
        mescladas = {str(m) for m in planilha.merged_cells.ranges}
        largura = len([c for c in COLUNAS_FICHA3 if c.bloco == "Dados Gerais"])
        assert f"A1:{openpyxl.utils.get_column_letter(largura)}1" in mescladas
        blocos = {planilha.cell(row=1, column=i).value for i in range(1, len(COLUNAS_FICHA3) + 1)}
        assert blocos >= {"Dados Gerais", "Entradas", "Saídas", "Valor de Confronto",
                          "Saldo", "Apuração", "Inconsistências"}

    def test_faixas_junta_colunas_seguidas_do_mesmo_bloco(self):
        colunas = (Coluna("a", "A", bloco="Um"), Coluna("b", "B", bloco="Um"),
                   Coluna("c", "C", bloco="Dois"))
        assert _faixas(colunas) == [("Um", 0, 1), ("Dois", 2, 2)]

    def test_todo_campo_do_leiaute_esta_numerado_uma_vez(self):
        numeros = [c.numero for c in COLUNAS_FICHA3 if c.numero]
        assert numeros == [str(n) for n in range(1, 28)]


class TestEstiloPadrao:
    def test_o_cabecalho_e_o_mesmo_em_qualquer_planilha(self, ficha3, tmp_path):
        """O estilo é do projeto, não da Ficha 3: a planilha de fichas usa o mesmo."""
        vazio = tmp_path / "fichas.parquet"
        pq.write_table(pa.Table.from_pydict(
            {c: [] for c in ESQUEMA_FICHAS.names}, schema=ESQUEMA_FICHAS), str(vazio))
        caminho = tmp_path / "fichas.xlsx"
        gerar_fichas(str(vazio), str(caminho))
        aba = openpyxl.load_workbook(str(caminho)).active
        celula = aba.cell(row=1, column=1)
        assert celula.value == "CNPJ do estabelecimento"      # uma linha só, como era
        assert aba.freeze_panes == "A2"
        assert celula.fill.start_color.rgb == "FF" + AZUL_DO_CABECALHO.lstrip("#")
        assert (celula.font.name, celula.font.sz, celula.font.b) == ("Arial", 10.0, True)
        assert celula.font.color.rgb == "FFFFFFFF"
        assert (celula.alignment.horizontal, celula.alignment.vertical) == ("center", "center")
        assert celula.alignment.wrap_text

    def test_a_faixa_de_titulos_tem_altura_para_tres_linhas(self, planilha):
        assert planilha.row_dimensions[2].height == ALTURA_DO_CABECALHO


class TestOQueCaiEmCadaColuna:
    def test_dados_gerais(self, planilha):
        periodo = planilha.cell(row=4, column=_coluna(planilha, "Período")).value
        assert periodo.date() == date(2021, 1, 1)      # o mês da linha, dia 1
        assert planilha.cell(row=4, column=_coluna(planilha, "NCM")).value == "22021000"
        assert planilha.cell(row=4, column=_coluna(planilha, "Descrição")).value == "Refrigerante cola 2L"
        assert planilha.cell(row=4, column=_coluna(planilha, "VL_ITEM (base de cálculo do ICMS)")).value == 100
        # sem código de origem, o "Código Original" repete o da mercadoria
        assert planilha.cell(row=4, column=_coluna(planilha, "Código Original")).value == "X"

    def test_tipo_0_entrada_1_saida(self, planilha):
        coluna = _coluna(planilha, "Tipo 0 - Entrada 1 - Saída")
        assert [planilha.cell(row=l, column=coluna).value for l in (4, 5, 6)] == ["0", "1", "1"]

    def test_entrada_e_saida_em_colunas_separadas(self, planilha):
        entrada = _coluna(planilha, "Quantidade (Entrada)")
        saida = _coluna(planilha, "Quantidade (Saída)")
        assert planilha.cell(row=4, column=entrada).value == 10
        assert planilha.cell(row=4, column=saida).value is None
        assert planilha.cell(row=5, column=entrada).value is None
        assert planilha.cell(row=5, column=saida).value == 2      # sem o sinal da baixa

    def test_o_suportado_baixado_cai_na_coluna_do_enquadramento(self, planilha):
        """(15) a (19) levam o ICMS suportado que sai da ficha, não o valor da
        venda: é dele que o confronto é subtraído (correção do Victor,
        18/09/2026)."""
        enq1 = _coluna(planilha, "Saída a Consumidor ou Usuário Final - Código Enquadramento 1")
        enq4 = _coluna(planilha, "Saída para Outro Estado - Código Enquadramento 4")
        assert (planilha.cell(row=5, column=enq1).value,
                planilha.cell(row=5, column=enq4).value) == (4, None)
        assert (planilha.cell(row=6, column=enq1).value,
                planilha.cell(row=6, column=enq4).value) == (None, 2)

    def test_a_conta_fecha_na_horizontal(self, planilha):
        """O que o leiaute promete: suportado baixado - confronto = ressarcimento,
        e o contrário vira complemento."""
        enq1 = _coluna(planilha, "Saída a Consumidor ou Usuário Final - Código Enquadramento 1")
        confronto = _coluna(planilha, "ICMS Efetivo na Saída a Consumidor ou Usuário Final")
        compl = _coluna(planilha, "Valor do Complemento")
        ressarc = _coluna(planilha, "Valor do Ressarcimento")
        # 4,00 de suportado baixado contra 2,88 de confronto: sobra 1,12 de ressarcimento
        assert round(planilha.cell(row=5, column=enq1).value
                     - planilha.cell(row=5, column=confronto).value
                     - planilha.cell(row=5, column=ressarc).value, 2) == 0
        assert planilha.cell(row=5, column=compl).value == 0
        enq4 = _coluna(planilha, "Saída para Outro Estado - Código Enquadramento 4")
        confronto_entrada = _coluna(planilha, "ICMS Efetivo da Entrada nas Demais Hipóteses")
        assert round(planilha.cell(row=6, column=enq4).value
                     - planilha.cell(row=6, column=confronto_entrada).value
                     - planilha.cell(row=6, column=ressarc).value, 2) == 0

    def test_o_confronto_separa_saida_de_entrada(self, planilha):
        saida = _coluna(planilha, "ICMS Efetivo na Saída a Consumidor ou Usuário Final")
        entrada = _coluna(planilha, "ICMS Efetivo da Entrada nas Demais Hipóteses")
        assert planilha.cell(row=5, column=saida).value == 2.88     # enquadramento 1
        assert planilha.cell(row=5, column=entrada).value is None
        assert planilha.cell(row=6, column=entrada).value == 0.63   # enquadramento 4
        assert planilha.cell(row=6, column=saida).value is None

    def test_a_aliquota_do_documento_e_a_do_confronto_sao_colunas_diferentes(self, planilha):
        """A dos Dados Gerais é a da operação — 4% na venda interestadual; a do
        confronto é a interna da mercadoria (correção do Victor, 18/09/2026)."""
        documento = _coluna(planilha, "Alíquota do ICMS")
        confronto = _coluna(planilha, "Alíquota do Confronto (%)")
        assert planilha.cell(row=6, column=documento).value == 4        # saída para outro estado
        assert planilha.cell(row=6, column=confronto).value is None     # enq 4 não confronta a saída
        assert planilha.cell(row=5, column=documento).value == 18
        assert planilha.cell(row=5, column=confronto).value == 18
        assert planilha.cell(row=5, column=_coluna(planilha, "Redução de Base (%)")).value == 52
        assert planilha.cell(row=5, column=_coluna(planilha, "CST")).value == "560"

    def test_inconsistencias_marcadas_na_linha(self, planilha):
        negativo = _coluna(planilha, "Saldo Parcial Negativo")
        assert planilha.cell(row=6, column=negativo).value == "Sim"
        assert planilha.cell(row=5, column=negativo).value == "Não"


class TestCompatibilidade:
    def test_ficha_sem_as_colunas_novas_sai_com_elas_vazias(self, ficha3, tmp_path):
        """Rodada antiga não tem NCM nem VL_ITEM: a planilha sai, com a coluna vazia."""
        antiga = tmp_path / "antiga.parquet"
        tabela = pq.read_table(str(ficha3)).drop(["ncm", "valor_item", "descricao"])
        pq.write_table(tabela, str(antiga))
        caminho = tmp_path / "antiga.xlsx"
        assert gerar_ficha3(str(antiga), str(caminho)) == 3
        aba = openpyxl.load_workbook(str(caminho)).active
        assert aba.cell(row=4, column=_coluna(aba, "NCM")).value is None
        assert aba.cell(row=4, column=_coluna(aba, "Código da Mercadoria")).value == "X"

    def test_csv_leva_o_numero_junto_do_titulo(self, ficha3, tmp_path):
        caminho = tmp_path / "ficha3.csv"
        assert gerar_ficha3(str(ficha3), str(caminho), formato="csv") == 3
        with open(caminho, encoding="utf-8-sig", newline="") as f:
            cabecalho = next(csv.reader(f, delimiter=";"))
        assert "Chave (3)" in cabecalho and "Valor do Ressarcimento (25)" in cabecalho
        assert "Período" in cabecalho          # sem número, fica só o título


class TestOLimiteDoZip:
    """O xlsx é um zip, e o zip comum para em 4 GB.

    Sem ZIP64 o xlsxwriter só descobre o estouro no `close()` — depois de
    montar a planilha inteira. A Consulta de Entradas da empresa 24, com
    4.721.980 linhas, trabalhou **35 minutos** para terminar em
    `FileSizeError: Filesize would require ZIP64 extensions`, e quem pediu viu
    só o download falhando sem explicação.

    O teste olha a configuração e não o arquivo: gerar 4 GB para conferir
    custaria meia hora por rodada.
    """

    def test_o_livro_e_aberto_com_zip64(self, ficha3, tmp_path, monkeypatch):
        import xlsxwriter

        from cat.infraestrutura.planilhas import conferencia

        opcoes = {}
        original = xlsxwriter.Workbook

        def espiar(destino, config=None, *args, **kwargs):
            opcoes.update(config or {})
            return original(destino, config, *args, **kwargs)

        monkeypatch.setattr(conferencia.xlsxwriter, "Workbook", espiar)
        gerar_ficha3(str(ficha3), str(tmp_path / "ficha3.xlsx"))

        assert opcoes["use_zip64"] is True
        # e o que já estava: rascunho ao lado do arquivo, não no disco do Windows
        assert opcoes["constant_memory"] is True
        assert opcoes["tmpdir"].startswith(str(tmp_path))




class TestOArquivoQuebradoNaoViraCache:
    """Geração que falha não pode deixar o nome final ocupado.

    O cache de planilha olha a **idade**, não o conteúdo: um arquivo quebrado
    com o nome certo passa a ser servido para sempre. Em 14/10/2026 a Consulta
    de Entradas da empresa 24 ficou em 969 bytes — que nem zip eram — depois de
    a geração estourar no fim, e foi baixada assim, abrindo vazia no Excel.
    """

    def test_falha_no_meio_nao_deixa_planilha_pela_metade(self, ficha3, tmp_path, monkeypatch):
        from cat.infraestrutura.planilhas import conferencia

        destino = tmp_path / "ficha3.xlsx"

        def estourar(*_, **__):
            raise RuntimeError("acabou o disco no fim")

        monkeypatch.setattr(conferencia, "_gerar_xlsx", estourar)
        with pytest.raises(RuntimeError):
            gerar_ficha3(str(ficha3), str(destino))

        assert not destino.exists()
        assert not list(tmp_path.glob("*.parcial"))

    def test_quando_dá_certo_o_nome_final_aparece_com_a_planilha_inteira(self, ficha3, tmp_path):
        destino = tmp_path / "ficha3.xlsx"
        gerar_ficha3(str(ficha3), str(destino))

        assert destino.exists() and destino.stat().st_size > 5_000
        assert not list(tmp_path.glob("*.parcial"))
        openpyxl.load_workbook(destino, read_only=True).close()


class TestOAndamentoDaGeracao:
    """Montar planilha grande é a espera mais longa do sistema — 35 minutos na
    Consulta de Entradas da empresa 24 — e era a única sem nenhum sinal de vida.
    """

    def test_a_geracao_conta_as_linhas_e_depois_diz_que_esta_compactando(
            self, ficha3, tmp_path, monkeypatch):
        from cat.aplicacao import progresso

        monkeypatch.setattr(progresso, "INTERVALO_DE_PUBLICACAO", 0.0)
        passos = []
        with progresso.relatando("ficha3-teste") as r:
            original = r.passo
            monkeypatch.setattr(r, "passo", lambda t, total=0: (passos.append((t, total)),
                                                               original(t, total))[1])
            gerar_ficha3(str(ficha3), str(tmp_path / "ficha3.xlsx"))

        assert passos[0][0] == "Montando a planilha"
        assert passos[0][1] == 3           # as três linhas da ficha de teste
        assert passos[-1][0] == "Compactando o arquivo"
        assert progresso.ler("ficha3-teste").terminado

    def test_sem_chave_a_geracao_e_a_mesma_de_sempre(self, ficha3, tmp_path):
        """O contador não pode ser condição para gerar: sem ninguém olhando,
        tudo funciona igual."""
        linhas = gerar_ficha3(str(ficha3), str(tmp_path / "ficha3.xlsx"))
        assert linhas == 3


class TestAOrdemDaFicha:
    """A Ficha 3 sai na ordem oficial, venha o parquet na ordem que vier.

    A ordem não é estética: o saldo, o custo médio e o ressarcimento de uma
    linha vêm da linha anterior, e `numero` — o campo (1) do leiaute — é a
    sequência que o domínio atribuiu em `RazaoDoItem.apurar`. Em 04/12/2026
    saiu para o cliente um xlsx ordenado por composição de bloco: a ficha
    abria com quatro entradas de números 71, 105, 167 e 237 antes da saída
    número 1. Daí este teste: quem gera a planilha ordena, sempre, e não há
    parâmetro para pedir outra ordem.
    """

    @pytest.fixture
    def embaralhada(self, tmp_path):
        """Duas filiais, duas mercadorias, e as linhas em desordem no parquet."""
        linhas = [
            _linha(cnpj="22222222000191", codigo="B", numero=2),
            _linha(cnpj="11111111000191", codigo="B", numero=3),
            _linha(cnpj="11111111000191", codigo="A", numero=2),
            _linha(cnpj="22222222000191", codigo="B", numero=1),
            _linha(cnpj="11111111000191", codigo="B", numero=1),
            _linha(cnpj="11111111000191", codigo="A", numero=1),
            _linha(cnpj="11111111000191", codigo="B", numero=2),
        ]
        caminho = tmp_path / "embaralhada.parquet"
        pq.write_table(pa.Table.from_pydict(
            {c: [l[c] for l in linhas] for c in ESQUEMA_FICHA3.names}, schema=ESQUEMA_FICHA3),
            str(caminho))
        return caminho

    def _lido(self, caminho) -> list[tuple[str, str, int]]:
        with open(caminho, encoding="utf-8-sig", newline="") as f:
            leitor = csv.reader(f, delimiter=";")
            titulos = next(leitor)
            cnpj = titulos.index("CNPJ do Estabelecimento")
            codigo = titulos.index("Código da Mercadoria")
            numero = titulos.index("Número da Ordem (1)")
            return [(l[cnpj], l[codigo], int(l[numero])) for l in leitor]

    def test_sai_por_cnpj_mercadoria_e_numero(self, embaralhada, tmp_path):
        destino = tmp_path / "ficha3.csv"
        assert gerar_ficha3(str(embaralhada), str(destino), formato="csv") == 7
        assert self._lido(destino) == [
            ("11111111000191", "A", 1),
            ("11111111000191", "A", 2),
            ("11111111000191", "B", 1),
            ("11111111000191", "B", 2),
            ("11111111000191", "B", 3),
            ("22222222000191", "B", 1),
            ("22222222000191", "B", 2),
        ]

    def test_o_numero_nunca_retrocede_dentro_da_ficha(self, embaralhada, tmp_path):
        """A garantia que quem confere usa: dentro de uma ficha, o número só sobe.

        É o que o arquivo errado não tinha — ali a leitura ia a 237 e voltava
        para 1 na linha seguinte.
        """
        destino = tmp_path / "ficha3.csv"
        gerar_ficha3(str(embaralhada), str(destino), formato="csv")
        anterior: dict[tuple[str, str], int] = {}
        for cnpj, codigo, numero in self._lido(destino):
            assert numero > anterior.get((cnpj, codigo), 0), (
                f"a ficha {cnpj}/{codigo} voltou de {anterior[(cnpj, codigo)]} para {numero}")
            anterior[(cnpj, codigo)] = numero

    def test_a_ordem_vale_para_o_xlsx_tambem(self, embaralhada, tmp_path):
        destino = tmp_path / "ficha3.xlsx"
        assert gerar_ficha3(str(embaralhada), str(destino)) == 7
        aba = openpyxl.load_workbook(str(destino), read_only=True).active
        coluna_cnpj = _coluna(aba, "CNPJ do Estabelecimento")
        coluna_numero = _coluna(aba, "Número da Ordem")
        lido = [(aba.cell(row=i, column=coluna_cnpj).value,
                 aba.cell(row=i, column=coluna_numero).value) for i in range(4, 11)]
        assert lido == [("11111111000191", 1), ("11111111000191", 2),
                        ("11111111000191", 1), ("11111111000191", 2), ("11111111000191", 3),
                        ("22222222000191", 1), ("22222222000191", 2)]
