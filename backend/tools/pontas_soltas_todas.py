"""Todos os itens sem par do de-para numa planilha só, cada um com a outra ponta ou com o motivo.

As duas buscas (`pontas_soltas_provaveis.py` e `pontas_soltas_restantes.py`) só tratam quem o período não explica. A
maior parte das entradas sem saída não precisa de busca: a compra cobre mais meses que a venda, e a outra ponta é o
próprio código. Aqui entra essa parte, e junto vão as sugestões das duas buscas, para a conta fechar no total.

A coluna Decisão separa o trabalho: `pendente` é para validar, `não precisa` está resolvido (o próprio código, o
devolvido ao fornecedor, a despesa) e vazia é quem ficou sem par, com o motivo ao lado.

A outra ponta de uma entrada, na ordem: o próprio código vendido na filial antes do período (CAT 42 transmitida), o
próprio código transferido para outra loja, o próprio código vendido por outra filial, a família do produto e o par já
aprovado em outra filial.

`--familias` é o arquivo de `item_provavel.py`, lido ao contrário: [{"codigos": ["venda"], "nome": "...", "compra":
"regex da descrição do fornecedor"}]. Serve ao que a padaria compra em muitos códigos e vende num só.

Uso:
    pontas_soltas_todas.py <pasta do fator> --execucao <execução base> --saidas-anteriores cat42_saidas.parquet
        --ate AAAA-MM --planilha NOME.xlsx [--familias familias.json]

O `cat42_saidas.parquet` tem de trazer os códigos de todas as entradas sem saída em todas as filiais: lido só com os
códigos de uma versão antiga, o item acrescentado depois parece nunca ter vendido.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from collections import Counter, defaultdict

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from cat.aplicacao.casos_de_uso.depara_do_trabalho import CASADO, ENTRADA_SEM_SAIDA, SAIDA_SEM_ENTRADA
from cat.infraestrutura.planilhas.conferencia import gerar
from cat.log import configurar, obter_log
from tools import depara_formato_do_sistema as sistema
from tools import item_provavel as provavel
from tools import pontas_soltas_provaveis as primeira
from tools import pontas_soltas_restantes as segunda
from tools.fator_conversao_por_filial import _br, fator_do_par, medida_de_venda

log = obter_log(__name__)
TRANSFERENCIAS = ("5152", "5409", "6152", "6409")
VENDEU_AQUI = "mesmo código, vendido nesta filial antes do período"
TRANSFERIU = "mesmo código, transferido para outra loja"
VENDEU_FORA = "mesmo código, vendido por outra filial antes do período"
PAR_DE_OUTRA = "par aprovado em outra filial"
DA_FAMILIA = "mesma família do produto vendido"
A_VALIDAR = (PAR_DE_OUTRA, DA_FAMILIA)                          # códigos diferentes: quem decide é o analista
_INSUMO = "insumo da loja (ROT, PAD ou MP): costuma sair dentro de outro produto"
_CUSTO_E_PRECO = "o custo não combina com o preço da outra filial: confira a unidade da nota"


# ---------------------------------------------------------------------------
# a outra ponta
# ---------------------------------------------------------------------------
def outra_ponta(cnpj: str, cod: str, vendas: dict, transferencias: dict, na_rede: dict, antes_na_rede: dict,
                familia: dict | None, pares: dict) -> tuple[str, dict | None]:
    """(prova, de onde ela vem) da outra ponta de uma entrada sem saída; ('', None) quando não há."""
    if v := vendas.get((cnpj, cod)):
        return VENDEU_AQUI, v
    if v := transferencias.get((cnpj, cod)):
        return TRANSFERIU, v
    if v := _melhor(na_rede.get(cod), cnpj):
        return segunda.MESMO_CODIGO, v
    if v := _melhor(antes_na_rede.get(cod), cnpj):
        return VENDEU_FORA, v
    if familia:
        return DA_FAMILIA, familia
    if v := _melhor(pares.get(cod), cnpj):
        return PAR_DE_OUTRA, v
    return "", None


def _melhor(opcoes: list[dict] | None, cnpj: str) -> dict | None:
    return max((o for o in opcoes or [] if o["cnpj"] != cnpj), key=lambda o: o["valor"], default=None)


def decisao(prova: str, motivo: str) -> str:
    """O próprio código não se valida: é o mesmo cadastro. Só o par de códigos diferentes espera o analista."""
    if prova in A_VALIDAR:
        return sistema.PENDENTE
    return sistema.NAO_PRECISA if prova or "não precisa de par" in motivo else ""


def saidas_anteriores(caminho: str) -> tuple[dict, dict, dict]:
    """(vendas por filial + código, transferências por filial + código, vendas por código) da CAT 42 transmitida."""
    con = duckdb.connect()
    fora = (*sistema.NAO_E_VENDA, *TRANSFERENCIAS)
    sql = """SELECT cnpj, cod, sum(abs(qtd)), min(competencia), max(competencia) FROM read_parquet(?)
             WHERE cfop {filtro} GROUP BY 1, 2 HAVING sum(abs(qtd)) > 0"""
    nomes = ("cnpj", "cod", "valor", "de", "ate")               # sem preço na CAT 42: a filial que mais vendeu
    vendas, transferencias, por_codigo = {}, {}, defaultdict(list)
    for r in con.execute(sql.format(filtro=f"NOT IN {fora}"), [caminho]).fetchall():
        v = dict(zip(nomes, r))
        vendas[(v["cnpj"], v["cod"])] = v
        por_codigo[v["cod"]].append(v)
    for r in con.execute(sql.format(filtro=f"IN {TRANSFERENCIAS}"), [caminho]).fetchall():
        v = dict(zip(nomes, r))
        transferencias[(v["cnpj"], v["cod"])] = v
    con.close()
    return vendas, transferencias, dict(por_codigo)


def pares_da_rede(pasta: str, vendas: list[dict], reabertos: set[tuple[str, str]]) -> dict[str, list[dict]]:
    """Os pares de códigos diferentes que outra filial já tem, com a venda dela, sem os que voltaram para revisão."""
    con = duckdb.connect()
    caminho = os.path.join(pasta, "_rascunho", "depara_formato_do_sistema.parquet").replace("\\", "/")
    da_venda = {(v["cnpj"], v["cod"]): v for v in vendas}
    pares = defaultdict(list)
    for cnpj, e, s, nome in con.execute(
            f"SELECT DISTINCT cnpj, codigo_entrada, codigo_saida, descricao_saida FROM read_parquet('{caminho}') "
            f"WHERE casamento = '{CASADO}' AND codigo_entrada <> codigo_saida AND codigo_entrada <> ''").fetchall():
        v = da_venda.get((cnpj, s))
        if v and (e, s) not in reabertos:
            pares[e].append({**v, "nome": nome})
    con.close()
    return dict(pares)


def vendas_da_familia(caminho: str | None, execucao: str, vendas: list[dict]) -> dict[tuple[str, str], dict]:
    """Por filial + código comprado, a venda da família dele, casada pela descrição que o fornecedor põe na nota."""
    if not caminho:
        return {}
    with open(caminho, encoding="utf-8") as f:
        familias = json.load(f)
    da_venda = {(v["cnpj"], v["cod"]): v for v in vendas}
    con = duckdb.connect(os.path.join(execucao, "relatorio_v5.duckdb"), read_only=True)
    compradas = con.execute("SELECT cnpj, codigo, upper(descricao) FROM ent WHERE quantidade > 0").fetchall()
    nomes = dict(con.execute("SELECT codigo, any_value(descricao) FROM cad GROUP BY 1").fetchall())
    con.close()
    achadas = {}
    for familia in familias:
        regra = re.compile(familia["compra"])
        for cnpj, cod, descricao in compradas:
            venda = next((da_venda[(cnpj, s)] for s in familia["codigos"] if (cnpj, s) in da_venda), None)
            if venda and cod not in familia["codigos"] and regra.search(descricao or ""):
                achadas.setdefault((cnpj, cod), {**venda, "nome": nomes.get(venda["cod"]) or venda["descr"]})
    return achadas


def no_preco(custo: float | None, preco: float | None, par: float | None) -> bool:
    """O preço de venda cabe no custo; sem um dos dois não há o que contestar."""
    menor, maior = primeira.PRECO_SOBRE_CUSTO
    return not (custo and preco and par) or menor <= preco / (custo / par) <= maior


# ---------------------------------------------------------------------------
# as linhas
# ---------------------------------------------------------------------------
def _quando(prova: str, v: dict) -> str:
    de, ate = sistema.mes(v.get("de") or ""), sistema.mes(v.get("ate") or "")
    if prova == VENDEU_AQUI:
        return f"vendeu {_br(round(v['valor'], 3))} de {de} a {ate}; nada depois"
    if prova == TRANSFERIU:
        return f"transferiu {_br(round(v['valor'], 3))} para outra loja de {de} a {ate}; nada depois"
    return f"a filial {v['cnpj']} vendeu de {de} a {ate}" if prova == VENDEU_FORA else ""


def _fator(x: dict, v: dict, unidades: dict) -> tuple[float | None, str, bool]:
    comprada = unidades.get((x["cnpj"], x["codigo_entrada"])) or "UN1"
    return fator_do_par(medida_de_venda(comprada, x["descricao_entrada"]), medida_de_venda(v["unid"], v["nome"]),
                        x["descricao_entrada"], v["nome"], x["valor_medio_entrada"], v["valor"] / v["qtd"])


def linha_da_entrada(x: dict, motivo: str, prova: str, v: dict | None, unidades: dict, eans: dict) -> dict:
    """A entrada sem saída com a outra ponta: o próprio código, ou o par que outra filial já tem."""
    linha = {k: x[k] for k in x if k not in ("vc", "vv")}
    cnpj, cod = x["cnpj"], x["codigo_entrada"]
    partes = [p for p in (_quando(prova, v) if v else "", "" if v and motivo.startswith("sem venda") else motivo) if p]
    linha.update(ean_entrada=eans.get(cod, ""), ean_saida="", vale_sozinho="", confianca="", travas="", como_casou="",
                 situacao_do_par=decisao(prova, motivo), motivo="; ".join(partes))
    if not v:
        return linha
    if prova not in A_VALIDAR:
        precos = (v["menor"], v["valor"] / v["qtd"], v["maior"]) if prova == segunda.MESMO_CODIGO else (None,) * 3
        linha.update(**sistema._saida(cod, x["descricao_entrada"], x["ncm_entrada"], None, precos),
                     ficha_do_codigo=cod, como_casou=prova, confianca=provavel.ALTA, ean_saida=eans.get(cod, ""))
        if prova == segunda.MESMO_CODIGO:
            linha["avisos"] = "; ".join(a for a in (x["avisos"], f"o preço é o da filial {v['cnpj']}") if a)
            linha["travas"] = "" if no_preco(x["valor_medio_entrada"], precos[1], 1.0) else _CUSTO_E_PRECO
        return linha
    preco = v["valor"] / v["qtd"]
    par, conta, duvida = _fator(x, v, unidades)
    da_nota = float(x["fator"]) if x["fator"] else None
    for campo in ("min", "medio", "max"):
        valor = x[f"valor_{campo}_entrada"]
        linha[f"valor_{campo}_entrada"] = valor / par if valor and par else valor
    linha.update(
        quantidade_entrada=(sistema._decimal(float(x["quantidade_entrada"]) * (par or 1)) if x["quantidade_entrada"]
                            else None),
        **sistema._saida(v["cod"], v["nome"], v["ncm"], None, (v["menor"], preco, v["maior"])),
        **sistema._ligacao((da_nota or 1.0) * par if par else None, v["cod"], prova, provavel.MEDIA, sistema.PENDENTE,
                           primeira.SUGERIDO_POR, "", primeira.explicar(da_nota, par, conta) if par else conta,
                           [conta] if duvida else [],
                           [x["avisos"], f"a venda é da filial {v['cnpj']}" if v["cnpj"] != cnpj else ""]),
        ean_saida=eans.get(v["cod"], ""))
    return linha


def motivo_da_compra(mov: dict, ultima_compra: str | None, ate: str, x: dict, prova: str) -> str:
    """O motivo da segunda busca, sem o que a coluna Prova já diz e com o insumo e o estoque parado."""
    m = {**mov, "outras_filiais": 0, "transferido": 0.0}
    if not ultima_compra and not m["comprado"]:
        motivo = f"sem compra no período: tinha {_br(round(m['estoque'], 3))} no inventário de {m['data_do_estoque']}" \
            if m["estoque"] else "sem compra no período"
    else:
        motivo = segunda.motivo_da_entrada(m, ultima_compra, ate, x["descricao_entrada"])
    if not prova and "não precisa" not in motivo and sistema.e_insumo(x["descricao_entrada"]):
        return f"{_INSUMO}; {motivo}" if not motivo.startswith("sem venda") else _INSUMO
    return motivo


def ler_rodadas(pasta: str) -> tuple[list[dict], list[dict]]:
    """As linhas da primeira e da segunda busca, como elas foram gravadas."""
    rascunho = os.path.join(pasta, "_rascunho")
    return tuple(pq.read_table(os.path.join(rascunho, f"pontas_soltas_{n}.parquet")).to_pylist()
                 for n in ("provaveis", "restantes"))


def montar(args: argparse.Namespace) -> tuple[list[dict], Counter]:
    d = primeira.ler(args)
    rodada1, rodada2 = ler_rodadas(args.pasta)
    _, eans = primeira._eans(d["cad"])
    entradas = [x for x in d["soltas"] if x["casamento"] == ENTRADA_SEM_SAIDA]
    mov = segunda.movimento(args, {(x["cnpj"], x["codigo_entrada"]) for x in entradas}
                            | {(x["cnpj"], x["codigo_saida"]) for x in rodada1 if x["casamento"] == SAIDA_SEM_ENTRADA})
    vendas, transferencias, antes_na_rede = saidas_anteriores(args.saidas_anteriores)
    na_rede = defaultdict(list)
    for v in d["vendas"]:
        na_rede[v["cod"]].append(v)
    abertos = {(a.split(" ")[0], x["codigo_saida"]) for x in rodada2 if x["casamento"] == CASADO
               for a in x["avisos"].split(";")[0].removeprefix("aprovado hoje: ").split(", ")}
    pares = pares_da_rede(args.pasta, d["vendas"], abertos)
    familias = vendas_da_familia(args.familias, args.execucao, d["vendas"])

    def chave(x: dict) -> tuple[str, str]:
        return x["cnpj"], x["codigo_entrada"]

    # a releitura das saídas pode explicar o que a primeira busca, com menos códigos lidos, tratou como sem explicação
    com_sugestao = {k for k in (chave(x) for x in rodada1 + rodada2 if x["casamento"] == ENTRADA_SEM_SAIDA
                                and x["situacao_do_par"] == sistema.PENDENTE and x["como_casou"] != segunda.MESMO_CODIGO)
                    if primeira.precisa_de_par(d["ultima_compra"].get(k), d["ultima_saida"].get(k), False)}
    linhas, contagem, vistos = [], Counter(), set()
    comprado: dict[tuple[str, str], float] = defaultdict(float)
    for x in entradas:
        comprado[chave(x)] += float(x["quantidade_entrada"] or 0)
    for x in entradas:
        if chave(x) in com_sugestao:
            continue
        m = mov[chave(x)]
        m["comprado"] = comprado[chave(x)] or m["comprado"]
        prova, v = outra_ponta(*chave(x), vendas, transferencias, na_rede, antes_na_rede,
                               familias.get(chave(x)), pares)
        if prova == PAR_DE_OUTRA and not no_preco(x["valor_medio_entrada"], v["valor"] / v["qtd"],
                                                  _fator(x, v, d["unidade"])[0]):
            prova, v = "", None                             # 1 kg comprado a 45 não é o pacote de 200 g vendido a 3,75
        motivo = motivo_da_compra(m, d["ultima_compra"].get(chave(x)), args.ate, x, prova)
        if "não precisa de par" in motivo and prova not in (VENDEU_AQUI, TRANSFERIU):
            prova, v = "", None                             # devolvido ou despesa: a venda de outra loja não muda nada
        linha = linha_da_entrada(x, motivo, prova, v, d["unidade"], eans)
        linhas.append(linha)
        if chave(x) not in vistos:
            vistos.add(chave(x))
            contagem[f"entrada: {prova or ('não precisa de par' if 'não precisa' in motivo else 'sem par')}"] += 1
    for x in rodada1 + rodada2:
        if x["casamento"] == ENTRADA_SEM_SAIDA:
            if chave(x) not in com_sugestao:
                continue
            if "motivo" not in x:
                x["motivo"] = motivo_da_compra(mov[chave(x)], d["ultima_compra"].get(chave(x)), args.ate, x, "sugestão")
        elif "motivo" not in x:
            x["motivo"] = segunda.motivo_da_saida(mov[(x["cnpj"], x["codigo_saida"])],
                                                  len(mov[(x["cnpj"], x["codigo_saida"])]["compram"]))
        linhas.append(x)
        lado = "codigo_entrada" if x["casamento"] == ENTRADA_SEM_SAIDA else "codigo_saida"
        quem = (x["casamento"], x["cnpj"], x[lado])
        if quem not in vistos:
            vistos.add(quem)
            grupo = {CASADO: "reaberto", ENTRADA_SEM_SAIDA: "entrada", SAIDA_SEM_ENTRADA: "saída"}[x["casamento"]]
            contagem[f"{grupo}: {'sugestão' if x['situacao_do_par'] == sistema.PENDENTE else 'sem par'}"] += 1
    return linhas, contagem


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pasta", help="pasta de tools/fator_conversao_por_filial.py, com as duas buscas em _rascunho/")
    parser.add_argument("--execucao", required=True, help="pasta da execução base (relatorio_v5.duckdb)")
    parser.add_argument("--saidas-anteriores", required=True, metavar="cat42_saidas.parquet")
    parser.add_argument("--ate", required=True, help="AAAA-MM da última venda da base")
    parser.add_argument("--planilha", required=True, metavar="NOME.xlsx")
    parser.add_argument("--familias", metavar="familias.json", help="compras de muitos códigos vendidas num só")
    args = parser.parse_args(argv)
    configurar()
    inicio = time.time()
    linhas, contagem = montar(args)
    situacao = {CASADO: 0, ENTRADA_SEM_SAIDA: 1, SAIDA_SEM_ENTRADA: 2}
    ordem = {sistema.PENDENTE: 0, "": 1, sistema.NAO_PRECISA: 2}
    linhas.sort(key=lambda x: (ordem[x["situacao_do_par"]], situacao[x["casamento"]], x["como_casou"] or "",
                               x["codigo_entrada"] or x["codigo_saida"], x["cnpj"]))
    esquema = pa.schema([(c.campo, sistema._TIPOS[c.tipo]) for c in segunda.COLUNAS])
    origem = os.path.join(args.pasta, "_rascunho", "pontas_soltas_todas.parquet")
    tabela = pa.table({c.campo: [x.get(c.campo) for x in linhas] for c in segunda.COLUNAS}, schema=esquema)
    pq.write_table(tabela, origem, compression="zstd")
    destino = os.path.join(args.pasta, args.planilha)
    gravadas = gerar(origem, destino, segunda.COLUNAS, "Itens sem par")
    log.info("todos os itens sem par gravados", extra={
        "arquivo": destino, "linhas": gravadas, "itens": dict(contagem),
        "minutos": round((time.time() - inicio) / 60, 1)})
    return 0


if __name__ == "__main__":
    raise SystemExit(principal())
