"""Os itens sem par no leiaute de validação do de-para, e não no do fator.

Lê `pontas_soltas_todas.parquet` (de `tools/pontas_soltas_todas.py`) e grava duas planilhas com as colunas que o
analista já validou na "Saída sem entrada - EAN das duas pontas e item provável":

- **Saída sem entrada**: "Por produto" (uma linha por código vendido), "Item provável" (uma por filial) e "Rever
  aprovados" (pares aprovados que ligam produtos diferentes).
- **Entrada sem saída**: o mesmo, do lado da compra, mais "Mesmo código" (a outra ponta é o próprio código, nada a
  validar) e "Sem par" (devolvido, despesa, insumo, estoque, compra recente).

A última coluna de cada aba diz por que o item está sem par. Nada daqui entra no de-para sem a VALIDAÇÃO.

Uso:
    pontas_soltas_para_validar.py <pasta do fator> <pasta de destino> --execucao <execução base> --c170 <partes>
        --janela AAAA-MM:AAAA-MM --versao vNN [--complemento "texto do nome do arquivo"]
"""
from __future__ import annotations

import argparse
import os
import re
import time
from collections import Counter, defaultdict

import pyarrow.parquet as pq
import xlsxwriter

from cat.aplicacao.casos_de_uso.depara_do_trabalho import CASADO, ENTRADA_SEM_SAIDA, SAIDA_SEM_ENTRADA
from cat.log import configurar, obter_log
from tools import depara_formato_do_sistema as sistema
from tools import item_provavel as provavel
from tools import pontas_soltas_todas as todas
from tools import saida_sem_entrada_outros_anos as base
from tools.fator_conversao_por_filial import _br

log = obter_log(__name__)
POR_QUE = "Por que está sem par"
APROVADA = "Compra aprovada hoje"

CAB_ITEM_ENTRADA = [
    "CNPJ da filial", "Filial", "COD_ITEM", "Situação no de-para", "Tipo do item", "VALIDAÇÃO",
    "Descrição de compra", "EAN DA COMPRA", "Descrição na nota de compra", "NCM da compra", "Unid. da compra",
    "CFOPs da compra", "CST ICMS da compra (060 = ST retido antes)", "1ª competência da compra",
    "Última competência da compra", "Qtd comprada", "VALOR DE COMPRA (R$)", "Custo médio unit. (R$)",
    "CÓDIGO PROVÁVEL (venda)", "Descrição do provável (cadastro)", "EAN DA VENDA", "NCM de venda", "Unid. de venda",
    "Onde vendeu", "Filial que vendeu", "Qtd vendida", "VALOR DE VENDA (R$)", "Preço médio unit. (R$)",
    "Confiança", "Como achei", "EAN igual?", "NCM igual?", "Semelhança da descrição",
    "Preço de venda ÷ custo de compra", "2ª opção", "3ª opção", POR_QUE,
]
GRUPOS_ITEM_ENTRADA = [("#D9D9D9", 0, 4), ("#FFFF00", 5, 5), ("#E2EFDA", 6, 17), ("#FCE4D6", 18, 27),
                       ("#DDEBF7", 28, 36)]
LARGURAS_ITEM_ENTRADA = [16.7, 24.7, 10.7, 19.7, 15.7, 12.1, 40.7, 15.7, 36.7, 10.7, 9.7, 13.7, 12.7, 11.7, 11.7, 12.7,
                         14.7, 11.7, 12.7, 40.7, 15.7, 10.7, 8.7, 13.7, 20.7, 12.7, 14.7, 11.7, 10.7, 36.7, 12.7, 13.7,
                         11.7, 11.7, 40.7, 40.7, 60.7]
FORMATOS_ITEM_ENTRADA = {15: "#,##0.000", 16: "#,##0.00", 17: "#,##0.00", 25: "#,##0.000", 26: "#,##0.00",
                         27: "#,##0.00", 32: "0%", 33: "0.00"}
