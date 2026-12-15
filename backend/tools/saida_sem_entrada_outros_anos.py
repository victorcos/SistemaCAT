"""Saída sem entrada: compras do mesmo código, na mesma filial, em outros anos da EFD.

Os itens "saída sem entrada" do de-para (filial + código que vendeu e não tem
compra no período do de-para) às vezes compraram o mesmo código **antes** da
janela da base, ou depois dela. Esta planilha traz essas compras, tiradas do C170
de entrada (as partes de `tools/c170_entradas_por_filial.py`, 2020 em diante),
lado a lado com a venda do item no de-para, e separa por semelhança da descrição:

* **Descrição aproximada** — a compra antiga parece ser do mesmo produto;
* **Descrição divergente** — o código foi reaproveitado, ou é outra medida.

É o leiaute da planilha "Saída sem entrada - compras do mesmo código em outros
anos" do projeto 1 (14/12/2026), com a coluna F "VALIDAÇÃO" que o analista
acrescentou para conferir — aqui ela vem vazia.

## A triagem

O script do projeto 1 não ficou guardado; as regras abaixo são as do Leia-me
dele, refeitas e conferidas contra a própria planilha: a aba sai igual em 1.357
das 1.359 linhas (os dois casos que divergem estão nos testes).

* A **semelhança** é a média de quanto das palavras de um texto aparece no
  outro, nos dois sentidos. Abreviação conta (HID = HIDRATANTE, TART dentro de
  ANTITARTARO), e a medida entra como palavra. Texto colado
  ("SHAMPOODOVE200ML...") é comparado letra a letra.
* **Medida** é número com g, kg, mg, ml, l ou m (5% de tolerância). Contagem
  (C/10, 10 UN) não é medida, mas multiplica: 8 G C/10 = 80 G.
* **Aproximada**: (a) semelhança >= 60%, sem medida diferente, NCM no mesmo
  capítulo; (b) 2+ palavras em comum, sem medida diferente, NCM no mesmo
  capítulo; (c) semelhança >= 45% com o mesmo NCM e a mesma 1ª palavra.
* O resto é **divergente**, com o motivo.

Uso:
    saida_sem_entrada_outros_anos.py <pasta de saída> --depara <série> --versao vNN
        --c170 <pasta das partes do C170> --janela AAAA-MM:AAAA-MM
        [--execucao <pasta da execução base>] [--inventario AAAA-MM-DD ...]
        [--origem <pasta das EFD> ...] [--rotulo-venda "jan-ago/2026"]
        [--item-provavel [--cat42-0200 <parquet do 0200 da CAT 42 transmitida>]
         [--familias <json>]]

Com `--item-provavel` a planilha sai com outro nome e ganha o EAN da venda e o da
compra, e duas abas com a compra que provavelmente é o item, mesmo com outro
código (`tools/item_provavel.py`).
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import itertools
import json
import os
import re
import time
import unicodedata
from collections import defaultdict

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import xlsxwriter

from cat.infraestrutura.sped.leitor import campos, codificacao_de
from cat.log import configurar, obter_log
from tools import c170_entradas_por_filial as c170

log = obter_log(__name__)

DEVOLUCOES_DE_VENDA = ("1202", "1411", "2202", "2411")
SITUACAO_ALVO = "saída sem entrada"
NOME = "Saída sem entrada - compras do mesmo código em outros anos ({versao}).xlsx"
NOME_COM_PROVAVEL = "Saída sem entrada - EAN das duas pontas e item provável ({versao}).xlsx"

# ---------------------------------------------------------------------------
# texto: medidas, semelhança e triagem
# ---------------------------------------------------------------------------
_UNIDADE = r"(KGS?|GRS?|G|MG|ML|LTS?|L|LITROS?|MTS?|M|CM|MM)"
_MEDIDA = re.compile(r"(?<!\d)(?<!\d[.,])(\d+(?:[.,]\d+)?)\s*" + _UNIDADE + r"(?![A-Z0-9])")
_CONTAGEM = re.compile(r"(?:C/|\bCX|\bLV|\bX)\s*(\d{1,3})(?!\d)|(?<!\d)(\d{1,3})\s*(?:UN|UND|UNID|X)(?![A-Z])")
_FATOR = {"KG": 1000, "KGS": 1000, "L": 1000, "LT": 1000, "LTS": 1000, "LITRO": 1000,
          "LITROS": 1000, "MG": 0.001}
_VAZIAS = {"DE", "DA", "DO", "DOS", "DAS", "COM", "SEM", "PARA", "E", "C", "S", "P", "EM", "NO",
           "NA", "UN", "UND", "UNID", "A", "O"}
_OUTRAS = re.compile(r"\s*\(\+\d+ outras?\)\s*$")


def normalizar(texto: str | None) -> str:
    """Maiúsculas, sem acento."""
    return unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode().upper()


def _medidas_detalhadas(texto: str | None) -> list[tuple[float, str, bool, float]]:
    """(valor na unidade menor, algarismos, tinha vírgula/ponto?, fator) de cada medida do texto."""
    saida = []
    for n, u in _MEDIDA.findall(normalizar(texto)):
        fator = _FATOR.get(u, 1)
        saida.append((float(n.replace(",", ".")) * fator, re.sub(r"[.,]", "", n), "," in n or "." in n, fator))
    return saida


def medidas(texto: str | None) -> list[float]:
    """Os números com unidade de peso, volume ou comprimento, na unidade menor."""
    return [m[0] for m in _medidas_detalhadas(texto)]


def _casam(a: tuple, b: tuple) -> bool:
    """Mesma medida (5%), ou o mesmo número com a vírgula perdida num dos lados (1,5L e 15L).

    O texto da CAT 42 transmitida vem sem pontuação: "SUCO 1,5L" vira "SUCO 15L".
    """
    if _mesma_medida(a[0], b[0]):
        return True
    return a[1] == b[1] and a[3] == b[3] and a[2] != b[2]


def _contagens(texto: str) -> list[int]:
    return [n for a, b in _CONTAGEM.findall(normalizar(texto)) if (n := int(a or b)) > 1]


def _mesma_medida(x: float, y: float) -> bool:
    return abs(x - y) <= 0.05 * max(x, y)


def comparar_medidas(a: str, b: str) -> str:
    """'iguais', 'diferentes' ou '—' (um dos lados não tem medida)."""
    da, db = _medidas_detalhadas(a), _medidas_detalhadas(b)
    if not da or not db:
        return "—"
    if any(_casam(x, y) for x, y in itertools.product(da, db)):
        return "iguais"
    ma, mb = [x[0] for x in da], [x[0] for x in db]
    for lado, outro, texto in ((ma, mb, a), (mb, ma, b)):
        for n in _contagens(texto):
            if any(_mesma_medida(x * n, y) for x in lado for y in outro):
                return "iguais"
    return "diferentes"


def palavras(texto: str | None, com_medidas: bool = True) -> list[str]:
    """As palavras que contam (sem preposição, sem número solto) e as medidas, como '#480|480|0|1'."""
    n = normalizar(texto)
    extras = ([f"#{v:g}|{d}|{int(sep)}|{f:g}" for v, d, sep, f in _medidas_detalhadas(texto)]
              if com_medidas else [])
    n = _MEDIDA.sub(" ", n)
    ditas = [x for x in re.findall(r"[A-Z0-9]+", n) if x.isalpha() and x not in _VAZIAS and len(x) >= 2]
    return ditas + extras


def casa(a: str, b: str) -> float:
    """Quanto uma palavra vale como a outra: igual, abreviação, ou parecida."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a[0] == "#" or b[0] == "#":
        if not (a[0] == b[0] == "#"):
            return 0.0
        x, y = a[1:].split("|"), b[1:].split("|")
        return 1.0 if _casam((float(x[0]), x[1], x[2] == "1", float(x[3])),
                             (float(y[0]), y[1], y[2] == "1", float(y[3]))) else 0.0
    curta, longa = (a, b) if len(a) <= len(b) else (b, a)
    if len(curta) >= 2 and longa.startswith(curta):
        return 1.0
    if len(curta) >= 4 and curta in longa:
        return 1.0
    if len(curta) >= 3 and curta[0] == longa[0]:
        resto = iter(longa)
        if all(letra in resto for letra in curta):      # FGO em FRANGO
            return 0.8
    r = difflib.SequenceMatcher(None, a, b).ratio()
    return r if r >= 0.8 else 0.0


