"""Segunda busca das pontas soltas: o que `tools/pontas_soltas_provaveis.py` deixou sem sugestão.

A primeira busca exige duas palavras do produto iguais dos dois lados e só olha o que a própria filial vende. Sobra
quem não tem como passar nela, e cada caso pede uma régua:

- a **matéria-prima da loja** tem nome de uma palavra só ("MP MORTADELA (PAD) KG", "MP ATUM"): vale a compra da filial
  que tem todas as palavras da venda e cujo custo por quilo é o preço da baixa;
- o código **"(DEV)"** é o que a loja abre para receber e devolver a nota: a marca sai da descrição antes de comparar;
- **vários sabores num código só**: compra "X SABORES 15G", vende "X PISTACHE 15G" e "X AVELA 15G";
- o item que **só outra filial vende** (ou compra) com o próprio código: a outra ponta é ele mesmo.

Na matéria-prima o primeiro nome da compra tem de ser o do produto: sem isso a "MP ATUM" casava com a ração de gato
sabor atum, e a "MP DAMASCO" com a geleia.

O resto não tem par porque não precisa, e a planilha diz por quê, na coluna POR QUE ESTÁ SEM PAR: devolvido ao
fornecedor, parado no inventário, comprado há pouco. Sugestão e motivo nunca entram no de-para sozinhos.

`--reabrir "compra>venda,..."` refaz a busca para um par já aprovado que se mostrou errado; a linha sai com a compra
aprovada no aviso.

Uso:
    pontas_soltas_restantes.py <pasta do fator> --execucao <execução base> --c170 <partes> --janela AAAA-MM:AAAA-MM
        --planilha NOME.xlsx [--saidas-anteriores cat42_saidas.parquet] [--reabrir "C>V,C>V"]
"""
from __future__ import annotations

import argparse
import os
import re
import time
from collections import Counter, defaultdict

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from cat.aplicacao.casos_de_uso.depara_do_trabalho import CASADO, ENTRADA_SEM_SAIDA, SAIDA_SEM_ENTRADA
from cat.infraestrutura.planilhas.conferencia import Coluna, gerar
from cat.log import configurar, obter_log
from tools import depara_formato_do_sistema as sistema
from tools import item_provavel as provavel
from tools import pontas_soltas_provaveis as primeira
from tools import saida_sem_entrada_outros_anos as base
from tools.fator_conversao_por_filial import _br, fator_do_par, medida_de_venda, por_quilo

log = obter_log(__name__)

DEVOLUCOES = ("5201", "5202", "5410", "5411", "6201", "6202", "6410", "6411")
PARTE_DO_TODO = 0.95            # devolveu ou tem em estoque praticamente tudo o que comprou
MESES_DE_COMPRA_RECENTE = 3
# palavras que dizem o corte ou o preparo, e faltam no nome da peça comprada
FRACAS = {"EXTRA", "FINO", "FINA", "ENLATADO", "ENLATADA", "DEF", "DEFUMADO", "DEFUMADA", "PED", "PONTA", "CONG", "TORRAR"}
SINONIMOS = {"FGO": "FRANGO", "SUI": "SUINA", "SUINO": "SUINA", "PAES": "PAO", "ITA": "ITALIANO", "NAT": "NATURAL"}
NAO_SAO_O_PRODUTO = {"FILE", "FOLHA", "FOLHAS"}     # "FILE ATUM", "FOLHA DE LOURO": o produto é a palavra seguinte
SABORES = {"SABORES", "SORTIDO", "SORTIDOS", "SORTIDA", "SORTIDAS", "DIVERSOS", "VARIADOS"}
VARIOS_SABORES = "um código de compra para vários sabores"
MESMO_CODIGO = "mesmo código, com movimento em outra filial"
PALAVRAS_DE_PRODUTO_UNICO = 4   # com tantas palavras iguais, o NCM de outro capítulo é cadastro, não outro produto
PAR_REABERTO = "par já aprovado, mas a compra parece ser de outro produto"
TODAS_AS_PALAVRAS = "a compra tem todas as palavras da venda"
QUASE_IGUAL = "descrição quase igual"
_ORDEM = {provavel.MEDIA: 0, provavel.BAIXA: 1}


def _colunas() -> tuple[Coluna, ...]:
    *antes, validacao = primeira.COLUNAS
    return (*antes, Coluna("motivo", "POR QUE ESTÁ SEM PAR", "texto", 48, bloco=validacao.bloco), validacao)


