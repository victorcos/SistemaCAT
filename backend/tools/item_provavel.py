"""Saída sem entrada: o item de compra que provavelmente é o vendido, com o EAN das duas pontas.

Complemento de `tools/saida_sem_entrada_outros_anos.py` (`--item-provavel`). A
planilha de lá só acha quem comprou o **mesmo código** em outro período. A maior
parte do valor não está aí: o frio vende pelo código do fatiado ("PRESUNTO X
FAT.KG") e entra pelo código da peça ("PRESUNTO X PECA KG"). Aqui, para cada
filial + código sem entrada, procura-se a compra que parece ser o produto:

1. **mesmo EAN**, outro código;
2. **mesma descrição**, tirando a forma de venda (FAT, PECA, RAL, (E), KG...);
3. **mesmo código** comprado na filial em outro período;
4. **mesmo código** comprado só em outra filial;
5. descrição só parecida — vai como confiança baixa, para o analista decidir.

Há o caso em que **muitos códigos de compra viram um só de venda** (o "SALGADO GDE
ASSADO/FRITO" é a coxinha, a esfiha e o croissant crus, cada um com o seu código).
A descrição não liga os dois; quem conhece o negócio diz quais são, num JSON
(`--familias`), e a planilha soma as compras da família na filial:

    [{"codigos": ["<código vendido>"], "nome": "<como chamar>", "compra": "<regex da descrição da compra>"}]

É sugestão para conferir, não de-para: nada aqui entra no sistema sozinho.

O EAN é validado (dígito verificador) e o código de uso interno (prefixo 2, o da
balança) não conta como EAN: item pesado na loja fica com o EAN da venda vazio.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache

import duckdb

from cat.log import obter_log
from tools import saida_sem_entrada_outros_anos as base

log = obter_log(__name__)

# a forma como o produto é vendido ou embalado; não diz qual é o produto
FORMA = {"FAT", "FATIADO", "FATIADA", "FATIADOS", "FATIAS", "FATIA", "PECA", "PECAS", "PC", "RAL", "RALADO",
         "RALADA", "KG", "GRANEL", "ENT", "PAD", "BDJ", "BANDEJA", "CX", "PT", "PCT", "RESF", "RESFRIADO",
         "CONG", "CONGELADO", "VARIAVEL", "FRIOS", "BALANCA", "PEDACO", "PED", "PEC", "UNID", "GF", "LT", "VD", "PET",
         "MP"}
# na padaria o item entra cru (matéria-prima, MP) e sai assado ou frito
FORMA_DA_PADARIA = {"CRU", "CRUA", "ASSADO", "ASSADA", "ASSAD", "FRITO", "FRITA", "PRE"}
# marca diferente é produto diferente, por mais que o resto da descrição bata
MARCAS = ("SADIA", "SEARA", "PERDIGAO", "CERATTI", "AURORA", "CATABY", "LEPAIN", "WICKBOLD", "PULLMAN", "REZENDE",
          "FRIMESA", "MARBA", "PRIETO", "CONFIANCA", "PAMPLONA", "SWIFT", "FRIBOI", "BAUDUCCO", "VISCONTI",
          "NESTLE", "LACTA", "GAROTO", "ARCOR", "HERSHEYS", "TIROLEZ", "PRESIDENT", "VIGOR", "ITAMBE", "DANONE",
          "QUALY", "DORIANA", "HEINZ", "HELLMANNS", "POMAROLA", "ELEFANTE", "QUERO", "KNORR", "MAGGI", "YOKI",
          "COPACOL", "EXCELSIOR", "BERNA", "SULINA", "SAUDALI", "DALIA", "ALEGRA")
# começam como uma marca e não são ela: a COPA é o frio, não a COPACOL (a "LING.FGO.COPACOL" saiu como compra da
# "MP COPA"), PRES é presunto, CONF é confeitado, DORI e TIROL são outras marcas
NAO_ABREVIAM_MARCA = {"COPA", "PRES", "CONF", "LACT", "CERA", "DORI", "TIROL", "HELL", "ARCO"}
# palavras que a abreviação juntaria, mas são outro produto
PARECIDOS_MAS_OUTROS = (("PRESUNTO", "APRESUNTADO"),)
# entrada de mercadoria (compra, transferência, bonificação); fora uso e consumo, ativo e devolução
CFOPS_DE_MERCADORIA = tuple(u + s for u in "12" for s in (
    "101", "102", "111", "113", "116", "117", "118", "120", "121", "122", "151", "152", "401", "403", "408",
    "409", "910"))
PRECO_SOBRE_CUSTO = (0.8, 6.0)
# abaixo disto a compra não explica a venda: é acerto entre lojas (0,2 kg do fatiado), não a origem do item
COBERTURA_MINIMA = 0.1
ALTA, MEDIA, BAIXA = "alta", "média", "baixa"
VARIOS = "vários"
_PESO = {ALTA: 0, MEDIA: 1, BAIXA: 2}


# ---------------------------------------------------------------------------
# EAN e descrição
# ---------------------------------------------------------------------------
def ean_valido(texto) -> str:
    """O EAN só com os algarismos, sem zero à esquerda; '' se não for um GTIN de verdade."""
    d = re.sub(r"\D", "", re.sub(r"[.,]0+$", "", str(texto or "").strip())).lstrip("0")
    if not 7 <= len(d) <= 14:
        return ""
    n = d.zfill(14)
    soma = sum(int(x) * (3 if i % 2 == 0 else 1) for i, x in enumerate(n[:13]))
    if (10 - soma % 10) % 10 != int(n[13]):
        return ""
    if len(d) == 13 and d[0] == "2":                 # 20 a 29: uso interno da loja (balança)
        return ""
    return d.zfill(8)


def _miolo(ean: str) -> str:
    """Os 12 algarismos que o EAN da unidade e o DUN da caixa têm em comum."""
    return ean.zfill(14)[1:13]


def comparar_ean(a: str, b: str) -> str:
    if not a or not b:
        return "—"
    if a == b:
        return "sim"
    return "sim (DUN da caixa)" if 14 in (len(a), len(b)) and _miolo(a) == _miolo(b) else "não"


def tipo_do_item(descricao: str) -> str:
    """Como o item chega ao cliente, pela descrição: ajuda a filtrar o que é transformado na loja."""
    n = base.normalizar(descricao)
    if "(PAD" in n:
        return "padaria"
    if not base.medidas(descricao):
        if re.search(r"\bFAT(IAD[OA]S?)?\b", n):
            return "fatiado na loja"
        if re.search(r"\bRAL(AD[OA])?\b", n):
            return "ralado na loja"
    return "pesado na loja" if "(E)" in n or re.search(r"\bKG\W*$", n) else "outros"


@lru_cache(maxsize=2_000_000)
def _casa(a: str, b: str) -> float:
    return base.casa(a, b)


def nucleo(texto: str) -> tuple[str, ...]:
    """As palavras que dizem qual é o produto: sem a forma de venda e sem as medidas."""
    n = base.normalizar(texto)
    ignorar = FORMA | FORMA_DA_PADARIA if "(PAD" in n else FORMA
    limpo = re.sub(r"\((E|PAD|PADARIA|P\.?\s?FRIOS|FRIOS|ENT|ROT)\)?", " ", n)
    return tuple(dict.fromkeys(p for p in base.palavras(limpo, False) if p not in ignorar))


def _marcas(palavras: tuple[str, ...]) -> set[str]:
    return {m for m in MARCAS for p in palavras
            if p == m or (len(p) >= 4 and p not in NAO_ABREVIAM_MARCA and m.startswith(p))}


def _com_e_sem(texto: str) -> dict[str, str]:
    """{palavra: 'S' ou 'C'} do que o produto traz com S/ e C/ (S/GORD, C/LACTOSE)."""
    return {p[:4]: s for s, p in re.findall(r"\b([SC])/\s?([A-Z]{3,})", base.normalizar(texto))}


def contradiz(a: str, b: str) -> bool:
    """Os textos dizem produtos diferentes: S/GORD x C/GORD, PRESUNTO x APRESUNTADO."""
    ca, cb = _com_e_sem(a), _com_e_sem(b)
    if any(cb.get(p, s) != s for p, s in ca.items()):
        return True
    pa, pb = set(base.palavras(base.normalizar(a), False)), set(base.palavras(base.normalizar(b), False))
    return any((x in pa and y in pb) or (y in pa and x in pb) for x, y in PARECIDOS_MAS_OUTROS)


def comparar_nucleos(a: tuple[str, ...], b: tuple[str, ...]) -> tuple[str, float]:
    """('mesma' | 'contida' | 'parecida' | '', semelhança) entre os núcleos da venda e da compra."""
    if not a or not b:
        return "", 0.0
    ma, mb = _marcas(a), _marcas(b)
    if ma and mb and not ma & mb:
        return "", 0.0
    va = [max(_casa(x, y) for y in b) for x in a]
    vb = [max(_casa(x, y) for y in a) for x in b]
    s = round((sum(va) / len(va) + sum(vb) / len(vb)) / 2, 3)
    falta_a, falta_b = sum(v < 0.8 for v in va), sum(v < 0.8 for v in vb)
    comuns = len(a) - falta_a
    if not falta_a and not falta_b:
        return ("mesma" if min(len(a), len(b)) >= 2 else "contida"), s
    if comuns >= 2 and not (falta_a and falta_b):
        return "contida", s
    return ("parecida" if comuns >= 2 and s >= 0.6 else ""), s


def _unidade(unidade: str | None) -> str:
    """A unidade do cadastro sem o fator 1 (KG1 = KG, UN1 = UN; KG5 é outra unidade)."""
    return re.sub(r"(?<=[A-Z])1$", "", base.normalizar(unidade).strip())


def _em_kg(unidade: str | None) -> bool:
    return base.normalizar(unidade).startswith("KG")


# ---------------------------------------------------------------------------
# fontes
# ---------------------------------------------------------------------------
def carregar(itens: list[dict], partes: list[dict], execucao: str, janela: tuple[str, str], rascunho: str,
             cat42_0200: str | None = None) -> dict:
    """As compras por filial e código (C170), o movimento convertido da base e os cadastros de toda a rede."""
    con = duckdb.connect()
    con.execute("SET enable_progress_bar = false")
    con.execute("SET memory_limit = '4GB'")
    con.execute(f"SET temp_directory = '{rascunho.replace(chr(39), chr(39) * 2)}'")
    con.execute("CREATE TEMP TABLE arq (arquivo VARCHAR, cnpj VARCHAR, comp VARCHAR)")
    con.executemany("INSERT INTO arq VALUES (?, ?, ?)", [(p["caminho"], p["cnpj"], p["competencia"]) for p in partes])
    lista = ", ".join("'" + p["caminho"].replace("'", "''") + "'" for p in partes)
    de, ate = janela
    qtd, valor = base._num("p.QTD"), base._num("p.VL_ITEM")
    compras = con.execute(f"""
        SELECT a.cnpj, p.COD_ITEM, (a.comp BETWEEN '{de}' AND '{ate}') AS na_janela,
               arg_max(p.DESCR_ITEM, a.comp), arg_max(p.NCM, a.comp),
               arg_max(p.COD_BARRA, a.comp) FILTER (WHERE nullif(trim(p.COD_BARRA), '') IS NOT NULL),
               arg_max(p.DESCR_COMPL, {valor}) FILTER (WHERE nullif(trim(p.DESCR_COMPL), '') IS NOT NULL),
               arg_max(p.UNID, a.comp), sum({qtd}), sum({valor}), min(a.comp), max(a.comp),
               string_agg(DISTINCT p.CFOP, ', ' ORDER BY p.CFOP),
               string_agg(DISTINCT p.CST_ICMS, ', ' ORDER BY p.CST_ICMS)
        FROM read_parquet([{lista}], filename = true) p
        JOIN arq a ON a.arquivo = replace(p.filename, '\\', '/')
        WHERE p.CFOP IN {CFOPS_DE_MERCADORIA}
        GROUP BY 1, 2, 3""").fetchall()
    nomes = ("cnpj", "cod", "na_janela", "descr", "ncm", "ean", "nota", "unid", "qtd", "valor", "primeira", "ultima",
             "cfops", "csts")
    compras = [dict(zip(nomes, r)) for r in compras]
    rel = os.path.join(execucao, "relatorio_v5.duckdb").replace("\\", "/")
    con.execute(f"ATTACH '{rel}' AS r (READ_ONLY)")
    ent = {(a, b): (float(q or 0), float(v or 0), d) for a, b, q, v, d in con.execute(
        "SELECT cnpj, codigo, quantidade, valor, descricao FROM r.ent").fetchall()}
    sai = {(a, b): float(q or 0) for a, b, q in con.execute("SELECT cnpj, codigo, quantidade FROM r.sai").fetchall()}
    cad = con.execute("SELECT cnpj, codigo, descricao, codigo_barras FROM r.cad").fetchall()
    con.execute("CREATE TEMP TABLE alvo (cod VARCHAR)")
    con.executemany("INSERT INTO alvo VALUES (?)", [(c,) for c in sorted({i["cod"] for i in itens})])
    relatorio = os.path.join(execucao, "itens_do_relatorio.parquet").replace("\\", "/")
    gtin, cat = [], []
    if os.path.isfile(relatorio):
        gtin = con.execute(f"""SELECT codigo, arg_max(gtin, n) FROM (
            SELECT codigo, gtin, count(*) AS n FROM read_parquet('{relatorio}') SEMI JOIN alvo ON alvo.cod = codigo
            WHERE nullif(trim(gtin), '') IS NOT NULL GROUP BY 1, 2) GROUP BY 1""").fetchall()
    if cat42_0200:
        cat = con.execute(f"""SELECT c1, arg_max(c3, arquivo) FROM read_parquet('{cat42_0200}')
            SEMI JOIN alvo ON alvo.cod = c1
            WHERE nullif(ltrim(trim(c3), '0'), '') IS NOT NULL GROUP BY 1""").fetchall()
    con.close()
    log.info("fontes do item provável carregadas", extra={
        "compras": len(compras), "codigos_comprados": len({c["cod"] for c in compras}), "cadastros": len(cad),
        "gtin_do_relatorio": len(gtin), "ean_da_cat42": len(cat)})
    return {"compras": compras, "ent": ent, "sai": sai, "cad": cad, "gtin": dict(gtin), "cat": dict(cat)}


def eans_da_venda(itens: list[dict], fontes: dict) -> dict[tuple[str, str], tuple[str, str]]:
    """O EAN de cada item vendido e de onde ele veio: primeiro o escriturado, do mais perto da filial ao mais longe."""
    da_filial, da_rede, do_c170 = {}, {}, {}
    for cnpj, cod, _, ean in fontes["cad"]:
        if e := ean_valido(ean):
            da_filial[(cnpj, cod)] = e
            da_rede.setdefault(cod, e)
    for c in sorted(fontes["compras"], key=lambda x: x["ultima"], reverse=True):
        if c["cod"] not in do_c170 and (e := ean_valido(c["ean"])):
            do_c170[c["cod"]] = e
    saida = {}
    for it in itens:
        chave, cod = (it["cnpj"], it["cod"]), it["cod"]
        for valor, fonte in (
                (ean_valido(it["ean"]), "de-para"), (da_filial.get(chave), "cadastro 0200 da filial"),
                (da_rede.get(cod), "cadastro 0200 de outra filial"),
                (do_c170.get(cod), "0200 de compra em outro período ou filial"),
                (ean_valido(fontes["cat"].get(cod)), "0200 da CAT 42 transmitida"),
                # a única que não é escriturada: só entra quando nenhum 0200 traz o EAN
                (ean_valido(fontes["gtin"].get(cod)), "relatório do ERP (não escriturado)")):
            if valor:
                saida[chave] = (valor, fonte)
                break
    return saida


# ---------------------------------------------------------------------------
# a busca
# ---------------------------------------------------------------------------
def pares_de_codigos(itens: list[dict], textos: dict, fontes: dict, eans: dict) -> dict[str, list[dict]]:
    """Para cada código vendido sem entrada, os códigos comprados na rede que podem ser o produto."""
    nome_do_cadastro: dict[str, Counter] = defaultdict(Counter)
    for _, cod, d, _ in fontes["cad"]:
        if d:
            nome_do_cadastro[cod][d] += 1
    comprado: dict[str, dict] = {}
    for c in sorted(fontes["compras"], key=lambda x: (x["ultima"], x["valor"] or 0)):
        atual = comprado.setdefault(c["cod"], {"textos": Counter(), "ncm": "", "ean": "", "unid": ""})
        atual["ncm"], atual["unid"] = c["ncm"] or atual["ncm"], c["unid"] or atual["unid"]
        atual["ean"] = ean_valido(c["ean"]) or atual["ean"]
        atual["textos"].update(t for t in (c["descr"], c["nota"]) if t)
    por_capitulo: dict[str, list[str]] = defaultdict(list)
    por_ean: dict[str, set[str]] = defaultdict(set)
    por_nucleo: dict[frozenset, set[str]] = defaultdict(set)
    for cod, d in comprado.items():
        oficial = [t for t, _ in nome_do_cadastro[cod].most_common(1)] if cod in nome_do_cadastro else []
        d["nomes"] = list(dict.fromkeys(oficial + [t for t, _ in d["textos"].most_common(2)])) or [""]
        d["nucleos"] = list(dict.fromkeys(nucleo(t) for t in d["nomes"]))
        d["marcas"] = _marcas(d["nucleos"][0]) or {m for n in d["nucleos"] for m in _marcas(n)}
        por_capitulo[(d["ncm"] or "")[:2]].append(cod)
        if d["ean"]:
            por_ean[_miolo(d["ean"])].add(cod)
        for n in d["nucleos"]:
            if len(n) >= 2:
                por_nucleo[frozenset(n)].add(cod)
    vendidos: dict[str, dict] = {}
    for it in itens:
        chave = (it["cnpj"], it["cod"])
        v = vendidos.setdefault(it["cod"], {"textos": [], "ncm": Counter(), "unid": Counter(), "eans": set()})
        v["textos"] += [base._OUTRAS.sub("", t) for t in textos.get(chave, []) if t]
        v["ncm"][it["ncm"] or ""] += 1
        v["unid"][it["unid"] or ""] += 1
        if chave in eans:
            v["eans"].add(eans[chave][0])
    peso = {"mesma": 3, "contida": 2, "parecida": 1, "": 0}
    pares: dict[str, list[dict]] = {}
    for cod, v in vendidos.items():
        oficial = [t for t, _ in nome_do_cadastro[cod].most_common(1)] if cod in nome_do_cadastro else []
        nomes = [t for t, _ in Counter(v["textos"]).most_common(3)]
        nomes = list(dict.fromkeys(nomes + oficial))
        nucleos = list(dict.fromkeys(nucleo(t) for t in nomes))
        marcas = {m for n in nucleos for m in _marcas(n)}
        ncm = v["ncm"].most_common(1)[0][0]
        em_kg = _em_kg(v["unid"].most_common(1)[0][0]) or any(
            re.search(r"\bKG\b", base.normalizar(t)) and not base.medidas(t) for t in nomes)
        candidatos = set(por_capitulo.get(ncm[:2], ())) if ncm else set()
        for n in nucleos:
            candidatos |= por_nucleo.get(frozenset(n), set())
        iguais = {c for e in v["eans"] for c in por_ean.get(_miolo(e), ())}
        achados = []
        for outro in (candidatos | iguais) - {cod}:
            d = comprado[outro]
            # a nota às vezes cala a marca que o cadastro diz: vale a do código, não a de cada texto
            if marcas and d["marcas"] and not marcas & d["marcas"] and outro not in iguais:
                continue
            classe, s = max((comparar_nucleos(a, b) for a in nucleos for b in d["nucleos"]),
                            key=lambda x: (peso[x[0]], x[1]), default=("", 0.0))
            if not classe and outro not in iguais:
                continue
            if any(contradiz(a, b) for a in nomes for b in d["nomes"]):
                continue
            medidas = {base.comparar_medidas(a, b) for a in nomes for b in d["nomes"]}
            achados.append({
                "cod": outro, "classe": classe, "semelhanca": s, "nome": d["nomes"][0], "ean": d["ean"],
                "medidas": next((x for x in ("iguais", "diferentes") if x in medidas), "—"),
                # o que se vende a peso não vem do pacote fechado (PRESUNTO FAT.180G não é o PRESUNTO FAT.KG)
                "pacote": em_kg and not _em_kg(d["unid"]) and bool(base.medidas(d["nomes"][0])),
                "mesmo_ean": outro in iguais,
                "mesmo_capitulo": bool(ncm) and (d["ncm"] or "")[:2] == ncm[:2],
                "ncm_igual": ("—" if not ncm or not d["ncm"] else "sim" if d["ncm"] == ncm else
                              "mesmo capítulo" if d["ncm"][:2] == ncm[:2] else "não")})
        pares[cod] = achados
    log.info("códigos comparados", extra={"codigos_vendidos": len(vendidos), "codigos_comprados": len(comprado),
                                          "com_algum_candidato": sum(1 for p in pares.values() if p)})
    return pares


def ler_familias(caminho: str | None) -> list[dict]:
    """As famílias "vários códigos comprados, um vendido" do JSON, com a regex já compilada."""
    if not caminho:
        return []
    with open(caminho, encoding="utf-8") as f:
        familias = json.load(f)
    return [{"codigos": {str(c) for c in x["codigos"]}, "nome": x["nome"], "compra": re.compile(x["compra"])}
            for x in familias]


def compras_das_familias(itens: list[dict], fontes: dict, familias: list[dict]) -> dict[tuple[str, str], list[dict]]:
    """Para cada item vendido que é de uma família, as compras dela na mesma filial, dentro da janela."""
    alvo = {c for f in familias for c in f["codigos"]}
    por_filial: dict[str, list[dict]] = defaultdict(list)
    for c in fontes["compras"]:
        if not c["na_janela"] or c["cod"] in alvo:
            continue
        q, v, descr = fontes["ent"].get((c["cnpj"], c["cod"]), (0.0, 0.0, ""))
        # o texto da nota costuma dizer o que o cadastro abrevia
        textos = {base.normalizar(x) for x in (c["descr"], c["nota"], descr) if x}
        for n, f in enumerate(familias):
            if any(f["compra"].search(x) for x in textos):
                # quem já vende no próprio código não é a matéria-prima do item
                if q > 0 and fontes["sai"].get((c["cnpj"], c["cod"]), 0.0) < q * 0.5:
                    por_filial[c["cnpj"]].append({**c, "familia": n, "qtd": q, "valor": v, "nota": descr or c["nota"]})
    achadas = {}
    for it in itens:
        for n, f in enumerate(familias):
            seus = [c for c in por_filial.get(it["cnpj"], []) if c["familia"] == n]
            if it["cod"] in f["codigos"] and seus:
                achadas[(it["cnpj"], it["cod"])] = sorted(seus, key=lambda c: -c["valor"])
    if familias:
        log.info("famílias de compra lidas", extra={"familias": len(familias), "itens_com_familia": len(achadas)})
    return achadas


def _da_familia(it: dict, compras: list[dict], familias: list[dict], vendidas: dict) -> dict:
    """As compras da família somadas, no formato de um candidato."""
    q, v = sum(c["qtd"] for c in compras), sum(c["valor"] for c in compras)
    vendida = sum(vendidas.get((c["cnpj"], c["cod"]), 0.0) for c in compras)

    def juntos(campo: str) -> str:
        return ", ".join(sorted({x for c in compras for x in (c[campo] or "").split(", ") if x}))

    razao = it["preco"] / (v / q) if it["preco"] and v else None
    par = {"classe": "mesma", "mesmo_ean": False, "pacote": False, "medidas": "—", "mesmo_capitulo": True}
    # um para muitos nunca é alta: depende de quem montou a família
    nivel = confianca(par, "nesta filial", razao, q / it["qtd"] if it["qtd"] else None)
    return {"cod": VARIOS, "nome": familias[compras[0]["familia"]]["nome"], "nota": compras[0]["nota"], "ean": "",
            "ncm": juntos("ncm"), "unid": juntos("unid"), "onde": "nesta filial",
            "como": "vários códigos de compra para um de venda (aba 'Vários para um')",
            "primeira": min(c["primeira"] for c in compras), "ultima": max(c["ultima"] for c in compras),
            "cfops": juntos("cfops"), "csts": juntos("csts"), "qtd": q, "valor": v, "custo": v / q,
            "vendida": vendida, "sobra": q - vendida, "razao": razao, "semelhanca": None, "ncm_igual": "—",
            "filial_da_compra": it["cnpj"], "confianca": BAIXA if nivel == BAIXA else MEDIA, "pequena": False, "par": par}


def confianca(par: dict, onde: str, razao: float | None, cobertura: float | None = None,
              outro_ean: str = "") -> str:
    """Alta só com a compra nesta filial, na janela, e com EAN ou descrição iguais; o resto desce.

    `cobertura` é quanto a quantidade comprada representa da vendida (None = unidades que não se comparam).
    `outro_ean` é o tipo do item quando os dois lados têm EAN e ele é diferente: no produto de fábrica isso é
    outro produto (outro sabor); no que a loja fatia ou pesa, o EAN da venda é só o do cadastro, e não passa de média.
    """
    if par["pacote"] or par["medidas"] == "diferentes" or (
            cobertura is not None and cobertura < COBERTURA_MINIMA) or (
            razao is not None and not PRECO_SOBRE_CUSTO[0] <= razao <= PRECO_SOBRE_CUSTO[1]):
        return BAIXA
    if outro_ean == "outros":
        return BAIXA
    aqui = onde == "nesta filial" and not outro_ean
    if par["classe"] and (par["mesmo_ean"] or (par["classe"] == "mesma" and par["mesmo_capitulo"])):
        return ALTA if aqui else MEDIA
    if par["classe"] == "contida" and par["mesmo_capitulo"] and aqui:
        return MEDIA
    return BAIXA


def escolher(itens: list[dict], textos: dict, fontes: dict, eans: dict, das_familias: dict | None = None,
             familias: list[dict] | None = None) -> dict[tuple[str, str], list[dict]]:
    """Os candidatos de cada filial + código, do mais provável para o menos (no máximo 5)."""
    pares = pares_de_codigos(itens, textos, fontes, eans)
    na_filial: dict[tuple[str, str], dict[bool, dict]] = defaultdict(dict)
    na_rede: dict[str, list[dict]] = defaultdict(list)
    for c in fontes["compras"]:
        na_filial[(c["cnpj"], c["cod"])][c["na_janela"]] = c
        na_rede[c["cod"]].append(c)

    def candidato(it: dict, cod: str, compra: dict, onde: str, como: str, par: dict) -> dict:
        chave = (compra["cnpj"], cod)
        # dentro da base, a quantidade já convertida para a unidade do cadastro; fora dela, a da nota
        convertida = fontes["ent"].get(chave) if compra["na_janela"] else None
        na_base = bool(convertida and convertida[0] > 0)
        q, v = convertida[:2] if na_base else (compra["qtd"] or 0, compra["valor"] or 0)
        vendida = fontes["sai"].get(chave, 0.0) if na_base else None
        custo = v / q if q else None
        comparavel = na_base or _unidade(it["unid"]) == _unidade(compra["unid"]) != ""
        razao = it["preco"] / custo if it["preco"] and custo and comparavel else None
        cobertura = q / it["qtd"] if it["qtd"] and comparavel else None
        if cobertura is not None and cobertura < COBERTURA_MINIMA:
            como += " (quantidade pequena demais)"
        ean = ean_valido(compra["ean"]) or par["ean"]
        outro_ean = ""
        if cod != it["cod"] and comparar_ean(eans.get((it["cnpj"], it["cod"]), ("", ""))[0], ean) == "não":
            outro_ean = tipo_do_item(it["descricao"])
            como += " (EAN diferente)"
        return {"cod": cod, "nome": par["nome"] or compra["descr"], "nota": compra["nota"],
                "ean": ean, "ncm": compra["ncm"], "unid": compra["unid"],
                "onde": onde, "como": como, "primeira": compra["primeira"], "ultima": compra["ultima"],
                "cfops": compra["cfops"], "csts": compra["csts"], "qtd": q, "valor": v, "custo": custo, "vendida": vendida,
                "sobra": q - vendida if vendida is not None else None, "razao": razao,
                "semelhanca": par["semelhanca"], "ncm_igual": par["ncm_igual"], "filial_da_compra": compra["cnpj"],
                "confianca": confianca(par, onde, razao, cobertura, outro_ean),
                "pequena": "(quantidade pequena demais)" in como, "par": par}

    ordem_onde = {"nesta filial": 0, "nesta filial, outro período": 1, "outra filial": 2}
    ordem_classe = {"mesma": 0, "contida": 1, "parecida": 2, "": 3}

    def maior(lista: list[dict]) -> dict:
        return max(lista, key=lambda c: (c["na_janela"], c["valor"] or 0))

    resultado = {}
    for it in itens:
        chave = (it["cnpj"], it["cod"])
        achados = []
        for par in pares.get(it["cod"], []):
            como = ("mesmo EAN, outro código" if par["mesmo_ean"] else
                    {"mesma": "mesma descrição, outra forma de venda", "contida": "descrição quase igual",
                     "parecida": "descrição parecida"}[par["classe"]])
            como += (" (pacote fechado)" if par["pacote"] else
                     " (outra medida)" if par["medidas"] == "diferentes" else "")
            propria = na_filial.get((it["cnpj"], par["cod"]), {})
            if True in propria:
                achados.append(candidato(it, par["cod"], propria[True], "nesta filial", como, par))
            elif False in propria:
                achados.append(candidato(it, par["cod"], propria[False], "nesta filial, outro período", como, par))
            elif par["classe"] in ("mesma", "contida") or par["mesmo_ean"]:
                achados.append(candidato(it, par["cod"], maior(na_rede[par["cod"]]), "outra filial", como, par))
        # o próprio código: em outro período, ou só em outra filial
        antiga = na_filial.get(chave, {}).get(False)
        outras = [c for c in na_rede.get(it["cod"], []) if c["cnpj"] != it["cnpj"]]
        compra = antiga or (maior(outras) if outras else None)
        if compra:
            t = base.triar(compra["descr"] or compra["nota"] or "", textos.get(chave, []), compra["ncm"], it["ncm"])
            # texto igual com NCM de outro capítulo ainda é o mesmo produto: o NCM do cadastro é que mudou
            mesmo = t["aproximada"] or ((t["semelhanca"] or 0) >= 0.8 and base.comparar_medidas(
                compra["descr"] or "", it["descricao"] or "") != "diferentes")
            par = {"nome": compra["descr"], "ean": "", "semelhanca": t["semelhanca"] or 0.0, "classe": "contida",
                   "ncm_igual": t["ncm_igual"], "medidas": "—", "pacote": False, "mesmo_ean": False,
                   "mesmo_capitulo": t["ncm_igual"] in ("sim", "mesmo capítulo")}
            c = candidato(it, it["cod"], compra, "nesta filial, outro período" if antiga else "outra filial",
                          "mesmo código" + ("" if mesmo else " (descrição diferente)"), par)
            c["confianca"] = MEDIA if mesmo and not c["pequena"] else BAIXA
            # fatiado, pesado e padaria chegam de outra loja só em acerto: a peça comprada aqui explica melhor
            c["so_de_outra_loja"] = not antiga and tipo_do_item(it["descricao"]) != "outros"
            achados.append(c)
        achados.sort(key=lambda c: (_PESO[c["confianca"]], not c["par"]["mesmo_ean"], c.get("so_de_outra_loja", False),
                                    c["par"]["classe"] != "mesma" and not c["como"].startswith("mesmo código"),
                                    ordem_onde[c["onde"]], ordem_classe[c["par"]["classe"]],
                                    -round(c["semelhanca"], 1), -(c["sobra"] or 0), -(c["valor"] or 0), c["cod"]))
        if das_familias and chave in das_familias:
            achados.insert(0, _da_familia(it, das_familias[chave], familias, fontes["sai"]))
        resultado[chave] = achados[:5]
    com = [r[0] for r in resultado.values() if r]
    log.info("item provável escolhido", extra={"itens": len(itens), "com_candidato": len(com),
                                               "confianca": dict(Counter(c["confianca"] for c in com))})
    return resultado


# ---------------------------------------------------------------------------
# abas
# ---------------------------------------------------------------------------
CAB_ITEM = [
    "CNPJ da filial", "Filial", "COD_ITEM", "Situação no de-para", "Tipo do item", "VALIDAÇÃO",
    "Descrição de venda", "EAN DA VENDA", "De onde veio o EAN da venda", "NCM de venda", "Unid. de venda",
    "Qtd vendida", "VALOR DE VENDA (R$)", "Preço médio unit. (R$)",
    "CÓDIGO PROVÁVEL (compra)", "Descrição do provável (cadastro)", "Descrição na nota de compra", "EAN DA COMPRA",
    "NCM da compra", "Unid. da compra", "Onde comprou", "Filial que comprou", "1ª competência da compra",
    "Última competência da compra", "CFOPs da compra", "CST ICMS da compra (060 = ST retido antes)", "Qtd comprada", "VALOR DE COMPRA (R$)",
    "Custo médio unit. (R$)", "Qtd vendida no próprio código", "Sobra da compra (comprada - vendida)",
    "Confiança", "Como achei", "EAN igual?", "NCM igual?", "Semelhança da descrição",
    "Preço de venda ÷ custo de compra", "Quantos itens sem entrada apontam para esta compra", "2ª opção", "3ª opção",
]
GRUPOS_ITEM = [("#D9D9D9", 0, 4), ("#FFFF00", 5, 5), ("#FCE4D6", 6, 13), ("#E2EFDA", 14, 30), ("#DDEBF7", 31, 39)]
LARGURAS_ITEM = [16.7, 24.7, 10.7, 26.7, 15.7, 12.1, 40.7, 15.7, 24.7, 10.7, 8.7, 12.7, 14.7, 11.7, 12.7, 40.7, 36.7,
                 15.7, 10.7, 9.7, 18.7, 20.7, 11.7, 11.7, 13.7, 12.7, 12.7, 14.7, 11.7, 12.7, 13.7, 10.7, 32.7, 12.7, 13.7,
                 11.7, 11.7, 13.7, 46.7, 46.7]
FORMATOS_ITEM = {11: "#,##0.000", 12: "#,##0.00", 13: "#,##0.00", 26: "#,##0.000", 27: "#,##0.00", 28: "#,##0.00",
                 29: "#,##0.000", 30: "#,##0.000", 35: "0%", 36: "0.00"}
CAB_EAN = ["EAN DA VENDA", "EAN DA COMPRA (0200 da época)", "EAN igual?"]
CAB_PRODUTO = [
    "COD_ITEM", "Tipo do item", "Nº filiais sem entrada", "NCM de venda", "Unid. de venda", "VALIDAÇÃO",
    "Descrição de venda", "EAN DA VENDA", "Qtd vendida", "VALOR DE VENDA (R$)", "Preço médio unit. (R$)",
    "CÓDIGO PROVÁVEL (compra)", "Descrição do provável (cadastro)", "EAN DA COMPRA", "NCM da compra",
    "Unid. da compra", "CST ICMS da compra", "Nº filiais com este provável", "Qtd comprada (filiais que compraram)",
    "Qtd vendida no próprio código (mesmas filiais)", "Custo médio unit. (R$)",
    "Confiança", "Como achei", "EAN igual?", "NCM igual?", "Preço de venda ÷ custo de compra",
    "Outros prováveis em outras filiais",
]
GRUPOS_PRODUTO = [("#D9D9D9", 0, 4), ("#FFFF00", 5, 5), ("#FCE4D6", 6, 10), ("#E2EFDA", 11, 20), ("#DDEBF7", 21, 26)]
LARGURAS_PRODUTO = [10.7, 15.7, 10.7, 10.7, 8.7, 12.1, 40.7, 15.7, 13.7, 15.7, 11.7, 12.7, 40.7, 15.7, 10.7, 9.7,
                    12.7, 11.7, 13.7, 13.7, 11.7, 10.7, 32.7, 12.7, 13.7, 11.7, 60.7]
FORMATOS_PRODUTO = {8: "#,##0.000", 9: "#,##0.00", 10: "#,##0.00", 18: "#,##0.000", 19: "#,##0.000", 20: "#,##0.00",
                    25: "0.00"}


def _opcao(c: dict) -> str:
    return " | ".join(x for x in (c["cod"], c["nome"], f"EAN {c['ean']}" if c["ean"] else "", c["onde"],
                                  c["confianca"]) if x)


def _comum(valores) -> str | None:
    """O valor mais frequente entre os preenchidos."""
    achados = Counter(v for v in valores if v).most_common(1)
    return achados[0][0] if achados else None


def montar(itens: list[dict], escolhidos: dict, eans: dict, fantasia: dict) -> tuple[list[list], list[list], dict]:
    """As linhas de "Item provável" e "Por produto", e os totais por confiança."""
    apontam = Counter((r[0]["filial_da_compra"], r[0]["cod"]) for r in escolhidos.values() if r)
    linhas, por_codigo = [], defaultdict(list)
    for it in itens:
        chave = (it["cnpj"], it["cod"])
        r = escolhidos.get(chave) or []
        c = r[0] if r else None
        ean, fonte = eans.get(chave, ("", ""))
        descr = base._OUTRAS.sub("", it["descricao"] or "")
        tipo = tipo_do_item(descr)
        linha = [it["cnpj"], fantasia.get(it["cnpj"], ""), it["cod"], it["situacao"], tipo, None, descr, ean, fonte,
                 it["ncm"], it["unid"], it["qtd"], it["valor"], it["preco"]]
        if c:
            linha += [c["cod"], c["nome"], c["nota"], c["ean"], c["ncm"], c["unid"], c["onde"],
                      fantasia.get(c["filial_da_compra"], c["filial_da_compra"]), c["primeira"], c["ultima"],
                      c["cfops"], c["csts"],
                      c["qtd"], c["valor"], c["custo"], c["vendida"], c["sobra"], c["confianca"], c["como"],
                      comparar_ean(ean, c["ean"]), c["ncm_igual"], c["semelhanca"], c["razao"],
                      apontam[(c["filial_da_compra"], c["cod"])], *[_opcao(x) for x in r[1:3]]]
        linhas.append(linha + [None] * (len(CAB_ITEM) - len(linha)))
        por_codigo[it["cod"]].append({"it": it, "c": c, "ean": ean, "descr": descr, "tipo": tipo})
    linhas.sort(key=lambda x: (-(x[12] or 0), x[0], x[2]))

    produtos = []
    for cod, grupo in por_codigo.items():
        valor, qtd = (sum(g["it"][k] or 0 for g in grupo) for k in ("valor", "qtd"))
        ean = _comum(g["ean"] for g in grupo) or ""
        linha = [cod, grupo[0]["tipo"], len(grupo), _comum(g["it"]["ncm"] for g in grupo),
                 _comum(g["it"]["unid"] for g in grupo), None, _comum(g["descr"] for g in grupo), ean, qtd, valor,
                 valor / qtd if qtd else None]
        votos: dict[str, list[dict]] = defaultdict(list)
        for g in grupo:
            if g["c"]:
                votos[g["c"]["cod"]].append(g)
        # o provável do produto é o de melhor confiança; no empate, o que cobre mais venda
        ordem = sorted(votos.items(), key=lambda kv: (min(_PESO[g["c"]["confianca"]] for g in kv[1]),
                                                      -sum(g["it"]["valor"] or 0 for g in kv[1]), kv[0]))
        if ordem:
            escolhido, seus = ordem[0]
            melhor = min((g["c"] for g in seus), key=lambda c: _PESO[c["confianca"]])
            # só as compras na unidade do cadastro se somam entre si
            compras = {g["c"]["filial_da_compra"]: g["c"] for g in seus if g["c"]["vendida"] is not None}.values()
            q, v = sum(c["qtd"] for c in compras), sum(c["valor"] for c in compras)
            custo = v / q if q else melhor["custo"]
            ean_c = _comum(g["c"]["ean"] for g in seus) or ""
            csts = ", ".join(sorted({x for g in seus for x in (g["c"]["csts"] or "").split(", ") if x}))
            linha += [escolhido, melhor["nome"], ean_c, melhor["ncm"], melhor["unid"], csts, len(seus), q or None,
                      sum(c["vendida"] for c in compras) if q else None, custo, melhor["confianca"], melhor["como"],
                      comparar_ean(ean, ean_c), melhor["ncm_igual"],
                      valor / qtd / custo if q and qtd and custo else None,
                      "; ".join(f"{k} {g[0]['c']['nome'] or ''} ({len(g)} filiais, {g[0]['c']['confianca']})"
                                for k, g in ordem[1:4])]
        produtos.append(linha + [None] * (len(CAB_PRODUTO) - len(linha)))
    produtos.sort(key=lambda x: (-(x[9] or 0), x[0]))

    def resumo(sel: list[list]) -> dict:
        return {"itens": len(sel), "venda": round(sum(x[12] or 0 for x in sel), 2)}

    totais: dict = {"itens": len(itens), "produtos": len(produtos), "venda": round(sum(x[12] or 0 for x in linhas), 2),
                    "confianca": {}, "tipo": {t: resumo([x for x in linhas if x[4] == t])
                                              for t, _ in Counter(x[4] for x in linhas).most_common()},
                    "com_ean_da_venda": sum(1 for x in linhas if x[7]),
                    "com_ean_da_compra": sum(1 for x in linhas if x[17]),
                    "com_os_dois_ean": sum(1 for x in linhas if x[7] and x[17])}
    for nivel in (ALTA, MEDIA, BAIXA, None):
        totais["confianca"][nivel or "sem candidato"] = {
            **resumo([x for x in linhas if x[31] == nivel]), "produtos": sum(1 for p in produtos if p[21] == nivel)}
    return linhas, produtos, totais


CAB_VARIOS = [
    "COD_ITEM (venda)", "Descrição de venda", "Unid. de venda", "Qtd vendida (filiais com compra)",
    "VALOR DE VENDA (R$)", "VALIDAÇÃO", "Família", "CÓDIGO DA COMPRA", "Descrição da compra (cadastro)",
    "Descrição na nota de compra", "EAN DA COMPRA",
    "NCM da compra", "Unid. da compra", "CFOPs da compra", "CST ICMS da compra (060 = ST retido antes)",
    "Nº filiais que compraram", "Qtd comprada", "VALOR DE COMPRA (R$)", "Custo médio unit. (R$)",
    "Parte da quantidade da família",
]
GRUPOS_VARIOS = [("#FCE4D6", 0, 4), ("#FFFF00", 5, 5), ("#E2EFDA", 6, 18), ("#DDEBF7", 19, 19)]
LARGURAS_VARIOS = [11.7, 38.7, 8.7, 13.7, 15.7, 12.1, 36.7, 11.7, 38.7, 60.7, 15.7, 10.7, 9.7, 13.7, 13.7, 10.7, 13.7, 15.7,
                   11.7, 11.7]
FORMATOS_VARIOS = {3: "#,##0.000", 4: "#,##0.00", 16: "#,##0.000", 17: "#,##0.00", 18: "#,##0.00", 19: "0.0%"}


def montar_varios(itens: list[dict], das_familias: dict, familias: list[dict], eans_de_compra: dict) -> list[list]:
    """Uma linha por item de venda × código de compra da família, com o EAN de cada um."""
    por_venda: dict[tuple[str, int], list[tuple[dict, list[dict]]]] = defaultdict(list)
    por_item = {(i["cnpj"], i["cod"]): i for i in itens}
    for chave, compras in das_familias.items():
        por_venda[(chave[1], compras[0]["familia"])].append((por_item[chave], compras))
    linhas = []
    for (cod, n), grupo in sorted(por_venda.items(), key=lambda kv: -sum(i["valor"] or 0 for i, _ in kv[1])):
        por_compra: dict[str, list[dict]] = defaultdict(list)
        for _, compras in grupo:
            for c in compras:
                por_compra[c["cod"]].append(c)
        total = sum(c["qtd"] for x in por_compra.values() for c in x)
        venda = [cod, base._OUTRAS.sub("", _comum(i["descricao"] for i, _ in grupo) or ""),
                 _comum(i["unid"] for i, _ in grupo), sum(i["qtd"] or 0 for i, _ in grupo),
                 sum(i["valor"] or 0 for i, _ in grupo), None, familias[n]["nome"]]
        for outro, x in sorted(por_compra.items(), key=lambda kv: -sum(c["valor"] for c in kv[1])):
            q, v = sum(c["qtd"] for c in x), sum(c["valor"] for c in x)

            def juntos(campo: str) -> str:
                return ", ".join(sorted({y for c in x for y in (c[campo] or "").split(", ") if y}))

            linhas.append(venda + [outro, _comum(c["descr"] for c in x), _comum(c["nota"] for c in x), eans_de_compra.get(outro, ""), juntos("ncm"),
                                   juntos("unid"), juntos("cfops"), juntos("csts"), len(x), q, v, v / q, q / total])
    return linhas


def leia_me(totais: dict, periodo_venda: str, janela: tuple[str, str]) -> list[tuple[str, bool]]:
    m, r = base._milhar, base._moeda
    de, ate = (base._rotulo_mes(x) for x in janela)
    minimo, maximo = (f"{x:g}".replace(".", ",") for x in PRECO_SOBRE_CUSTO)
    linhas = [
        f"  Para os {m(totais['itens'])} itens 'saída sem entrada' ({m(totais['produtos'])} códigos), a compra que "
        "provavelmente é o mesmo produto, ainda que tenha entrado com outro código.",
        "  'Por produto' tem uma linha por código vendido (junta as filiais). 'Item provável' tem uma linha por filial + "
        "código. Nas duas, a coluna VALIDAÇÃO vem vazia.",
        "  É SUGESTÃO para conferir, não é de-para: nenhuma linha daqui entrou no de-para.",
        "  COMO ACHEI: mesmo EAN com outro código; mesma descrição sem a forma de venda (FAT, PECA, RAL, (E), KG, "
        "(PAD)...); mesmo código em outro período ou em outra",
        "  filial; descrição quase igual (um lado tem palavra a mais) ou só parecida. Marca diferente não vira candidato "
        "(Sadia x Seara).",
        f"  ALTA: comprado nesta filial em {de} a {ate}, com o mesmo EAN ou a mesma descrição, NCM do mesmo capítulo e "
        f"preço de venda entre {minimo} e {maximo} vezes o custo.",
        "  MÉDIA: descrição quase igual, ou a compra está em outro período ou em outra filial. BAIXA: só parecida, outra "
        "medida, pacote fechado para item vendido a peso,",
        f"  EAN diferente num produto de fábrica (outro sabor, outra versão), preço que não combina com o custo, ou compra pequena demais para explicar a venda (menos de "
        f"{COBERTURA_MINIMA:.0%} da quantidade vendida).",
        "  EAN DA VENDA: o cupom não traz o item, então vem do cadastro 0200 do código (da filial, de outra filial, de "
        "compras antigas ou da CAT 42 transmitida); só se nenhum",
        "  0200 tiver é que entra o do relatório do ERP, que não é escriturado. A coluna ao lado diz de onde veio. EAN "
        "com dígito errado e código",
        "  interno de balança (começa com 2) não contam. O que é fatiado, pesado ou feito na loja em geral não tem EAN: a "
        "célula fica vazia.",
        "  EAN DA COMPRA: o do 0200 na EFD em que a compra foi escriturada. Não vem do XML do fornecedor.",
        "  'vários' na coluna do código provável: o item é vendido num código só e comprado em vários (os salgados da "
        "padaria). A aba 'Vários para um' lista cada código com o EAN.",
        "  'Sobra da compra' = comprada - vendida no próprio código, na unidade do cadastro (só para compra dentro da base: "
        "entradas desde out/2025,",
        f"  vendas de {periodo_venda}). Perda, transferência e estoque também estão na sobra, e vários itens podem apontar "
        "para a mesma compra (fatiado e ralado da mesma peça).",
        f"  Com EAN da venda: {m(totais['com_ean_da_venda'])} itens | com EAN da compra: "
        f"{m(totais['com_ean_da_compra'])} | com os dois: {m(totais['com_os_dois_ean'])}",
    ]
    for nivel, t in totais["confianca"].items():
        rotulo = "Sem candidato" if nivel == "sem candidato" else f"Confiança {nivel}"
        linhas.append(f"  {rotulo}: {m(t['itens'])} itens, {m(t['produtos'])} produtos | venda R$ {r(t['venda'])}")
    linhas += [f"    {t}: {m(x['itens'])} itens | venda R$ {r(x['venda'])}" for t, x in totais["tipo"].items()]
    return [("ITEM PROVÁVEL E EAN DAS DUAS PONTAS (abas 'Por produto' e 'Item provável')", True),
            *[(x, False) for x in linhas], ("", False)]


# ---------------------------------------------------------------------------
# tudo junto
# ---------------------------------------------------------------------------
@dataclass
class Provavel:
    """O resultado da busca, pronto para as abas da planilha."""
    por_item: list[list]
    por_produto: list[list]
    totais: dict
    eans: dict[tuple[str, str], tuple[str, str]]
    varios: list[list]

    def colunas_de_ean(self, chave: tuple[str, str], compra: dict) -> list:
        """As colunas `CAB_EAN` de uma compra do mesmo código em outro ano."""
        venda, da_compra = self.eans.get(chave, ("", ""))[0], ean_valido(compra.get("ean"))
        return [venda, da_compra, comparar_ean(venda, da_compra)]

    def abas(self, versao: str) -> list[tuple]:
        """(nome, título, cabeçalho, linhas, grupos, larguras, formatos) de cada aba."""
        varios = [("Vários para um", f"Saída sem entrada da {versao}: itens vendidos num código só e comprados em vários. "
                   "Uma linha por código comprado, com o EAN de cada um.",
                   CAB_VARIOS, self.varios, GRUPOS_VARIOS, LARGURAS_VARIOS, FORMATOS_VARIOS)] if self.varios else []
        return [
            ("Por produto", f"Saída sem entrada da {versao}: a compra que provavelmente é o produto vendido, com o EAN "
             "das duas pontas. Uma linha por código, do maior valor de venda para o menor.",
             CAB_PRODUTO, self.por_produto, GRUPOS_PRODUTO, LARGURAS_PRODUTO, FORMATOS_PRODUTO),
            ("Item provável", f"Saída sem entrada da {versao}, filial por filial: a compra que provavelmente é o item "
             "vendido, com o EAN das duas pontas. É sugestão para conferir, não é de-para.",
             CAB_ITEM, self.por_item, GRUPOS_ITEM, LARGURAS_ITEM, FORMATOS_ITEM), *varios]


def apurar(itens: list[dict], textos: dict, partes: list[dict], fantasia: dict, execucao: str,
           janela: tuple[str, str], rascunho: str, cat42_0200: str | None = None,
           caminho_familias: str | None = None) -> Provavel:
    familias = ler_familias(caminho_familias)
    fontes = carregar(itens, partes, execucao, janela, rascunho, cat42_0200)
    eans = eans_da_venda(itens, fontes)
    das_familias = compras_das_familias(itens, fontes, familias)
    escolhidos = escolher(itens, textos, fontes, eans, das_familias, familias)
    por_item, por_produto, totais = montar(itens, escolhidos, eans, fantasia)
    eans_de_compra: dict[str, str] = {}
    for c in sorted(fontes["compras"], key=lambda x: x["ultima"], reverse=True):
        if e := ean_valido(c["ean"]):
            eans_de_compra.setdefault(c["cod"], e)
    varios = montar_varios(itens, das_familias, familias, eans_de_compra)
    totais["fontes_do_ean_da_venda"] = dict(Counter(f for _, f in eans.values()))
    totais["vários para um"] = {"itens": len(das_familias), "codigos_comprados": len(varios),
                                "venda": round(sum(i["valor"] or 0 for i in itens
                                                   if (i["cnpj"], i["cod"]) in das_familias), 2)}
    log.info("item provável apurado", extra={"totais": totais})
    return Provavel(por_item, por_produto, totais, eans, varios)