def _cobre(a: list[str], b: list[str]) -> float:
    return sum(max((casa(x, y) for y in b), default=0.0) for x in a) / len(a) if a else 0.0


def _colado(texto: str) -> bool:
    return any(len(x) >= 16 for x in re.findall(r"[A-Z0-9]+", normalizar(texto)))


def semelhanca(a: str, b: str) -> float:
    """De 0 a 1: as palavras de um no outro, nos dois sentidos; texto colado, letra a letra."""
    pa_, pb = palavras(a), palavras(b)
    s = (_cobre(pa_, pb) + _cobre(pb, pa_)) / 2
    if _colado(a) or _colado(b):
        x = re.sub(r"[^A-Z0-9]", "", normalizar(a))
        y = re.sub(r"[^A-Z0-9]", "", normalizar(b))
        s = max(s, difflib.SequenceMatcher(None, x, y).ratio())
    return round(s, 3)


def palavras_em_comum(a: str, b: str) -> int:
    """Palavras de 3+ letras (marca, produto, sabor) que os dois textos têm, abreviação conta."""
    pa_ = [x for x in palavras(a, False) if len(x) >= 3]
    pb = [x for x in palavras(b, False) if len(x) >= 3]
    usadas: set[int] = set()
    n = 0
    for x in pa_:
        for j, y in enumerate(pb):
            if j not in usadas and casa(x, y) >= 0.8:
                usadas.add(j)
                n += 1
                break
    return n


def triar(compra: str, textos_de_venda: list[str], ncm_compra: str | None,
          ncm_venda: str | None) -> dict:
    """Compara a descrição da compra com todos os textos de venda e diz a aba e o porquê."""
    candidatos = [t for t in dict.fromkeys(_OUTRAS.sub("", t or "").strip() for t in textos_de_venda) if t]
    if not candidatos:
        return {"semelhanca": None, "texto": None, "ncm_igual": "—", "medidas": "—",
                "aproximada": False, "motivo": "sem texto de venda para comparar"}
    s, texto = max((semelhanca(compra, t), t) for t in candidatos)
    med = comparar_medidas(compra, texto)
    ncm_a, ncm_b = (ncm_compra or "").strip(), (ncm_venda or "").strip()
    mesmo_ncm = bool(ncm_a) and ncm_a == ncm_b
    capitulo = bool(ncm_a) and bool(ncm_b) and ncm_a[:2] == ncm_b[:2]
    ncm_igual = "sim" if mesmo_ncm else "mesmo capítulo" if capitulo else "não" if ncm_a and ncm_b else "—"
    primeira_a = (palavras(compra, False) or [""])[0]
    primeira_b = (palavras(texto, False) or [""])[0]
    mesma_primeira = bool(primeira_a) and casa(primeira_a, primeira_b) >= 0.8
    comuns = palavras_em_comum(compra, texto)
    ncm_txt = "mesmo NCM" if mesmo_ncm else "NCM do mesmo capítulo"
    if s >= 0.6 and med != "diferentes" and capitulo:
        return {"semelhanca": s, "texto": texto, "ncm_igual": ncm_igual, "medidas": med,
                "aproximada": True, "motivo": f"descrição parecida e {ncm_txt}"}
    if comuns >= 2 and med != "diferentes" and capitulo:
        medida_txt = " e mesma medida" if med == "iguais" else ""
        return {"semelhanca": s, "texto": texto, "ncm_igual": ncm_igual, "medidas": med,
                "aproximada": True,
                "motivo": f"escrita diferente, mas {comuns} palavras em comum (marca/produto){medida_txt} e {ncm_txt}"}
    if s >= 0.45 and mesmo_ncm and mesma_primeira and med != "diferentes":
        return {"semelhanca": s, "texto": texto, "ncm_igual": ncm_igual, "medidas": med, "aproximada": True,
                "motivo": "descrição parcialmente parecida, mesmo NCM e mesmo tipo de produto (confira a marca)"}
    if med == "diferentes":
        motivo = "mesmo produto com OUTRA MEDIDA/tamanho" if s >= 0.6 else "outra medida e descrição diferente"
    elif s >= 0.6 and not capitulo:
        motivo = "descrição parecida, mas NCM de outro capítulo"
    else:
        motivo = "produto diferente"
    return {"semelhanca": s, "texto": texto, "ncm_igual": ncm_igual, "medidas": med,
            "aproximada": False, "motivo": motivo}