COLUNAS = _colunas()


# ---------------------------------------------------------------------------
# a descrição
# ---------------------------------------------------------------------------
def palavras(descricao: str | None) -> tuple[str, ...]:
    """As palavras do produto, sem a marca de devolução, o "MP " e o setor da loja."""
    texto = re.sub(r"\(\s*(DEV|ACOUGUE|ACOUG|FLV|M)\s*\)?", " ", base.normalizar(descricao))
    nucleo = provavel.nucleo(re.sub(r"^MP\s+", "", texto.strip()))
    return tuple(dict.fromkeys(SINONIMOS.get(p, p) for p in nucleo))


def casa(a: str, b: str) -> bool:
    """Igual ou abreviada. "CHOC" e "CHOCOLATE" casam; "PED" e "PEPPERONI", "ATM" e "ATUM" não."""
    curta, longa = sorted((a, b), key=len)
    outra_coisa = longa in provavel.MARCAS and curta in provavel.NAO_ABREVIAM_MARCA
    return a == b or (len(curta) >= 4 and longa.startswith(curta) and not outra_coisa)


def faltam(a: tuple[str, ...], b: tuple[str, ...]) -> list[str]:
    """As palavras de `a` que `b` não tem."""
    return [x for x in a if not any(casa(x, y) for y in b)]


def ligacao(venda: str | None, compra: str | None) -> tuple[str, int]:
    """(TODAS_AS_PALAVRAS | VARIOS_SABORES | QUASE_IGUAL | '', quantas palavras em comum) entre a venda e a compra."""
    v, c = palavras(venda), palavras(compra)
    fortes = tuple(p for p in v if p not in FRACAS) or v
    if not fortes or not c or provavel.contradiz(venda or "", compra or ""):
        return "", 0
    marcas_v, marcas_c = provavel._marcas(v), provavel._marcas(c)
    if marcas_v and not marcas_v & marcas_c:
        return "", 0
    if base.comparar_medidas(venda or "", compra or "") == "diferentes":
        return "", 0
    sem_c, sem_v = faltam(c, v), faltam(fortes, c)
    comuns = len(fortes) - len(sem_v)
    if comuns >= 2 and sem_c and set(sem_c) <= SABORES:
        return VARIOS_SABORES, comuns
    if not sem_v:
        return TODAS_AS_PALAVRAS, comuns
    # uma palavra diferente de cada lado costuma ser o sabor (FRANGO x CARNE); só no "(DEV)", digitado à mão, é grafia
    so_grafia = de_devolucao(compra) and comuns >= 3 and len(sem_v) == len(sem_c) == 1
    return (QUASE_IGUAL, comuns) if comuns >= 2 and (not sem_c or so_grafia) else ("", comuns)


def de_devolucao(descricao: str | None) -> bool:
    return "(DEV)" in base.normalizar(descricao).replace(" ", "")


def e_o_produto(venda: str | None, compra: str | None) -> bool:
    """O primeiro nome da compra é o do item vendido: 'DAMASCO TURCO 150G' é damasco, 'GELEIA DE DAMASCO' é geleia."""
    nomes = [p for p in palavras(compra) if p not in NAO_SAO_O_PRODUTO]
    return bool(nomes) and any(casa(nomes[0], p) for p in palavras(venda))


def materia_prima(descricao: str | None) -> bool:
    return base.normalizar(descricao).startswith("MP ")


def confianca(como: str, razao: float | None, mesmo_capitulo: bool, da_loja: bool, e_produto: bool = True,
              duvida: bool = False) -> str:
    """média | baixa | '' (não serve). Nada aqui é alta: a primeira busca já ficou com o que era."""
    menor, maior = primeira.PRECO_DA_MATERIA_PRIMA if da_loja else primeira.PRECO_SOBRE_CUSTO
    no_preco = razao is not None and menor <= razao <= maior
    if da_loja:
        # o nome de uma palavra só liga qualquer coisa: sem o preço da baixa igual ao custo não há prova
        if not no_preco or not (e_produto or mesmo_capitulo):
            return ""
        return provavel.MEDIA if e_produto and not duvida else provavel.BAIXA
    if razao is not None and not no_preco:
        return ""
    certa = no_preco and mesmo_capitulo and como in (TODAS_AS_PALAVRAS, VARIOS_SABORES) and not duvida
    return provavel.MEDIA if certa else provavel.BAIXA


