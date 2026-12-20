"""A planilha da amostra no modelo "Ressarcimento consolidado por produto": colunas, faixas e abas.

As colunas do modelo vão na ordem dele, de "RELEVÂNCIA Interestadual" a "Não-participante", com o cabeçalho azul dele.
Entram faixas que o modelo não tem, em outra cor: o controle da amostra e a filial no começo, o de-para ao lado do item,
e no fim a conta do estoque e a prova de que a saída é da própria filial.
"""
from __future__ import annotations

import calendar
import os
from dataclasses import dataclass
from datetime import date, datetime

import xlsxwriter
from xlsxwriter.utility import xl_range

# a versão completa leva um grupo além das situações da amostra, e a planilha conta quantos saíram por motivo
DEMAIS = "Demais itens"
SEM_ST = ("entrada e saída sem ST", "só entrada, sem ST na entrada", "só saída, sem ST na saída",
          "sem entrada nem saída no período")
# acima disto a planilha é escrita linha a linha, sem segurar as células na memória (a versão completa tem ~10^5 linhas
# de 120 colunas; o xlsxwriter guardaria dezenas de milhões de células antes de gravar)
LINHAS_EM_MEMORIA = 20_000

CONTROLE, FILIAL, ITEM, DEPARA = "Amostra", "Filial", "Item", "De-para (código de compra)"
ENTRADAS, SAIDAS, INTERNO = "Entradas", "Saídas", "Interno"
NAO_REALIZADO, ISENTO, INTERESTADUAL, TOTAL = "Não-realizado", "Isento ou não-tributado", "Interestadual", "Total"
ESTOQUE_INICIAL, ESTOQUE_FINAL = "Estoque Inicial", "Estoque Final"
CONTA, PROVA = "Conta do estoque", "Prova da saída (C100 → C190 → item)"
# as faixas do modelo levam o azul dele; as que ele não tem, outra cor, para ver de longe o que foi acrescentado
AZUL_DO_MODELO = "#001E50"
CORES = {CONTROLE: "#7F6000", FILIAL: "#404040", ITEM: AZUL_DO_MODELO, DEPARA: "#7030A0", ENTRADAS: AZUL_DO_MODELO,
         SAIDAS: AZUL_DO_MODELO, INTERNO: AZUL_DO_MODELO, NAO_REALIZADO: AZUL_DO_MODELO, ISENTO: AZUL_DO_MODELO,
         INTERESTADUAL: AZUL_DO_MODELO, TOTAL: AZUL_DO_MODELO, ESTOQUE_INICIAL: AZUL_DO_MODELO,
         ESTOQUE_FINAL: AZUL_DO_MODELO, CONTA: "#806000", PROVA: "#385723"}


@dataclass(frozen=True)
class Coluna:
    faixa: str
    titulo: str
    campo: str | None
    tipo: str = "texto"
    largura: int = 14


def _c(faixa: str, titulo: str, campo: str | None, tipo: str = "texto", largura: int | None = None) -> Coluna:
    padrao = {"texto": 14, "valor": 14, "unitario": 12, "quantidade": 13, "data": 11, "inteiro": 9, "taxa": 10,
              "relevancia": 11}[tipo]
    return Coluna(faixa, titulo, campo, tipo, largura or padrao)