# ---------------------------------------------------------------------------
# fontes
# ---------------------------------------------------------------------------
T_FILIAL, T_COD, T_SIT, T_EAN = "CNPJ da filial", "COD_ITEM", "Situação do item", "EAN"
T_VENDA = {
    "descricao": "DESCRIÇÃO NA SAÍDA (como saiu na venda: cupom / NF-e)",
    "ncm": "SAÍDA - NCM", "cfops": "SAÍDA - CFOPs", "qtd": "SAÍDA - Quantidade",
    "unid": "SAÍDA - Unidade", "valor": "SAÍDA - Valor Total", "preco": "SAÍDA - Valor Unitário Médio",
}


def itens_da_situacao(pasta_da_serie: str, versao: str, situacao: str, campos_do_lado: dict[str, str],
                      lado: str) -> tuple[list[dict], dict[tuple[str, str], list[str]]]:
    """As linhas do estado do de-para cuja situação contém `situacao`, e os textos do `lado` de cada uma.

    Os textos são a descrição do próprio lado (`campos_do_lado["descricao"]`) e os
    da aba "Outras descrições" com o mesmo Lado ('venda' ou 'compra').
    """
    pasta = os.path.join(pasta_da_serie, versao)
    with open(os.path.join(pasta, "meta.json"), encoding="utf-8") as f:
        meta = json.load(f)
    ids = {c["titulo"]: c["id"] for c in meta["colunas"]}
    pedidos = {"cnpj": T_FILIAL, "cod": T_COD, "situacao": T_SIT, "ean": T_EAN, **campos_do_lado}
    faltando = [t for t in pedidos.values() if t not in ids]
    if faltando:
        raise SystemExit(f"o estado {versao} não tem as colunas {faltando}")
    dados = pq.read_table(os.path.join(pasta, "dados.parquet"),
                          columns=[ids[t] for t in pedidos.values()]).to_pylist()
    itens = []
    for linha in dados:
        item = {k: linha[ids[t]] for k, t in pedidos.items()}
        if situacao in str(item["situacao"] or ""):
            item["cnpj"], item["cod"] = str(item["cnpj"]), str(item["cod"])
            itens.append(item)
    textos: dict[tuple[str, str], list[str]] = defaultdict(list)
    for it in itens:
        if it["descricao"]:
            textos[(it["cnpj"], it["cod"])].append(str(it["descricao"]))
    # os outros textos do mesmo lado e do mesmo código, da aba "Outras descrições"
    alvo = {(it["cnpj"], it["cod"]) for it in itens}
    for aba in meta["abas"]:
        if aba["nome"] != "Outras descrições":
            continue
        cab = aba["cabecalho"]
        if not {"CNPJ da filial", "COD_ITEM", "Lado", "Texto"} <= set(cab):
            log.warning("aba Outras descrições com outro leiaute: textos extras não usados",
                        extra={"cabecalho": cab})
            continue
        pos = {t: f"a{cab.index(t):02d}" for t in ("CNPJ da filial", "COD_ITEM", "Lado", "Texto")}
        for r in pq.read_table(os.path.join(pasta, aba["arquivo"])).to_pylist():
            chave = (str(r[pos["CNPJ da filial"]]), str(r[pos["COD_ITEM"]]))
            if chave in alvo and str(r[pos["Lado"]] or "").lower() == lado and r[pos["Texto"]]:
                textos[chave].append(str(r[pos["Texto"]]))
    log.info("itens lidos do de-para",
             extra={"versao": versao, "situacao": situacao, "itens": len(itens), "linhas_da_aba_dados": len(dados),
                    f"com_textos_de_{lado}": sum(1 for v in textos.values() if v)})
    return itens, textos


def itens_sem_entrada(pasta_da_serie: str, versao: str) -> tuple[list[dict], dict[tuple[str, str], list[str]]]:
    """As linhas 'saída sem entrada' do estado do de-para e os textos de venda de cada uma."""
    return itens_da_situacao(pasta_da_serie, versao, SITUACAO_ALVO, T_VENDA, "venda")


def cadastro_da_base(execucao: str | None) -> dict[tuple[str, str], str]:
    """O 0200 da própria filial na base do de-para (`relatorio_v5.duckdb`, tabela `cad`)."""
    if not execucao:
        return {}
    caminho = os.path.join(execucao, "relatorio_v5.duckdb")
    if not os.path.isfile(caminho):
        log.warning("base da execução sem relatorio_v5.duckdb: coluna do 0200 fica vazia",
                    extra={"execucao": execucao})
        return {}
    con = duckdb.connect(caminho, read_only=True)
    try:
        return {(str(c), str(k)): d for c, k, d in con.execute("SELECT cnpj, codigo, descricao FROM cad").fetchall()}
    finally:
        con.close()


def partes_do_c170(pasta_partes: str) -> tuple[list[dict], dict[str, str]]:
    """As partes do C170 de entrada, uma EFD por filial e competência, e o nome de cada loja."""
    leituras = []
    for nome in os.listdir(pasta_partes):
        if nome.endswith(".parquet.json"):
            with open(os.path.join(pasta_partes, nome), encoding="utf-8") as f:
                leituras.append(c170.Leitura(**json.load(f)))
    escolhidas, descartadas = c170.escolher_versoes(leituras)
    fantasia: dict[str, str] = {}
    for x in sorted(escolhidas, key=lambda x: x.competencia):
        fantasia[x.cnpj] = x.fantasia or x.nome or x.cnpj
    partes = [{"caminho": os.path.join(pasta_partes, x.parte).replace("\\", "/"), "cnpj": x.cnpj,
               "competencia": x.competencia} for x in escolhidas]
    log.info("partes do C170 escolhidas", extra={"partes": len(partes), "descartadas": len(descartadas),
                                                 "filiais": len(fantasia)})
    return partes, fantasia


def _num(coluna: str) -> str:
    return f"TRY_CAST(replace(nullif(trim({coluna}), ''), ',', '.') AS DOUBLE)"


