"""Os passos da série do de-para (v6 em diante), cada um uma mudança só.

Cada passo recebe o estado da versão anterior e devolve o da nova, com a camada
do Leia-me que diz o que mudou e por quê. Ver `depara_serie.py` e
`docs/especificacoes/depara-planilha/README.md`.

Uso:
    depara_serie_passos.py v6 <pasta_da_serie> <execucao_da_base> <execucao_do_razao> <saida.xlsx>
    depara_serie_passos.py v8 <pasta_da_serie> <execucao_da_base> <execucao_do_razao> <partes_do_c170> <saida.xlsx>
                              [<0200 da CAT 42>...]
    depara_serie_passos.py v9 <pasta_da_serie> <execucao_da_base> <partes_do_c170> <saida.xlsx> [AAAA-MM AAAA-MM]
    depara_serie_passos.py v10 <pasta_da_serie> <execucao_da_base> <execucao_do_razao> <saida.xlsx> [<pares_revisados.json>]
    depara_serie_passos.py v11 <pasta_da_serie> <execucao_da_base> <saida.xlsx>
    depara_serie_passos.py v12 <pasta_da_serie> <execucao_da_base> <partes_do_c170> <saida.xlsx>
    depara_serie_passos.py v13 <pasta_da_serie> <execucao_da_base> <partes_do_c170> <saida.xlsx>

Cada passo lê o estado da versão anterior, grava o da nova e a validação
contra a anterior; a planilha só é gravada se a validação bater com o que o
passo disse que fez (linhas que entraram, que saíram e colunas que mudaram).
"""
from __future__ import annotations

import logging
import os
import sys
import time
from collections import Counter

import duckdb

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from depara_serie import Estado, comparar, gravar_validacao, gravar_xlsx  # noqa: E402
from relatorio_cat42_filial import (CAMPOS_ENT, CAMPOS_SAI, aplicar_fator,  # noqa: E402
                                    classificar, fator_da_caixa)
from relatorio_cat42_filial_comum import (ESTOQUE, MESMO, PARADO, SEM_PAR,  # noqa: E402
                                          SO_DEVOLUCAO, SO_ENTRADA, UNIFICADO, descricao_com_outras,
                                          ean, lista, media, n, sem_acento)
from relatorio_cat42_filial_planilha import linha_dados  # noqa: E402

log = logging.getLogger("depara_serie")

FORA_DO_V5 = "fora do v5 — "
ROTULO_FORA = {SEM_PAR: "saída sem entrada", MESMO: "compra e venda no mesmo código",
               ESTOQUE: "saída coberta pelo estoque inicial",
               SO_ENTRADA: "só entrada na base (sem saída no período)",
               SO_DEVOLUCAO: "só devolução no período", PARADO: "sem movimento no período (só estoque inicial)",
               UNIFICADO: "unificado"}
ORDEM_SITUACAO = {SEM_PAR: 1, MESMO: 2, ESTOQUE: 3, SO_ENTRADA: 4, SO_DEVOLUCAO: 5, PARADO: 6}


def num(x) -> str:
    """Número no jeito brasileiro: 12.345."""
    return f"{x:,}".replace(",", ".")


def _caminho(*partes: str) -> str:
    return os.path.join(*partes).replace("\\", "/")


def _tabela_temp(con, nome: str, colunas: list[str], linhas: list[tuple]) -> None:
    """Tabela temporária a partir de tuplas, de uma vez só (inserir linha a linha leva minutos)."""
    import pyarrow as pa

    dados = {c: [r[j] for r in linhas] for j, c in enumerate(colunas)}
    con.register(f"_{nome}", pa.table(dados))
    con.execute(f"CREATE TEMP TABLE {nome} AS SELECT * FROM _{nome}")
    con.unregister(f"_{nome}")


def _itens_da_base(banco: str, chaves: list[tuple[str, str]]) -> list[dict]:
    """Os itens no formato da v5 (blocos de entrada e saída, cadastro, estoque) para estas chaves.

    Lê as tabelas que o gerador da v5 deixou no banco da execução
    (`relatorio_v5.duckdb`): é a mesma conta, então a linha nova sai igual a
    uma linha da v5. Chave sem movimento nenhum (só estoque inicial) vem com os
    blocos vazios; chave sem 0200 vem sem cadastro.
    """
    con = duckdb.connect(banco, read_only=True)
    _tabela_temp(con, "chaves", ["cnpj", "codigo"], chaves)
    sel_e = ", ".join(f"e.{c} AS e_{c}" for c in CAMPOS_ENT)
    sel_s = ", ".join(f"s.{c} AS s_{c}" for c in CAMPOS_SAI)
    cur = con.execute(f"""
        SELECT k.cnpj, k.codigo, c.descricao AS cad_descricao, c.codigo_barras, c.unidade AS cad_unidade,
               c.ncm AS cad_ncm, c.cest AS cad_cest, c.aliq_icms AS cad_aliq,
               {sel_e}, {sel_s},
               coalesce(q.quantidade, 0) AS estoque_qtd,
               coalesce(f.filiais, 0) AS filiais_que_compram
        FROM chaves k
        LEFT JOIN cad c ON c.cnpj = k.cnpj AND c.codigo = k.codigo
        LEFT JOIN ent e ON e.cnpj = k.cnpj AND e.codigo = k.codigo
        LEFT JOIN sai s ON s.cnpj = k.cnpj AND s.codigo = k.codigo
        LEFT JOIN estoque q ON q.cnpj = k.cnpj AND q.codigo = k.codigo
        LEFT JOIN compra_em f ON f.codigo = k.codigo
        ORDER BY k.cnpj, k.codigo
    """)
    nomes = [d[0] for d in cur.description]
    itens = [dict(zip(nomes, r)) for r in cur.fetchall()]
    con.close()
    return itens


# ---------------------------------------------------------------------------
# v6: itens com Ficha 3 que não estão na v5
# ---------------------------------------------------------------------------
def passo_v6(anterior: Estado, execucao_base: str, execucao_razao: str) -> tuple[Estado, dict]:
    """Entram os itens que têm Ficha 3 e não estão na v5.

    A v5 só lista quem participa da ST na filial (alguma linha de ST naquele
    filial + código). A Ficha 3 é aberta por código com saída de ST em
    qualquer filial, então há filial + código com ficha e fora da v5 — abriram
    com estoque, só venderam ou só compraram ali.

    Particularidade desta base: a saída vem do relatório do ERP para todos os
    itens, então a linha nova traz os dois blocos completos, como a da v5 — não
    só a descrição do 0200, como foi no projeto 1. O de-para não é procurado.
    O código antigo que a v5 já unificou num código de venda não volta como
    linha própria.
    """
    inicio = time.time()
    nova = anterior.copiar("v6")
    situacao = nova.id_de("Situação do item")
    na_v5 = {(str(r["c00"]), str(r["c01"])) for r in nova.linhas}
    unificados = {(str(r[0]), str(r[3])) for r in nova.aba("Códigos unificados")["linhas"]}

    con = duckdb.connect()
    fichas = con.execute(f"""
        SELECT DISTINCT cnpj, codigo FROM read_parquet('{_caminho(execucao_razao, "fichas.parquet")}')
    """).fetchall()
    con.close()
    fichas = {(str(c), str(k)) for c, k in fichas}
    ja_unificados = fichas & unificados
    fora = sorted(fichas - na_v5 - unificados)
    log.info("v6: %d filial+código com Ficha 3; %d já na v5; %d códigos antigos já unificados; %d entram",
             len(fichas), len(fichas & na_v5), len(ja_unificados), len(fora))

    itens = _itens_da_base(_caminho(execucao_base, "relatorio_v5.duckdb"), fora)
    if len(itens) != len(fora):
        raise SystemExit(f"v6: pedi {len(fora)} chaves ao banco da v5 e voltaram {len(itens)}")

    # o fator da caixa, como na v5: aplicado e listado na aba Conferir unidade
    conferir = []
    convertidos = 0
    for i in itens:
        f, diagnostico, custo, preco, razao = fator_da_caixa(i)
        if f:
            aplicar_fator(i, f)
            convertidos += 1
        if diagnostico:
            conferir.append([i["cnpj"], i["codigo"], "", i.get("cad_descricao") or "",
                             ", ".join(sorted(i.get("e_unidades") or [])[:4]), "", "", i.get("e_linhas") or 0,
                             n(i.get("e_quantidade")) or 0.0, custo, preco, razao,
                             "sim" if any("x1.0" not in c for c in (i.get("e_conversoes") or [])) else "não",
                             diagnostico, None, None])
        i["situacao"] = classificar(i)
    sem_cadastro = sum(1 for i in itens if i.get("cad_descricao") is None)
    log.info("v6: fator da caixa aplicado em %d linhas novas; %d na aba Conferir unidade; %d sem 0200",
             convertidos, len(conferir), sem_cadastro)

    por_situacao: Counter = Counter()
    sem_par_novos, ent_sem_sai_novos = [], []
    for i in sorted(itens, key=lambda i: (i["cnpj"], ORDEM_SITUACAO.get(i["situacao"], 9),
                                          -(n(i.get("e_valor")) or 0.0))):
        linha = {c["id"]: None for c in nova.colunas}
        for j, v in enumerate(linha_dados(i)):
            linha[f"c{j:02d}"] = None if v == "" else v
        linha[situacao] = FORA_DO_V5 + ROTULO_FORA.get(i["situacao"], i["situacao"])
        linha.update({"_cor": "fora_v5", "_bloco": 1, "_seq": len(nova.linhas)})
        nova.linhas.append(linha)
        por_situacao[linha[situacao]] += 1
        if i["situacao"] == SEM_PAR:
            sem_par_novos.append([
                i["cnpj"], i["codigo"],
                descricao_com_outras(i.get("s_descricao"), i.get("s_descricoes"), i.get("cad_descricao"), "venda"),
                ean(i.get("codigo_barras")) or "", i.get("cad_ncm") or "", i.get("cad_unidade") or "",
                n(i.get("s_quantidade")) or 0.0, n(i.get("s_valor")) or 0.0,
                media(i.get("s_valor"), i.get("s_quantidade")) or 0.0, i.get("filiais_que_compram") or 0,
                None, None, None])
        elif i["situacao"] == SO_ENTRADA:
            ent_sem_sai_novos.append([
                i["cnpj"], i["codigo"],
                descricao_com_outras(i.get("e_descricao"), i.get("e_descricoes"), i.get("cad_descricao"), "compra"),
                ean(i.get("codigo_barras")) or "", i.get("cad_ncm") or "", i.get("cad_unidade") or "",
                n(i.get("e_quantidade")) or 0.0, n(i.get("e_valor")) or 0.0,
                media(i.get("e_valor"), i.get("e_quantidade")) or 0.0, i.get("e_data_min"), i.get("e_data_max")])
    nova.ordenar()

    # Sem par, Entrada sem saída e Conferir unidade: as linhas novas marcadas numa coluna nova
    origem = "fora do v5 (entrou na v6)"
    abas_mudadas = {}
    for nome, novas_linhas in (("Sem par", sem_par_novos), ("Entrada sem saída", ent_sem_sai_novos),
                               ("Conferir unidade", conferir)):
        aba = nova.aba(nome)
        antes = len(aba["linhas"])
        j = nova.coluna_na_aba(nome, "v6: ORIGEM DA LINHA", "v6")
        for r in novas_linhas:
            aba["linhas"].append(r + [None] * (j - len(r)) + [origem])
        if nome != "Conferir unidade":
            # no fim de cada filial; a ordem da v5 fica (o sort é estável)
            aba["linhas"].sort(key=lambda r: (str(r[0]), r[j] is not None))
        abas_mudadas[nome] = (antes, len(aba["linhas"]))

    # Resumo por filial: quantos itens de fora da v5 cada filial ganhou
    resumo = nova.aba("Resumo por filial")
    por_filial = Counter(i["cnpj"] for i in itens)
    j = nova.coluna_na_aba("Resumo por filial", "v6: itens fora do v5 (com Ficha 3)", "v6")
    presentes = {str(r[0]) for r in resumo["linhas"]}
    for r in resumo["linhas"]:
        r[j] = sum(por_filial.values()) if str(r[0]) == "TODAS" else por_filial.get(str(r[0]), 0)
    filiais_novas = sorted(set(por_filial) - presentes)
    for cnpj in filiais_novas:
        resumo["linhas"].insert(len(resumo["linhas"]) - 1, [cnpj] + [0] * (j - 1) + [por_filial[cnpj]])

    numeros = {"fichas": len(fichas), "ja_na_v5": len(fichas & na_v5), "ja_unificados": len(ja_unificados),
               "entraram": len(fora), "por_situacao": dict(por_situacao), "sem_cadastro_0200": sem_cadastro,
               "fator_da_caixa": convertidos, "conferir_unidade_novos": len(conferir),
               "abas": {k: list(v) for k, v in abas_mudadas.items()}, "filiais_novas_no_resumo": filiais_novas,
               "segundos": round(time.time() - inicio),
               "esperado": {"entraram": len(fora), "sairam": 0, "colunas": set()}}
    linhas_sit = "\n".join(f"    {s}: {num(q)}" for s, q in por_situacao.most_common())
    sp_antes, sp_depois = abas_mudadas["Sem par"]
    es_antes, es_depois = abas_mudadas["Entrada sem saída"]
    cu_antes, cu_depois = abas_mudadas["Conferir unidade"]
    razao_nome = os.path.basename(execucao_razao.rstrip("/\\"))
    nova.leia_me.insert(0, {"versao": "v6", "data": time.strftime("%d/%m/%Y"), "texto": f"""\
POR QUÊ: a v5 só lista quem participa da ST na filial (filial + código com alguma linha de ST). A Ficha 3 é aberta para
  todo código que tem saída com ST em QUALQUER filial, então há filial + código com Ficha 3 que não estava na v5: abriu
  com estoque, só vendeu ou só comprou ali, sem linha de ST naquela filial.
O QUE MUDOU: entraram {num(len(fora))} itens que têm Ficha 3 (razão da {razao_nome}) e não estavam na v5.
  Ficam depois das linhas da v5 de cada filial, em AMARELO CLARO, com a situação começando por 'fora do v5 — ':
{linhas_sit}
  Nesta base a saída vem do relatório do ERP para todos os itens, então as linhas novas trazem os blocos de entrada e
  saída completos, calculados do mesmo jeito que os da v5 (o fator da caixa foi aplicado em {num(convertidos)} delas).
  {num(sem_cadastro)} das linhas novas não têm 0200 na própria filial: a descrição do cadastro fica em branco.
  O código antigo que a v5 já tinha unificado num código de venda não volta como linha própria ({num(len(ja_unificados))} casos).
  O de-para NÃO foi procurado para essas linhas.
SEM PAR: passa de {num(sp_antes)} para {num(sp_depois)} linhas; as novas ficam no fim de cada filial, com 'fora do v5' na coluna
  nova 'v6: ORIGEM DA LINHA' (a coluna Observação, amarela, continua sendo do analista).
ENTRADA SEM SAÍDA: passa de {num(es_antes)} para {num(es_depois)} linhas, marcadas do mesmo jeito.
CONFERIR UNIDADE: passa de {num(cu_antes)} para {num(cu_depois)} linhas (no fim da aba), marcadas do mesmo jeito.
RESUMO POR FILIAL: coluna nova no fim com quantos itens de fora da v5 cada filial ganhou.
NADA MAIS MUDOU: as linhas da v5 estão iguais, uma a uma (ver validacao_v6_contra_v5.json ao lado da planilha)."""})
    log.info("v6 pronta: %s", {k: v for k, v in numeros.items() if k != "esperado"})
    return nova, numeros