COLUNAS = (
    _c(CONTROLE, "Nº", "n", "inteiro", 6),
    _c(CONTROLE, "SITUAÇÃO NA AMOSTRA", "grupo", largura=26),
    _c(CONTROLE, "O QUE CONFERIR", "conferir", largura=34),
    _c(CONTROLE, "VALIDAÇÃO (sim / não)", None, largura=11),
    _c(CONTROLE, "OBSERVAÇÃO (preencher)", None, largura=24),
    _c(FILIAL, "CNPJ da filial", "cnpj", largura=16),
    _c(FILIAL, "Filial", "filial", largura=15),
    _c(ITEM, "RELEVÂNCIA Interestadual", "relevancia_fora", "relevancia", 12),
    _c(ITEM, "RELEVÂNCIA", "relevancia", "relevancia", 12),
    _c(ITEM, "COD_ITEM", "codigo", largura=10),
    _c(ITEM, "DESC. PRODUTO", "descricao", largura=36),
    _c(ITEM, "ST na entrada", "st_entrada", largura=12),
    _c(ITEM, "ST na saída", "st_saida", largura=12),
    _c(DEPARA, "EAN", "ean", largura=15),
    _c(DEPARA, "Situação no de-para", "situacao", largura=50),
    _c(DEPARA, "CÓDIGO DE COMPRA (par)", "par_codigo", largura=12),
    _c(DEPARA, "Descrição do par a validar (sugerido, pendente ou recusado)", "par_a_validar", largura=38),
    _c(DEPARA, "EAN do código de compra", "par_ean", largura=15),
    _c(DEPARA, "Como se ligaram", "par_como", largura=26),
    _c(DEPARA, "Decisão do par", "par_decisao", largura=12),
    _c(DEPARA, "Parte da compra que cabe a este código", "par_parte", "taxa", 13),
    _c(DEPARA, "Fator (1 unidade da nota = X da venda)", "fatores", largura=22),
    _c(DEPARA, "Trava", "par_trava", largura=30),
    _c(ITEM, "Alíquota ICMS", "aliquota", "taxa", 9),
    _c(ITEM, "Redução de Base do ST", None, "taxa", 9),
    _c(ENTRADAS, "CNPJs", "fornecedores_texto", largura=20),
    _c(ENTRADAS, "NCM", "ncm", largura=10),
    _c(ENTRADAS, "CEST", "cest", largura=9),
    _c(ENTRADAS, "CFOPs", "e_cfops", largura=12),
    _c(ENTRADAS, "Quantidade", "e_quantidade", "quantidade"),
    _c(ENTRADAS, "Quantidade - Devolução", "dev_compra", "quantidade"),
    _c(ENTRADAS, "Unidade", "unidade", largura=8),
    _c(ENTRADAS, "CST ICMS\nCSOSN", "csts", largura=9),
    _c(ENTRADAS, "Valor Total", "e_valor", "valor"),
    _c(ENTRADAS, "Valor Unitário Mínimo", "e_unit_min", "unitario"),
    _c(ENTRADAS, "Valor Unitário Máximo", "e_unit_max", "unitario"),
    _c(ENTRADAS, "Valor Unitário Médio", "e_medio", "unitario"),
    _c(ENTRADAS, "Data Mínima", "e_data_min", "data"),
    _c(ENTRADAS, "Data Máxima", "e_data_max", "data"),
    _c(ENTRADAS, "Valor Unitário do ICMS - Mínimo", "e_icms_min", "unitario"),
    _c(ENTRADAS, "Valor Unitário do ICMS - Máximo", "e_icms_max", "unitario"),
    _c(ENTRADAS, "Valor Unitário do ICMS - Médio", "e_icms_medio", "unitario"),
    _c(ENTRADAS, "Valor Unitário da base do ST - Mínimo", "bcst_min", "unitario"),
    _c(ENTRADAS, "Valor Unitário da base do ST - Máximo", "bcst_max", "unitario"),
    _c(ENTRADAS, "Valor Unitário da base do ST - Médio", "bcst_medio", "unitario"),
    _c(ENTRADAS, "Quantidade de itens sem base do ST", "itens_sem_base", "inteiro"),
    _c(ENTRADAS, "Quantidade de NFs sem base do ST", "nfs_sem_base", "inteiro"),
    _c(ENTRADAS, "Quantidade de NFs", "nfs", "inteiro"),
    _c(ENTRADAS, "NFs sem ST", "nfs_sem_st", "inteiro"),
    _c(SAIDAS, "NCM", "ncm", largura=10),
    _c(SAIDAS, "CEST", "cest", largura=9),
    _c(SAIDAS, "CFOPs", "s_cfops", largura=14),
    _c(SAIDAS, "Quantidade", "s_quantidade", "quantidade"),
    _c(SAIDAS, "Quantidade - Devolução", "dev_venda", "quantidade"),
    _c(SAIDAS, "Unidade", "unidade", largura=8),
    _c(SAIDAS, "Valor Total", "s_valor", "valor"),
    _c(SAIDAS, "Valor Unitário Mínimo", "s_unit_min", "unitario"),
    _c(SAIDAS, "Valor Unitário Máximo", "s_unit_max", "unitario"),
    _c(SAIDAS, "Valor Unitário Médio", "s_medio", "unitario"),
    _c(SAIDAS, "Valor Total Interestadual", "s_interestadual", "valor"),
    _c(SAIDAS, "Data Mínima", "s_data_min", "data"),
    _c(SAIDAS, "Data Máxima", "s_data_max", "data"),
    _c(SAIDAS, "Valor Unitário do ICMS - Mínimo", "s_icms_min", "unitario"),
    _c(SAIDAS, "Valor Unitário do ICMS - Máximo", "s_icms_max", "unitario"),
    _c(SAIDAS, "Valor Unitário do ICMS - Médio", "s_icms_medio", "unitario"),
    _c(SAIDAS, "MVA ST Mínimo", "mva_min", "taxa"),
    _c(SAIDAS, "MVA ST Máximo", "mva_max", "taxa"),
    _c(SAIDAS, "MVA ST Médio", "mva_medio", "taxa"),
    _c(SAIDAS, "IVA Médio", "iva", "taxa"),
    _c(SAIDAS, "Relação Base do ST / Venda", "base_sobre_venda", "taxa"),
    _c(INTERNO, "Ressarcimento", None, "valor"),
    _c(INTERNO, "Complemento", None, "valor"),
    _c(INTERNO, "Ressarcimento Líquido", None, "valor"),
    _c(NAO_REALIZADO, "Ressarcimento", "r2", "valor"),
    _c(NAO_REALIZADO, "Complemento", "c2", "valor"),
    _c(NAO_REALIZADO, "Ressarcimento Líquido", "l2", "valor"),
    _c(ISENTO, "Ressarcimento", "r3", "valor"),
    _c(ISENTO, "Complemento", "c3", "valor"),
    _c(ISENTO, "Ressarcimento Líquido", "l3", "valor"),
    _c(INTERESTADUAL, "Ressarcimento", "r4", "valor"),
    _c(INTERESTADUAL, "Complemento", "c4", "valor"),
    _c(INTERESTADUAL, "Ressarcimento Líquido", "l4", "valor"),
    _c(INTERESTADUAL, "ICMS Próprio", "proprio", "valor"),
    _c(TOTAL, "Ressarcimento", "r_total", "valor"),
    _c(TOTAL, "Complemento", "c_total", "valor"),
    _c(TOTAL, "Ressarcimento Líquido", "l_total", "valor"),
    _c(TOTAL, "Fator Ajuste", None, "taxa"),
    _c(TOTAL, "Ressarcimento Ajustado Líquido - Enq 1", None, "valor"),
    _c(TOTAL, "Ressarcimento Ajustado Líquido - Enq 2", None, "valor"),
    _c(ESTOQUE_INICIAL, "Unidade", "unidade", largura=8),
    _c(ESTOQUE_INICIAL, "Ajustado", "estoque_ajustado", "quantidade"),
    _c(ESTOQUE_INICIAL, "Real", "f_abertura", "quantidade"),
    _c(ESTOQUE_INICIAL, "Valor Unitário do ICMS Suportado", "estoque_unitario", "unitario"),
    _c(ESTOQUE_FINAL, "Unidade", "unidade", largura=8),
    _c(ESTOQUE_FINAL, "Ajustado", "f_saldo", "quantidade"),
    _c(ESTOQUE_FINAL, "Real", "saldo_ficha", "quantidade"),
    _c(ESTOQUE_FINAL, "Estouro", "estouro_txt", largura=9),
    _c(ESTOQUE_FINAL, "Saldo Parcial Negativo", "negativo_txt", largura=9),
    _c(ESTOQUE_FINAL, "Unidades diversas", "unidades_diversas", largura=9),
    _c(ESTOQUE_FINAL, "Não-participante", "nao_participante_txt", largura=9),
    _c(CONTA, "Estouro (quantidade que a Ficha 3 pôs no estoque inicial)", "f_estouro", "quantidade", 18),
    _c(CONTA, "Estoque inicial pelo bloco H (com o do código de compra)", "abertura", "quantidade", 17),
    _c(CONTA, "Inicial + entradas − devoluções − saídas", "estoque_calculado", "quantidade"),
    _c(CONTA, "Estoque final Real (Ficha 3)", "saldo_ficha", "quantidade"),
    _c(CONTA, "Diferença", "diferenca", "quantidade"),
    _c(CONTA, "Por que difere", "por_que_difere", largura=26),
    _c(PROVA, "É venda da própria loja?", "venda_efetiva", largura=18),
    _c(PROVA, "Notas de saída", "s_notas", "inteiro"),
    _c(PROVA, "Emitidas pela própria filial (C100 IND_EMIT 0)", "s_notas_proprias", "inteiro", 15),
    _c(PROVA, "Emitidas por fornecedor ou terceiro", "s_notas_de_terceiro", "inteiro", 13),
    _c(PROVA, "Nota sem C100 no período", "s_notas_sem_c100", "inteiro"),
    _c(PROVA, "Venda em cupom (R$)", "s_venda_cupom", "valor"),
    _c(PROVA, "Venda em NF-e (R$)", "s_venda_nfe", "valor"),
    _c(PROVA, "Transferência (R$)", "s_transferencia", "valor"),
    _c(PROVA, "Perda 5927 (R$)", "s_perda", "valor"),
    _c(PROVA, "Outras saídas (R$)", "s_outras", "valor"),
    _c(PROVA, "Devolução ao fornecedor (R$)", "s_devolucao", "valor"),
    _c(PROVA, "NF-e 5929 de venda já no cupom (R$)", "s_cupom_5929", "valor"),
    _c(PROVA, "Fora da Ficha 3: X.949 e uso e consumo (R$)", "s_fora", "valor"),
    _c(PROVA, "Linhas repetidas tiradas", "s_repetidas", "inteiro"),
    _c(PROVA, "Nota de venda (a mais recente)", "chave_venda", largura=46),
    _c(PROVA, "Nota de compra (a mais recente)", "chave_exemplo", largura=46),
    _c(PROVA, "Fornecedor dessa compra", "fornecedor_exemplo", largura=30),
)