CAB_PRODUTO_ENTRADA = [
    "COD_ITEM", "Tipo do item", "Nº filiais sem saída", "NCM da compra", "Unid. da compra", "VALIDAÇÃO",
    "Descrição de compra", "EAN DA COMPRA", "Qtd comprada", "VALOR DE COMPRA (R$)", "Custo médio unit. (R$)",
    "CÓDIGO PROVÁVEL (venda)", "Descrição do provável (cadastro)", "EAN DA VENDA", "NCM de venda", "Unid. de venda",
    "Nº filiais com este provável", "Preço médio unit. (R$)", "Confiança", "Como achei", "EAN igual?", "NCM igual?",
    "Preço de venda ÷ custo de compra", "Outros prováveis em outras filiais", POR_QUE,
]
GRUPOS_PRODUTO_ENTRADA = [("#D9D9D9", 0, 4), ("#FFFF00", 5, 5), ("#E2EFDA", 6, 10), ("#FCE4D6", 11, 17),
                          ("#DDEBF7", 18, 24)]
LARGURAS_PRODUTO_ENTRADA = [10.7, 15.7, 10.7, 10.7, 9.7, 12.1, 40.7, 15.7, 13.7, 15.7, 11.7, 12.7, 40.7, 15.7, 10.7,
                            8.7, 11.7, 11.7, 10.7, 36.7, 12.7, 13.7, 11.7, 60.7, 60.7]
FORMATOS_PRODUTO_ENTRADA = {8: "#,##0.000", 9: "#,##0.00", 10: "#,##0.00", 17: "#,##0.00", 22: "0.00"}


# ---------------------------------------------------------------------------
# a linha do leiaute do fator, nas palavras do leiaute de validação
# ---------------------------------------------------------------------------
def opcoes(avisos: str | None) -> list[dict]:
    """A 2ª e a 3ª opção, que o leiaute do fator guarda no aviso."""
    achadas = re.findall(r"outra opção: (\S+) ([^;]*)", avisos or "")
    return [{"cod": c, "nome": n.strip(), "ean": "", "onde": "", "confianca": ""} for c, n in achadas]


def filial_no_aviso(avisos: str | None, cnpj: str) -> str:
    """O aviso traz o CNPJ sozinho ou depois do nome da loja: 'a compra é da filial 12 - CENTRO (111...)'."""
    achada = re.search(r"(?:a (?:compra|venda) é|o preço é o) da filial [^;]*?(\d{14})", avisos or "")
    return achada.group(1) if achada else cnpj


def _onde(cnpj: str, outra: str) -> str:
    return "nesta filial" if cnpj == outra else "outra filial"


def _comparacao(compra: str, venda: str, ncm_compra: str, ncm_venda: str) -> tuple[float | None, str]:
    t = base.triar(compra or "", [venda or ""], ncm_compra, ncm_venda)
    return t["semelhanca"], t["ncm_igual"]


def _razao(x: dict) -> float | None:
    """Preço ÷ custo com os dois na mesma medida: o leiaute do fator já traz o custo na unidade da venda."""
    preco, custo = x["valor_medio_saida"], x["valor_medio_entrada"]
    return preco / custo if preco and custo else None


class Fontes:
    """A nota de compra, o movimento convertido e a unidade de cada filial + código."""

    def __init__(self, fontes: dict, fantasia: dict, vendas: list[dict]):
        self.compra = {}
        for c in sorted(fontes["compras"], key=lambda c: c["na_janela"]):
            self.compra[(c["cnpj"], c["cod"])] = c              # a da janela fica por último e vale
        self.ent, self.sai, self.fantasia = fontes["ent"], fontes["sai"], fantasia
        self.venda = {(v["cnpj"], v["cod"]): v for v in vendas}

    def movimento(self, chave: tuple[str, str]) -> tuple[float | None, float | None]:
        """(quantidade, valor) comprados: na unidade do cadastro quando a base tem; senão, os da nota."""
        q, v, _ = self.ent.get(chave) or (0.0, 0.0, "")
        if q > 0:
            return q, v
        c = self.compra.get(chave)
        return (c["qtd"], c["valor"]) if c else (None, None)


def item_da_venda(x: dict, f: Fontes) -> dict:
    chave = (x["cnpj"], x["codigo_saida"])
    qtd, preco = float(x["quantidade_saida"] or 0), x["valor_medio_saida"]
    v = f.venda.get(chave) or {}
    return {"cnpj": x["cnpj"], "cod": x["codigo_saida"], "descricao": x["descricao_saida"], "ncm": x["ncm_saida"],
            "unid": v.get("unid") or "", "qtd": qtd, "valor": qtd * preco if preco else 0.0, "preco": preco,
            "situacao": "par aprovado a rever" if x["casamento"] == CASADO else "só saída na base",
            "ean": x["ean_saida"] or ""}