# ---------------------------------------------------------------------------
# v8: sai só o código sem nenhuma possibilidade de ST
# ---------------------------------------------------------------------------
SQL_CST_ST = ("(right(coalesce({cst}, ''), 2) IN ('10','30','60','70')"
              " OR coalesce({cst}, '') IN ('201','202','203','500'))")
SQL_CFOP_ST = "(substr(replace(coalesce({cfop}, ''), '.', ''), 2, 2) IN ('40','41','65'))"


def _numero_sql(campo: str) -> str:
    """Texto do SPED ("1234,56") para número; vazio vira 0."""
    return f"coalesce(TRY_CAST(replace(nullif(trim({campo}), ''), ',', '.') AS DOUBLE), 0)"


def possibilidade_de_st(codigos: set[str], execucao_base: str, partes_c170: str | None,
                        cat42_0200: list[str]) -> tuple[dict[str, set[str]], dict[str, int]]:
    """Para cada código, as fontes em que ele tem alguma possibilidade de ST.

    Possibilidade = qualquer linha com CST x10/x30/x60/x70 ou CSOSN
    201/202/203/500, ou CFOP de ST (x.40x, x.41x, x.65x), ou base/valor de ST
    na nota (EFD ou XML). Vale entrada e saída, qualquer filial. A CAT 42 já
    transmitida conta como prova: o item só está nela porque foi tratado como ST.
    """
    con = duckdb.connect()
    con.execute(f"SET memory_limit = '{os.environ.get('CAT_MEMORIA_ANALITICA', '3GB')}'")
    _tabela_temp(con, "cod", ["codigo"], [(c,) for c in sorted(codigos)])
    achados: dict[str, set[str]] = {}
    linhas_por_fonte: dict[str, int] = {}

    def juntar(fonte: str, sql: str) -> None:
        inicio = time.time()
        r = con.execute(sql).fetchall()
        for (c,) in r:
            achados.setdefault(c, set()).add(fonte)
        linhas_por_fonte[fonte] = len(r)
        log.info("v8: %s — %d códigos com possibilidade de ST (%.0fs)", fonte, len(r), time.time() - inicio)

    mov = _caminho(execucao_base, "movimentos.parquet")
    juntar("base da execução (entradas e saídas)", f"""
        SELECT DISTINCT codigo FROM read_parquet('{mov}')
        WHERE codigo IN (SELECT codigo FROM cod)
          AND ({SQL_CST_ST.format(cst='cst_icms')} OR {SQL_CFOP_ST.format(cfop='cfop')}
               OR coalesce(bc_st, 0) > 0 OR coalesce(valor_st, 0) > 0
               OR coalesce(bc_st_xml, 0) > 0 OR coalesce(valor_st_xml, 0) > 0)
    """)
    if partes_c170:
        juntar("EFD C170 de entrada (2020 em diante)", f"""
            SELECT DISTINCT COD_ITEM FROM read_parquet('{_caminho(partes_c170, "*.parquet")}')
            WHERE COD_ITEM IN (SELECT codigo FROM cod)
              AND ({SQL_CST_ST.format(cst='CST_ICMS')} OR {SQL_CFOP_ST.format(cfop='CFOP')}
                   OR {_numero_sql('VL_BC_ICMS_ST')} > 0 OR {_numero_sql('VL_ICMS_ST')} > 0)
        """)
    for arq in cat42_0200:
        juntar(f"CAT 42 transmitida ({os.path.basename(os.path.dirname(arq))})", f"""
            SELECT DISTINCT c1 FROM read_parquet('{_caminho(arq)}') WHERE c1 IN (SELECT codigo FROM cod)
        """)
    con.close()
    return achados, linhas_por_fonte


def ligados_pelo_depara(execucao_razao: str) -> dict[tuple[str, str], set[str]]:
    """Filial + código → os códigos ligados a ele pelo de-para do sistema (nos dois sentidos).

    É a ligação que a razão usou: a Ficha 3 do código de venda recebe a
    entrada do código de entrada. Para a v8 ela vale como a unificação da v5.
    """
    caminho = _caminho(execucao_razao, "depara.parquet")
    if not os.path.exists(caminho):
        log.warning("v8: sem de-para em %s — só a unificação da planilha conta como ligação", caminho)
        return {}
    con = duckdb.connect()
    pares = con.execute(f"SELECT cnpj, codigo_origem, codigo_destino FROM read_parquet('{caminho}')").fetchall()
    con.close()
    ligados: dict[tuple[str, str], set[str]] = {}
    for cnpj, origem, destino in pares:
        ligados.setdefault((str(cnpj), str(destino)), set()).add(str(origem))
        ligados.setdefault((str(cnpj), str(origem)), set()).add(str(destino))
    log.info("v8: %d pares do de-para do sistema (%s)", len(pares), caminho)
    return ligados