NATUREZAS = {"venda_cupom": "Venda em cupom (NFC-e / SAT)", "venda_nfe": "Venda em NF-e", "transferencia": "Transferência",
             "perda": "Perda (5927)", "outras": "Outras saídas", "devolucao": "Devolução ao fornecedor",
             "cupom_5929": "NF-e 5929 de venda já no cupom", "fora": "Fora da Ficha 3 (X.949 e uso e consumo)",
             "cfop_de_entrada": "CFOP de entrada na saída"}
ROTULOS_DA_CADEIA = {(True, True, True): "no C100 da própria filial, com o CFOP no C190",
                     (True, True, False): "no C100 da própria filial, CFOP fora do C190",
                     (True, False, True): "no C100, mas emitida por outro",
                     (False, False, False): "chave em nenhum C100 do período"}


def periodo(de: str, ate: str) -> str:
    """'2026-01', '2026-08' → '01/01/2026 a 31/08/2026'."""
    ano, mes = (int(p) for p in ate.split("-"))
    return f"01/{de[5:7]}/{de[:4]} a {calendar.monthrange(ano, mes)[1]:02d}/{mes:02d}/{ano}"


# a versão completa não é amostra: a faixa e a coluna da situação mudam de nome
ROTULOS_DO_COMPLETO = {CONTROLE: "Controle", "SITUAÇÃO NA AMOSTRA": "SITUAÇÃO"}