def compra_provavel(x: dict, f: Fontes) -> dict:
    """A compra sugerida, com os dados da nota dela."""
    onde = filial_no_aviso(x["avisos"], x["cnpj"])
    chave = (onde, x["codigo_entrada"])
    c = f.compra.get(chave) or {}
    q, v = f.movimento(chave)
    # a sobra só existe na unidade do cadastro: a quantidade da nota não se compara com a vendida
    na_base = (f.ent.get(chave) or (0.0,))[0] > 0
    vendida = f.sai.get(chave, 0.0) if na_base else None
    semelhanca, ncm_igual = _comparacao(x["descricao_entrada"], x["descricao_saida"], x["ncm_entrada"], x["ncm_saida"])
    return {"cod": x["codigo_entrada"], "nome": x["descricao_entrada"], "nota": c.get("nota"), "ean": x["ean_entrada"] or "",
            "ncm": x["ncm_entrada"], "unid": c.get("unid"), "onde": _onde(x["cnpj"], onde), "filial_da_compra": onde,
            "primeira": c.get("primeira"), "ultima": c.get("ultima"), "cfops": c.get("cfops"), "csts": c.get("csts"),
            "qtd": q, "valor": v, "custo": v / q if q and v else None, "vendida": vendida,
            "sobra": q - vendida if na_base else None, "confianca": x["confianca"], "como": x["como_casou"],
            "ncm_igual": ncm_igual, "semelhanca": semelhanca, "razao": _razao(x)}


def abas_da_saida(linhas: list[dict], f: Fontes, versao: str, eans: dict) -> tuple[list[tuple], dict]:
    """As abas da saída sem entrada: as colunas de `item_provavel.montar`, mais o motivo."""
    def montar(selecao: list[dict]) -> tuple[list[list], list[list], dict]:
        itens = [item_da_venda(x, f) for x in selecao]
        escolhidos = {(x["cnpj"], x["codigo_saida"]): [compra_provavel(x, f), *opcoes(x["avisos"])] if x["codigo_entrada"]
                      else [] for x in selecao}
        return provavel.montar(itens, escolhidos, eans, f.fantasia)

    soltas = [x for x in linhas if x["casamento"] == SAIDA_SEM_ENTRADA]
    rever = [x for x in linhas if x["casamento"] == CASADO]
    por_item, por_produto, totais = montar(soltas)
    motivo = {(x["cnpj"], x["codigo_saida"]): x["motivo"] for x in soltas}
    por_codigo = defaultdict(Counter)
    for (_, cod), m in motivo.items():
        por_codigo[cod][m] += 1
    cab_item = [*provavel.CAB_ITEM, POR_QUE]
    grupos_item = [*provavel.GRUPOS_ITEM[:-1], ("#DDEBF7", 31, len(cab_item) - 1)]
    abas = [
        ("Por produto", f"Saída sem entrada da {versao}: a compra que provavelmente é o produto vendido, com o EAN das duas "
         "pontas. Uma linha por código, do maior valor de venda para o menor.", [*provavel.CAB_PRODUTO, POR_QUE],
         [[*p, por_codigo[p[0]].most_common(1)[0][0]] for p in por_produto],
         [*provavel.GRUPOS_PRODUTO[:-1], ("#DDEBF7", 21, len(provavel.CAB_PRODUTO))], [*provavel.LARGURAS_PRODUTO, 60.7],
         provavel.FORMATOS_PRODUTO),
        ("Item provável", f"Saída sem entrada da {versao}, filial por filial: a compra que provavelmente é o item vendido, "
         "com o EAN das duas pontas. É sugestão para conferir, não é de-para.", cab_item,
         [[*i, motivo[(i[0], i[2])]] for i in por_item], grupos_item, [*provavel.LARGURAS_ITEM, 60.7],
         provavel.FORMATOS_ITEM)]
    if rever:
        hoje = {(x["cnpj"], x["codigo_saida"]): x["avisos"].split(";")[0].removeprefix("aprovado hoje: ") for x in rever}
        abas.append((
            "Rever aprovados", "Pares já aprovados em que a compra parece ser de outro produto. A compra aprovada está na "
            "última coluna; a sugerida, quando há, no bloco verde.", [*provavel.CAB_ITEM, APROVADA],
            [[*i, hoje[(i[0], i[2])]] for i in montar(rever)[0]], grupos_item, [*provavel.LARGURAS_ITEM, 60.7],
            provavel.FORMATOS_ITEM))
    totais["rever"] = len(rever)
    return abas, totais