def passo_v8(anterior: Estado, execucao_base: str, execucao_razao: str, partes_c170: str | None,
             cat42_0200: list[str]) -> tuple[Estado, dict]:
    """Sai só o código que não tem possibilidade de ST em nenhuma fonte, filial ou ano.

    É a regra da v8 do README (a v7, de descarte amplo, foi superada e não se
    repete): se houver qualquer possibilidade de destaque, o item fica; o
    unificado fica se o código antigo tiver essa possibilidade. Nesta base o
    de-para aprovado no sistema também liga códigos (o de entrada ao de venda),
    então o par dele conta como a unificação: o código fica se o ligado tiver
    possibilidade. As linhas que saem vão para a aba nova "Descartados (v8)",
    com a situação que tinham.
    """
    inicio = time.time()
    nova = anterior.copiar("v8")
    depara = ligados_pelo_depara(execucao_razao)
    antigos_de = {}
    for r in nova.linhas:
        chave = (str(r["c00"]), str(r["c01"]))
        antigos_de[(r["c00"], r["c01"])] = sorted(
            {x.strip() for x in str(r.get("c02") or "").split(",") if x.strip()} | depara.get(chave, set()))
    codigos = {str(r["c01"]) for r in nova.linhas} | {a for v in antigos_de.values() for a in v}
    achados, por_fonte = possibilidade_de_st(codigos, execucao_base, partes_c170, cat42_0200)

    def fica(r: dict) -> bool:
        return str(r["c01"]) in achados or any(a in achados for a in antigos_de[(r["c00"], r["c01"])])

    salvos_pela_ligacao = sum(1 for r in nova.linhas
                              if str(r["c01"]) not in achados and fica(r))
    saem = [r for r in nova.linhas if not fica(r)]
    codigos_fora = sorted({str(r["c01"]) for r in saem})
    chaves_fora = {(str(r["c00"]), str(r["c01"])) for r in saem}
    nova.linhas = [r for r in nova.linhas if fica(r)]
    log.info("v8: %d códigos na %s; %d sem possibilidade de ST; %d linhas saem; %d ficam pelo código ligado",
             len(codigos), anterior.versao, len(codigos_fora), len(saem), salvos_pela_ligacao)

    # as mesmas chaves saem das abas de apoio
    abas_mudadas = {}
    for nome in ("Sem par", "Entrada sem saída", "Conferir unidade"):
        aba = nova.aba(nome)
        antes = len(aba["linhas"])
        aba["linhas"] = [r for r in aba["linhas"] if (str(r[0]), str(r[1])) not in chaves_fora]
        abas_mudadas[nome] = (antes, len(aba["linhas"]))

    ids = {c["titulo"]: c["id"] for c in nova.colunas}
    cab = ["CNPJ da filial", "COD_ITEM", "DESCRIÇÃO NA ENTRADA (como veio na nota de compra)",
           "DESCRIÇÃO NA SAÍDA (como saiu na venda: cupom / NF-e)", "EAN", "Situação do item (na versão anterior)",
           "ENTRADA - CST ICMS / CSOSN", "ENTRADA - CFOPs", "SAÍDA - CFOPs", "ENTRADA - Valor Total",
           "SAÍDA - Valor Total", "Onde se procurou possibilidade de ST"]
    onde = "; ".join(por_fonte)
    descartados = [[r["c00"], r["c01"], r[ids[cab[2]]], r[ids[cab[3]]], r[ids["EAN"]], r[ids["Situação do item"]],
                    r[ids[cab[6]]], r[ids[cab[7]]], r[ids[cab[8]]], r[ids[cab[9]]], r[ids[cab[10]]], onde]
                   for r in saem]
    nova.abas.append({"nome": "Descartados (v8)", "cabecalho": cab, "linhas": descartados,
                      "amarelas": set(), "versao": "v8", "novas": {}})

    resumo = nova.aba("Resumo por filial")
    por_filial = Counter(str(r["c00"]) for r in saem)
    j = nova.coluna_na_aba("Resumo por filial", "v8: linhas descartadas (código sem possibilidade de ST)", "v8")
    for r in resumo["linhas"]:
        r[j] = len(saem) if str(r[0]) == "TODAS" else por_filial.get(str(r[0]), 0)

    situacoes = Counter(str(r[ids["Situação do item"]]) for r in saem)
    numeros = {"codigos": len(codigos), "codigos_fora": codigos_fora, "linhas_fora": len(saem),
               "ficam_pelo_codigo_ligado": salvos_pela_ligacao,
               "por_fonte": por_fonte, "situacoes": dict(situacoes),
               "abas": {k: list(v) for k, v in abas_mudadas.items()}, "segundos": round(time.time() - inicio),
               "esperado": {"entraram": 0, "sairam": len(saem), "colunas": set()}}
    fontes = "\n".join(f"    {f}: {num(q)} códigos com possibilidade" for f, q in por_fonte.items())
    sp_antes, sp_depois = abas_mudadas["Sem par"]
    nova.leia_me.insert(0, {"versao": "v8", "data": time.strftime("%d/%m/%Y"), "texto": f"""\
POR QUÊ: tirar da planilha o código que não tem como ser de ST, para a análise não gastar tempo com ele. O critério é o
  estreito (o amplo, da v7 do projeto de referência, foi recusado e não se repete aqui).
REGRA: sai só o código que NÃO tem nenhuma linha com CST x10/x30/x60/x70 ou CSOSN 201/202/203/500, nem CFOP de ST
  (x.40x, x.41x, x.65x: 1403, 1409, 5405, 5409, 6404...), nem base ou valor de ST na nota — em qualquer filial, na
  entrada ou na saída. Se houver qualquer possibilidade, o item fica. O unificado fica se o código antigo tiver essa
  possibilidade, e o mesmo vale para o par do de-para aprovado no sistema (código de entrada → código de venda):
  {num(salvos_pela_ligacao)} linhas ficaram só por isso. Onde se procurou:
{fontes}
  Esta base não tem XML; a saída de 2020 a 2025 só aparece pela CAT 42 transmitida de 2025 (quem está nela foi
  tratado como ST).
O QUE MUDOU: {num(len(codigos))} códigos conferidos; {num(len(codigos_fora))} sem nenhuma possibilidade de ST, em {num(len(saem))} linhas, que saíram
  da aba Dados e foram para a aba nova 'Descartados (v8)' (com a situação que tinham e as fontes consultadas).
  Saem também das abas Sem par ({num(sp_antes)} → {num(sp_depois)}), Entrada sem saída e Conferir unidade.
RESUMO POR FILIAL: coluna nova no fim com as linhas descartadas de cada filial.
NADA MAIS MUDOU: as linhas que ficaram estão iguais, uma a uma (ver validacao_v8_contra_v6.json)."""})
    log.info("v8 pronta: %s", {k: v for k, v in numeros.items() if k != "esperado"})
    return nova, numeros


# ---------------------------------------------------------------------------
# v9: compras anteriores à base (jan-set/2025) para quem não comprou no período
# ---------------------------------------------------------------------------
SEM_PAR_DA_SERIE = {SEM_PAR, FORA_DO_V5 + ROTULO_FORA[SEM_PAR]}
V9_MESMO_CODIGO = "complemento 2025: compra no mesmo código (jan-set/2025)"
V9_OUTRO_CODIGO = "complemento 2025: código de entrada com o mesmo EAN/descrição (jan-set/2025)"
# as colunas da aba Dados que dependem só da entrada (D, F, T a AR, BI a BM); CEST e unidade são do cadastro
COLUNAS_DA_ENTRADA = [3, 5] + [j for j in range(19, 44) if j not in (21, 25)] + list(range(60, 65))
COLUNAS_DO_OUTRO_CODIGO = list(range(9, 16))      # J a P


def partes_do_periodo(partes_c170: str, de: str, ate: str) -> dict[str, str]:
    """Parte do C170 → CNPJ da filial, só das competências de..ate (AAAA-MM), pelo marcador de cada parte."""
    import glob
    import json

    escolhidas = {}
    for marcador in glob.glob(os.path.join(partes_c170, "*.parquet.json")):
        with open(marcador, encoding="utf-8") as f:
            m = json.load(f)
        if de <= m["competencia"] <= ate:
            escolhidas[_caminho(marcador[:-len(".json")])] = (m["cnpj"], m["caminho"])
    return escolhidas


def fatores_0220(arquivos: list[str]) -> list[tuple[str, str, str, float, str]]:
    """(cnpj, código, unidade, fator, competência) do 0220 de cada EFD. Lê só o bloco 0."""
    saida = []
    for arq in arquivos:
        cnpj = competencia = codigo = None
        with open(arq, encoding="cp1252", errors="replace") as f:
            for linha in f:
                campos = linha.rstrip("\r\n").split("|")
                if len(campos) < 3:
                    continue
                reg = campos[1]
                if reg == "0000":
                    cnpj, dt_ini = campos[7], campos[4]
                    competencia = f"{dt_ini[4:8]}-{dt_ini[2:4]}"
                elif reg == "0200":
                    codigo = campos[2]
                elif reg == "0220" and codigo and len(campos) > 3:
                    try:
                        fator = float(campos[3].replace(",", "."))
                    except ValueError:
                        continue
                    if fator > 0:
                        saida.append((cnpj, codigo, campos[2].strip().upper(), fator, competencia))
                elif reg in ("0990", "C001"):
                    break
    return saida


def compras_do_periodo(partes: dict[str, str], execucao_base: str, de: str, ate: str):
    """Bloco de entrada (o mesmo da v5) das compras de..ate, por filial + código, mais o cadastro delas.

    Fonte: as partes do C170 de entrada da EFD. A conversão de unidade é a do
    0220 das próprias EFDs do período; sem ele, a da base da execução.
    """
    from cat.dominio.icms.cat42.enquadramento import CFOP_DEVOLUCAO
    from relatorio_cat42_filial_comum import SITUACOES_REGULARES

    inicio = time.time()
    fatores = fatores_0220(sorted({caminho for _, caminho in partes.values()}))
    log.info("v9: %d conversões no 0220 de %d EFDs (%.0fs)", len(fatores), len(partes), time.time() - inicio)
    con = duckdb.connect()
    con.execute(f"SET memory_limit = '{os.environ.get('CAT_MEMORIA_ANALITICA', '3GB')}'")
    _tabela_temp(con, "parte", ["arquivo", "cnpj"], [(k.replace("/", os.sep), v[0]) for k, v in partes.items()])
    _tabela_temp(con, "f0220", ["cnpj", "codigo", "unidade", "fator", "comp"], fatores)
    banco_v5 = _caminho(execucao_base, "relatorio_v5.duckdb")
    con.execute(f"ATTACH '{banco_v5}' AS v5 (READ_ONLY)")
    con.execute("""
        CREATE TEMP TABLE fator AS
        SELECT cnpj, codigo, unidade, max_by(fator, comp) AS fator, '0220 do período' AS origem
        FROM f0220 GROUP BY 1, 2, 3
        UNION ALL
        SELECT b.cnpj, b.codigo, b.unidade, b.fator, '0220 da base' FROM v5.fator b
        WHERE NOT EXISTS (SELECT 1 FROM f0220 p WHERE p.cnpj = b.cnpj AND p.codigo = b.codigo
                          AND p.unidade = b.unidade)
    """)
    lista = ", ".join(f"'{p}'" for p in partes)
    devol = ", ".join(f"'{c}'" for c in sorted(CFOP_DEVOLUCAO))
    regulares = ", ".join(f"'{s}'" for s in SITUACOES_REGULARES)
    tem_st = (f"({SQL_CST_ST.format(cst='cst_icms')} OR {SQL_CFOP_ST.format(cfop='cfop')}"
              " OR coalesce(bc_st, 0) > 0)")
    con.execute(f"""
        CREATE TEMP TABLE c170 AS
        SELECT p.cnpj, r.COD_ITEM AS codigo, r.CHV_NFE AS chave, r.NUM_DOC AS numero,
               nullif(trim(r.CNPJ_CPF_FORN), '') AS fornecedor,
               replace(r.CFOP, '.', '') AS cfop, r.CST_ICMS AS cst_icms,
               upper(trim(coalesce(r.UNID, ''))) AS unidade_nota,
               {_numero_sql('r.QTD')} AS quantidade, {_numero_sql('r.VL_ITEM')} - {_numero_sql('r.VL_DESC')} AS valor,
               {_numero_sql('r.VL_ICMS')} AS valor_icms, {_numero_sql('r.VL_BC_ICMS_ST')} AS bc_st,
               coalesce(TRY_STRPTIME(nullif(r.DT_E_S, ''), '%d%m%Y'), TRY_STRPTIME(r.DT_DOC, '%d%m%Y'))::DATE AS data,
               coalesce(nullif(trim(r.DESCR_COMPL), ''), nullif(trim(r.DESCR_ITEM), '')) AS descricao_doc,
               r.DESCR_ITEM AS descricao_0200, r.COD_BARRA AS ean_0200, r.NCM AS ncm_0200
        FROM read_parquet([{lista}], filename = true) r
        JOIN parte p ON p.arquivo = replace(r.filename, '/', '\\')
        WHERE r.COD_SIT IN ({regulares})
    """)
    con.execute(f"""
        CREATE TEMP TABLE base AS
        SELECT c.*, coalesce(f.fator, 1) AS fator_0220, c.quantidade * coalesce(f.fator, 1) AS qtd,
               cfop IN ({devol}) AS devolucao, {tem_st} AS st
        FROM c170 c
        LEFT JOIN fator f ON f.cnpj = c.cnpj AND f.codigo = c.codigo AND f.unidade = c.unidade_nota
        WHERE c.quantidade <> 0 AND c.data BETWEEN DATE '{de}-01' AND last_day(DATE '{ate}-01')
    """)
    cur = con.execute("""
        SELECT cnpj, codigo,
               list_distinct(list(DISTINCT coalesce(substr(chave, 7, 14), fornecedor)) FILTER (WHERE NOT devolucao)) AS e_fornecedores,
               list_distinct(list(DISTINCT cfop) FILTER (WHERE NOT devolucao)) AS e_cfops,
               list_distinct(list(DISTINCT cst_icms) FILTER (WHERE NOT devolucao)) AS e_csts,
               list_distinct(list(DISTINCT unidade_nota || ' x' || CAST(fator_0220 AS VARCHAR))
                             FILTER (WHERE NOT devolucao)) AS e_conversoes,
               list_distinct(list(DISTINCT unidade_nota) FILTER (WHERE NOT devolucao)) AS e_unidades,
               list_distinct(list(DISTINCT ncm_0200) FILTER (WHERE NOT devolucao)) AS e_ncms,
               sum(qtd) FILTER (WHERE NOT devolucao) AS e_quantidade,
               -sum(qtd) FILTER (WHERE devolucao) AS e_devolucao,
               sum(valor) FILTER (WHERE NOT devolucao) AS e_valor,
               min(valor / qtd) FILTER (WHERE NOT devolucao AND qtd > 0) AS e_unit_min,
               max(valor / qtd) FILTER (WHERE NOT devolucao AND qtd > 0) AS e_unit_max,
               min(data) FILTER (WHERE NOT devolucao) AS e_data_min,
               max(data) FILTER (WHERE NOT devolucao) AS e_data_max,
               min(valor_icms / qtd) FILTER (WHERE NOT devolucao AND qtd > 0) AS e_icms_min,
               max(valor_icms / qtd) FILTER (WHERE NOT devolucao AND qtd > 0) AS e_icms_max,
               sum(valor_icms) FILTER (WHERE NOT devolucao) AS e_icms_total,
               min(bc_st / qtd) FILTER (WHERE NOT devolucao AND qtd > 0 AND bc_st > 0) AS e_bcst_min,
               max(bc_st / qtd) FILTER (WHERE NOT devolucao AND qtd > 0 AND bc_st > 0) AS e_bcst_max,
               sum(bc_st) FILTER (WHERE NOT devolucao) AS e_bcst_total,
               count(*) FILTER (WHERE NOT devolucao AND coalesce(bc_st, 0) = 0) AS e_itens_sem_bcst,
               count(*) FILTER (WHERE NOT devolucao) AS e_linhas,
               count(DISTINCT coalesce(chave, numero)) FILTER (WHERE NOT devolucao) AS e_nfs,
               count(DISTINCT coalesce(chave, numero)) FILTER (WHERE NOT devolucao AND coalesce(bc_st, 0) = 0) AS e_nfs_sem_bcst,
               count(DISTINCT coalesce(chave, numero)) FILTER (WHERE NOT devolucao AND NOT st) AS e_nfs_sem_st,
               min(bc_st / nullif(valor, 0) - 1) FILTER (WHERE NOT devolucao AND bc_st > 0) AS e_mva_min,
               max(bc_st / nullif(valor, 0) - 1) FILTER (WHERE NOT devolucao AND bc_st > 0) AS e_mva_max,
               max_by(descricao_doc, valor) FILTER (WHERE NOT devolucao) AS e_descricao,
               count(DISTINCT descricao_doc) FILTER (WHERE NOT devolucao) AS e_descricoes,
               bool_or(st) AS e_tem_st,
               max_by(descricao_0200, data) AS descricao_0200, max_by(ean_0200, data) AS ean_0200,
               bool_or(fator_0220 <> 1) AS convertido_0220
        FROM base GROUP BY cnpj, codigo
    """)
    nomes = [d[0] for d in cur.description]
    blocos = {(r[0], r[1]): dict(zip(nomes, r)) for r in cur.fetchall()}
    cad = {(c, k): (d, e) for c, k, d, e in con.execute(
        "SELECT cnpj, codigo, descricao, codigo_barras FROM v5.cad").fetchall()}
    con.close()
    log.info("v9: compras de %s a %s: %d filial+código (%.0fs)", de, ate, len(blocos), time.time() - inicio)
    return blocos, cad