def _abertura(fora, completo: bool) -> list[str]:
    if not completo:
        topo = [
            "AMOSTRA NO MODELO 'CAT 42 - RESSARCIMENTO CONSOLIDADO POR PRODUTO'"
            + ("" if fora is None else " — SÓ OS ITENS QUE VÃO PARA A CAT"),
            "",
            "Para que serve: conferir se a leitura está certa antes de preencher a base toda. Cada linha é uma filial + "
            "código de",
            "venda, escolhida para representar uma situação (aba Situações). Marque VALIDAÇÃO e escreva na OBSERVAÇÃO o "
            "que estiver errado.",
            "",
        ]
    else:
        topo = [
            "VERSÃO COMPLETA NO MODELO 'CAT 42 - RESSARCIMENTO CONSOLIDADO POR PRODUTO' — SÓ OS ITENS QUE VÃO PARA A CAT",
            "",
            "Cada linha é uma filial + código de venda do de-para, na primeira situação da amostra em que se encaixa (aba "
            "Situações;",
            f"o que não se encaixa em nenhuma fica em '{DEMAIS}').",
            "",
        ]
    return topo + ([] if fora is None else _filtro_de_st(fora))


def _filtro_de_st(fora) -> list[str]:
    return [
        "FILTRO DE ST (pedidos de 18/12 e 20/12/2026): não vai para a CAT a linha de entrada e saída sem ST nos dois "
        "lados, a de só",
        "  entrada sem ST na entrada e a de só saída sem ST na saída. Quem diz se o lado tem ST é o CFOP (40x, 41x ou "
        "65x).",
        f"  Saíram {_milhar(sum(fora.values()))} linhas:",
        *[f"    {motivo}: {_milhar(fora.get(motivo, 0))}" for motivo in SEM_ST],
        "  ST NA ENTRADA e ST NA SAÍDA dizem por onde se sabe:",
        "    'Sim': CFOP de ST e CST de ST (10, 30, 60, 70 ou CSOSN 201, 202, 203, 500).",
        "    'Sim, só pelo CFOP': CFOP de ST com outro CST. Na saída é o 5405 com CST 00, que a Ficha 3 deixa de fora.",
        "    'Sim, pela base do ST': CFOP sem ST, mas o relatório de entradas traz base do ST na nota. Só na entrada.",
        "    'Não, só o CST': CST de ST com CFOP sem ST, como a venda 5102 com CST 60 e ICMS próprio destacado. Não "
        "conta como ST;",
        "      a linha só fica se o outro lado tiver ST. A Ficha 3 do sistema ainda abre esse item, porque olha o CST.",
        "    'Não': nem CFOP nem CST de ST. Vazio: o lado não teve movimento no período.",
        "  Na saída só conta a que baixa o estoque (venda, transferência, perda e 5929): a devolução ao fornecedor e o "
        "X.949",
        "    não dizem se o item é ST.",
        "",
    ]