# ---------------------------------------------------------------------------
# a entrada sem saída
# ---------------------------------------------------------------------------
def uma_por_item(linhas: list[dict]) -> list[dict]:
    """O leiaute do fator abre por unidade da nota; aqui o item é um só."""
    unicas: dict[tuple[str, str], dict] = {}
    for x in linhas:
        unicas.setdefault((x["cnpj"], x["codigo_entrada"]), x)
    return list(unicas.values())


def linha_da_compra(x: dict, f: Fontes) -> list:
    """Uma linha de "Item provável" da entrada sem saída."""
    cnpj, cod = x["cnpj"], x["codigo_entrada"]
    c = f.compra.get((cnpj, cod)) or {}
    q, v = f.movimento((cnpj, cod))
    linha = [cnpj, f.fantasia.get(cnpj, ""), cod, "só entrada na base" if q else "só estoque na base",
             provavel.tipo_do_item(x["descricao_entrada"]), None, x["descricao_entrada"], x["ean_entrada"], c.get("nota"),
             x["ncm_entrada"], c.get("unid"), c.get("cfops"), c.get("csts"), c.get("primeira"), c.get("ultima"), q, v,
             v / q if q and v else None]
    if x["codigo_saida"]:
        onde = filial_no_aviso(x["avisos"], cnpj)
        venda = f.venda.get((onde, x["codigo_saida"])) or {}
        semelhanca, ncm_igual = _comparacao(x["descricao_entrada"], x["descricao_saida"], x["ncm_entrada"], x["ncm_saida"])
        proprio = cod == x["codigo_saida"]
        linha += [x["codigo_saida"], x["descricao_saida"], x["ean_saida"], x["ncm_saida"], venda.get("unid"),
                  _onde(cnpj, onde), f.fantasia.get(onde, onde), venda.get("qtd"), venda.get("valor"),
                  x["valor_medio_saida"], x["confianca"], x["como_casou"],
                  provavel.comparar_ean(x["ean_entrada"] or "", x["ean_saida"] or ""),
                  "sim" if proprio and x["ncm_entrada"] else ncm_igual, 1.0 if proprio else semelhanca, _razao(x),
                  *[provavel._opcao(o) for o in opcoes(x["avisos"])[:2]]]
    linha += [None] * (len(CAB_ITEM_ENTRADA) - 1 - len(linha))
    return [*linha, "; ".join(t for t in (x["motivo"], x["travas"]) if t)]


def por_produto(linhas: list[list]) -> list[list]:
    """As filiais juntas: uma linha por código comprado, com o provável que mais se repete."""
    grupos: dict[str, list[list]] = defaultdict(list)
    for x in linhas:
        grupos[x[2]].append(x)
    produtos = []
    for cod, g in grupos.items():
        q, v = sum(x[15] or 0 for x in g), sum(x[16] or 0 for x in g)
        votos: dict[str, list[list]] = defaultdict(list)
        for x in g:
            votos[x[18]].append(x)
        ordem = sorted(votos.values(), key=lambda s: (min(provavel._PESO[x[28]] for x in s), -len(s), s[0][18]))
        seus = ordem[0]
        melhor = min(seus, key=lambda x: provavel._PESO[x[28]])
        precos = [x[27] for x in seus if x[27]]
        razoes = [x[33] for x in seus if x[33]]

        def comum(i: int, de: list[list]) -> str | None:
            return provavel._comum(x[i] for x in de)

        produtos.append([cod, melhor[4], len(g), comum(9, g), comum(10, g), None, comum(6, g), comum(7, g), q or None,
                         v or None, v / q if q else None, melhor[18], melhor[19], comum(20, seus), melhor[21], comum(22, seus),
                         len(seus), sum(precos) / len(precos) if precos else None, melhor[28], melhor[29], melhor[30],
                         melhor[31], sum(razoes) / len(razoes) if razoes else None,
                         "; ".join(f"{s[0][18]} {s[0][19]} ({len(s)} filiais, {s[0][28]})" for s in ordem[1:4]),
                         comum(36, g)])
    return sorted(produtos, key=lambda p: (-(p[9] or 0), p[0]))