def compras_em_outros_anos(partes: list[dict], chaves: set[tuple[str, str]], janela_de: str,
                           janela_ate: str, rascunho: str) -> tuple[list[dict], dict]:
    """As compras dos códigos-alvo fora da janela, agrupadas por filial + código + descrição."""
    con = duckdb.connect()
    con.execute(f"SET temp_directory = '{rascunho.replace(chr(39), chr(39) * 2)}'")
    con.execute("SET memory_limit = '2GB'")
    con.execute("CREATE TEMP TABLE arq (arquivo VARCHAR, cnpj VARCHAR, comp VARCHAR)")
    con.executemany("INSERT INTO arq VALUES (?, ?, ?)",
                    [(p["caminho"], p["cnpj"], p["competencia"]) for p in partes])
    con.execute("CREATE TEMP TABLE alvo (cnpj VARCHAR, cod VARCHAR)")
    con.executemany("INSERT INTO alvo VALUES (?, ?)", sorted(chaves))
    lista = ", ".join("'" + p["caminho"].replace("'", "''") + "'" for p in partes)
    con.execute(f"""
        CREATE TEMP VIEW todas AS
        SELECT a.cnpj, a.comp, p.* EXCLUDE (filename)
        FROM read_parquet([{lista}], filename = true) p
        JOIN arq a ON a.arquivo = replace(p.filename, '\\', '/')""")
    gerais = con.execute(f"""
        SELECT count(*), count(*) FILTER (WHERE {_num('VL_ICMS_ST')} > 0), min(comp), max(comp)
        FROM todas""").fetchone()
    con.execute(f"""
        CREATE TEMP TABLE c AS
        SELECT t.cnpj, t.comp, t.COD_ITEM AS cod,
               coalesce(nullif(trim(t.DESCR_COMPL), ''), t.DESCR_ITEM) AS descr,
               upper(trim(regexp_replace(coalesce(nullif(trim(t.DESCR_COMPL), ''), t.DESCR_ITEM, ''),
                                         '\\s+', ' ', 'g'))) AS chave,
               t.DESCR_ITEM, t.NCM, t.COD_BARRA, t.CFOP, t.CST_ICMS, t.UNID, t.CNPJ_CPF_FORN AS forn,
               {_num('t.QTD')} AS qtd, {_num('t.VL_ITEM')} AS vl,
               coalesce(TRY_STRPTIME(nullif(t.DT_E_S, ''), '%d%m%Y'),
                        TRY_STRPTIME(nullif(t.DT_DOC, ''), '%d%m%Y'))::DATE AS dt,
               coalesce(nullif(t.CHV_NFE, ''), t.COD_PART || '|' || t.SER || '|' || t.NUM_DOC) AS nf,
               lpad(coalesce(t.LINHA, '0'), 10, '0') AS linha
        FROM todas t JOIN alvo ON alvo.cnpj = t.cnpj AND alvo.cod = t.COD_ITEM
        WHERE (t.comp < '{janela_de}' OR t.comp > '{janela_ate}')
          AND coalesce(t.CFOP, '') NOT IN {DEVOLUCOES_DE_VENDA}""")
    linhas = con.execute(f"""
        WITH forn AS (
            SELECT cnpj, cod, chave, forn, sum(vl) AS v FROM c GROUP BY ALL),
        principal AS (
            SELECT cnpj, cod, chave, arg_max(forn, v) AS forn, count(DISTINCT forn) AS n_forn
            FROM forn GROUP BY ALL)
        SELECT c.cnpj, c.cod, c.chave,
               arg_max(c.descr, c.vl) AS descr,
               arg_max(c.DESCR_ITEM, strftime(c.dt, '%Y%m%d') || c.linha) AS d0200,
               arg_max(c.NCM, strftime(c.dt, '%Y%m%d') || c.linha) AS ncm,
               string_agg(DISTINCT c.CFOP, ', ' ORDER BY c.CFOP) AS cfops,
               bool_or(c.comp < '{janela_de}') AS antes, bool_or(c.comp > '{janela_ate}') AS depois,
               string_agg(DISTINCT substr(c.comp, 1, 4), ', ' ORDER BY substr(c.comp, 1, 4)) AS anos,
               min(c.dt) AS primeira, max(c.dt) AS ultima, count(DISTINCT c.nf) AS nfs,
               any_value(p.forn) AS forn, any_value(p.n_forn) AS n_forn,
               sum(c.qtd) AS qtd, string_agg(DISTINCT c.UNID, ', ' ORDER BY c.UNID) AS unid,
               sum(c.vl) AS valor, string_agg(DISTINCT c.CST_ICMS, ', ' ORDER BY c.CST_ICMS) AS csts,
               arg_max(c.COD_BARRA, strftime(c.dt, '%Y%m%d') || c.linha)
                   FILTER (WHERE nullif(trim(c.COD_BARRA), '') IS NOT NULL) AS ean
        FROM c JOIN principal p USING (cnpj, cod, chave)
        GROUP BY c.cnpj, c.cod, c.chave""").fetchall()
    nomes = ("cnpj", "cod", "chave", "descr", "d0200", "ncm", "cfops", "antes", "depois", "anos",
             "primeira", "ultima", "nfs", "forn", "n_forn", "qtd", "unid", "valor", "csts", "ean")
    compras = [dict(zip(nomes, r)) for r in linhas]
    resumo = {"itens_c170": gerais[0], "itens_com_icms_st": gerais[1], "de": gerais[2], "ate": gerais[3],
              "linhas_de_compra": con.execute("SELECT count(*) FROM c").fetchone()[0]}
    con.close()
    log.info("compras em outros anos apuradas", extra={"grupos": len(compras), **resumo})
    return compras, resumo


def _competencias_seguintes(data: dt.date, quantas: int = 3) -> list[str]:
    ano, mes = data.year, data.month
    saida = []
    for _ in range(quantas):
        mes += 1
        if mes > 12:
            ano, mes = ano + 1, 1
        saida.append(f"{ano}-{mes:02d}")
    return saida