def _rotulo_do_periodo(de: str, ate: str) -> str:
    meses = "jan fev mar abr mai jun jul ago set out nov dez".split()
    a, b = int(de[5:7]), int(ate[5:7])
    if de[:4] == ate[:4]:
        return f"{meses[a - 1]}-{meses[b - 1]}/{de[:4]}"
    return f"{meses[a - 1]}/{de[:4]}-{meses[b - 1]}/{ate[:4]}"


def passo_v9(anterior: Estado, execucao_base: str, partes_c170: str, de: str = "2025-01",
             ate: str = "2025-09") -> tuple[Estado, dict]:
    """Quem não comprou no período da base recebe as compras de antes dela.

    A linha sem entrada (a descrição na entrada diz '— sem compra nesta
    filial') pode ter comprado antes do início das entradas da base. Duas saídas:

    * comprou o próprio código: o bloco de entrada recebe essas compras e a
      descrição na entrada começa por 'compra jan-set/2025:'; se era sem par,
      a situação passa a `complemento 2025: compra no mesmo código`;
    * não comprou o próprio código (só para o sem par): outro código da mesma
      filial, comprado no período, com o mesmo EAN ou a mesma descrição de
      cadastro (o critério da unificação da v5, com um alvo só) vai para as
      colunas J a P, e a situação passa a `complemento 2025: código de entrada
      com o mesmo EAN/descrição`.

    As linhas mudadas ficam em verde; a aba nova 'Complemento 2025' traz a conta.
    """
    inicio = time.time()
    rotulo = _rotulo_do_periodo(de, ate)
    nova = anterior.copiar("v9")
    t = {c["titulo"]: c["id"] for c in nova.colunas}
    ids = [c["id"] for c in nova.colunas]
    q_ent, situacao = t["ENTRADA - Quantidade"], t["Situação do item"]
    partes = partes_do_periodo(partes_c170, de, ate)
    blocos, cad = compras_do_periodo(partes, execucao_base, de, ate)

    # candidatos do 2º caso: por filial, os códigos comprados no período, por EAN e por descrição do cadastro
    por_ean: dict[tuple[str, str], set[str]] = {}
    por_desc: dict[tuple[str, str], set[str]] = {}
    for (cnpj, codigo), b in blocos.items():
        if not (n(b.get("e_quantidade")) or 0) > 0:
            continue
        g = ean(b.get("ean_0200"))
        if g:
            por_ean.setdefault((cnpj, g), set()).add(codigo)
        d = sem_acento(b.get("descricao_0200")).strip()
        if d:
            por_desc.setdefault((cnpj, d), set()).add(codigo)

    conferir, complemento, mudadas = [], [], Counter()
    ambiguos = 0
    for r in nova.linhas:
        if (n(r.get(q_ent)) or 0) > 0:
            continue
        cnpj, codigo = str(r["c00"]), str(r["c01"])
        antes = r[situacao]
        b = blocos.get((cnpj, codigo))
        if b and (n(b.get("e_quantidade")) or 0) > 0:
            item = dict(b)
            item.update({"cnpj": cnpj, "codigo": codigo, "situacao": antes,
                         "cad_descricao": (cad.get((cnpj, codigo)) or (None, None))[0],
                         "s_quantidade": r.get(t["SAÍDA - Quantidade"]), "s_valor": r.get(t["SAÍDA - Valor Total"]),
                         "s_descricao": _sem_outras(r.get(t["DESCRIÇÃO NA SAÍDA (como saiu na venda: cupom / NF-e)"]))})
            f, diagnostico, custo, preco, razao = fator_da_caixa(item)
            if f:
                aplicar_fator(item, f)
            if diagnostico:
                conferir.append([cnpj, codigo, "", item.get("cad_descricao") or "",
                                 ", ".join(sorted(item.get("e_unidades") or [])[:4]), "", "", item.get("e_linhas") or 0,
                                 n(item.get("e_quantidade")) or 0.0, custo, preco, razao,
                                 "sim" if item.get("convertido_0220") else "não", diagnostico, None, None])
            valores = linha_dados(item)
            for j in COLUNAS_DA_ENTRADA:
                if j == 20 and not valores[j]:
                    continue
                r[ids[j]] = None if valores[j] == "" else valores[j]
            r[ids[3]] = f"compra {rotulo}: {valores[3]}"
            if antes in SEM_PAR_DA_SERIE:
                r[situacao] = V9_MESMO_CODIGO
            caso, alvo, motivo = "compra no mesmo código", codigo, ""
        elif antes in SEM_PAR_DA_SERIE:
            g = ean(r.get(t["EAN"]))
            alvos = por_ean.get((cnpj, g), set()) - {codigo} if g else set()
            motivo = "mesmo EAN no cadastro"
            if not alvos:
                d = sem_acento((cad.get((cnpj, codigo)) or (None, None))[0]).strip()
                alvos = por_desc.get((cnpj, d), set()) - {codigo} if d else set()
                motivo = "descrição do cadastro exatamente igual"
            if len(alvos) != 1:
                ambiguos += len(alvos) > 1
                continue
            alvo = next(iter(alvos))
            b = blocos[(cnpj, alvo)]
            unidade = r.get(t["SAÍDA - Unidade"]) or r.get(t["ENTRADA - Unidade"]) or ""
            r.update({ids[9]: alvo, ids[10]: f"compra {rotulo}: {b.get('e_descricao') or b.get('descricao_0200') or ''}",
                      ids[11]: ean(b.get("ean_0200")),
                      ids[12]: f"o outro é comprado ({rotulo}); este é vendido",
                      ids[13]: f"{n(b.get('e_quantidade')) or 0:,.0f} → {n(r.get(t['SAÍDA - Quantidade'])) or 0:,.0f}",
                      ids[14]: f"{motivo} (compra {rotulo})",
                      ids[15]: f"{unidade} × {', '.join(sorted(b.get('e_unidades') or []))}"})
            r[situacao] = V9_OUTRO_CODIGO
            caso = "código de entrada com o mesmo EAN/descrição"
        else:
            continue
        r["_cor"] = "complemento"
        mudadas[caso] += 1
        complemento.append([cnpj, codigo, antes, r[situacao], caso, alvo, motivo,
                            b.get("e_descricao") or b.get("descricao_0200") or "", ean(b.get("ean_0200")) or "",
                            lista(b.get("e_ncms")), lista(b.get("e_unidades")), lista(b.get("e_conversoes"), 4),
                            n(b.get("e_quantidade")), n(b.get("e_valor")), media(b.get("e_valor"), b.get("e_quantidade")),
                            b.get("e_data_min"), b.get("e_data_max"), b.get("e_nfs"), lista(b.get("e_fornecedores")),
                            lista(b.get("e_csts")), lista(b.get("e_cfops"))])
    log.info("v9: %s; %d sem par com mais de um código candidato (ficaram como estavam)", dict(mudadas), ambiguos)

    # Sem par perde quem deixou de ser; Conferir unidade ganha o fator da caixa das compras novas
    sem_par = nova.aba("Sem par")
    sp_antes = len(sem_par["linhas"])
    resolvidos = {(c[0], c[1]) for c in complemento if c[3] in (V9_MESMO_CODIGO, V9_OUTRO_CODIGO)}
    sem_par["linhas"] = [r for r in sem_par["linhas"] if (str(r[0]), str(r[1])) not in resolvidos]
    aba_cu = nova.aba("Conferir unidade")
    cu_antes = len(aba_cu["linhas"])
    for r in conferir:
        aba_cu["linhas"].append(r + [None] * (len(aba_cu["cabecalho"]) - 1 - len(r)) + [f"compra {rotulo} (v9)"])
    nova.abas.append({"nome": "Complemento 2025", "versao": "v9", "novas": {}, "amarelas": set(), "linhas": complemento,
                      "cabecalho": ["CNPJ da filial", "COD_ITEM", "Situação antes (v8)", "Situação agora (v9)", "Caso",
                                    "Código de entrada", "Por que ligou (2º caso)",
                                    f"Descrição na entrada ({rotulo})", "EAN (0200)", "NCM", "Unidade na nota",
                                    "Conversão aplicada (nota → cadastro)", "Quantidade de entrada",
                                    "Valor Total de entrada", "Valor Unitário Médio", "Data Mínima", "Data Máxima",
                                    "Quantidade de NFs", "CNPJs (fornecedores)", "CST ICMS / CSOSN", "CFOPs"]})
    resumo = nova.aba("Resumo por filial")
    por_filial = Counter(c[0] for c in complemento)
    j = nova.coluna_na_aba("Resumo por filial", f"v9: linhas complementadas com compras de {rotulo}", "v9")
    for r in resumo["linhas"]:
        r[j] = len(complemento) if str(r[0]) == "TODAS" else por_filial.get(str(r[0]), 0)

    titulos = {c["id"]: c["titulo"] for c in nova.colunas}
    permitidas = {titulos[ids[j]] for j in COLUNAS_DA_ENTRADA + COLUNAS_DO_OUTRO_CODIGO} | {"Situação do item"}
    numeros = {"periodo": rotulo, "partes": len(partes), "compras_filial_codigo": len(blocos),
               "por_caso": dict(mudadas), "linhas_mudadas": len(complemento), "ambiguos": ambiguos,
               "sem_par": [sp_antes, len(sem_par["linhas"])], "conferir_unidade": [cu_antes, len(aba_cu["linhas"])],
               "segundos": round(time.time() - inicio),
               "esperado": {"entraram": 0, "sairam": 0, "colunas": permitidas}}
    situacoes = Counter(c[3] for c in complemento)
    linhas_sit = "\n".join(f"    {s}: {num(q)}" for s, q in situacoes.most_common())
    nova.leia_me.insert(0, {"versao": "v9", "data": time.strftime("%d/%m/%Y"), "texto": f"""\
POR QUÊ: as entradas da base começam em 10/2025. Quem não comprou desde então aparecia como '— sem compra nesta
  filial', mesmo tendo comprado antes. As compras de {rotulo} (C170 de entrada da EFD, {num(len(partes))} arquivos, com a conversão
  do 0220 das próprias EFDs) completam essas linhas.
O QUE MUDOU: {num(len(complemento))} linhas, todas em VERDE:
  - comprou o próprio código em {rotulo} ({num(mudadas['compra no mesmo código'])} linhas): as colunas de entrada (T a AR e BI a BM) recebem essas
    compras e a descrição na entrada começa por 'compra {rotulo}:'. Se era sem par, a situação passa a
    '{V9_MESMO_CODIGO}'; nas outras situações (coberta pelo estoque, sem movimento) só a entrada muda;
  - não comprou o próprio código e era sem par ({num(mudadas['código de entrada com o mesmo EAN/descrição'])} linhas): outro código da mesma filial, comprado em
    {rotulo}, com o mesmo EAN ou a mesma descrição de cadastro (o critério da unificação da v5, com um alvo só) vai
    para as colunas J a P, e a situação passa a '{V9_OUTRO_CODIGO}'.
    {num(ambiguos)} sem par tinham mais de um código candidato e ficaram como estavam.
{linhas_sit}
  O fator da caixa da v5 foi aplicado também nessas compras; os casos a conferir entram na aba Conferir unidade
  ({num(cu_antes)} → {num(len(aba_cu['linhas']))}).
SEM PAR: {num(sp_antes)} → {num(len(sem_par['linhas']))} linhas (saem as que deixaram de ser sem par).
ABA NOVA: 'Complemento 2025', uma linha por linha mudada, com a situação de antes e de agora e a conta das compras.
RESUMO POR FILIAL: coluna nova no fim com as linhas complementadas.
NADA MAIS MUDOU: só as colunas de entrada, J a P e a situação, e só nessas linhas (ver validacao_v9_contra_v8.json)."""})
    log.info("v9 pronta: %s", {k: v for k, v in numeros.items() if k != "esperado"})
    return nova, numeros