def _mesmo_produto(como: str, comuns: int, mesmo_capitulo: bool) -> bool:
    return bool(como) and (mesmo_capitulo or (como == QUASE_IGUAL and comuns >= PALAVRAS_DE_PRODUTO_UNICO))


def _medida(unidade: str | None, descricao: str | None) -> str:
    """Há cadastro em UN de item pesado ('MP ATUM ENLATADO (ROT) KG'): na matéria-prima vale a descrição."""
    if materia_prima(descricao):
        if por_quilo(descricao):
            return "KG"
        if base.normalizar(descricao).endswith(" L"):
            return "L"
    return medida_de_venda(unidade, descricao)


# ---------------------------------------------------------------------------
# por que está sem par
# ---------------------------------------------------------------------------
def motivo_da_entrada(m: dict, ultima_compra: str | None, fim_das_saidas: str, descricao: str = "") -> str:
    """O que aconteceu com a compra que ninguém vendeu. `m` são as quantidades na unidade do cadastro."""
    if "DESPESA" in base.normalizar(descricao):
        return "despesa, não é mercadoria: não precisa de par"
    comprado, devolvido, baixado = m["comprado"], m["devolvido"], m["baixado"]
    if comprado and devolvido >= comprado * PARTE_DO_TODO:
        return "devolvido ao fornecedor: não precisa de par"
    partes = []
    if devolvido:
        partes.append(f"devolveu {_br(round(devolvido, 3))} de {_br(round(comprado, 3))}")
    if baixado:
        partes.append(f"baixou {_br(round(baixado, 3))} como perda ou consumo (CFOP 5927)")
    if m["transferido"]:
        partes.append(f"transferiu {_br(round(m['transferido'], 3))} para outra loja")
    if m["estoque"]:
        partes.append(f"tinha {_br(round(m['estoque'], 3))} no inventário de {m['data_do_estoque']}")
    if m["outras_filiais"]:
        partes.append(f"{m['outras_filiais']} outra(s) filial(is) vende(m) com o mesmo código")
    if ultima_compra and _meses(ultima_compra, fim_das_saidas) < MESES_DE_COMPRA_RECENTE:
        partes.append(f"compra recente ({sistema.mes(ultima_compra)}), ainda sem venda")
    return "; ".join(partes) or "sem venda, devolução nem estoque deste código"


def _meses(de: str, ate: str) -> int:
    return (int(ate[:4]) - int(de[:4])) * 12 + int(ate[5:7]) - int(de[5:7])


def motivo_da_saida(m: dict, compram: int) -> str:
    partes = []
    if not m["vendido"] and m["baixado"]:
        partes.append("só saiu como perda ou consumo (CFOP 5927): é baixa de estoque, não venda")
    if compram:
        partes.append(f"só {compram} outra(s) filial(is) compra(m) este código")
    elif not partes:
        partes.append("vendeu, e nenhuma filial comprou este código")
    return "; ".join(partes)