def inventarios(origens: list[str], datas: list[dt.date]) -> tuple[dict, dict, list[str]]:
    """Quantidade no bloco H (H005 motivo 01) de cada data, por filial e código.

    O inventário de 31/12 sai na EFD de fevereiro, às vezes na de janeiro ou
    março: lê os três meses seguintes e fica com o primeiro que tiver o H005 da
    data. Soma as linhas de propriedade do informante (IND_PROP 0 e 1). Devolve
    também as filiais que declararam o inventário zerado (H005 sem nenhum H010).
    """
    if not origens or not datas:
        return {}, {}, []
    arquivos = c170.achar_arquivos(origens)
    alvo = {c: d for d in datas for c in _competencias_seguintes(d)}
    por_mes: dict[tuple[str, str], list] = defaultdict(list)
    for a in arquivos:
        m = re.match(r"(\d{14})-[^-]*-(\d{4})(\d{2})\d{2}-\d{8}-(\d)-", a.nome)
        if m and f"{m.group(2)}-{m.group(3)}" in alvo:
            por_mes[(m.group(1), f"{m.group(2)}-{m.group(3)}")].append((m.group(4) == "1", a.modificado, a))
    quantidade: dict[tuple[str, dt.date, str], float] = defaultdict(float)
    achado: dict[tuple[str, dt.date], str] = {}
    zerados: list[str] = []
    lidos = 0
    for (cnpj, comp), candidatos in sorted(por_mes.items()):
        if all((cnpj, d) in achado for d in datas if comp in _competencias_seguintes(d)):
            continue                                    # o inventário já saiu num mês anterior
        arquivo = max(candidatos, key=lambda x: (x[0], x[1]))[2]
        lidos += 1
        codificacao = codificacao_de(arquivo.caminho)
        inv_data = inv_motivo = None
        lidas: dict[tuple[dt.date, str], float] = defaultdict(float)
        declarados: set[dt.date] = set()
        with open(arquivo.caminho, "rb", buffering=8 * 1024 * 1024) as f:
            for bruta in f:
                if bruta.startswith(b"|H005|"):
                    c = campos(bruta.decode(codificacao, errors="replace"))
                    try:
                        inv_data = dt.datetime.strptime(c[1], "%d%m%Y").date()
                    except (ValueError, IndexError):
                        inv_data = None
                    inv_motivo = c[3] if len(c) > 3 else ""
                    if inv_motivo == "01" and inv_data in datas and (cnpj, inv_data) not in achado:
                        declarados.add(inv_data)
                elif bruta.startswith(b"|H010|"):
                    if inv_motivo != "01" or inv_data not in datas or (cnpj, inv_data) in achado:
                        continue
                    c = campos(bruta.decode(codificacao, errors="replace"))
                    if len(c) > 6 and c[6] not in ("0", "1"):
                        continue
                    try:
                        lidas[(inv_data, c[1])] += float(c[3].replace(",", "."))
                    except (ValueError, IndexError):
                        log.warning("H010 com quantidade ilegível", extra={"arquivo": arquivo.nome,
                                                                          "linha": bruta[:80].decode(codificacao, "replace")})
                elif bruta.startswith((b"|K001|", b"|1001|", b"|9999|")):
                    break
        for (d, cod), q in lidas.items():
            quantidade[(cnpj, d, cod)] += q
        for d in declarados:
            achado[(cnpj, d)] = arquivo.nome
            if not any(x == d for x, _ in lidas):
                zerados.append(f"{cnpj}|{d}")
    log.info("bloco H lido", extra={"datas": [str(d) for d in datas], "arquivos_lidos": lidos,
                                    "filiais_com_inventario": {str(d): sum(1 for k in achado if k[1] == d)
                                                               for d in datas},
                                    "inventario_zerado": zerados})
    return dict(quantidade), {f"{c}|{d}": n for (c, d), n in achado.items()}, zerados


# ---------------------------------------------------------------------------
# planilha
# ---------------------------------------------------------------------------
def cabecalho(versao: str, rotulo_venda: str, datas: list[dt.date]) -> list[str]:
    d1, d2 = (list(datas) + [None, None])[:2]
    return [
        "CNPJ da filial", "Filial", "COD_ITEM", f"Situação na {versao}", "EAN (cadastro)", "VALIDAÇÃO",
        "Descrição da compra (C170, a de maior valor)", "Descrição no cadastro 0200 da época",
        "NCM da compra (0200 da época)", "CFOPs da compra", "Período da compra", "Anos", "1ª entrada",
        "Última entrada", "Nº NFs", "Fornecedor principal (CNPJ)", "Qtd comprada", "Unid. da compra",
        "VALOR DE COMPRA (R$)", "CST ICMS da compra (060 = ST retido antes)", "Custo médio unit. (R$)",
        f"Descrição de venda (coluna E da {versao})", "Descrição no cadastro 0200 de 2026", "NCM de venda",
        "CFOPs de venda", f"Qtd vendida {rotulo_venda}", "Unid. de venda", "VALOR DE VENDA (R$)",
        "Preço médio unit. (R$)", "Semelhança da descrição", "Texto de venda mais parecido", "NCM igual?",
        "Medidas (números da descrição)", "Por que caiu nesta aba", "Preço de venda ÷ custo de compra",
        f"Bloco H {d1:%d/%m/%Y} (qtd)" if d1 else "Bloco H (qtd)",
        f"Bloco H {d2:%d/%m/%Y} (qtd)" if d2 else "Bloco H (qtd) ",
    ]


# grupo de cada coluna (cor do cabeçalho) e largura, como no projeto 1 com a F do analista
_GRUPOS = [("#D9D9D9", 0, 4), ("#FFFF00", 5, 5), ("#E2EFDA", 6, 20), ("#FCE4D6", 21, 28), ("#DDEBF7", 29, 36)]
_LARGURAS = [16.7, 26.7, 10.7, 28.7, 15.7, 12.1, 40.7, 34.7, 12.7, 14.7, 18.7, 14.7, 11.7, 11.7, 7.7, 18.7,
             11.7, 9.7, 14.7, 12.7, 11.7, 40.7, 34.7, 11.7, 12.7, 11.7, 8.7, 14.7, 11.7, 10.7, 34.7, 10.7,
             11.7, 34.7, 10.7, 11.7, 11.7]
_FORMATOS = {12: 14, 13: 14, 16: "#,##0.000", 18: "#,##0.00", 20: "#,##0.00", 25: "#,##0.000",
             27: "#,##0.00", 28: "#,##0.00", 29: "0%", 34: "0.00", 35: "#,##0.000", 36: "#,##0.000"}