def _sem_outras(texto) -> str:
    """A descrição sem o '(+N outras)' do fim e sem o aviso de 'sem venda'."""
    t = str(texto or "")
    if t.startswith("— sem "):
        return ""
    i = t.rfind(" (+")
    return t[:i] if i > 0 and t.endswith(" outras)") else t


# ---------------------------------------------------------------------------
# v10: o item entra com outro código (balança "(E)", caixa → UN, recadastro)
# ---------------------------------------------------------------------------
V10 = ("complemento v10: entra com outro código (código de compra → código da balança (E), caixa→UN, "
       "recadastro) — par revisado")
FONTE_APROVADO = "de-para aprovado no sistema"


def pares_da_v10(execucao_razao: str, confirmados: str | None) -> list[dict]:
    """Os pares código de entrada → código de venda: os aprovados no sistema e os revisados para a v10."""
    con = duckdb.connect()
    pares = [{"cnpj": str(c), "origem": str(o), "destino": str(d), "fator": float(f), "fonte": FONTE_APROVADO,
              "motivo": "aprovado no de-para do sistema (usado na razão)"}
             for c, o, d, f in con.execute(f"""SELECT cnpj, codigo_origem, codigo_destino, fator
                 FROM read_parquet('{_caminho(execucao_razao, "depara.parquet")}')""").fetchall()]
    con.close()
    if confirmados:
        import json

        with open(confirmados, encoding="utf-8") as f:
            extra = json.load(f)
        vistos = {(p["cnpj"], p["origem"]) for p in pares}
        for p in extra:
            if (p["cnpj"], p["origem"]) in vistos:
                log.warning("v10: par revisado repete código de entrada já aprovado no sistema: %s", p)
                continue
            pares.append({**p, "fator": float(p.get("fator") or 1)})
    log.info("v10: %d pares (%s)", len(pares), dict(Counter(p["fonte"] for p in pares)))
    return pares


def passo_v10(anterior: Estado, execucao_base: str, execucao_razao: str,
              confirmados: str | None) -> tuple[Estado, dict]:
    """O sem par que vende por um código e entra por outro ganha o código de entrada nas colunas J a P.

    Particularidade desta base: o caso típico é o item pesado na loja, que
    vende pelo código com o marcador "(E)" da balança e entra pelo código sem
    ele. Os pares vêm de duas fontes, ambas revisadas: o de-para aprovado no
    sistema (que a razão já usa) e os pares que dois revisores independentes
    confirmaram (a busca do README — mesma filial, código que entra e quase não
    vende, NCM de 4 dígitos, descrição sem palavras de embalagem — e os
    pendentes do de-para do sistema).

    Diferente do projeto de referência, a entrada do código de entrada NÃO é
    copiada para as colunas de entrada aqui: lá ela saiu inteira em cada linha
    ligada (o defeito que a v11 corrigiu). Aqui ela entra só na v11, já
    dividida entre as linhas que abastece.
    """
    inicio = time.time()
    nova = anterior.copiar("v10")
    t = {c["titulo"]: c["id"] for c in nova.colunas}
    ids = [c["id"] for c in nova.colunas]
    situacao = t["Situação do item"]
    pares = pares_da_v10(execucao_razao, confirmados)
    por_destino: dict[tuple[str, str], list[dict]] = {}
    for p in pares:
        por_destino.setdefault((p["cnpj"], p["destino"]), []).append(p)

    con = duckdb.connect(_caminho(execucao_base, "relatorio_v5.duckdb"), read_only=True)
    ent = {(c, k): (float(q or 0), float(v or 0), d, u) for c, k, q, v, d, u in con.execute(
        "SELECT cnpj, codigo, quantidade, valor, descricao, unidades FROM ent").fetchall()}
    cad = {(c, k): (d, g, u) for c, k, d, g, u in con.execute(
        "SELECT cnpj, codigo, descricao, codigo_barras, unidade FROM cad").fetchall()}
    con.close()

    aba, ligados, sem_compra = [], Counter(), 0
    for r in nova.linhas:
        cnpj, codigo = str(r["c00"]), str(r["c01"])
        candidatos = por_destino.get((cnpj, codigo))
        if not candidatos or r[situacao] not in SEM_PAR_DA_SERIE:
            continue
        com_compra = [p for p in candidatos if ent.get((cnpj, p["origem"]), (0,))[0] > 0]
        qs = n(r.get(t["SAÍDA - Quantidade"])) or 0.0
        for p in candidatos:
            qe, ve, de, ue = ent.get((cnpj, p["origem"]), (0.0, 0.0, None, None))
            cd, cg, cu = cad.get((cnpj, p["origem"]), (None, None, None))
            aba.append([cnpj, codigo, r.get(t["DESCRIÇÃO NA SAÍDA (como saiu na venda: cupom / NF-e)"]),
                        p["origem"], de or cd or "", ean(cg) or "", p["fonte"], p["motivo"], p["fator"],
                        qe, ve, qs, f"{r.get(t['SAÍDA - Unidade']) or ''} × {lista(ue) or cu or ''}",
                        r[situacao], "ligado" if p in com_compra else
                        "não ligado: o código de entrada não tem compra no período da base"])
        if not com_compra:
            sem_compra += 1
            continue
        descr = [ent[(cnpj, p["origem"])][2] or (cad.get((cnpj, p["origem"])) or ("",))[0] or "" for p in com_compra]
        eans = [ean((cad.get((cnpj, p["origem"])) or (None, None))[1]) or "" for p in com_compra]
        unidades = sorted({u for p in com_compra for u in (ent[(cnpj, p["origem"])][3] or [])})
        qe_total = sum(ent[(cnpj, p["origem"])][0] * p["fator"] for p in com_compra)
        r.update({ids[9]: ", ".join(p["origem"] for p in com_compra), ids[10]: " | ".join(descr),
                  ids[11]: ", ".join(x for x in eans if x) or None,
                  ids[12]: "o outro é comprado; este é vendido",
                  ids[13]: f"{qe_total:,.0f} → {qs:,.0f}",
                  ids[14]: "; ".join(sorted({p["motivo"] for p in com_compra})),
                  ids[15]: f"{r.get(t['SAÍDA - Unidade']) or ''} × {', '.join(unidades)}"})
        r[situacao] = V10
        r["_cor"] = "complemento"
        for p in com_compra:
            ligados[p["fonte"]] += 1
    linhas_ligadas = {(str(x[0]), str(x[1])) for x in aba if x[-1] == "ligado"}
    log.info("v10: %d linhas ligadas (%s); %d sem par com par cujo código de entrada não comprou no período",
             len(linhas_ligadas), dict(ligados), sem_compra)

    sem_par = nova.aba("Sem par")
    sp_antes = len(sem_par["linhas"])
    sem_par["linhas"] = [x for x in sem_par["linhas"] if (str(x[0]), str(x[1])) not in linhas_ligadas]
    nova.abas.append({"nome": "Entra com outro código (v10)", "versao": "v10", "novas": {}, "amarelas": set(),
                      "linhas": aba,
                      "cabecalho": ["CNPJ da filial", "COD_ITEM (venda)", "Descrição na venda", "Código de entrada",
                                    "Descrição na entrada", "EAN do código de entrada", "De onde veio o par",
                                    "Por que é o mesmo produto", "Fator do par",
                                    "Quantidade de entrada do código de entrada (base)",
                                    "Valor Total de entrada do código de entrada (base)", "Quantidade vendida",
                                    "Unidade (venda × entrada)", "Situação antes (v9)", "Resultado"]})
    resumo = nova.aba("Resumo por filial")
    por_filial = Counter(c for c, _ in linhas_ligadas)
    j = nova.coluna_na_aba("Resumo por filial", "v10: sem par ligados a um código de entrada", "v10")
    for x in resumo["linhas"]:
        x[j] = len(linhas_ligadas) if str(x[0]) == "TODAS" else por_filial.get(str(x[0]), 0)

    titulos = {c["id"]: c["titulo"] for c in nova.colunas}
    numeros = {"pares": len(pares), "linhas_ligadas": len(linhas_ligadas), "por_fonte": dict(ligados),
               "sem_compra_no_periodo": sem_compra, "sem_par": [sp_antes, len(sem_par["linhas"])],
               "segundos": round(time.time() - inicio),
               "esperado": {"entraram": 0, "sairam": 0,
                            "colunas": {titulos[ids[j]] for j in COLUNAS_DO_OUTRO_CODIGO} | {"Situação do item"}}}
    fontes = Counter(p["fonte"] for p in pares)
    nova.leia_me.insert(0, {"versao": "v10", "data": time.strftime("%d/%m/%Y"), "texto": f"""\
POR QUÊ: o item vende por um código e entra na loja por outro. Nesta rede o caso típico é o item pesado na loja: vende
  pelo código com o marcador '(E)' da balança e é comprado (ou transferido) pelo código sem ele. Como o EAN é diferente,
  a unificação da v5 (EAN ou descrição igual) não liga os dois, e a venda aparecia como sem par.
DE ONDE VÊM OS PARES (todos revisados):
  - o de-para aprovado no sistema, o mesmo que a razão da Ficha 3 já usa: {num(fontes[FONTE_APROVADO])} pares;
  - pares que DOIS REVISORES INDEPENDENTES confirmaram (só entrou o que os dois confirmaram): {num(sum(q for f, q in fontes.items() if f != FONTE_APROVADO))} pares de filial,
    vindos da busca do método (mesma filial, código que entra e quase não vende, mesmo NCM de 4 dígitos, mesma
    descrição sem as palavras de embalagem) e dos pares pendentes do de-para do sistema. Sabor, tamanho de varejo ou
    variante diferentes contam como produto diferente.
O QUE MUDOU: {num(len(linhas_ligadas))} linhas deixaram de ser sem par. Ficam em VERDE, com a situação '{V10}',
  e o código de entrada nas colunas J a P (código, descrição, EAN, quem é comprado e quem é vendido, quantidade
  compra → venda, por que ligou, unidades).
  {num(sem_compra)} sem par tinham par, mas o código de entrada não comprou no período da base: ficaram como estavam.
A ENTRADA DO CÓDIGO DE ENTRADA ainda NÃO está nas colunas de entrada dessas linhas: ela entra na v11, dividida entre as
  linhas que abastece (no projeto de referência ela foi copiada inteira para cada linha nesta versão, e isso
  precisou ser corrigido depois).
SEM PAR: {num(sp_antes)} → {num(len(sem_par['linhas']))} linhas.
ABA NOVA: 'Entra com outro código (v10)', um par por linha, com a fonte, o motivo e o resultado.
RESUMO POR FILIAL: coluna nova no fim com os sem par ligados.
NADA MAIS MUDOU: só as colunas J a P e a situação, e só nessas linhas (ver validacao_v10_contra_v9.json)."""})
    log.info("v10 pronta: %s", {k: v for k, v in numeros.items() if k != "esperado"})
    return nova, numeros