# ---------------------------------------------------------------------------
# fontes
# ---------------------------------------------------------------------------
def movimento(args: argparse.Namespace, itens: set[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    """Devolução, baixa, transferência, estoque e venda de cada filial + código, e quantas outras filiais o vendem."""
    con = duckdb.connect()
    con.execute("SET enable_progress_bar = false")
    con.execute("SET memory_limit = '4GB'")
    execucao = os.path.join(args.execucao, "relatorio_v5.duckdb").replace("\\", "/")
    con.execute(f"ATTACH '{execucao}' AS v5 (READ_ONLY)")
    con.execute("CREATE TEMP TABLE alvo (cnpj VARCHAR, codigo VARCHAR)")
    con.executemany("INSERT INTO alvo VALUES (?, ?)", sorted(itens))
    zero = {"comprado": 0.0, "devolvido": 0.0, "baixado": 0.0, "transferido": 0.0, "vendido": 0.0, "estoque": 0.0,
            "data_do_estoque": "", "outras_filiais": 0, "compram": {}}
    m = {k: dict(zero) for k in itens}
    saidas = """SELECT cnpj, codigo, sum(abs(qtd)) FILTER (WHERE cfop IN {dev}), sum(abs(qtd)) FILTER (WHERE cfop = '5927'),
        sum(abs(qtd)) FILTER (WHERE cfop IN ('5152', '5409', '6152', '6409')), sum(abs(qtd)) FILTER (WHERE cfop NOT IN
        ('5927', '5152', '5409', '6152', '6409', {lista})) FROM {fonte} SEMI JOIN alvo USING (cnpj, codigo)
        {filtro} GROUP BY 1, 2"""
    lista = ", ".join(f"'{c}'" for c in DEVOLUCOES)
    fontes = [("v5.base", "WHERE operacao = 'saida'")]
    if args.saidas_anteriores:
        # as saídas da base começam depois das compras: a devolução do fim do ano anterior está na CAT 42 transmitida
        inicio = con.execute("SELECT strftime(min(data), '%Y-%m') FROM v5.base WHERE operacao = 'entrada'").fetchone()[0]
        fontes.append((f"(SELECT cnpj, cod AS codigo, cfop, qtd FROM read_parquet('{args.saidas_anteriores}') "
                       f"WHERE competencia >= '{inicio}')", ""))
    for fonte, filtro in fontes:
        for c, k, dev, bai, tra, ven in con.execute(
                saidas.format(dev=DEVOLUCOES, lista=lista, fonte=fonte, filtro=filtro)).fetchall():
            for campo, q in (("devolvido", dev), ("baixado", bai), ("transferido", tra), ("vendido", ven)):
                m[(c, k)][campo] += float(q or 0)
    for c, k, q in con.execute("SELECT cnpj, codigo, quantidade FROM v5.ent SEMI JOIN alvo USING (cnpj, codigo)").fetchall():
        m[(c, k)]["comprado"] = float(q or 0)
    for c, k, dia, q in con.execute("""SELECT cnpj, codigo, strftime(data_inventario, '%d/%m/%Y'), max(quantidade)
            FROM v5.inv SEMI JOIN alvo USING (cnpj, codigo) WHERE quantidade > 0
            GROUP BY cnpj, codigo, data_inventario ORDER BY data_inventario""").fetchall():
        m[(c, k)].update(estoque=float(q), data_do_estoque=dia)
    compram: dict[str, list[dict]] = defaultdict(list)
    for c, k, t, n, u, q, v, de, ate in con.execute("""SELECT cnpj, codigo, descricao, ncms[1], unidades[1], quantidade,
            valor, strftime(data_min, '%Y-%m'), strftime(data_max, '%Y-%m') FROM v5.ent
            WHERE quantidade > 0 AND valor > 0 AND codigo IN (SELECT codigo FROM alvo)""").fetchall():
        compram[k].append({"cnpj": c, "cod": k, "descr": t, "ncm": n, "unid": u, "qtd": float(q), "valor": float(v),
                           "custo": float(v) / float(q), "primeira": de, "ultima": ate, "ean": ""})
    vendem = defaultdict(set)
    for c, k in con.execute("SELECT s.cnpj, s.codigo FROM v5.sai s WHERE s.quantidade > 0 AND s.codigo IN "
                            "(SELECT codigo FROM alvo)").fetchall():
        vendem[k].add(c)
    con.close()
    for (c, k), x in m.items():
        x["outras_filiais"] = len(vendem[k] - {c})
        x["compram"] = {e["cnpj"]: e for e in compram[k] if e["cnpj"] != c}
    return m


def compras_da_janela(args: argparse.Namespace, rascunho: str, f0220: dict) -> dict:
    """As compras de mercadoria por filial + código (C170), com a quantidade e o custo na unidade do cadastro."""
    partes, _ = base.partes_do_c170(args.c170)
    # o item só serve para buscar o GTIN do relatório, que aqui não se usa
    fontes = provavel.carregar([{"cod": ""}], partes, args.execucao, tuple(args.janela.split(":")), rascunho)
    compras = {}
    for c in fontes["compras"]:
        if not c["na_janela"]:
            continue
        q, v, _ = fontes["ent"].get((c["cnpj"], c["cod"])) or (0.0, 0.0, "")
        antiga = not (q > 0 and v > 0)
        if antiga:
            # comprado só antes do começo da base: a quantidade da nota, convertida pelo 0220
            q = float(c["qtd"] or 0) * float(f0220.get((c["cnpj"], c["cod"], c["unid"])) or 1)
            v = float(c["valor"] or 0)
        if q > 0 and v > 0:
            compras[(c["cnpj"], c["cod"])] = {**c, "qtd": q, "valor": v, "custo": v / q, "antiga": antiga}
    return compras


# ---------------------------------------------------------------------------
# a busca
# ---------------------------------------------------------------------------
def _mesmo_capitulo(a: str | None, b: str | None) -> bool:
    return bool(a) and (a or "")[:2] == (b or "")[:2]


def _longe_do_custo(razao: float | None) -> float:
    """Distância entre o preço da baixa e o custo, em passos de 10%: perto disso manda o volume comprado."""
    return round(abs(razao - 1), 1) if razao else 9.0


def compras_provaveis(it: dict, compras: dict, unidade: dict) -> list[dict]:
    """As compras da filial que podem ser a origem do item vendido, da mais provável para a menos."""
    da_loja, achados = materia_prima(it["descricao"]), []
    for (cnpj, cod), c in compras.items():
        if cnpj != it["cnpj"] or cod == it["cod"]:
            continue
        como, comuns = ligacao(it["descricao"], c["descr"])
        capitulo = _mesmo_capitulo(it["ncm"], c["ncm"])
        if not como or (como == QUASE_IGUAL if da_loja else not _mesmo_produto(como, comuns, capitulo)):
            continue
        fator, conta, duvida = fator_do_par(
            _medida(unidade.get((cnpj, cod)) or c["unid"], c["descr"]), _medida(it["unid"], it["descricao"]),
            c["descr"] or "", it["descricao"], c["custo"], it["preco"])
        razao = it["preco"] / (c["custo"] / fator) if fator and it["preco"] else None
        nivel = confianca(como, razao, capitulo, da_loja, e_o_produto(it["descricao"], c["descr"]), duvida) if fator else ""
        if nivel:
            # quem parou de ser comprado antes do período explica mal a venda dele
            antiga = bool(c.get("antiga"))
            achados.append({**c, "como": como, "fator": fator, "conta": conta, "duvida": duvida, "razao": razao,
                            "antiga": antiga, "confianca": provavel.BAIXA if antiga else nivel})
    achados.sort(key=lambda c: (_ORDEM[c["confianca"]], c["antiga"], c["como"] != VARIOS_SABORES,
                                _longe_do_custo(c["razao"]) if da_loja else 0, -c["valor"], c["cod"]))
    return achados


def vendas_provaveis(it: dict, vendas: list[dict], eans: dict) -> list[dict]:
    """As vendas da filial que podem ser o item comprado."""
    achados = []
    for v in vendas:
        if v["cod"] == it["cod"] or not _mesmo_capitulo(it["ncm"], v["ncm"]) or materia_prima(v["nome"]):
            continue
        # produto de fábrica com EAN diferente é outro sabor ou outra versão
        if provavel.comparar_ean(eans.get(it["cod"], ""), eans.get(v["cod"], "")) == "não":
            continue
        como, _ = ligacao(v["nome"], it["descricao"])
        if not como or len(palavras(v["nome"])) < 2:
            continue
        preco = v["valor"] / v["qtd"]
        fator, conta, duvida = fator_do_par(medida_de_venda(it["unid"], it["descricao"]), medida_de_venda(v["unid"], v["nome"]),
                                            it["descricao"], v["nome"], it["custo"], preco)
        razao = preco / (it["custo"] / fator) if fator and it["custo"] else None
        nivel = confianca(como, razao, True, False, duvida=duvida) if fator else ""
        if nivel:
            achados.append({**v, "como": como, "fator": fator, "conta": conta, "duvida": duvida, "razao": razao,
                            "confianca": nivel})
    achados.sort(key=lambda c: (_ORDEM[c["confianca"]], -c["valor"], c["cod"]))
    return achados


# ---------------------------------------------------------------------------
# as linhas
# ---------------------------------------------------------------------------
def _explicacao(c: dict, da_nota: float | None) -> str:
    partes = [primeira.explicar(da_nota, c["fator"], c["conta"])]
    if c["razao"]:
        partes.append(f"preço de venda é {_br(c['razao'], 2)}x o custo")
    return "; ".join(partes)


def _opcoes(outras: list[dict], nome: str) -> list[str]:
    return [f"outra opção: {o['cod']} {o[nome]}" for o in outras[:3]]


def linhas_da_entrada(soltas: list[dict], d: dict, mov: dict, eans: dict, fim: str) -> tuple[list[dict], Counter]:
    """Todas as entradas restantes: com a venda provável quando há, e sempre com o motivo."""
    nomes = {cod: t for _, cod, t, _ in d["cad"] if t}
    por_filial, na_rede = defaultdict(list), defaultdict(list)
    for v in d["vendas"]:
        v = {**v, "nome": nomes.get(v["cod"]) or v["descr"] or ""}
        por_filial[v["cnpj"]].append(v)
        na_rede[v["cod"]].append(v)
    compradas: dict[tuple[str, str], float] = defaultdict(float)
    for x in soltas:
        compradas[(x["cnpj"], x["codigo_entrada"])] += float(x["quantidade_entrada"] or 0)
    prontos, linhas, contagem = {}, [], Counter()
    for x in soltas:
        chave = (x["cnpj"], x["codigo_entrada"])
        if chave not in prontos:
            m = mov[chave]
            m["comprado"] = compradas[chave] or m["comprado"]
            motivo = motivo_da_entrada(m, d["ultima_compra"].get(chave), fim, x["descricao_entrada"])
            it = {"cnpj": chave[0], "cod": chave[1], "ncm": x["ncm_entrada"], "descricao": x["descricao_entrada"],
                  "unid": d["unidade"].get(chave) or "UN1", "custo": x["valor_medio_entrada"]}
            achados = [] if "não precisa" in motivo else vendas_provaveis(it, por_filial[chave[0]], eans)
            outra = max(na_rede.get(chave[1], []), key=lambda v: v["valor"], default=None)
            if not achados and outra and "não precisa" not in motivo:
                preco = outra["valor"] / outra["qtd"]
                achados = [{**outra, "como": MESMO_CODIGO, "fator": 1.0, "conta": "é o mesmo código dos dois lados",
                            "duvida": False, "razao": preco / it["custo"] if it["custo"] else None,
                            "confianca": provavel.MEDIA}]
            prontos[chave] = motivo, achados
            contagem[achados[0]["como"] if achados else "não precisa de par" if "não precisa" in motivo
                      else "sem candidato"] += 1
        motivo, achados = prontos[chave]
        da_nota = float(x["fator"]) if x["fator"] else None
        linha = {k: x[k] for k in x if k not in ("vc", "vv")}
        # a confiança e a trava da linha falam do fator da nota; aqui a coluna é da sugestão, e ela não existe
        linha.update(ean_entrada=eans.get(chave[1], ""), ean_saida="", motivo=motivo, vale_sozinho="", confianca="",
                     situacao_do_par="", travas="")
        if achados:
            c, *outras = achados
            avisos = [x["avisos"]] + _opcoes(outras, "nome")
            if c["cnpj"] != chave[0]:
                avisos.append(f"a venda é da filial {c['cnpj']}")
            par = c["fator"]
            for campo in ("min", "medio", "max"):
                valor = x[f"valor_{campo}_entrada"]
                linha[f"valor_{campo}_entrada"] = valor / par if valor else None
            linha.update(
                quantidade_entrada=sistema._decimal(float(x["quantidade_entrada"]) * par) if x["quantidade_entrada"] else None,
                **sistema._saida(c["cod"], c["nome"], c["ncm"], c["qtd"], (c["menor"], c["valor"] / c["qtd"], c["maior"])),
                **sistema._ligacao((da_nota or 1.0) * par, c["cod"], c["como"], c["confianca"], sistema.PENDENTE,
                                   primeira.SUGERIDO_POR, "", _explicacao(c, da_nota), [c["conta"]] if c["duvida"] else [],
                                   avisos),
                ean_saida=eans.get(c["cod"], ""))
        linhas.append(linha)
    return linhas, contagem


def linhas_da_saida(soltas: list[dict], d: dict, mov: dict, eans: dict, compras: dict,
                    aprovadas: dict[tuple[str, str], dict[str, str]]) -> tuple[list[dict], Counter]:
    """Todas as saídas restantes, e as dos pares reabertos."""
    linhas, contagem = [], Counter()
    na_rede = defaultdict(dict)
    for (cnpj, cod), c in compras.items():
        na_rede[cod][cnpj] = c
    for x in soltas:
        chave = (x["cnpj"], x["codigo_saida"])
        it = {"cnpj": chave[0], "cod": chave[1], "ncm": x["ncm_saida"], "descricao": x["descricao_saida"],
              "unid": d["unidade"].get(chave) or "UN1", "preco": x["valor_medio_saida"]}
        recusadas = aprovadas.get(chave, {})
        de_outras = {**na_rede.get(chave[1], {}), **mov[chave]["compram"]}
        de_outras.pop(chave[0], None)
        achados = [c for c in compras_provaveis(it, compras, d["unidade"]) if c["cod"] not in recusadas]
        motivo = PAR_REABERTO if recusadas else motivo_da_saida(mov[chave], len(de_outras))
        outra = max(de_outras.values(), key=lambda c: c["valor"], default=None)
        if outra and (recusadas or not achados):
            # para o par reaberto, o próprio código comprado por outra loja vale mais que outro produto parecido
            achados = [{**outra, "como": MESMO_CODIGO, "fator": 1.0, "conta": "é o mesmo código dos dois lados",
                        "duvida": False, "razao": it["preco"] / outra["custo"] if it["preco"] else None,
                        "confianca": provavel.MEDIA}]
        contagem[("reaberto: " if recusadas else "") + (achados[0]["como"] if achados else "sem candidato")] += 1
        linha = {k: x[k] for k in x if k not in ("vc", "vv")}
        linha.update(**sistema._entrada(), ean_entrada="", ean_saida=eans.get(chave[1], ""), motivo=motivo, vale_sozinho="")
        avisos = [x["avisos"] if not recusadas else "aprovado hoje: " + ", ".join(
            f"{k} {nome}".strip() for k, nome in recusadas.items())]
        if achados:
            c, *outras = achados
            da_nota = d["f0220"].get((c["cnpj"], c["cod"], c["unid"])) or 1.0
            avisos += [f"unidade da nota: {c['unid']}", f"compra de {sistema.mes(c['primeira'])} a {sistema.mes(c['ultima'])}"]
            daqui = c["cnpj"] == chave[0]
            if not daqui:
                avisos.append(f"a compra é da filial {c['cnpj']}")
            linha.update(
                **sistema._entrada(c["cod"], c["descr"], c["ncm"], c["qtd"] * c["fator"] if daqui else None, None,
                                   (None, c["custo"] / c["fator"], None)),
                **sistema._ligacao(da_nota * c["fator"], chave[1], c["como"], c["confianca"], sistema.PENDENTE,
                                   primeira.SUGERIDO_POR, "", _explicacao(c, da_nota), [c["conta"]] if c["duvida"] else [],
                                   avisos + _opcoes(outras, "descr")),
                ean_entrada=provavel.ean_valido(c["ean"]) or eans.get(c["cod"], ""))
        else:
            linha.update(**sistema._ligacao(avisos=avisos))
        linha["casamento"] = CASADO if recusadas else SAIDA_SEM_ENTRADA
        linhas.append(linha)
    return linhas, contagem


def restantes(args: argparse.Namespace, soltas: list[dict]) -> tuple[list[dict], list[dict]]:
    """(entradas, saídas) sem sugestão na primeira busca, que o período não explica e sem par em filial nenhuma."""
    con = duckdb.connect()
    rascunho = os.path.join(args.pasta, "_rascunho").replace("\\", "/")
    ja = {(t, c, e if t == ENTRADA_SEM_SAIDA else s) for t, c, e, s in con.execute(
        f"SELECT DISTINCT casamento, cnpj, codigo_entrada, codigo_saida FROM read_parquet('{rascunho}/pontas_soltas_provaveis.parquet')"
    ).fetchall()}
    com_par = {k for (k,) in con.execute(
        f"SELECT codigo_entrada FROM read_parquet('{rascunho}/depara_formato_do_sistema.parquet') WHERE casamento = '{CASADO}' "
        f"UNION SELECT codigo_saida FROM read_parquet('{rascunho}/depara_formato_do_sistema.parquet') WHERE casamento = '{CASADO}'"
    ).fetchall()}
    con.close()
    explicado = ("teve saída", sistema.PODE_SER_INSUMO, "relatório do cliente", "só estoque")
    entradas = [x for x in soltas if x["casamento"] == ENTRADA_SEM_SAIDA and x["codigo_entrada"] not in com_par
                and (ENTRADA_SEM_SAIDA, x["cnpj"], x["codigo_entrada"]) not in ja]
    fora = {(x["cnpj"], x["codigo_entrada"]) for x in entradas if any(t in x["avisos"] for t in explicado)}
    entradas = [x for x in entradas if (x["cnpj"], x["codigo_entrada"]) not in fora]
    saidas = [x for x in soltas if x["casamento"] == SAIDA_SEM_ENTRADA
              and (SAIDA_SEM_ENTRADA, x["cnpj"], x["codigo_saida"]) not in ja]
    return entradas, saidas


def reabertos(args: argparse.Namespace) -> tuple[list[dict], dict[tuple[str, str], dict[str, str]]]:
    """As vendas dos pares de `--reabrir`, uma linha por filial, e as compras que estão aprovadas para elas."""
    pares = [tuple(p.strip() for p in x.split(">")) for x in (args.reabrir or "").split(",") if ">" in x]
    if not pares:
        return [], {}
    con = duckdb.connect()
    caminho = os.path.join(args.pasta, "_rascunho", "depara_formato_do_sistema.parquet").replace("\\", "/")
    nomes = [c[0] for c in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{caminho}')").fetchall()]
    linhas, aprovadas = {}, defaultdict(dict)
    for compra, venda in pares:
        for r in con.execute(f"SELECT * FROM read_parquet('{caminho}') WHERE casamento = '{CASADO}' AND codigo_entrada = ? "
                             "AND codigo_saida = ?", [compra, venda]).fetchall():
            x = dict(zip(nomes, r))
            chave = (x["cnpj"], venda)
            linhas.setdefault(chave, x)
            aprovadas[chave][compra] = x["descricao_entrada"] or ""
    con.close()
    return list(linhas.values()), dict(aprovadas)


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pasta", help="pasta de tools/fator_conversao_por_filial.py (com _rascunho/ e a primeira busca)")
    parser.add_argument("--execucao", required=True, help="pasta da execução base (relatorio_v5.duckdb)")
    parser.add_argument("--c170", required=True, help="pasta das partes de tools/c170_entradas_por_filial.py")
    parser.add_argument("--janela", required=True, help="AAAA-MM:AAAA-MM das compras")
    parser.add_argument("--planilha", required=True, metavar="NOME.xlsx")
    parser.add_argument("--saidas-anteriores", metavar="cat42_saidas.parquet")
    parser.add_argument("--reabrir", metavar="C>V,C>V", help="pares aprovados para procurar de novo")
    args = parser.parse_args(argv)
    configurar()
    inicio = time.time()
    d = primeira.ler(args)
    entradas, saidas = restantes(args, d["soltas"])
    de_novo, aprovadas = reabertos(args)
    _, eans = primeira._eans(d["cad"])
    mov = movimento(args, {(x["cnpj"], x["codigo_entrada"]) for x in entradas}
                    | {(x["cnpj"], x["codigo_saida"]) for x in saidas + de_novo})
    compras = compras_da_janela(args, os.path.join(args.pasta, "_rascunho"), d["f0220"])
    linhas, da_entrada = linhas_da_entrada(entradas, d, mov, eans, args.janela.split(":")[1])
    da_saida, contagem_saida = linhas_da_saida(saidas, d, mov, eans, compras, {})
    das_reabertas, contagem_reaberta = linhas_da_saida(de_novo, d, mov, eans, compras, aprovadas)
    ordem = {CASADO: 0, ENTRADA_SEM_SAIDA: 1, SAIDA_SEM_ENTRADA: 2}
    linhas = sorted(linhas + da_saida + das_reabertas, key=lambda x: (
        ordem[x["casamento"]], _ORDEM.get(x["confianca"] if x["situacao_do_par"] == sistema.PENDENTE else "", 2),
        x["motivo"].startswith("devolvido"), x["codigo_entrada"] if x["casamento"] == ENTRADA_SEM_SAIDA else x["codigo_saida"],
        x["cnpj"]))
    esquema = pa.schema([(c.campo, sistema._TIPOS[c.tipo]) for c in COLUNAS])
    origem = os.path.join(args.pasta, "_rascunho", "pontas_soltas_restantes.parquet")
    pq.write_table(pa.table({c.campo: [x.get(c.campo) for x in linhas] for c in COLUNAS}, schema=esquema), origem,
                   compression="zstd")
    destino = os.path.join(args.pasta, args.planilha)
    gravadas = gerar(origem, destino, COLUNAS, "Sugestões")
    log.info("segunda busca das pontas soltas gravada", extra={
        "arquivo": destino, "linhas": gravadas, "entrada_sem_saida": dict(da_entrada),
        "saida_sem_entrada": dict(contagem_saida), "reabertos": dict(contagem_reaberta),
        "minutos": round((time.time() - inicio) / 60, 1)})
    return 0


if __name__ == "__main__":
    raise SystemExit(principal())