def leia_me(de: str, ate: str, fora=None, completo: bool | None = None) -> list[str]:
    return [
        *_abertura(fora, fora is not None if completo is None else completo),
        f"PERÍODO: entradas e saídas de {periodo(de, ate)}, o mesmo da Ficha 3. A compra anterior aparece só no estoque inicial.",
        "",
        "COLUNAS: as do modelo, na ordem dele, com o cabeçalho azul. Entram faixas que ele não tem, em outra cor:",
        "  Amostra (Controle, na versão completa), no começo: a situação, o que conferir e a sua validação.",
        "  ST na entrada e ST na saída, ao lado do item: se o lado tem ST e por onde se sabe (CST, CFOP ou base do ST).",
        "  Filial: a Ficha 3 é por estabelecimento, então cada linha é filial + COD_ITEM.",
        "  De-para, ao lado do item: EAN, situação no de-para, o código de compra, o fator e a decisão.",
        "    Mesmo código: o código de compra fica vazio.",
        "  Conta do estoque: bloco H + entradas − devoluções − saídas, contra o estoque final da Ficha 3.",
        "  Prova da saída: quem emitiu cada nota de saída, pela cadeia C100 → C190 → item.",
        "",
        "COMO CADA LADO CONTA (a mesma leitura da Ficha 3):",
        "  Entradas: a compra, já na unidade da venda (Fator). A devolução AO FORNECEDOR (5202, 5411...) fica aqui, negativa.",
        "  Saídas: venda, transferência, perda e o 5929. A devolução DO CLIENTE (1202, 1411...) fica aqui.",
        "  O 5929 é a NF-e de uma venda que já saiu no cupom. A Ficha 3 baixa o estoque com ele, como na CAT 42 transmitida",
        "    e aceita; o valor aparece à parte na Prova da saída.",
        "  Fora das duas: X.949 e uso e consumo, que a Ficha 3 também tira. O valor aparece na Prova da saída.",
        "  Valor: o do item menos o desconto. Valor unitário médio = valor ÷ quantidade (ponderado).",
        "  O valor da compra no C170 já traz o ST e o IPI. A base do ST vem do relatório de entradas.",
        "",
        "DE-PARA: o código que abastece mais de um código de venda é dividido pela venda de cada um (coluna Parte da compra).",
        "  Sugestão aguardando validação: o par ainda não vale e entra só nas linhas dessa situação.",
        "  Par com a compra em outra filial: fica na Trava e não soma na entrada desta filial.",
        "  SITUAÇÃO NO DE-PARA: '<o par>: <o que a linha tem>', tirada das próprias colunas de Entradas e Saídas.",
        "    O par: Mesmo código, Par aprovado, Par sugerido, Par pendente, Par recusado, Par com a compra em outra",
        "      filial ou Sem par.",
        "    O que a linha tem: entrada e saída, só entrada, só saída (com a última compra antes do período, ou com",
        "      estoque inicial), saída sem entrada ou sem movimento.",
        "    O texto do v13 ficou de fora: ele é anterior aos pares aprovados depois e chamava de 'sem par' linha com par.",
        "  DESCRIÇÃO: uma por linha. Com par, a da saída (o produto é o código de venda); sem par, a mais completa entre",
        "    o 0200 e o relatório do ERP. A descrição do código de compra aparece só no par que ainda falta validar.",
        "",
        "RESSARCIMENTO: o da Ficha 3 já apurada, por enquadramento. A venda ao consumidor está no enquadramento 0 (decisão",
        "  do projeto), por isso a faixa Interno fica vazia. Fator Ajuste e Ressarcimento Ajustado não existem no sistema.",
        "",
        "ESTOQUE: os da Ficha 3. Real = sem ajuste; Ajustado = com o Estouro, a quantidade que a Ficha 3 acrescentou ao",
        "  inicial por falta de saldo. A Conta do estoque refaz a conta pelo bloco H, com o do código de compra, como a",
        "  Ficha 3 faz: o de-para leva para o código de venda todo o movimento do código de compra.",
        "  A Ficha 3 foi apurada antes de parte dos pares e dos fatores. 'Por que difere' diz o que mudou desde então.",
        "",
        "PROVA DA SAÍDA: a nota de saída é procurada no C100 da EFD. Só conta como da loja a que tem IND_OPER 1,",
        "  IND_EMIT 0 e a chave com o CNPJ da própria filial. 'É venda da própria loja?' diz não quando a saída do item é só",
        "  transferência, perda ou devolução.",
        "",
        "RELEVÂNCIA: o valor de saída do item sobre o total da base. Na interestadual, sobre o total das saídas para fora.",
        "Campo vazio: a fonte não traz o dado.",
    ]


NUMEROS = {"valor": "#,##0.00;\\-#,##0.00", "unitario": "#,##0.00##;\\-#,##0.00##", "quantidade": "#,##0.000;\\-#,##0.000",
           "data": "dd/mm/yyyy", "inteiro": "#,##0", "taxa": "0.00%", "relevancia": "#,##0.0000#%", "texto": None}
FONTE_DO_MODELO = {"font_name": "Arial", "font_size": 10}
LARANJA_DO_MODELO = "#FF6600"
A_PREENCHER = "#FFF2CC"
# a altura do topo do modelo, linha a linha: as linhas de 1 pt separam título, empresa, CNPJ e período
ALTURAS_DO_TOPO = {0: 32.7, 1: 1.05, 3: 15.3, 4: 1.05, 5: 16.95, 6: 1.05, 7: 16.95, 8: 5.4, 9: 2.55, 10: 15, 11: 15}
ALTURA_DA_LINHA = 12.75   # uma linha de Arial 10: com quebra de texto, a segunda linha não aparece pela metade


def _formatos(livro, **extra) -> dict[str, object]:
    """Os do modelo: borda fina, texto no topo da célula; valor com 2 casas, quantidade com 3, relevância com 4 a 5."""
    return {tipo: livro.add_format({"border": 1, "valign": "top", **({"num_format": nf} if nf else {}), **extra})
            for tipo, nf in NUMEROS.items()}


