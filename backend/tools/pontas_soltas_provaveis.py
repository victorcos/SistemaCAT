"""Pontas soltas do de-para com fator por CNPJ: a outra ponta provável, para o analista validar.

Complemento de `tools/fator_conversao_por_filial.py --formato-sistema`. Aquela planilha traz o que já está
decidido; sobram a **entrada sem saída** (comprou e não vendeu com o mesmo código) e a **saída sem entrada**.
Para a saída sem entrada já existe a busca de `tools/item_provavel.py`. Aqui ela roda também no outro sentido:
para cada compra sem venda, qual código a **mesma filial** vende que parece ser o produto.

Só entra na busca a entrada sem saída que o período não explica. Quem comprou em 2025 e teve a última venda
depois da última compra já fechou a conta antes do período das saídas: não precisa de par.

A ordem da prova, da mais forte para a mais fraca:

1. o mesmo par (compra → venda) já foi aprovado em outra filial;
2. mesmo EAN, outro código;
3. mesma descrição, tirando a forma de venda (FAT, PECA, KG, (E)...);
4. descrição quase igual.

Na descrição quase igual, o que os dois lados dividem tem de dizer qual é o produto: "BISC" e "CHOC" servem a quase
trezentos códigos do cadastro e ligavam qualquer biscoito de chocolate ao biscoito a granel da padaria.

Descrição só parecida não entra, nem a de confiança baixa, salvo o EAN igual e o item a peso: na empresa 17 ligavam
sabor com sabor, marca com marca e pote de 450 g com o de 90 g. O código de venda que já tem compra própria
suficiente desce um degrau, e a venda que não chega a um décimo da compra não a explica: o grosso daquilo é insumo da
loja ("(ROT)", "(PAD)", "(P.FRIOS)") e sai na receita.

O leiaute é o do relatório De-para do sistema, com o EAN nas duas pontas e a coluna VALIDAÇÃO no fim. Toda linha
sai `pendente`: é sugestão, nada aqui entra no de-para sozinho.

Uso:
    pontas_soltas_provaveis.py <pasta do fator> --execucao <execução base> --c170 <partes> --janela AAAA-MM:AAAA-MM
        --planilha NOME.xlsx [--saidas-anteriores cat42_saidas.parquet] [--cat42-0200 r0200.parquet]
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
from cat.infraestrutura.planilhas.depara import ENTRADA, SAIDA
from cat.log import configurar, obter_log
from tools import depara_formato_do_sistema as sistema
from tools import item_provavel as provavel
from tools import saida_sem_entrada_outros_anos as base
from tools.fator_conversao_por_filial import _br, fator_do_par, medida_de_venda, por_quilo

log = obter_log(__name__)

SUGERIDO_POR = "item provável (a validar)"
JA_APROVADO = "par já aprovado em outra filial"
COMPRA_PROPRIA_BASTA = 0.9          # a compra do próprio código já cobre a venda: a solta não é a origem
_ORDEM = {provavel.ALTA: 0, provavel.MEDIA: 1, provavel.BAIXA: 2}
PRECO_SOBRE_CUSTO = provavel.PRECO_SOBRE_CUSTO
# as palavras que os dois lados dividem servem a quantos produtos do cadastro: acima disso a semelhança é da categoria
# ("BISC" + "CHOC" servem a 295), não do produto ("LING" + "TOSCANA" + "AURORA" servem a 3)
PRODUTOS_COM_AS_MESMAS_PALAVRAS = 25
# o código "MP" é matéria-prima baixada pelo custo, com nome sempre genérico: aceita mais, desde que o preço seja o do custo
PRODUTOS_DA_MATERIA_PRIMA, PRECO_DA_MATERIA_PRIMA = 90, (0.8, 1.2)
_CALIBRE = re.compile(r"\b\d{2,3}/\d{2,3}\b")      # azeitona 28/32, camarão 90/110: calibre diferente é outro produto


def _colunas() -> tuple[Coluna, ...]:
    """As colunas do de-para com fator, com o EAN depois da descrição de cada lado e a VALIDAÇÃO no fim."""
    prontas: list[Coluna] = []
    for c in sistema.COLUNAS:
        prontas.append(c)
        if c.campo in ("descricao_entrada", "descricao_saida"):
            lado, bloco = ("entrada", ENTRADA) if c.campo.endswith("entrada") else ("saida", SAIDA)
            prontas.append(Coluna(f"ean_{lado}", "EAN", "texto", 16, bloco=bloco))
    return (*prontas, Coluna("validacao", "VALIDAÇÃO", "texto", 14, bloco=prontas[-1].bloco))


COLUNAS = _colunas()


def precisa_de_par(ultima_compra: str | None, ultima_saida: str | None, despesa: bool) -> bool:
    """A entrada sem saída que o período não explica: tem compra e ela não foi vendida depois com o próprio código."""
    return bool(ultima_compra) and not despesa and not (ultima_saida and ultima_saida >= ultima_compra)


def sem_marcador(descricao: str | None) -> str:
    """A descrição sem o que só diz como o item é pesado: 'AZEIT.VERDE X 16/20 (E) KG' e 'AZEIT.VERDE X 16/20 KG'."""
    limpo = re.sub(r"\((E|PAD|P\.?\s?FRIOS|FRIOS|ROT)\)?|\bKG\b", " ", base.normalizar(descricao))
    return " ".join(re.split(r"[\s.,]+", limpo)).strip()


def proximidade(a: str | None, b: str | None) -> int:
    """0 = mesma descrição sem o marcador da balança; 1 = nada contra; 2 = calibre diferente."""
    if sem_marcador(a) == sem_marcador(b):
        return 0
    ca, cb = set(_CALIBRE.findall(a or "")), set(_CALIBRE.findall(b or ""))
    return 2 if ca and cb and ca != cb else 1


class Vocabulario:
    """Quantos produtos do cadastro têm as palavras que duas descrições dividem."""

    def __init__(self, descricoes: dict[str, str]):
        self._onde: dict[str, set[str]] = defaultdict(set)
        for cod, texto in descricoes.items():
            for palavra in provavel.nucleo(texto):
                self._onde[palavra].add(cod)
        self._prontas: dict[str, set[str]] = {}

    def _com(self, palavra: str) -> set[str]:
        if palavra not in self._prontas:
            self._prontas[palavra] = set().union(*(s for p, s in self._onde.items() if p.startswith(palavra)))
        return self._prontas[palavra]

    def produtos_parecidos(self, a: str, b: str) -> int | None:
        """None = nenhuma palavra em comum. Vale a abreviação ("DEF" e "DEFUMADO"), não a palavra só parecida."""
        comuns = set()
        for x in provavel.nucleo(a):
            for y in provavel.nucleo(b):
                curta, longa = sorted((x, y), key=len)
                if x == y or (len(curta) >= 3 and longa.startswith(curta)):
                    comuns.add(curta)
        return len(set.intersection(*(self._com(p) for p in comuns))) if comuns else None


def e_do_produto(parecidos: int | None, venda: str, razao: float | None) -> bool:
    """A descrição quase igual fala do produto, e não só da categoria dele."""
    if parecidos is None:
        return False
    if base.normalizar(venda).startswith("MP "):
        menor, maior = PRECO_DA_MATERIA_PRIMA
        return parecidos <= PRODUTOS_DA_MATERIA_PRIMA and razao is not None and menor <= razao <= maior
    return parecidos <= PRODUTOS_COM_AS_MESMAS_PALAVRAS


def nivel(par: dict, razao: float | None, aprovado: bool, outro_ean: str, compra_propria: float | None,
          cobertura: float | None = None, perto: int = 1) -> str:
    """alta | média | baixa, com as réguas do item provável mais as da compra própria, da cobertura e do calibre.

    `cobertura` é quanto a venda representa da compra: a que não chega a um décimo não explica para onde ela foi.
    """
    if aprovado:
        dentro = razao is None or PRECO_SOBRE_CUSTO[0] <= razao <= PRECO_SOBRE_CUSTO[1]
        return provavel.ALTA if dentro else provavel.MEDIA
    if perto == 2 or (cobertura is not None and cobertura < provavel.COBERTURA_MINIMA):
        return provavel.BAIXA
    achado = provavel.confianca(par, "nesta filial", razao, None, outro_ean)
    if achado == provavel.ALTA and compra_propria is not None and compra_propria >= COMPRA_PROPRIA_BASTA:
        return provavel.MEDIA
    return achado


def ler(args: argparse.Namespace) -> dict:
    """As linhas soltas, o que cada filial vende e compra, os cadastros e os pares já aprovados."""
    con = duckdb.connect()
    con.execute("SET enable_progress_bar = false")
    con.execute("SET memory_limit = '4GB'")
    linhas = os.path.join(args.pasta, "_rascunho", "depara_formato_do_sistema.parquet").replace("\\", "/")
    fator = os.path.join(args.pasta, "_rascunho", "fator.duckdb").replace("\\", "/")
    execucao = os.path.join(args.execucao, "relatorio_v5.duckdb").replace("\\", "/")
    con.execute(f"CREATE VIEW d AS SELECT * FROM read_parquet('{linhas}')")
    con.execute(f"ATTACH '{fator}' AS f (READ_ONLY)")
    con.execute(f"ATTACH '{execucao}' AS v5 (READ_ONLY)")
    nomes = [c[0] for c in con.execute("DESCRIBE d").fetchall()]
    soltas = [dict(zip(nomes, r)) for r in con.execute(
        f"SELECT * FROM d WHERE casamento IN ('{ENTRADA_SEM_SAIDA}', '{SAIDA_SEM_ENTRADA}')").fetchall()]
    aprovados = {(e, s) for e, s in con.execute(
        "SELECT DISTINCT codigo_entrada, codigo_saida FROM d WHERE codigo_entrada <> codigo_saida AND "
        f"casamento = '{CASADO}' AND situacao_do_par IN ('aprovado', 'pendente')").fetchall()}
    ultima_compra = {(c, k): a for c, k, a in con.execute(
        "SELECT cnpj, codigo, max(comp) FROM f.linha WHERE na_janela GROUP BY 1, 2").fetchall()}
    ultima_saida = {}
    if args.saidas_anteriores:
        ultima_saida = {(c, k): a for c, k, a in con.execute(
            f"SELECT cnpj, cod, max(competencia) FROM read_parquet('{args.saidas_anteriores}') "
            f"WHERE cfop NOT IN {sistema.NAO_E_VENDA} GROUP BY 1, 2").fetchall()}
    cad = con.execute("SELECT cnpj, codigo, descricao, codigo_barras FROM v5.cad").fetchall()
    unidade = {(c, k): u for c, k, u in con.execute("SELECT cnpj, codigo, unidade FROM f.cad").fetchall()}
    vendas = [dict(zip(("cnpj", "cod", "descr", "ncm", "ean", "nota", "unid", "qtd", "valor", "menor", "maior", "ultima",
                        "na_janela"), r)) for r in con.execute("""
        SELECT s.cnpj, s.codigo, s.descricao, s.ncms[1], c.codigo_barras, NULL, s.unidades[1], s.quantidade::DOUBLE,
               s.valor::DOUBLE, s.unit_min, s.unit_max, strftime(s.data_max, '%Y-%m'), true
        FROM v5.sai s LEFT JOIN v5.cad c ON c.cnpj = s.cnpj AND c.codigo = s.codigo
        WHERE s.quantidade > 0 AND s.valor > 0""").fetchall()]
    comprado = {(c, k): float(q or 0) for c, k, q in con.execute(
        "SELECT cnpj, codigo, quantidade FROM v5.ent").fetchall()}
    no_depara = {(c, k) for c, k in con.execute(
        "SELECT DISTINCT cnpj, codigo_saida FROM d WHERE codigo_saida <> ''").fetchall()}
    f0220 = {(c, k, u): x for c, k, u, x in con.execute("SELECT cnpj, codigo, unidade, fator FROM f.f0220").fetchall()}
    con.close()
    log.info("pontas soltas lidas", extra={"linhas": len(soltas), "pares_aprovados": len(aprovados),
                                           "itens_vendidos": len(vendas), "com_saida_anterior": len(ultima_saida)})
    return {"soltas": soltas, "aprovados": aprovados, "ultima_compra": ultima_compra, "ultima_saida": ultima_saida,
            "cad": cad, "unidade": unidade, "vendas": vendas, "comprado": comprado, "no_depara": no_depara, "f0220": f0220}


def _eans(cad: list[tuple]) -> tuple[dict, dict]:
    da_filial, da_rede = {}, {}
    for cnpj, cod, _, ean in cad:
        if e := provavel.ean_valido(ean):
            da_filial[(cnpj, cod)] = e
            da_rede.setdefault(cod, e)
    return da_filial, da_rede


def vendas_provaveis(d: dict) -> tuple[dict[tuple[str, str], list[dict]], Counter]:
    """Para cada filial + código comprado sem venda, as vendas candidatas, da mais provável para a menos."""
    da_filial, da_rede = _eans(d["cad"])
    contagem: Counter = Counter()
    itens, textos = {}, {}
    compradas: dict[tuple[str, str], float] = defaultdict(float)
    for x in d["soltas"]:
        compradas[(x["cnpj"], x["codigo_entrada"])] += float(x["quantidade_entrada"] or 0)
    for x in d["soltas"]:
        if x["casamento"] != ENTRADA_SEM_SAIDA:
            continue
        chave = (x["cnpj"], x["codigo_entrada"])
        despesa = "DESPESA" in x["descricao_entrada"].upper() or x["ncm_entrada"].startswith("99")
        if chave in itens or chave in textos:
            continue
        textos[chave] = [x["descricao_entrada"]]
        if not precisa_de_par(d["ultima_compra"].get(chave), d["ultima_saida"].get(chave), despesa):
            contagem["o período explica"] += 1
            continue
        itens[chave] = {"cnpj": chave[0], "cod": chave[1], "ncm": x["ncm_entrada"], "descricao": x["descricao_entrada"],
                        "unid": d["unidade"].get(chave) or "UN1", "custo": x["valor_medio_entrada"],
                        "qtd": compradas[chave]}
    contagem["procurados"] = len(itens)
    eans = {k: (e, "cadastro") for k in itens if (e := da_filial.get(k) or da_rede.get(k[1]))}
    pares = provavel.pares_de_codigos(list(itens.values()), textos, {"cad": d["cad"], "compras": d["vendas"]}, eans)
    vendas = {(v["cnpj"], v["cod"]): v for v in d["vendas"]}
    nome_da_rede = {cod: t for _, cod, t, _ in d["cad"] if t}
    aprovados = defaultdict(set)
    for compra, venda in d["aprovados"]:
        aprovados[compra].add(venda)
    vocabulario = Vocabulario(nome_da_rede)
    ordem = {"mesma": 0, "contida": 1, "parecida": 2, "": 3}
    resultado = {}
    for chave, it in itens.items():
        achados = []
        por_codigo = {p["cod"]: p for p in pares.get(it["cod"], [])}
        for cod in aprovados.get(it["cod"], ()):
            por_codigo.setdefault(cod, {"cod": cod, "classe": "", "semelhanca": 0.0, "nome": nome_da_rede.get(cod, ""),
                                        "medidas": "—", "pacote": False, "mesmo_ean": False, "mesmo_capitulo": True})
        for cod, par in por_codigo.items():
            v = vendas.get((it["cnpj"], cod))
            aprovado = cod in aprovados.get(it["cod"], ())
            if not v or not (aprovado or par["mesmo_ean"] or par["classe"] in ("mesma", "contida")):
                continue
            nome = par["nome"] or v["descr"] or ""
            preco = v["valor"] / v["qtd"]
            fator, como, duvida = fator_do_par(medida_de_venda(it["unid"], it["descricao"]), medida_de_venda(v["unid"], nome),
                                               it["descricao"], nome, it["custo"], preco)
            razao = preco / (it["custo"] / fator) if fator and it["custo"] else None
            if par["classe"] == "contida" and not (aprovado or par["mesmo_ean"]) and not e_do_produto(
                    vocabulario.produtos_parecidos(it["descricao"], nome), nome, razao):
                contagem["só a categoria é igual"] += 1
                continue
            ean = provavel.ean_valido(v["ean"]) or da_rede.get(cod, "")
            outro_ean = provavel.tipo_do_item(it["descricao"]) if provavel.comparar_ean(
                eans.get(chave, ("",))[0], ean) == "não" else ""
            propria = d["comprado"].get((it["cnpj"], cod), 0.0) / v["qtd"]
            cobertura = v["qtd"] / (it["qtd"] * fator) if fator and it["qtd"] else None
            perto = proximidade(it["descricao"], nome)
            confianca = nivel(par, razao, aprovado, outro_ean, propria, cobertura, perto)
            # produto de fábrica com a mesma descrição e confiança baixa é outro tamanho ou outra versão
            a_peso = par["classe"] == "mesma" and por_quilo(it["descricao"]) and por_quilo(nome)
            if confianca == provavel.BAIXA and not (par["mesmo_ean"] or a_peso):
                continue
            achados.append({
                "cod": cod, "nome": nome, "venda": v, "ean": ean, "par": par, "fator": fator, "como_fator": como,
                "duvida": duvida, "razao": razao, "propria": propria, "aprovado": aprovado,
                "confianca": confianca, "perto": perto, "cobertura": cobertura,
                "como": JA_APROVADO if aprovado else "mesmo EAN, outro código" if par["mesmo_ean"] else
                        "mesma descrição, outra forma de venda" if par["classe"] == "mesma" else "descrição quase igual"})
        achados.sort(key=lambda c: (_ORDEM[c["confianca"]], not c["aprovado"], not c["par"]["mesmo_ean"], c["perto"],
                                    ordem[c["par"]["classe"]], -round(c["par"]["semelhanca"], 1), c["propria"],
                                    -c["venda"]["valor"], c["cod"]))
        resultado[chave] = achados[:3]
        contagem[achados[0]["confianca"] if achados else "sem candidato"] += 1
    log.info("vendas prováveis escolhidas", extra={"contagem": dict(contagem)})
    return resultado, contagem


def explicar(da_nota: float | None, par: float | None, como: str) -> str:
    """O fator da linha por extenso; com 0220 diferente de 1, as duas partes da conta."""
    if not par:
        return como
    conta = f" ({_br(da_nota)} pela unidade da nota × {_br(par)} entre os códigos)" if da_nota and da_nota != 1 else ""
    return f"1 unidade da nota vira {_br((da_nota or 1) * par)} de venda{conta}: {como}"


def linhas_da_entrada(d: dict, achadas: dict, da_filial: dict, da_rede: dict) -> list[dict]:
    """A linha da entrada sem saída (uma por unidade da nota) com a venda provável no bloco Saída."""
    linhas = []
    for x in d["soltas"]:
        chave = (x["cnpj"], x["codigo_entrada"])
        if x["casamento"] != ENTRADA_SEM_SAIDA or not achadas.get(chave):
            continue
        c, *outras = achadas[chave]
        v = c["venda"]
        fator = float(x["fator"]) * c["fator"] if x["fator"] and c["fator"] else None
        partes = [explicar(float(x["fator"]) if x["fator"] else None, c["fator"], c["como_fator"])]
        if c["razao"]:
            partes.append(f"preço de venda é {_br(c['razao'], 2)}x o custo")
        avisos = [x["avisos"]]
        if c["propria"]:
            avisos.append(f"o código de saída já tem compra própria, que cobre {min(c['propria'], 9.99):.0%} da venda")
        if c["cobertura"] is not None and c["cobertura"] < 0.5:
            avisos.append(f"a venda é só {c['cobertura']:.0%} do que se comprou")
        if sistema.PODE_SER_INSUMO not in x["avisos"] and sistema.e_insumo(x["descricao_entrada"]):
            avisos.append(sistema.PODE_SER_INSUMO)
        if (x["cnpj"], c["cod"]) not in d["no_depara"]:
            avisos.append("o código de saída está fora do de-para: sem CST nem CFOP de ST na venda")
        avisos += [f"outra opção: {o['cod']} {o['nome']} ({o['confianca']})" for o in outras]
        q = float(x["quantidade_entrada"]) * c["fator"] if x["quantidade_entrada"] and c["fator"] else None
        custos = tuple(x[f"valor_{k}_entrada"] / c["fator"] if x[f"valor_{k}_entrada"] and c["fator"] else None
                       for k in ("min", "medio", "max"))
        linhas.append({
            "cnpj": x["cnpj"], "casamento": ENTRADA_SEM_SAIDA,
            **sistema._entrada(x["codigo_entrada"], x["descricao_entrada"], x["ncm_entrada"], q,
                               float(x["estoque_entrada"]) if x["estoque_entrada"] else None, custos),
            **sistema._saida(c["cod"], c["nome"], v["ncm"], v["qtd"], (v["menor"], v["valor"] / v["qtd"], v["maior"])),
            **sistema._ligacao(fator, c["cod"], c["como"], c["confianca"], sistema.PENDENTE, SUGERIDO_POR, "",
                               "; ".join(partes), [c["como_fator"]] if c["duvida"] else [], avisos),
            "ean_entrada": da_filial.get(chave) or da_rede.get(x["codigo_entrada"], ""), "ean_saida": c["ean"]})
    return linhas


def linhas_da_saida(d: dict, args: argparse.Namespace, da_filial: dict, da_rede: dict) -> tuple[list[dict], Counter]:
    """A saída sem entrada com a compra provável, pela busca de `item_provavel`."""
    itens, textos = [], {}
    for x in d["soltas"]:
        if x["casamento"] != SAIDA_SEM_ENTRADA:
            continue
        chave = (x["cnpj"], x["codigo_saida"])
        q, preco = float(x["quantidade_saida"] or 0), x["valor_medio_saida"]
        itens.append({"cnpj": chave[0], "cod": chave[1], "ncm": x["ncm_saida"], "descricao": x["descricao_saida"],
                      "unid": d["unidade"].get(chave) or "UN1", "ean": da_filial.get(chave), "qtd": q, "preco": preco,
                      "valor": q * (preco or 0), "linha": x})
        textos[chave] = [x["descricao_saida"]]
    partes, fantasia = base.partes_do_c170(args.c170)
    rascunho = os.path.join(args.pasta, "_rascunho")
    fontes = provavel.carregar(itens, partes, args.execucao, tuple(args.janela.split(":")), rascunho, args.cat42_0200)
    eans = provavel.eans_da_venda(itens, fontes)
    escolhidas = provavel.escolher(itens, textos, fontes, eans)
    linhas, contagem = [], Counter()
    for it in itens:
        achados = []
        for c in escolhidas.get((it["cnpj"], it["cod"])) or []:
            perto = 1 if c["cod"] == it["cod"] else proximidade(it["descricao"], c["nome"])
            # calibre diferente é outro produto, mesmo com o resto da descrição igual
            achados.append({**c, "perto": perto, "confianca": provavel.BAIXA if perto == 2 else c["confianca"]})
        achados.sort(key=lambda c: (_ORDEM[c["confianca"]], c["perto"]))
        contagem[achados[0]["confianca"] if achados else "sem candidato"] += 1
        if not achados:
            continue
        c, *outras = achados
        x, comprador = it["linha"], c["filial_da_compra"]
        da_nota = d["f0220"].get((comprador, c["cod"], c["unid"])) or 1.0
        # dentro da base o custo já vem na unidade do cadastro; fora dela, na unidade da nota
        # a de anos atrás não é régua para o preço de hoje
        na_base = c["vendida"] is not None
        custo = c["custo"] if na_base else (c["custo"] or 0) / da_nota or None
        if not na_base and c["ultima"] < args.janela.split(":")[0]:
            custo = None
        do_cadastro = d["unidade"].get((comprador, c["cod"])) or it["unid"]
        mesmo = c["cod"] == it["cod"]
        par, como, duvida = (1.0, "é o mesmo código dos dois lados", False) if mesmo else fator_do_par(
            medida_de_venda(do_cadastro, c["nome"]), medida_de_venda(it["unid"], it["descricao"]), c["nome"] or "",
            it["descricao"], custo, it["preco"])
        razao = it["preco"] / (custo / par) if par and custo and it["preco"] else None
        avisos = [x["avisos"], f"unidade da nota: {c['unid']}"]
        if comprador != it["cnpj"]:
            avisos.append(f"a compra é da filial {fantasia.get(comprador) or ''} ({comprador})")
        avisos.append(f"compra de {sistema.mes(c['primeira'])} a {sistema.mes(c['ultima'])}")
        avisos += [f"outra opção: {o['cod']} {o['nome']} ({o['confianca']})" for o in outras[:2]]
        explicacao = [explicar(da_nota, par, como)]
        travas, confianca = [como] if duvida else [], c["confianca"]
        if razao:
            explicacao.append(f"preço de venda é {_br(razao, 2)}x o custo")
            if not PRECO_SOBRE_CUSTO[0] <= razao <= PRECO_SOBRE_CUSTO[1]:
                travas.append(f"o preço de venda é {_br(razao, 2)}x o custo: conferir o fator")
                confianca = provavel.BAIXA
        linhas.append({
            "cnpj": it["cnpj"], "casamento": SAIDA_SEM_ENTRADA,
            **sistema._entrada(c["cod"], c["nome"], c["ncm"],
                               c["qtd"] * par * (1 if na_base else da_nota) if par and custo and comprador == it["cnpj"] else None,
                               None, (None, custo / par if par and custo else None, None)),
            **sistema._saida(it["cod"], it["descricao"], it["ncm"], it["qtd"],
                             (x["valor_min_saida"], x["valor_medio_saida"], x["valor_max_saida"])),
            **sistema._ligacao(da_nota * par if par else None, it["cod"], c["como"], confianca, sistema.PENDENTE,
                               SUGERIDO_POR, "", "; ".join(explicacao), travas, avisos),
            "ean_entrada": c["ean"], "ean_saida": eans.get((it["cnpj"], it["cod"]), ("", ""))[0]})
    log.info("compras prováveis escolhidas", extra={"contagem": dict(contagem)})
    return linhas, contagem


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pasta", help="pasta de tools/fator_conversao_por_filial.py (com _rascunho/)")
    parser.add_argument("--execucao", required=True, help="pasta da execução base (relatorio_v5.duckdb)")
    parser.add_argument("--c170", required=True, help="pasta das partes de tools/c170_entradas_por_filial.py")
    parser.add_argument("--janela", required=True, help="AAAA-MM:AAAA-MM das compras")
    parser.add_argument("--planilha", required=True, metavar="NOME.xlsx")
    parser.add_argument("--saidas-anteriores", metavar="cat42_saidas.parquet")
    parser.add_argument("--cat42-0200", metavar="r0200.parquet", help="0200 da CAT 42 transmitida, para o EAN da venda")
    args = parser.parse_args(argv)
    configurar()
    inicio = time.time()
    d = ler(args)
    da_filial, da_rede = _eans(d["cad"])
    achadas, da_entrada = vendas_provaveis(d)
    linhas = linhas_da_entrada(d, achadas, da_filial, da_rede)
    da_saida_linhas, da_saida = linhas_da_saida(d, args, da_filial, da_rede)
    linhas += da_saida_linhas
    linhas.sort(key=lambda x: (x["casamento"] != ENTRADA_SEM_SAIDA, _ORDEM[x["confianca"]], x["codigo_entrada"],
                               x["codigo_saida"], x["cnpj"], -(x["quantidade_entrada"] or 0)))
    esquema = pa.schema([(c.campo, sistema._TIPOS[c.tipo]) for c in COLUNAS])
    origem = os.path.join(args.pasta, "_rascunho", "pontas_soltas_provaveis.parquet")
    pq.write_table(pa.table({c.campo: [x.get(c.campo) for x in linhas] for c in COLUNAS}, schema=esquema), origem,
                   compression="zstd")
    gravadas = gerar(origem, os.path.join(args.pasta, args.planilha), COLUNAS, "Sugestões")
    log.info("sugestões para as pontas soltas gravadas", extra={
        "arquivo": os.path.join(args.pasta, args.planilha), "linhas": gravadas, "entrada_sem_saida": dict(da_entrada),
        "saida_sem_entrada": dict(da_saida), "minutos": round((time.time() - inicio) / 60, 1)})
    return 0


if __name__ == "__main__":
    raise SystemExit(principal())