TITULO_APROXIMADA = ("Compras antigas do MESMO produto: o código vendido em {ano} já entrou nesta filial "
                     "{fora}, com descrição parecida.")
TITULO_DIVERGENTE = ("Compras antigas de OUTRO produto (ou outra medida) com o mesmo código: o código foi "
                     "reaproveitado — a compra antiga não é do item vendido em {ano}.")


def _gravar_aba(livro, nome: str, titulo: str, cab: list[str], linhas: list[list],
                grupos: list | None = None, larguras: list | None = None, formatos_num: dict | None = None) -> None:
    """Uma aba no leiaute do projeto 1: título, faixa ITEM, cabeçalho colorido por grupo, filtro."""
    grupos, larguras = grupos or _GRUPOS, larguras or _LARGURAS
    formatos_num = _FORMATOS if formatos_num is None else formatos_num
    aba = livro.add_worksheet(nome)
    negrito = livro.add_format({"bold": True})
    aba.write(0, 0, titulo, negrito)
    aba.merge_range(1, 0, 1, 4, "ITEM", livro.add_format({"bold": True, "bg_color": "#D9D9D9",
                                                           "align": "center"}))
    for cor, de, ate in grupos:
        f = livro.add_format({"bold": True, "bg_color": cor, "text_wrap": True, "valign": "top"})
        for c in range(de, ate + 1):
            aba.write(2, c, cab[c], f)
    for c, largura in enumerate(larguras):
        aba.set_column(c, c, largura)
    formatos = {c: livro.add_format({"num_format": f}) for c, f in formatos_num.items()}
    for i, linha in enumerate(linhas, start=3):
        for c, valor in enumerate(linha):
            if valor is None or valor == "":
                continue
            if isinstance(valor, (dt.date, dt.datetime)):
                d = valor if isinstance(valor, dt.datetime) else dt.datetime(valor.year, valor.month, valor.day)
                aba.write_datetime(i, c, d, formatos.get(c))
            elif isinstance(valor, (int, float)) and not isinstance(valor, bool):
                aba.write_number(i, c, valor, formatos.get(c))
            else:
                aba.write_string(i, c, str(valor))
    aba.freeze_panes(3, 3)
    aba.autofilter(2, 0, max(2, 2 + len(linhas)), len(cab) - 1)


def _rotulo_mes(comp: str) -> str:
    meses = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]
    return f"{meses[int(comp[5:7]) - 1]}/{comp[:4]}"


def periodo_da_compra(antes: bool, depois: bool, janela_de: str, janela_ate: str) -> str:
    inicio = f"antes de {janela_de[:4]}" if janela_de.endswith("-01") else f"antes de {_rotulo_mes(janela_de)}"
    fim = f"depois de {_rotulo_mes(janela_ate)}"
    return " e ".join(x for x, ok in ((inicio, antes), (fim, depois)) if ok)


def montar_linhas(itens: list[dict], textos: dict, cadastro: dict, compras: list[dict], fantasia: dict,
                  inventario: dict, datas: list[dt.date], janela_de: str, janela_ate: str,
                  versao: str, eans_de=None) -> tuple[list[list], list[list], dict]:
    """As linhas das duas abas e os totais.

    `eans_de(filial + código, compra)` devolve as colunas de EAN do fim da linha (`--item-provavel`).
    """
    por_item = {(it["cnpj"], it["cod"]): it for it in itens}
    aproximadas, divergentes = [], []
    itens_a, itens_d = set(), set()
    for g in compras:
        chave = (g["cnpj"], g["cod"])
        it = por_item[chave]
        cad = cadastro.get(chave)
        t = triar(g["descr"] or "", textos.get(chave, []) + ([cad] if cad else []), g["ncm"], it["ncm"])
        custo = g["valor"] / g["qtd"] if g["qtd"] else None
        preco = it["preco"]
        forn = (f"{g['forn']} (+{g['n_forn'] - 1})" if g["n_forn"] and g["n_forn"] > 1 else g["forn"])
        linha = [
            g["cnpj"], fantasia.get(g["cnpj"], ""), g["cod"], it["situacao"], it["ean"], None,
            g["descr"], g["d0200"], g["ncm"], g["cfops"],
            periodo_da_compra(g["antes"], g["depois"], janela_de, janela_ate), g["anos"],
            g["primeira"], g["ultima"], g["nfs"], forn, g["qtd"], g["unid"], g["valor"], g["csts"], custo,
            it["descricao"], cad, it["ncm"], it["cfops"], it["qtd"], it["unid"], it["valor"], preco,
            t["semelhanca"], t["texto"], t["ncm_igual"], t["medidas"], t["motivo"],
            (preco / custo) if preco and custo else None,
            *[inventario.get((g["cnpj"], d, g["cod"])) for d in datas[:2]],
        ]
        linha += [None] * (37 - len(linha))
        if eans_de:
            linha += eans_de(chave, g)
        (aproximadas if t["aproximada"] else divergentes).append(linha)
        (itens_a if t["aproximada"] else itens_d).add(chave)

    def ordem(r):
        return (r[0], -(r[27] or 0), r[2], -(r[18] or 0))

    aproximadas.sort(key=ordem)
    divergentes.sort(key=ordem)

    def venda(chaves):
        return sum(por_item[c]["valor"] or 0 for c in chaves)

    com_compra = itens_a | itens_d
    totais = {
        "itens_alvo": len(itens),
        "aproximada": {"linhas": len(aproximadas), "itens": len(itens_a),
                       "compras": round(sum(r[18] or 0 for r in aproximadas), 2), "venda": round(venda(itens_a), 2)},
        "divergente": {"linhas": len(divergentes), "itens": len(itens_d),
                       "compras": round(sum(r[18] or 0 for r in divergentes), 2), "venda": round(venda(itens_d), 2)},
        "nas_duas": len(itens_a & itens_d),
        "sem_compra_em_outros_anos": len(set(por_item) - com_compra),
    }
    return aproximadas, divergentes, totais


def _moeda(x: float) -> str:
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _milhar(x: int) -> str:
    return f"{x:,}".replace(",", ".")