# ---------------------------------------------------------------------------
# v11: a entrada do código de entrada dividida entre as linhas que ela abastece
# ---------------------------------------------------------------------------
RATEADOS = ("e_quantidade", "e_devolucao", "e_valor", "e_icms_total", "e_bcst_total")


def _somar_entradas(blocos: list[dict]) -> dict:
    """Junta os blocos de entrada de mais de um código de entrada (linha com dois pares)."""
    if len(blocos) == 1:
        return dict(blocos[0])
    junto = dict(blocos[0])
    for b in blocos[1:]:
        for c in RATEADOS + ("e_itens_sem_bcst", "e_linhas", "e_nfs", "e_nfs_sem_bcst", "e_nfs_sem_st"):
            if b.get(c) is not None:
                junto[c] = (n(junto.get(c)) or 0) + n(b[c])
        for c in ("e_unit_min", "e_icms_min", "e_bcst_min", "e_mva_min", "e_data_min"):
            if b.get(c) is not None:
                junto[c] = b[c] if junto.get(c) is None else min(junto[c], b[c])
        for c in ("e_unit_max", "e_icms_max", "e_bcst_max", "e_mva_max", "e_data_max"):
            if b.get(c) is not None:
                junto[c] = b[c] if junto.get(c) is None else max(junto[c], b[c])
        for c in ("e_fornecedores", "e_cfops", "e_csts", "e_conversoes", "e_unidades", "e_ncms"):
            junto[c] = sorted(set(junto.get(c) or []) | set(b.get(c) or []))
        junto["e_tem_st"] = bool(junto.get("e_tem_st")) or bool(b.get("e_tem_st"))
        junto["e_descricoes"] = (junto.get("e_descricoes") or 0) + (b.get("e_descricoes") or 0)
    return junto


def outras_descricoes(execucao_base: str, chaves: list[tuple[str, str]]) -> list[list]:
    """Os textos de cada filial + código, com quantas linhas e quanto valor, dos dois lados.

    A descrição na planilha é a de maior valor; '(+N outras)' avisa que há mais.
    Fontes desta base: o relatório do ERP (saídas e entradas) e as notas de
    compra (descrição complementar do C170). Não há XML.
    """
    con = duckdb.connect()
    con.execute(f"SET memory_limit = '{os.environ.get('CAT_MEMORIA_ANALITICA', '3GB')}'")
    _tabela_temp(con, "chaves", ["cnpj", "codigo"], chaves)
    linhas = con.execute(f"""
        SELECT m.cnpj, m.codigo, m.operacao,
               CASE WHEN nullif(trim(m.descricao_relatorio), '') IS NOT NULL THEN 'relatório do ERP'
                    ELSE 'nota (descrição complementar)' END AS fonte,
               coalesce(nullif(trim(m.descricao_relatorio), ''), nullif(trim(m.descricao_complementar), '')) AS texto,
               count(*) AS linhas, sum(m.valor - coalesce(m.desconto, 0)) AS valor,
               min(m.data) AS primeira, max(m.data) AS ultima
        FROM read_parquet('{_caminho(execucao_base, "movimentos.parquet")}') m
        JOIN chaves k ON k.cnpj = m.cnpj AND k.codigo = m.codigo
        WHERE coalesce(nullif(trim(m.descricao_relatorio), ''), nullif(trim(m.descricao_complementar), '')) IS NOT NULL
        GROUP BY ALL
        ORDER BY 1, 2, 3, 7 DESC
    """).fetchall()
    con.close()
    return [[c, k, "venda" if op == "saida" else "compra", f, t, q, n(v), p, u] for c, k, op, f, t, q, v, p, u in linhas]


def passo_v11(anterior: Estado, execucao_base: str) -> tuple[Estado, dict]:
    """A entrada do código de entrada da v10 é dividida entre as linhas que ela abastece.

    A parte de cada linha é a sua venda do período, convertida para a unidade
    de entrada pelo fator do par. O próprio código de entrada entra no rateio
    quando também vende com o próprio código; se ele tem linha na planilha, ela
    fica com a sua parte e fica em AZUL. Nas linhas ligadas, as colunas de
    entrada recebem o bloco do código de entrada com a quantidade, a devolução,
    o valor (e os totais de ICMS e de base do ST) multiplicados pela parte;
    unitários, médias, datas e NFs são os do código de entrada. A coluna M diz a
    parte e com quem a linha divide.

    Também entra a aba 'Outras descrições': os outros textos do mesmo código
    quando a descrição termina em '(+N outras)'.
    """
    inicio = time.time()
    nova = anterior.copiar("v11")
    t = {c["titulo"]: c["id"] for c in nova.colunas}
    ids = [c["id"] for c in nova.colunas]
    situacao = t["Situação do item"]
    ligadas = [r for r in nova.linhas if r[situacao] == V10]
    pares = {}
    for r in ligadas:
        for origem in str(r[ids[9]]).split(", "):
            pares.setdefault((str(r["c00"]), origem), []).append(r)
    chaves = sorted(set(pares) | {(str(r["c00"]), str(r["c01"])) for r in ligadas})
    base = {(i["cnpj"], i["codigo"]): i for i in _itens_da_base(_caminho(execucao_base, "relatorio_v5.duckdb"), chaves)}
    por_chave = {(str(r["c00"]), str(r["c01"])): r for r in nova.linhas}

    rateio, partes_da_linha, proprios = [], {}, 0
    for (cnpj, origem), destinos in sorted(pares.items()):
        o = base[(cnpj, origem)]
        pesos = [(str(r["c01"]), n(r.get(t["SAÍDA - Quantidade"])) or 0.0, "venda ligada (v10)") for r in destinos]
        proprio = n(o.get("s_quantidade")) or 0.0
        if proprio > 0:
            pesos.append((origem, proprio, "o próprio código de entrada, que também vende"))
        total = sum(p for _, p, _ in pesos)
        for codigo, peso, papel in pesos:
            parte = peso / total if total else 1.0 / len(pesos)
            partes_da_linha.setdefault((cnpj, codigo), []).append((origem, parte, [c for c, _, _ in pesos if c != codigo]))
            rateio.append([cnpj, origem, o.get("e_descricao") or o.get("cad_descricao") or "",
                           n(o.get("e_quantidade")), n(o.get("e_devolucao")), n(o.get("e_valor")),
                           codigo, papel, peso, 1.0, peso, parte,
                           (n(o.get("e_quantidade")) or 0) * parte, (n(o.get("e_devolucao")) or 0) * parte,
                           (n(o.get("e_valor")) or 0) * parte,
                           "linha na planilha" if (cnpj, codigo) in por_chave else "sem linha na planilha"])

    mudadas_ligadas = mudadas_proprias = 0
    for (cnpj, codigo), partes in partes_da_linha.items():
        r = por_chave.get((cnpj, codigo))
        if r is None:
            continue
        explicacao = "; ".join(
            f"{p:.1%} da entrada do código {origem}" + (f", dividida com {', '.join(outros)}" if outros else "")
            for origem, p, outros in partes)
        if r[situacao] == V10:
            blocos = []
            for origem, p, _ in partes:
                b = {k: v for k, v in base[(cnpj, origem)].items() if k.startswith("e_")}
                for c in RATEADOS:
                    if b.get(c) is not None:
                        b[c] = n(b[c]) * p
                blocos.append(b)
            item = dict(base[(cnpj, codigo)])
            item.update(_somar_entradas(blocos))
            item["situacao"] = r[situacao]
            valores = linha_dados(item)
            for j in COLUNAS_DA_ENTRADA:
                if j == 20 and not valores[j]:
                    continue
                r[ids[j]] = None if valores[j] == "" else valores[j]
            r[ids[3]] = f"rateio do código {', '.join(o for o, _, _ in partes)}: {valores[3]}"
            r[ids[12]] = f"o outro é comprado; este é vendido — fica com {explicacao}"
            mudadas_ligadas += 1
        else:
            # o próprio código de entrada: fica com a sua parte, em azul
            p = sum(x for _, x, _ in partes)
            for titulo, campo in (("ENTRADA - Quantidade", "e_quantidade"),
                                  ("ENTRADA - Quantidade - Devolução", "e_devolucao"),
                                  ("ENTRADA - Valor Total", "e_valor")):
                if r.get(t[titulo]) is not None:
                    r[t[titulo]] = n(r[t[titulo]]) * p
            r[ids[12]] = f"código de entrada rateado: fica com {explicacao}"
            r["_cor"] = "rateio"
            mudadas_proprias += 1
            proprios += 1
    log.info("v11: %d códigos de entrada rateados; %d linhas ligadas recebem a entrada; %d linhas do próprio "
             "código de entrada ficam com a sua parte", len(pares), mudadas_ligadas, mudadas_proprias)

    # outras descrições: de toda linha cuja descrição termina em "(+N outras)"
    d_ent, d_sai = t["DESCRIÇÃO NA ENTRADA (como veio na nota de compra)"], \
        t["DESCRIÇÃO NA SAÍDA (como saiu na venda: cupom / NF-e)"]
    com_outras = sorted({(str(r["c00"]), str(r["c01"])) for r in nova.linhas
                         if str(r.get(d_ent) or "").endswith(" outras)") or str(r.get(d_sai) or "").endswith(" outras)")})
    textos = outras_descricoes(execucao_base, com_outras)
    log.info("v11: %d linhas com '(+N outras)'; %d textos na aba Outras descrições", len(com_outras), len(textos))

    nova.abas.append({"nome": "Rateio v11", "versao": "v11", "novas": {}, "amarelas": set(), "linhas": rateio,
                      "cabecalho": ["CNPJ da filial", "Código de entrada", "Descrição na entrada",
                                    "Entrada do código - Quantidade", "Entrada do código - Quantidade - Devolução",
                                    "Entrada do código - Valor Total", "Linha (COD_ITEM)", "Papel",
                                    "Venda do período - Quantidade", "Fator do par",
                                    "Venda convertida - Quantidade", "Parte", "Quantidade rateada",
                                    "Quantidade rateada - Devolução", "Valor rateado", "Na planilha?"]})
    nova.abas.append({"nome": "Outras descrições", "versao": "v11", "novas": {}, "amarelas": set(), "linhas": textos,
                      "cabecalho": ["CNPJ da filial", "COD_ITEM", "Lado", "Fonte", "Texto", "Linhas",
                                    "Valor Total", "Data Mínima", "Data Máxima"]})
    titulos = {c["id"]: c["titulo"] for c in nova.colunas}
    permitidas = {titulos[ids[j]] for j in COLUNAS_DA_ENTRADA} | {titulos[ids[12]]}
    numeros = {"codigos_de_entrada": len(pares), "linhas_ligadas": mudadas_ligadas, "linhas_proprias": mudadas_proprias,
               "linhas_do_rateio": len(rateio), "com_outras": len(com_outras), "textos": len(textos),
               "segundos": round(time.time() - inicio),
               "esperado": {"entraram": 0, "sairam": 0, "colunas": permitidas}}
    nova.leia_me.insert(0, {"versao": "v11", "data": time.strftime("%d/%m/%Y"), "texto": f"""\
POR QUÊ: na v10 a venda ligada ganhou o código de entrada (colunas J a P), mas não a entrada. A entrada do código de
  entrada abastece todas as linhas ligadas a ele e, às vezes, a venda do próprio código: copiá-la inteira em cada linha
  contaria a mesma compra mais de uma vez (o defeito do projeto de referência).
REGRA: a entrada do código de entrada é dividida entre as linhas que ela abastece, na proporção da venda do período de
  cada uma, convertida para a unidade de entrada pelo fator do par (todos os pares desta base têm fator 1). O próprio
  código de entrada entra no rateio quando também vende com o próprio código.
O QUE MUDOU: {num(len(pares))} códigos de entrada rateados, em {num(len(rateio))} partes:
  - {num(mudadas_ligadas)} linhas ligadas (verdes) recebem nas colunas de entrada o bloco do código de entrada: quantidade, devolução,
    valor total e os totais de ICMS e de base do ST multiplicados pela parte; unitários, médias, datas, NFs,
    fornecedores e MVA são os do código de entrada. A descrição na entrada começa por 'rateio do código ...';
  - {num(mudadas_proprias)} linhas do próprio código de entrada ficam só com a sua parte da quantidade, da devolução e do valor, em AZUL.
  A coluna M diz a parte da linha e com quem ela divide. A situação não muda.
ABAS NOVAS: 'Rateio v11', com a conta completa (venda de cada linha, parte, quantidade e valor rateados);
  'Outras descrições', com os outros textos do mesmo código quando a descrição termina em '(+N outras)' — {num(len(com_outras))} linhas,
  {num(len(textos))} textos. Fontes: o relatório do ERP e a descrição complementar das notas (esta base não tem XML).
NADA MAIS MUDOU: só as colunas de entrada e a M, e só nessas linhas (ver validacao_v11_contra_v10.json)."""})
    log.info("v11 pronta: %s", {k: v for k, v in numeros.items() if k != "esperado"})
    return nova, numeros