def faixas(colunas=COLUNAS) -> list[tuple[str, int, int]]:
    """Cada faixa com a primeira e a última coluna: o nome vai mesclado por cima delas, como no modelo."""
    saida: list[tuple[str, int, int]] = []
    for j, coluna in enumerate(colunas):
        if saida and saida[-1][0] == coluna.faixa:
            saida[-1] = (coluna.faixa, saida[-1][1], j)
        else:
            saida.append((coluna.faixa, j, j))
    return saida


def linhas_do_titulo(titulo: str, largura: float) -> int:
    """Quantas linhas o título ocupa com quebra de texto (Arial 10 negrito: ~1 caractere por unidade de largura)."""
    cabe, total = max(1, int(largura) - 1), 0
    for paragrafo in titulo.split("\n"):
        linhas, atual = 1, 0
        for palavra in paragrafo.split():
            if atual and atual + 1 + len(palavra) > cabe:
                linhas, atual = linhas + 1, len(palavra)
            else:
                atual += (1 if atual else 0) + len(palavra)
        total += linhas
    return total


def _sim_nao(sim: bool, tem: bool = True) -> str | None:
    return ("Sim" if sim else "Não") if tem else None


def _valor(linha: dict, coluna: Coluna, conferir: dict[str, str]):
    if coluna.campo is None:
        return None
    if coluna.campo == "conferir":
        return conferir.get(linha["grupo"], "")
    tem_ficha = linha.get("f_saldo") is not None
    if coluna.campo == "negativo_txt":
        return _sim_nao(bool(linha.get("ficou_negativo")), tem_ficha)
    if coluna.campo == "estouro_txt":
        return _sim_nao((linha.get("f_estouro") or 0) > 0, tem_ficha)
    if coluna.campo == "nao_participante_txt":
        return _sim_nao(bool(linha.get("nao_participante")))
    valor = linha.get(coluna.campo)
    if coluna.tipo == "taxa" and coluna.campo == "aliquota" and valor is not None:
        return float(valor) / 100
    return float(valor) if isinstance(valor, (int, float)) and not isinstance(valor, bool) and coluna.tipo != "texto" \
        else valor


def _topo(livro, aba, linhas: list[dict], empresa: str, cnpj: str, de: str, ate: str, fora=None,
          completo: bool = False) -> None:
    """O do modelo: título mesclado na linha 1; empresa, CNPJ e período em laranja, alinhados à direita do título.

    O título vai até a descrição do produto, para caber na tela sem rolar para o lado.
    """
    fim = next(j for j, c in enumerate(COLUNAS) if c.campo == "descricao")
    for linha, altura in ALTURAS_DO_TOPO.items():
        aba.set_row(linha, altura)
    versao = ("completo" if completo else "amostra") + ("" if fora is None else ", itens com ST")
    aba.merge_range(0, 0, 0, fim, f"CAT 42 - Ressarcimento consolidado por produto ({versao})",
                    livro.add_format({"bold": True, "font_size": 22, "font_color": "white", "bg_color": AZUL_DO_MODELO,
                                      "align": "center", "valign": "vcenter"}))
    laranja = {"font_color": LARANJA_DO_MODELO, "align": "right"}
    aba.merge_range(2, 2, 3, fim, empresa, livro.add_format({**laranja, "bold": True, "font_size": 15}))
    if cnpj:
        aba.merge_range(5, 2, 5, fim, f"CNPJ: {cnpj}", livro.add_format({**laranja, "font_size": 11, "valign": "top"}))
    aba.merge_range(7, 2, 7, fim, f"PERÍODO ANALISADO: {periodo(de, ate)}", livro.add_format({**laranja, "font_size": 11}))
    # o modelo põe "Gerado em" e o aviso na linha das faixas; aqui as faixas começam na coluna A, então sobem uma linha
    aba.merge_range(10, 0, 10, 1, datetime.now().replace(microsecond=0),
                    livro.add_format({"num_format": '"Gerado em: "dd/mm/yyyy hh:mm:ss', "align": "left",
                                      "valign": "vcenter"}))
    nao_participantes = sum(1 for x in linhas if x.get("nao_participante"))
    sem_st = "" if fora is None else f" · {_milhar(sum(fora.values()))} sem ST ficaram de fora (Leia-me)"
    aba.write(10, 2, f"{_milhar(len(linhas))} itens de {len({x['cnpj'] for x in linhas})} filiais (cada linha é filial + "
              f"COD_ITEM) · {_milhar(nao_participantes)} não-participantes{sem_st} · as faixas fora do azul não existem "
              f"no modelo",
              livro.add_format({"italic": True, "font_color": "#555555", "valign": "vcenter"}))


def _milhar(numero: int) -> str:
    return f"{numero:,}".replace(",", ".")