def leia_me(versao: str, totais: dict, janela_de: str, janela_ate: str, periodo_base: str,
            fora: str, resumo_c170: dict, datas: list[dt.date], abertura: str | None,
            achados: dict | None = None, zerados: list[str] | None = None,
            nomes: dict[str, str] | None = None) -> list[tuple[str, bool]]:
    achados, zerados, nomes = achados or {}, zerados or [], nomes or {}
    a, d = totais["aproximada"], totais["divergente"]
    datas_txt = " e ".join(f"{x:%d/%m/%Y}" for x in datas[:2]) or "—"
    texto = [
        (f"O QUE É (gerado em {time.strftime('%d/%m/%Y %H:%M')})", True),
        (f"  Os itens 'saída sem entrada' da {versao} ({_milhar(totais['itens_alvo'])} filial + código) não têm "
         f"compra no período do de-para ({periodo_base}).", False),
        (f"  Aqui estão as compras do MESMO código, na MESMA filial, nos outros anos que a EFD tem: {fora}.", False),
        ("  Fonte: EFD C170 de entrada, a mesma base do C170 de entradas por filial. Devolução de venda", False),
        (f"  (CFOP {'/'.join(DEVOLUCOES_DE_VENDA)}) ficou fora: não é compra.", False),
        (f"  ICMS-ST: a EFD C170 de entrada quase não informa o ST ({_milhar(resumo_c170['itens_com_icms_st'])} "
         f"itens com VL_ICMS_ST, de {_milhar(resumo_c170['itens_c170'])}, {resumo_c170['de']} a "
         f"{resumo_c170['ate']}); o retido está no XML", False),
        ("  do fornecedor, que a base não tem para esses anos. Por isso a planilha traz o CST da compra: "
         "060 = ICMS cobrado antes por ST.", False),
        ("", False),
        ("  Uma linha por filial + código + descrição da compra. Um item que entrou com dois textos diferentes "
         "aparece em duas linhas (e pode", False),
        ("  estar nas duas abas). As colunas de VENDA se repetem em cada linha do item — para somar a venda, "
         "conte cada filial + código uma vez.", False),
        ("  A coluna F (VALIDAÇÃO) vem vazia, para a conferência.", False),
        ("  'Descrição no cadastro 0200 da época' e o NCM da compra são os do 0200 da EFD da compra mais "
         "recente da linha;", False),
        ("  'Descrição no cadastro 0200 de 2026' é o 0200 da própria filial na base do de-para (vazio se a "
         "filial não tem o código no 0200).", False),
        ("", False),
        ("COMO SEPAROU", True),
        (f"  'Semelhança' compara a descrição da compra com TODOS os textos de venda do item (coluna E da "
         f"{versao}, os outros textos do relatório do ERP e o", False),
        ("  cadastro 0200 da base) e fica com o mais parecido. Abreviação conta (LING = LINGUICA, "
         "HID = HIDRATANTE, TART dentro de ANTITARTARO).", False),
        ("  APROXIMADA: (a) semelhança >= 60%, sem medida diferente e NCM no mesmo capítulo; (b) escrita "
         "diferente mas 2+ palavras em comum", False),
        ("  (marca, sabor...) sem medida diferente e NCM no mesmo capítulo; ou (c) semelhança >= 45% com o "
         "MESMO NCM e a mesma 1ª palavra (aqui confira a marca).", False),
        ("  'Medida' = número com g, kg, mg, ml, l ou m (tolerância de 5%: 74,3 g = 75 g); contagem (C/10, "
         "10 UN) não é medida, mas multiplica (8 G C/10 = 80 G).", False),
        ("  DIVERGENTE: o resto. 'Por que caiu nesta aba' diz o motivo — inclusive 'mesmo produto com OUTRA "
         "MEDIDA' (ex.: 900 ml x 500 ml).", False),
        ("  É uma triagem automática: confira a coluna 'Semelhança' perto de 45-70%. As regras são as da "
         "planilha de referência (14/12/2026),", False),
        ("  refeitas e conferidas contra ela: a aba sai igual em 1.357 das 1.359 linhas.", False),
        ("", False),
        ("TOTAIS", True),
        (f"  Aproximada: {_milhar(a['linhas'])} linhas, {_milhar(a['itens'])} itens | compras antigas R$ "
         f"{_moeda(a['compras'])} | venda desses itens R$ {_moeda(a['venda'])}", False),
        (f"  Divergente: {_milhar(d['linhas'])} linhas, {_milhar(d['itens'])} itens | compras antigas R$ "
         f"{_moeda(d['compras'])} | venda desses itens R$ {_moeda(d['venda'])}", False),
        (f"  Itens nas duas abas (entraram com um texto parecido e outro diferente): {_milhar(totais['nas_duas'])}",
         False),
        (f"  Itens 'saída sem entrada' sem nenhuma compra do mesmo código na filial em outros anos: "
         f"{_milhar(totais['sem_compra_em_outros_anos'])} (não aparecem aqui).", False),
        ("", False),
        ("PARA PESAR NA CAT", True),
        ("  Compra antiga só cobre a venda do ano se a mercadoria ainda estava no estoque no começo dele. "
         "As duas últimas colunas trazem o", False),
        (f"  bloco H (motivo 01) de {datas_txt}. Vazio = o código não estava no inventário da filial.", False),
    ]
    for d in datas[:2]:
        com = sorted(k.split("|")[0] for k in achados if k.endswith(f"|{d}"))
        zer = sorted(nomes.get(c, c) for c in (k.split("|")[0] for k in zerados if k.endswith(f"|{d}")))
        texto.append((f"  Inventário de {d:%d/%m/%Y}: achado em {_milhar(len(com))} filiais"
                      + (f", {_milhar(len(zer))} delas com o inventário zerado (H005 sem item): "
                         + ", ".join(zer) if zer else "") + ".", False))
    if abertura:
        texto.append((f"  {abertura}", False))
    return texto


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("destino", help="pasta onde a planilha é gravada")
    parser.add_argument("--depara", required=True, help="pasta da série de de-para (com vNN/)")
    parser.add_argument("--versao", required=True)
    parser.add_argument("--c170", required=True, help="pasta das partes de tools/c170_entradas_por_filial.py")
    parser.add_argument("--janela", required=True,
                        help="AAAA-MM:AAAA-MM — compras de dentro dela já estão no de-para e ficam fora")
    parser.add_argument("--periodo-base", default="",
                        help="texto do período do de-para para o Leia-me, p.ex. 'out/2025-ago/2026, mais ...'")
    parser.add_argument("--execucao", help="pasta da execução base (relatorio_v5.duckdb, tabela cad)")
    parser.add_argument("--inventario", action="append", default=[], help="data do bloco H, AAAA-MM-DD")
    parser.add_argument("--origem", action="append", default=[], help="pasta das EFD (para o bloco H)")
    parser.add_argument("--rotulo-venda", default="no período", help="p.ex. 'jan-ago/2026'")
    parser.add_argument("--abertura", help="frase final do Leia-me sobre a abertura da Ficha 3")
    parser.add_argument("--item-provavel", action="store_true",
                        help="traz o EAN das duas pontas e a compra que provavelmente é o item (exige --execucao)")
    parser.add_argument("--cat42-0200", help="parquet do 0200 da CAT 42 transmitida: mais uma fonte de EAN da venda")
    parser.add_argument("--familias", help="JSON dos itens comprados em vários códigos e vendidos num só")
    args = parser.parse_args(argv)
    if args.item_provavel and not args.execucao:
        parser.error("--item-provavel precisa de --execucao")
    configurar()
    inicio = time.time()
    janela_de, janela_ate = args.janela.split(":")
    datas = [dt.date.fromisoformat(x) for x in args.inventario]
    os.makedirs(args.destino, exist_ok=True)
    rascunho = os.path.join(args.destino, "_rascunho")
    os.makedirs(rascunho, exist_ok=True)

    itens, textos = itens_sem_entrada(args.depara, args.versao)
    cadastro = cadastro_da_base(args.execucao)
    partes, fantasia = partes_do_c170(args.c170)
    compras, resumo = compras_em_outros_anos(partes, {(i["cnpj"], i["cod"]) for i in itens},
                                             janela_de, janela_ate, rascunho)
    inventario, achados, zerados = inventarios(args.origem, datas)
    provavel = None
    if args.item_provavel:
        # importado aqui porque ele usa a triagem deste módulo
        from tools import item_provavel
        provavel = item_provavel.apurar(itens, textos, partes, fantasia, args.execucao, (janela_de, janela_ate),
                                        rascunho, args.cat42_0200, args.familias)
    aproximadas, divergentes, totais = montar_linhas(itens, textos, cadastro, compras, fantasia, inventario,
                                                     datas, janela_de, janela_ate, args.versao,
                                                     provavel and provavel.colunas_de_ean)
    anos = sorted({str(r[11]) for r in aproximadas + divergentes})
    fora = (f"{resumo['de'][:4]} a {int(janela_de[:4]) - 1}" if janela_de.endswith("-01") else
            f"de {_rotulo_mes(resumo['de'])} até antes de {_rotulo_mes(janela_de)}")
    depois = bool(resumo["ate"]) and resumo["ate"] > janela_ate
    if depois:
        seguinte = _competencias_seguintes(dt.date(int(janela_ate[:4]), int(janela_ate[5:7]), 1), 1)[0]
        fora += f" e de {_rotulo_mes(seguinte)} a {_rotulo_mes(resumo['ate'])}"
    ano_venda = janela_ate[:4]
    cab = cabecalho(args.versao, args.rotulo_venda, datas)
    grupos, larguras, explicacao = _GRUPOS, _LARGURAS, []
    if provavel:
        cab += item_provavel.CAB_EAN
        grupos = [*_GRUPOS[:-1], (_GRUPOS[-1][0], _GRUPOS[-1][1], len(cab) - 1)]
        larguras = _LARGURAS + [15.7, 15.7, 12.7]
        explicacao = item_provavel.leia_me(provavel.totais, args.rotulo_venda, (janela_de, janela_ate))
        totais["item_provavel"] = provavel.totais
    caminho = os.path.join(args.destino, (NOME_COM_PROVAVEL if provavel else NOME).format(versao=args.versao))
    livro = xlsxwriter.Workbook(caminho + ".tmp.xlsx", {"strings_to_numbers": False, "strings_to_formulas": False,
                                                       "strings_to_urls": False, "tmpdir": rascunho})
    fora_titulo = f"antes de {janela_de[:4]}" + (f" (ou só depois de {_rotulo_mes(janela_ate)})" if depois else "")
    if provavel:
        for nome, titulo, cab_p, linhas, grupos_p, larguras_p, formatos_p in provavel.abas(args.versao):
            _gravar_aba(livro, nome, titulo, cab_p, linhas, grupos_p, larguras_p, formatos_p)
    _gravar_aba(livro, "Descrição aproximada",
                TITULO_APROXIMADA.format(ano=ano_venda, fora=fora_titulo), cab, aproximadas, grupos, larguras)
    _gravar_aba(livro, "Descrição divergente", TITULO_DIVERGENTE.format(ano=ano_venda), cab, divergentes,
                grupos, larguras)
    aba = livro.add_worksheet("Leia-me")
    aba.set_column(0, 0, 140.7)
    negrito = livro.add_format({"bold": True})
    texto = explicacao + leia_me(args.versao, totais, janela_de, janela_ate,
                                 args.periodo_base or f"{janela_de} a {janela_ate}", fora,
                                 resumo, datas, args.abertura, achados, zerados, fantasia)
    for i, (linha, forte) in enumerate(texto):
        if linha:
            aba.write_string(i, 0, linha, negrito if forte else None)
    livro.close()
    os.replace(caminho + ".tmp.xlsx", caminho)
    controle = {"gerado_em": time.strftime("%d/%m/%Y %H:%M"), "planilha": caminho, "versao": args.versao,
                "janela": args.janela, "totais": totais, "c170": resumo, "anos_das_compras": anos,
                "inventario_achado_em": achados, "inventario_zerado": zerados, "minutos": round((time.time() - inicio) / 60, 1)}
    nome_do_controle = f"_controle_saida_sem_entrada{'_item_provavel' if provavel else ''}.json"
    with open(os.path.join(args.destino, nome_do_controle), "w", encoding="utf-8") as f:
        json.dump(controle, f, ensure_ascii=False, indent=1, default=str)
    log.info("planilha gravada", extra={"arquivo": caminho, **{k: v for k, v in controle.items()
                                                               if k in ("totais", "minutos")}})
    return 0


if __name__ == "__main__":
    raise SystemExit(principal())