def abas_da_entrada(linhas: list[dict], f: Fontes, versao: str) -> tuple[list[tuple], dict]:
    soltas = uma_por_item([x for x in linhas if x["casamento"] == ENTRADA_SEM_SAIDA])
    grupos: dict[str, list[list]] = {"validar": [], "mesmo": [], "sem": []}
    for x in soltas:
        grupo = ("sem" if not x["codigo_saida"] else "validar" if x["situacao_do_par"] == sistema.PENDENTE
                 else "mesmo")
        grupos[grupo].append(linha_da_compra(x, f))
    for g in grupos.values():
        g.sort(key=lambda x: (-(x[16] or 0), x[0], x[2]))
    produtos = por_produto(grupos["validar"])
    leiaute = (GRUPOS_ITEM_ENTRADA, LARGURAS_ITEM_ENTRADA, FORMATOS_ITEM_ENTRADA)
    abas = [
        ("Por produto", f"Entrada sem saída da {versao}: a venda que provavelmente é o produto comprado, com o EAN das duas "
         "pontas. Uma linha por código, do maior valor de compra para o menor.", CAB_PRODUTO_ENTRADA, produtos,
         GRUPOS_PRODUTO_ENTRADA, LARGURAS_PRODUTO_ENTRADA, FORMATOS_PRODUTO_ENTRADA),
        ("Item provável", f"Entrada sem saída da {versao}, filial por filial: a venda que provavelmente é o item comprado. "
         "É sugestão para conferir, não é de-para.", CAB_ITEM_ENTRADA, grupos["validar"], *leiaute),
        ("Mesmo código", "A outra ponta é o próprio código: já tinha saído nesta filial, ou outra filial vende. Nada a "
         "validar.", CAB_ITEM_ENTRADA, grupos["mesmo"], *leiaute),
        ("Sem par", "Sem venda provável. O motivo está na última coluna: devolvido ao fornecedor, despesa, insumo da loja, "
         "estoque ou compra recente.", CAB_ITEM_ENTRADA, grupos["sem"], *leiaute)]
    totais = {"itens": len(soltas), "compra": round(sum(x[16] or 0 for g in grupos.values() for x in g), 2),
              "produtos_a_validar": len(produtos),
              **{k: {"itens": len(g), "compra": round(sum(x[16] or 0 for x in g), 2)} for k, g in grupos.items()}}
    return abas, totais


# ---------------------------------------------------------------------------
# gravação
# ---------------------------------------------------------------------------
def leia_me_da_saida(t: dict, versao: str) -> list[str]:
    n, r = base._milhar, base._moeda
    nivel = t["confianca"]
    return [
        f"SAÍDA SEM ENTRADA: OS ITENS QUE FALTAVAM NA {versao}",
        f"  {n(t['itens'])} itens (filial + código) vendidos sem compra, {n(t['produtos'])} códigos, R$ {r(t['venda'])} de "
        "venda: os que ficaram sem candidato na planilha anterior e os que não estavam nela.",
        "  As colunas são as da planilha já validada, mais a última, que diz por que o item está sem par.",
        "  Preencha a VALIDAÇÃO em 'Por produto' (vale para todas as filiais) ou em 'Item provável' (só para a filial).",
        *[f"  {'Confiança ' + k if k != 'sem candidato' else 'Sem candidato'}: {n(x['itens'])} itens, "
          f"{n(x['produtos'])} códigos | venda R$ {r(x['venda'])}" for k, x in nivel.items()],
        f"  'Rever aprovados': {n(t['rever'])} itens com par aprovado em que a compra parece ser de outro produto.",
        "  'Preço de venda ÷ custo de compra' já converte a medida (pacote de 100 g comprado, quilo vendido).",
        "  'Custo médio unit.' é o da unidade do cadastro da compra.",
        "  É SUGESTÃO para conferir: nenhuma linha daqui entrou no de-para."]