def gravar_dados(livro, linhas: list[dict], situacoes, empresa: str, cnpj: str, de: str, ate: str, fora=None,
                 completo: bool = False) -> None:
    """O topo é o do modelo: título na linha 1, empresa na 3, CNPJ na 6, período na 8, faixas na 12, títulos na 13.

    Escreve em ordem de linha, de cima para baixo: é o que permite gravar a versão completa sem segurar as células na
    memória (`LINHAS_EM_MEMORIA`).
    """
    aba = livro.add_worksheet("Dados")
    aba.hide_gridlines(2)
    rotulo = (lambda texto: ROTULOS_DO_COMPLETO.get(texto, texto)) if completo else (lambda texto: texto)
    _topo(livro, aba, linhas, empresa, cnpj, de, ate, fora, completo)
    cabecalho = {f: livro.add_format({"bold": True, "bg_color": c, "font_color": "white", "text_wrap": True,
                                      "align": "center", "valign": "vcenter", "border": 1}) for f, c in CORES.items()}
    amarelo = livro.add_format({"bold": True, "bg_color": "#FFD966", "text_wrap": True, "align": "center",
                                "valign": "vcenter", "border": 1})
    for nome, primeira, ultima_da_faixa in faixas():
        if ultima_da_faixa > primeira:
            aba.merge_range(11, primeira, 11, ultima_da_faixa, rotulo(nome), cabecalho[nome])
        else:
            aba.write(11, primeira, rotulo(nome), cabecalho[nome])
    aba.set_row(12, max(45, 12.75 * max(linhas_do_titulo(c.titulo, c.largura) for c in COLUNAS) + 6))
    for j, coluna in enumerate(COLUNAS):
        preencher = coluna.campo is None and coluna.faixa == CONTROLE
        aba.write(12, j, rotulo(coluna.titulo), amarelo if preencher else cabecalho[coluna.faixa])
        aba.set_column(j, j, coluna.largura)
    # quebra de texto com a altura da linha fixa: o texto longo fica cortado na própria célula, em vez de invadir a
    # célula vazia ao lado (a VALIDAÇÃO em branco ficava coberta pelo "O que conferir")
    formatos, a_preencher = _formatos(livro, text_wrap=True), _formatos(livro, bg_color=A_PREENCHER)["texto"]
    conferir = {s.nome: s.conferir for s in situacoes}
    for i, linha in enumerate(linhas, start=13):
        aba.set_row(i, ALTURA_DA_LINHA)
        for j, coluna in enumerate(COLUNAS):
            formato = a_preencher if coluna.campo is None and coluna.faixa == CONTROLE else formatos[coluna.tipo]
            valor = _valor(linha, coluna, conferir)
            if valor is None or valor == "":
                aba.write_blank(i, j, None, formato)   # a borda do modelo vai também na célula vazia
            elif coluna.tipo == "data":
                aba.write_datetime(i, j, _datetime(valor), formato)
            else:
                aba.write(i, j, valor, formato)
    ultima = max(12 + len(linhas), 13)
    validacao = next(j for j, c in enumerate(COLUNAS) if c.titulo.startswith("VALIDAÇÃO"))
    aba.data_validation(13, validacao, ultima, validacao, {"validate": "list", "source": ["sim", "não"]})
    aba.autofilter(12, 0, ultima, len(COLUNAS) - 1)
    # CNPJ, código, EAN, NCM e CFOP são texto de propósito (zero à esquerda): sem o triângulo verde do Excel
    aba.ignore_errors({"number_stored_as_text": xl_range(13, 0, ultima, len(COLUNAS) - 1)})
    # só o cabeçalho fica parado: congelar as colunas da amostra tomava a tela inteira e não deixava rolar para o lado
    aba.freeze_panes(13, 0)


def _datetime(valor):
    return datetime(valor.year, valor.month, valor.day) if isinstance(valor, date) else valor


def _cabecalho(livro, cor: str):
    return livro.add_format({"bold": True, "font_color": "white", "bg_color": cor, "text_wrap": True, "align": "center",
                             "valign": "vcenter", "border": 1})


def gravar_situacoes(livro, linhas: list[dict], situacoes) -> None:
    aba = livro.add_worksheet("Situações")
    aba.hide_gridlines(2)
    topo, celula = _cabecalho(livro, CORES[CONTROLE]), _formatos(livro)
    aba.set_row(0, 30)
    for j, (titulo, largura) in enumerate((("Situação", 44), ("Itens", 8), ("Nº das linhas", 13),
                                           ("O que conferir", 110), ("Filiais", 8))):
        aba.write(0, j, titulo, topo)
        aba.set_column(j, j, largura)
    for i, s in enumerate(situacoes, start=1):
        delas = [x for x in linhas if x["grupo"] == s.nome]
        numeros = f"{delas[0]['n']} a {delas[-1]['n']}" if delas else ""
        for j, (valor, tipo) in enumerate(((s.nome, "texto"), (len(delas), "inteiro"), (numeros, "texto"),
                                           (s.conferir, "texto"), (len({x["cnpj"] for x in delas}), "inteiro"))):
            aba.write(i, j, valor, celula[tipo])
    aba.freeze_panes(1, 0)