# ---------------------------------------------------------------------------
# v12: descrição e origem para o item sem 0200 na própria filial
# ---------------------------------------------------------------------------
def _lojas(partes_c170: str | None) -> dict[str, str]:
    """CNPJ → nome da loja (0005 FANTASIA da EFD mais recente), pelos marcadores das partes do C170."""
    import glob
    import json

    lojas: dict[str, tuple[str, str]] = {}
    for marcador in glob.glob(os.path.join(partes_c170 or "", "*.parquet.json")):
        with open(marcador, encoding="utf-8") as f:
            m = json.load(f)
        if m.get("fantasia") and m["competencia"] >= lojas.get(m["cnpj"], ("", ""))[0]:
            lojas[m["cnpj"]] = (m["competencia"], m["fantasia"])
    return {c: v[1] for c, v in lojas.items()}


def cadastro_de_outra_filial(execucao_base: str, partes_c170: str | None,
                             chaves: list[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    """Para cada filial + código sem 0200 na própria filial, o cadastro de onde a descrição vem.

    1º o 0200 de outra filial na base, o mais recente (no empate, a filial de
    menor CNPJ); 2º, se nenhuma filial tem o código no 0200 da base, a nota de
    entrada mais recente de qualquer filial (C170 da EFD, desde 2020), com o
    cadastro do 0200 daquele arquivo. Avisa quando a rede tem mais de um texto.
    """
    con = duckdb.connect()
    con.execute(f"SET memory_limit = '{os.environ.get('CAT_MEMORIA_ANALITICA', '3GB')}'")
    _tabela_temp(con, "chaves", ["cnpj", "codigo"], chaves)
    achados: dict[tuple[str, str], dict] = {}
    for c, k, oc, comp, d, g, u, ncm, cest, textos in con.execute(f"""
        WITH cad AS (
            SELECT k.cnpj, k.codigo, i.cnpj AS outra, i.competencia, i.descricao, i.codigo_barras, i.unidade, i.ncm,
                   i.cest,
                   row_number() OVER (PARTITION BY k.cnpj, k.codigo ORDER BY i.competencia DESC, i.cnpj) AS ordem,
                   count(DISTINCT upper(trim(i.descricao))) OVER (PARTITION BY k.cnpj, k.codigo) AS textos
            FROM chaves k
            JOIN read_parquet('{_caminho(execucao_base, "itens.parquet")}') i
              ON i.codigo = k.codigo AND i.cnpj <> k.cnpj AND nullif(trim(i.descricao), '') IS NOT NULL)
        SELECT cnpj, codigo, outra, competencia, descricao, codigo_barras, unidade, ncm, cest, textos
        FROM cad WHERE ordem = 1
    """).fetchall():
        achados[(c, k)] = {"fonte": "0200", "filial": oc, "quando": str(comp), "descricao": d, "ean": g,
                           "unidade": u, "ncm": ncm, "cest": cest, "textos": textos}
    faltam = [x for x in chaves if x not in achados]
    if faltam and partes_c170:
        import glob
        import json

        cnpj_da_parte = {}
        for marcador in glob.glob(os.path.join(partes_c170, "*.parquet.json")):
            with open(marcador, encoding="utf-8") as f:
                m = json.load(f)
            cnpj_da_parte[_caminho(marcador[:-len(".json")])] = m["cnpj"]
        _tabela_temp(con, "faltam", ["cnpj", "codigo"], faltam)
        _tabela_temp(con, "parte", ["arquivo", "cnpj"], [(k.replace("/", os.sep), v) for k, v in cnpj_da_parte.items()])
        for c, k, oc, quando, d, g, u, ncm, cest, textos in con.execute(f"""
            WITH notas AS (
                SELECT f.cnpj, f.codigo, p.cnpj AS outra,
                       coalesce(TRY_STRPTIME(nullif(r.DT_E_S, ''), '%d%m%Y'), TRY_STRPTIME(r.DT_DOC, '%d%m%Y'))::DATE AS quando,
                       r.DESCR_ITEM AS descricao, r.COD_BARRA AS ean, r.UNID AS unidade, r.NCM AS ncm, r.CEST AS cest
                FROM read_parquet('{_caminho(partes_c170, "*.parquet")}', filename = true) r
                JOIN faltam f ON f.codigo = r.COD_ITEM
                JOIN parte p ON p.arquivo = replace(r.filename, '/', '\\')
                WHERE nullif(trim(r.DESCR_ITEM), '') IS NOT NULL),
            ordenadas AS (
                SELECT *, row_number() OVER (PARTITION BY cnpj, codigo ORDER BY quando DESC, outra) AS ordem,
                       count(DISTINCT upper(trim(descricao))) OVER (PARTITION BY cnpj, codigo) AS textos
                FROM notas)
            SELECT cnpj, codigo, outra, quando, descricao, ean, unidade, ncm, cest, textos FROM ordenadas WHERE ordem = 1
        """).fetchall():
            achados[(c, k)] = {"fonte": "nota", "filial": oc, "quando": str(quando), "descricao": d, "ean": g,
                               "unidade": u, "ncm": ncm, "cest": cest, "textos": textos}
    con.close()
    return achados


def passo_v12(anterior: Estado, execucao_base: str, partes_c170: str | None) -> tuple[Estado, dict]:
    """O item que não tem 0200 na própria filial ganha a descrição e o cadastro de outra filial.

    O código do item é o mesmo em toda a rede. Particularidade desta base: a
    descrição na venda já vem do relatório do ERP, então o que falta é o
    cadastro (descrição do 0200, EAN, CEST, unidade) e a descrição na entrada.
    Preenche-se só o que está vazio: D (o '— cadastro:' vazio vira '—
    cadastro de outra filial: ...' ou '— nota de outra filial: ...'), E (se
    vazia), G, AS, AT e AX. A coluna nova 'v12: ORIGEM DA DESCRIÇÃO' diz de onde
    veio. Na aba Sem par, o mesmo, com a coluna nova no fim. O de-para não é
    procurado de novo.
    """
    inicio = time.time()
    nova = anterior.copiar("v12")
    t = {c["titulo"]: c["id"] for c in nova.colunas}
    ids = [c["id"] for c in nova.colunas]
    con = duckdb.connect(_caminho(execucao_base, "relatorio_v5.duckdb"), read_only=True)
    com_0200 = set(con.execute("SELECT cnpj, codigo FROM cad").fetchall())
    con.close()
    alvos = sorted({(str(r["c00"]), str(r["c01"])) for r in nova.linhas} - com_0200)
    achados = cadastro_de_outra_filial(execucao_base, partes_c170, alvos)
    lojas = _lojas(partes_c170)
    log.info("v12: %d linhas sem 0200 na própria filial; %d com cadastro de outra filial (0200 %d, nota %d)",
             len(alvos), len(achados), sum(a["fonte"] == "0200" for a in achados.values()),
             sum(a["fonte"] == "nota" for a in achados.values()))

    origem = nova.nova_coluna("v12: ORIGEM DA DESCRIÇÃO", "v12")
    d_ent, d_sai = ids[3], ids[4]
    preencher = {ids[6]: "ean", t["SAÍDA - NCM"]: "ncm", t["SAÍDA - CEST"]: "cest", t["SAÍDA - Unidade"]: "unidade"}
    mudadas, por_situacao = 0, Counter()
    for r in nova.linhas:
        a = achados.get((str(r["c00"]), str(r["c01"])))
        if not a:
            continue
        rotulo = "cadastro de outra filial" if a["fonte"] == "0200" else "nota de outra filial"
        loja = lojas.get(a["filial"], "")
        quando = f"competência {a['quando']}" if a["fonte"] == "0200" else f"nota de {a['quando']}"
        texto = (f"{'0200' if a['fonte'] == '0200' else 'C170 (nota de entrada)'} da filial {loja} "
                 f"(CNPJ {a['filial']}), {quando}")
        if (a["textos"] or 0) > 1:
            texto += f" — atenção: a rede tem {a['textos']} textos diferentes para este código"
        r[origem] = texto
        for coluna in (d_ent, d_sai):
            v = str(r.get(coluna) or "")
            if not v.strip():
                r[coluna] = a["descricao"]
            elif v.rstrip().endswith("cadastro:"):
                r[coluna] = v.rstrip()[:-len("cadastro:")] + f"{rotulo}: {a['descricao']}"
        for coluna, campo in preencher.items():
            valor = ean(a["ean"]) if campo == "ean" else (a[campo] or None)
            if r.get(coluna) in (None, "") and valor:
                r[coluna] = valor
        mudadas += 1
        por_situacao[str(r[t["Situação do item"]])] += 1

    sem_par = nova.aba("Sem par")
    j = nova.coluna_na_aba("Sem par", "v12: ORIGEM DA DESCRIÇÃO", "v12")
    sp_mudadas = 0
    por_chave = {(str(r["c00"]), str(r["c01"])): r for r in nova.linhas}
    for x in sem_par["linhas"]:
        a = achados.get((str(x[0]), str(x[1])))
        if not a:
            continue
        x[j] = por_chave[(str(x[0]), str(x[1]))][origem]
        v = str(x[2] or "")
        if not v.strip():
            x[2] = a["descricao"]
        elif v.rstrip().endswith("cadastro:"):
            x[2] = v.rstrip()[:-len("cadastro:")] + f"cadastro de outra filial: {a['descricao']}"
        for pos, campo in ((3, "ean"), (4, "ncm"), (5, "unidade")):
            valor = ean(a["ean"]) if campo == "ean" else (a[campo] or None)
            if x[pos] in (None, "") and valor:
                x[pos] = valor
        sp_mudadas += 1

    titulos = {c["id"]: c["titulo"] for c in nova.colunas}
    permitidas = {titulos[c] for c in (d_ent, d_sai, *preencher)}
    sem_nada = len(alvos) - len(achados)
    numeros = {"sem_0200": len(alvos), "achados": len(achados), "linhas_mudadas": mudadas,
               "por_fonte": dict(Counter(a["fonte"] for a in achados.values())),
               "mais_de_um_texto": sum((a["textos"] or 0) > 1 for a in achados.values()),
               "sem_cadastro_em_lugar_nenhum": sem_nada, "sem_par_mudadas": sp_mudadas,
               "por_situacao": dict(por_situacao), "segundos": round(time.time() - inicio),
               "esperado": {"entraram": 0, "sairam": 0, "colunas": permitidas}}
    linhas_sit = "\n".join(f"    {s}: {num(q)}" for s, q in por_situacao.most_common())
    nova.leia_me.insert(0, {"versao": "v12", "data": time.strftime("%d/%m/%Y"), "texto": f"""\
POR QUÊ: {num(len(alvos))} linhas são de código que não aparece no 0200 da própria filial (ela só vende por cupom, e cupom não gera
  0200). Nelas a descrição na entrada ficava só com '— cadastro:' e faltavam o EAN, o CEST e a unidade.
DE ONDE VEM A DESCRIÇÃO (o código do item é o mesmo em toda a rede):
  - do 0200 de OUTRA FILIAL na base, o mais recente (no empate, a filial de menor CNPJ): {num(numeros['por_fonte'].get('0200', 0))} linhas;
  - da NOTA DE ENTRADA mais recente de qualquer filial (C170 da EFD, desde 2020), quando nenhuma filial tem o código no
    0200 da base: {num(numeros['por_fonte'].get('nota', 0))} linhas;
  - {num(sem_nada)} linhas não têm o código em cadastro nem nota de nenhuma filial e ficaram como estavam.
O QUE MUDOU: {num(mudadas)} linhas.
{linhas_sit}
  - a coluna D fica '… — cadastro de outra filial: …' (ou '… — nota de outra filial: …'); a E só é preenchida se estava
    vazia (nesta base a descrição na venda já vem do relatório do ERP);
  - as colunas G (EAN), AS (NCM), AT (CEST) e AX (unidade) são preenchidas quando estavam vazias;
  - a coluna nova BN ('v12: ORIGEM DA DESCRIÇÃO') traz a filial, o CNPJ e a competência do 0200 (ou a data da nota), e
    avisa quando a rede tem mais de um texto para o código ({num(numeros['mais_de_um_texto'])} casos).
  - na aba Sem par, o mesmo, com a origem na coluna nova no fim ({num(sp_mudadas)} linhas).
O QUE NÃO FOI FEITO: o de-para NÃO foi procurado de novo com esses textos.
NADA MAIS MUDOU: só D, E, G, AS, AT, AX e a coluna nova, e só nessas linhas (ver validacao_v12_contra_v11.json)."""})
    log.info("v12 pronta: %s", {k: v for k, v in numeros.items() if k != "esperado"})
    return nova, numeros


# ---------------------------------------------------------------------------
# v13: campo vazio no lugar de "— sem compra/venda nesta filial — cadastro: ..."
# ---------------------------------------------------------------------------
SEM_COMPRA, SEM_VENDA = "— sem compra nesta filial — ", "— sem venda nesta filial — "


def passo_v13(anterior: Estado, execucao_base: str, partes_c170: str | None) -> tuple[Estado, dict]:
    """A descrição na entrada (D) e na saída (E) fica vazia quando a filial não comprou (ou não vendeu).

    Pedido do usuário: o aviso '— sem compra nesta filial — cadastro: ...'
    atrapalha o filtro; vazio, o filtro de 'vazias' acha essas linhas na hora.
    A descrição do cadastro não se perde: vai para a coluna nova no fim,
    preenchida em todas as linhas — o 0200 da própria filial e, sem ele, o de
    outra filial ou a nota (a mesma regra da v12, que a coluna BN explica).
    """
    inicio = time.time()
    nova = anterior.copiar("v13")
    ids = [c["id"] for c in nova.colunas]
    d_ent, d_sai = ids[3], ids[4]
    con = duckdb.connect(_caminho(execucao_base, "relatorio_v5.duckdb"), read_only=True)
    cad = {(c, k): d for c, k, d in con.execute("SELECT cnpj, codigo, descricao FROM cad").fetchall()}
    con.close()
    sem_0200 = sorted({(str(r["c00"]), str(r["c01"])) for r in nova.linhas} - set(cad))
    de_outra = cadastro_de_outra_filial(execucao_base, partes_c170, sem_0200)
    coluna = nova.nova_coluna("v13: DESCRIÇÃO NO CADASTRO (0200)", "v13")
    vazias = Counter()
    for r in nova.linhas:
        chave = (str(r["c00"]), str(r["c01"]))
        r[coluna] = cad.get(chave) or (de_outra.get(chave) or {}).get("descricao")
        for campo, aviso in ((d_ent, SEM_COMPRA), (d_sai, SEM_VENDA)):
            if str(r.get(campo) or "").startswith(aviso):
                r[campo] = None
                vazias[campo] += 1
    abas = {}
    for nome, aviso in (("Sem par", SEM_VENDA), ("Entrada sem saída", SEM_COMPRA)):
        aba = nova.aba(nome)
        antes = sum(1 for x in aba["linhas"] if str(x[2] or "").startswith(aviso))
        for x in aba["linhas"]:
            if str(x[2] or "").startswith(aviso):
                x[2] = None
        abas[nome] = antes
    sem_nada = sum(1 for r in nova.linhas if not (r.get(d_ent) or r.get(d_sai) or r.get(coluna)))
    log.info("v13: D vazia em %d linhas, E em %d; abas %s; %d linhas sem descrição nenhuma",
             vazias[d_ent], vazias[d_sai], abas, sem_nada)
    titulos = {c["id"]: c["titulo"] for c in nova.colunas}
    numeros = {"d_vazia": vazias[d_ent], "e_vazia": vazias[d_sai], "abas": abas, "sem_descricao_nenhuma": sem_nada,
               "segundos": round(time.time() - inicio),
               "esperado": {"entraram": 0, "sairam": 0, "colunas": {titulos[d_ent], titulos[d_sai]}}}
    nova.leia_me.insert(0, {"versao": "v13", "data": time.strftime("%d/%m/%Y"), "texto": f"""\
POR QUÊ: o aviso '— sem compra nesta filial — cadastro: ...' (e '— sem venda nesta filial — ...') atrapalhava o filtro.
  Com o campo vazio, o filtro de vazias do Excel acha na hora quem não comprou (coluna D) ou não vendeu (coluna E).
O QUE MUDOU:
  - coluna D (descrição na entrada) vazia em {num(vazias[d_ent])} linhas, que não têm compra na filial;
  - coluna E (descrição na saída) vazia em {num(vazias[d_sai])} linhas, que não têm venda na filial;
  - nas abas Sem par e Entrada sem saída, o mesmo na coluna da descrição ({num(sum(abas.values()))} linhas);
  - coluna nova no fim, 'v13: DESCRIÇÃO NO CADASTRO (0200)', em TODAS as linhas: o 0200 da própria filial e, sem ele,
    o de outra filial ou a nota mais recente (a mesma regra da v12; a coluna BN diz de onde veio). É dela que vinha o
    texto depois de 'cadastro:', então nenhuma descrição se perdeu. {num(sem_nada)} linhas não têm descrição em lugar nenhum.
  O resto do texto da v5 sobre '— sem compra nesta filial —' deixa de valer.
NADA MAIS MUDOU: só D e E, e só nessas linhas (ver validacao_v13_contra_v12.json)."""})
    log.info("v13 pronta: %s", {k: v for k, v in numeros.items() if k != "esperado"})
    return nova, numeros


# ---------------------------------------------------------------------------
def conferir_o_esperado(relatorio: dict, esperado: dict) -> list[str]:
    """A validação contra a anterior tem de bater com o que o passo disse que fez."""
    erros = []
    for campo in ("entraram", "sairam"):
        if relatorio[campo] != esperado[campo]:
            erros.append(f"{campo}: {relatorio[campo]} (esperado {esperado[campo]})")
    fora_do_pretendido = set(relatorio["colunas_que_mudaram"]) - set(esperado["colunas"])
    if fora_do_pretendido:
        erros.append(f"colunas que não deviam mudar: {sorted(fora_do_pretendido)}")
    return erros


def principal(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        stream=sys.stdout)
    if len(argv) < 2:
        print(__doc__)
        return 2
    passo, pasta = argv[0], argv[1]
    if passo == "v6":
        execucao_base, execucao_razao, saida = argv[2], argv[3], argv[4]
        anterior = Estado.ler(pasta, "v5")
        nova, numeros = passo_v6(anterior, execucao_base, execucao_razao)
    elif passo == "v8":
        execucao_base, execucao_razao, partes_c170, saida = argv[2], argv[3], argv[4], argv[5]
        anterior = Estado.ler(pasta, "v6")
        nova, numeros = passo_v8(anterior, execucao_base, execucao_razao, partes_c170 or None, argv[6:])
    elif passo == "v9":
        execucao_base, partes_c170, saida = argv[2], argv[3], argv[4]
        anterior = Estado.ler(pasta, "v8")
        nova, numeros = passo_v9(anterior, execucao_base, partes_c170, *argv[5:7])
    elif passo == "v10":
        execucao_base, execucao_razao, saida = argv[2], argv[3], argv[4]
        anterior = Estado.ler(pasta, "v9")
        nova, numeros = passo_v10(anterior, execucao_base, execucao_razao, argv[5] if len(argv) > 5 else None)
    elif passo == "v11":
        execucao_base, saida = argv[2], argv[3]
        anterior = Estado.ler(pasta, "v10")
        nova, numeros = passo_v11(anterior, execucao_base)
    elif passo == "v12":
        execucao_base, partes_c170, saida = argv[2], argv[3], argv[4]
        anterior = Estado.ler(pasta, "v11")
        nova, numeros = passo_v12(anterior, execucao_base, partes_c170 or None)
    elif passo == "v13":
        execucao_base, partes_c170, saida = argv[2], argv[3], argv[4]
        anterior = Estado.ler(pasta, "v12")
        nova, numeros = passo_v13(anterior, execucao_base, partes_c170 or None)
    else:
        print(__doc__)
        return 2
    relatorio = comparar(anterior, nova)
    nova.gravar(pasta)
    gravar_validacao(pasta, relatorio)
    erros = conferir_o_esperado(relatorio, numeros["esperado"])
    if erros:
        log.error("a %s não bate com o que o passo fez: %s — a planilha não foi gravada", nova.versao, erros)
        return 1
    gravar_xlsx(nova, saida, rascunho=pasta)
    return 0


if __name__ == "__main__":
    raise SystemExit(principal(sys.argv[1:]))