def leia_me_da_entrada(t: dict, versao: str, janela: tuple[str, str]) -> list[str]:
    n, r = base._milhar, base._moeda
    de, ate = (base._rotulo_mes(c) for c in janela)
    return [
        f"ENTRADA SEM SAÍDA DA {versao}: A OUTRA PONTA DE CADA ITEM",
        f"  {n(t['itens'])} itens (filial + código) comprados sem venda no período, R$ {r(t['compra'])} de compra.",
        f"  'Item provável': {n(t['validar']['itens'])} itens com a venda em outro código, R$ {r(t['validar']['compra'])}. "
        f"'Por produto' junta as filiais: {n(t['produtos_a_validar'])} códigos. É aqui que a VALIDAÇÃO é preenchida.",
        f"  'Mesmo código': {n(t['mesmo']['itens'])} itens, R$ {r(t['mesmo']['compra'])}. A outra ponta é o próprio "
        "código: já tinha saído nesta filial antes do período (CAT 42 transmitida), ou outra filial vende. Nada a validar.",
        f"  'Sem par': {n(t['sem']['itens'])} itens, R$ {r(t['sem']['compra'])}. O motivo está na última coluna.",
        f"  Notas de compra de {de} a {ate}. Quantidade e valor são os da base, na unidade do cadastro; quem só "
        "comprou antes dela traz os da nota.",
        "  EAN da compra e da venda: o do cadastro 0200. O cupom não traz o item.",
        "  É SUGESTÃO para conferir: nenhuma linha daqui entrou no de-para."]


def gravar(caminho: str, abas: list[tuple], texto: list[str]) -> None:
    livro = xlsxwriter.Workbook(caminho + ".tmp.xlsx", {"strings_to_numbers": False, "strings_to_formulas": False,
                                                       "strings_to_urls": False})
    for aba in abas:
        base._gravar_aba(livro, *aba)
    folha = livro.add_worksheet("Leia-me")
    folha.set_column(0, 0, 140.7)
    for i, linha in enumerate(texto):
        folha.write_string(i, 0, linha, livro.add_format({"bold": True}) if i == 0 else None)
    livro.close()
    os.replace(caminho + ".tmp.xlsx", caminho)


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pasta", help="pasta de tools/pontas_soltas_todas.py")
    parser.add_argument("destino", help="pasta onde as duas planilhas são gravadas")
    parser.add_argument("--execucao", required=True)
    parser.add_argument("--c170", required=True, help="pasta das partes de tools/c170_entradas_por_filial.py")
    parser.add_argument("--janela", required=True, help="AAAA-MM:AAAA-MM das compras")
    parser.add_argument("--versao", required=True)
    parser.add_argument("--complemento", default="itens que faltavam", help="fim do nome da planilha da saída")
    parser.add_argument("--saidas-anteriores", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    configurar()
    inicio = time.time()
    os.makedirs(args.destino, exist_ok=True)
    rascunho = os.path.join(args.pasta, "_rascunho")
    linhas = pq.read_table(os.path.join(rascunho, "pontas_soltas_todas.parquet")).to_pylist()
    partes, fantasia = base.partes_do_c170(args.c170)
    janela = tuple(args.janela.split(":"))
    vendidos = [{"cnpj": x["cnpj"], "cod": x["codigo_saida"], "ean": ""} for x in linhas
                if x["casamento"] != ENTRADA_SEM_SAIDA]
    fontes = provavel.carregar(vendidos, partes, args.execucao, janela, rascunho)
    f = Fontes(fontes, fantasia, todas.primeira.ler(args)["vendas"])
    saida, totais_saida = abas_da_saida(linhas, f, args.versao, provavel.eans_da_venda(vendidos, fontes))
    entrada, totais_entrada = abas_da_entrada(linhas, f, args.versao)
    nome = "{lado} - EAN das duas pontas e item provável ({versao}){fim}.xlsx"
    arquivos = []
    for lado, fim, abas, texto in (
            ("Saída sem entrada", f" - {args.complemento}" if args.complemento else "", saida,
             leia_me_da_saida(totais_saida, args.versao)),
            ("Entrada sem saída", "", entrada, leia_me_da_entrada(totais_entrada, args.versao, janela))):
        arquivos.append(os.path.join(args.destino, nome.format(lado=lado, versao=args.versao, fim=fim)))
        gravar(arquivos[-1], abas, texto)
    log.info("itens sem par no leiaute de validação", extra={
        "arquivos": arquivos, "saida": {k: v for k, v in totais_saida.items() if k != "tipo"}, "entrada": totais_entrada,
        "minutos": _br(round((time.time() - inicio) / 60, 1))})
    return 0


if __name__ == "__main__":
    raise SystemExit(principal())