def gravar_prova(livro, prova: dict[str, list]) -> None:
    """A cadeia para a base toda, em blocos um embaixo do outro."""
    aba = livro.add_worksheet("Prova da saída")
    aba.hide_gridlines(2)
    topo = _cabecalho(livro, CORES[PROVA])
    titulo = livro.add_format({"bold": True, "font_size": 12})
    explica = livro.add_format({"italic": True, "font_color": "#555555"})
    celula = _formatos(livro)
    dinheiro, inteiro = celula["valor"], celula["inteiro"]
    for j, largura in enumerate((62, 16, 22, 18, 16, 20, 16)):   # a C leva R$ 1 bi e "outra filial do grupo"
        aba.set_column(j, j, largura)
    linha = 0

    def bloco(nome: str, explicacao: str, cabecalho: tuple[str, ...], dados: list[tuple], formatos: dict[int, object]):
        nonlocal linha
        aba.write(linha, 0, nome, titulo)
        aba.write(linha + 1, 0, explicacao, explica)
        aba.set_row(linha + 2, 30)
        aba.write_row(linha + 2, 0, cabecalho, topo)
        for i, d in enumerate(dados, start=linha + 3):
            for j, v in enumerate(d):
                aba.write(i, j, v, formatos.get(j, celula["texto"]))
        linha += len(dados) + 5

    bloco("1. Quem emitiu cada nota (C100 pela chave)",
          "O CNPJ do emitente está nas posições 7 a 20 da chave. Na saída, todas têm de ser da própria filial.",
          ("Registro", "IND_EMIT", "Emitente pela chave", "Modelo", "Notas", "Valor (R$)"), prova["c100"],
          {4: inteiro, 5: dinheiro})
    bloco("2. Do item de saída ao C100 e ao C190",
          "Cada item do relatório de saída procurado pela chave no C100 de saída e pelo CFOP no C190 da mesma nota.",
          ("Onde o item está", "Notas", "Itens", "Valor (R$)"),
          [(ROTULOS_DA_CADEIA.get((a, b, c), f"C100 {a}, própria {b}, C190 {c}"), n, i, v) for a, b, c, n, i, v in
           prova["cadeia"]], {1: inteiro, 2: inteiro, 3: dinheiro})
    bloco("3. Para quem vai a devolução de compra (0150 do C100 de saída)",
          "O destinatário da nota de devolução é um CNPJ que vendeu para o grupo?",
          ("Destinatário é fornecedor?", "Notas", "Valor (R$)"),
          [("sim" if a else "não", n, v) for a, n, v in prova["devolucao"]], {1: inteiro, 2: dinheiro})
    bloco("4. O que a saída é, pelo CFOP e pelo modelo",
          "Só cupom e NF-e de venda são venda da loja. Transferência, perda, 5929 e outras baixam o estoque da Ficha 3 sem "
          "ser venda; X.949 e uso e consumo ficam fora dela.",
          ("Natureza", "Códigos", "Valor (R$)"), [(NATUREZAS.get(a, a), n, v) for a, n, v in prova["natureza"]],
          {1: inteiro, 2: dinheiro})
    bloco("5. Situações do de-para × o que a saída é",
          "Quantos filial + código de cada situação do v13 têm venda, e quantos só saem por outro motivo.",
          ("Situação no de-para (v13)", "Itens", "Com venda", "Só transferência", "Só perda", "Só devolução", "Sem saída"),
          prova["situacao"], {j: inteiro for j in range(1, 7)})


def gravar_planilha(destino: str, linhas: list[dict], situacoes, prova: dict[str, list], empresa: str, cnpj: str,
                    de: str, ate: str, fora=None, memoria_constante: bool | None = None,
                    completo: bool | None = None) -> None:
    """Grava num nome provisório e só troca no fim: a planilha aberta pela metade nunca fica com o nome final.

    `fora`: quantas linhas saíram por falta de ST, por motivo (None quando o filtro não foi aplicado). `completo`: a
    versão de todo o de-para, e não a amostra; sem ele, vale o que `fora` disser (era assim até 20/12/2026).
    """
    if completo is None:
        completo = fora is not None
    if len(linhas) > 1_048_576 - 14:
        # o xlsxwriter grava linha além do limite sem reclamar, e o Excel recusa o arquivo depois
        raise ValueError(f"{len(linhas)} linhas não cabem numa aba do Excel")
    if memoria_constante is None:
        memoria_constante = len(linhas) > LINHAS_EM_MEMORIA
    provisorio = destino + ".tmp.xlsx"
    livro = xlsxwriter.Workbook(provisorio, {"default_date_format": "dd/mm/yyyy",
                                             "default_format_properties": FONTE_DO_MODELO,
                                             "constant_memory": memoria_constante})
    gravar_dados(livro, linhas, situacoes, empresa, cnpj, de, ate, fora, completo)
    gravar_situacoes(livro, linhas, situacoes)
    gravar_prova(livro, prova)
    aba = livro.add_worksheet("Leia-me")
    aba.hide_gridlines(2)
    aba.set_column(0, 0, 130)
    for i, texto in enumerate(leia_me(de, ate, fora, completo)):
        aba.write(i, 0, texto)
    livro.close()
    os.replace(provisorio, destino)
