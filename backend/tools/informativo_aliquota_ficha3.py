"""Informativo da origem da alíquota interna das mercadorias de uma Ficha 3.

## Por que existe

A Ficha 3 tem a coluna **Origem da Alíquota** (grupo Valor de Confronto) desde a
decisão de 14/10/2026, e ela diz menos do que o revisor precisa — por duas
razões.

**A primeira.** `aliquota_origem` fica **vazia quando a alíquota veio do 0200 do
contribuinte**, que é o caso da esmagadora maioria. A célula em branco guarda
então dois significados opostos — "veio do cadastro" e "nenhuma fonte tinha" —
e não distingue de qual 0200: o do próprio mês da saída, o de outra competência
do mesmo estabelecimento, ou o do código de destino do de-para.

**A segunda.** Onde a origem está escrita (`item_st`, `ncm_interna`, …), ela diz
a chave e a prova, mas não diz **se a entrada precedeu a saída** ou se o motor
teve de aceitar uma posterior — a segunda passada de `_completar_aliquota` —,
nem que a chave `ncm` procura em **qualquer estabelecimento**, porque `aliq_ncm`
é agrupada por `ncm, data, fonte` e a mediana do dia mistura as filiais.

Esta ferramenta refaz a cascata do motor sobre as mesmas fontes e escreve o caso
por extenso em toda linha. Com `--movimentacao` ela separa os oito casos; sem
ela, só distingue cadastro de entrada.

## O que ele não é

Não é a alíquota do documento (coluna "Alíquota do ICMS" da Ficha 3, que vem do
próprio XML/EFD de cada lançamento). É a alíquota **interna da mercadoria**, a
que o confronto do enquadramento 1 usa. As duas saem lado a lado na aba do
detalhe, de propósito: onde a origem é "nenhuma fonte informou" e o documento
diz uma alíquota, é ali que a lacuna se fecha.

## Uso

    python tools/informativo_aliquota_ficha3.py <pasta do razão> <destino.xlsx> \
        --movimentacao <pasta da etapa 3>

    # limitar a estabelecimentos, e provar que a base é a da ficha entregue
    ... --filial 00000000000000 --conferir-com <pasta do razão da ficha entregue>

`<pasta do razão>` é a pasta de trabalho da execução, a que tem `ficha3.parquet`.
Sem `--filial` entram todos os estabelecimentos da ficha. O de-para sai de
`<pasta do razão>/depara.parquet`, salvo se `--depara` disser outro.

**Não versiona dado de cliente.** Recebe caminhos e CNPJ por argumento.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

import duckdb
import xlsxwriter

# ---------------------------------------------------------------------------
# os casos, na ordem da cascata do motor
# ---------------------------------------------------------------------------
# `aliquota = coalesce(am.aliq_icms, u.aliq_icms, ud.aliq_icms)` em `razao.py`,
# e só no que sobra `_completar_aliquota` vai às entradas, em duas passadas:
# primeiro as que têm entrada até a data da saída, depois a primeira que houver.
# Cada rótulo abaixo é um ramo desse caminho, e é essa separação que a coluna
# `aliquota_origem` da Ficha 3 não guarda.
CADASTRO = "Cadastro do contribuinte (0200)"
NOTA = "Nota de entrada"

CASOS: dict[str, tuple[str, str, str]] = {
    # chave: (origem, de onde, a prova)
    "cad_mes": (
        CADASTRO, "Do próprio mês da saída, do próprio estabelecimento",
        "Registro 0200 da EFD ICMS/IPI da competência da saída — é a declaração "
        "do contribuinte ao fisco para aquele mês, e a primeira fonte do motor"),
    "cad_outro_mes": (
        CADASTRO, "De outra competência, do próprio estabelecimento",
        "O 0200 do mês da saída não traz este código; vale o cadastro "
        "consolidado do estabelecimento (a competência vai na coluna ao lado)"),
    "cad_depara": (
        CADASTRO, "Do código de destino do de-para, no próprio estabelecimento",
        "Nem o 0200 do mês nem o consolidado trazem o código da saída; o de-para "
        "aponta a mercadoria equivalente, e vale o 0200 dela"),
    "item_interna": (
        NOTA, "Entrada do mesmo código, no próprio estabelecimento",
        "ICMS destacado em entrada dentro do estado da mesma mercadoria: é a "
        "alíquota que o fornecedor usou na operação própria"),
    "item_st": (
        NOTA, "Entrada do mesmo código, no próprio estabelecimento",
        "pICMSST de entrada com ST retido (CST 10, 30, 70): o substituto retém "
        "com a alíquota interna do destino"),
    "item_efetiva": (
        NOTA, "Entrada do mesmo código, no próprio estabelecimento",
        "pICMSEfet de entrada com CST 60: é a interna já reduzida, e só entra "
        "onde a mercadoria não tem redução de base"),
    "ncm_interna": (
        NOTA, "Entrada de mesmo NCM, de qualquer estabelecimento",
        "Este código nunca teve entrada própria; vale o ICMS destacado em "
        "entrada interna de mercadoria do mesmo NCM — mediana do dia, somando "
        "os estabelecimentos (as filiais que a emprestaram vão na coluna ao lado)"),
    "ncm_st": (
        NOTA, "Entrada de mesmo NCM, de qualquer estabelecimento",
        "pICMSST de entrada com ST retido de mercadoria do mesmo NCM — mediana "
        "do dia, somando os estabelecimentos"),
    "ncm_efetiva": (
        NOTA, "Entrada de mesmo NCM, de qualquer estabelecimento",
        "pICMSEfet de entrada com CST 60 de mercadoria do mesmo NCM — mediana "
        "do dia, somando os estabelecimentos"),
    "cad_indeterminado": (
        CADASTRO, "Do cadastro, sem a fonte localizada",
        "A linha tem alíquota e nenhuma das fontes refeitas aqui a explica: "
        "conferir antes de usar — pode ser correção à mão (coluna \"Corrigida à "
        "Mão\" da Ficha 3) ou fonte que a etapa 3 não guardou"),
    "sem_fonte": (
        "Nenhuma fonte informou", "—",
        "Nem o 0200 do contribuinte nem qualquer entrada da mercadoria ou do "
        "NCM dizem a alíquota: a saída fica sem confronto e sem ressarcimento"),
}

# o que o sufixo da passada acrescenta ao caso de nota
NO_PERIODO = ("entrada até a data da saída",
              "Havia entrada da mercadoria até o dia da saída: é a alíquota "
              "vigente no fato gerador")
POSTERIOR = ("entrada posterior à saída",
             "Não havia entrada até o dia da saída; o motor aceitou a primeira "
             "que houve depois. Alíquota de depois do fato gerador — é o ramo "
             "a conferir primeiro")

# os enquadramentos que confrontam pela saída: os únicos em que o motor grava a
# alíquota na linha (`EnquadramentoLegal.confronta_com_saida`)
CONFRONTAM_PELA_SAIDA = (1, 3)

# as três provas de alíquota que uma entrada empresta, e a condição de cada uma.
# `{cfop}` recebe o teste de operação interna, que só a destacada exige: a
# compra de fora vem a 4%, 7% ou 12%, que não são a tributação interna.
FONTES_DA_ENTRADA = {
    "interna": ("aliq_icms", "left(replace(coalesce(cfop, ''), '.', ''), 1) = '1'"),
    "st": ("aliq_st", "TRUE"),
    "efetiva": ("aliquota_efetiva_xml", "TRUE"),
}


def _logar(evento: str, **campos) -> None:
    """Log estruturado numa linha: o evento e o contexto que localiza o erro.

    Vai para a saída padrão porque esta é ferramenta de linha de comando — quem
    a roda em lote redireciona e tem o diário da rodada sem repeti-la.
    """
    print(json.dumps({"evento": evento, "quando": datetime.now().isoformat(timespec="seconds"),
                      **campos}, ensure_ascii=False, default=str), flush=True)


def _mil(v) -> str:
    return f"{int(v or 0):,}".replace(",", ".")


def _p(*partes: str) -> str:
    """Caminho com barra normal: o SQL do DuckDB não quer a barra invertida."""
    return os.path.join(*partes).replace("\\", "/")


def _colunas(caminho: str) -> set[str]:
    with duckdb.connect() as c:
        return {r[0] for r in c.execute(
            f"DESCRIBE SELECT * FROM read_parquet('{_p(caminho)}') LIMIT 0").fetchall()}


def _filtro_de_filial(filiais: list[str], prefixo: str = "") -> str:
    if not filiais:
        return "TRUE"
    return f"{prefixo}cnpj IN (" + ", ".join(f"'{c}'" for c in filiais) + ")"


# ---------------------------------------------------------------------------
# as fontes da cascata, refeitas
# ---------------------------------------------------------------------------
def _cadastro(con, mov: str, depara: str | None) -> None:
    """Refaz as três portas do 0200 que o motor consulta, na ordem dele.

    `itens_da_efd.parquet` é o 0200 competência por competência e `itens.parquet`
    o consolidado — um registro por mercadoria, com a competência de onde veio.
    O de-para é a terceira porta, e só é consultado onde as duas primeiras
    falham.
    """
    con.execute(f"""CREATE OR REPLACE TABLE cad_do_mes AS
        SELECT cnpj, codigo, competencia, aliq_icms
        FROM read_parquet('{_p(mov, "itens_da_efd.parquet")}')
        WHERE aliq_icms IS NOT NULL
        QUALIFY row_number() OVER (
            PARTITION BY cnpj, codigo, competencia ORDER BY arquivo DESC) = 1""")
    con.execute(f"""CREATE OR REPLACE TABLE cad_consolidado AS
        SELECT cnpj, codigo, any_value(aliq_icms) AS aliq_icms,
               any_value(competencia) AS competencia
        FROM read_parquet('{_p(mov, "itens.parquet")}')
        WHERE aliq_icms IS NOT NULL GROUP BY 1, 2""")
    if depara and os.path.isfile(depara):
        con.execute(f"""CREATE OR REPLACE TABLE depara AS
            SELECT cnpj, codigo_origem, codigo_destino
            FROM read_parquet('{_p(depara)}')""")
    else:
        con.execute("CREATE OR REPLACE TABLE depara "
                    "(cnpj VARCHAR, codigo_origem VARCHAR, codigo_destino VARCHAR)")
    medidas = {
        "cad_do_mes": con.execute("SELECT count(*) FROM cad_do_mes").fetchone()[0],
        "cad_consolidado": con.execute("SELECT count(*) FROM cad_consolidado").fetchone()[0],
        "depara": con.execute("SELECT count(*) FROM depara").fetchone()[0],
    }
    _logar("cadastro_refeito", **medidas)


def _entradas(con, mov: str) -> None:
    """A primeira data de entrada que empresta alíquota, por chave e por prova.

    `min(data)` responde à pergunta da primeira passada do motor — "existe
    entrada até a data da saída?" — porque existir alguma até a data é o mesmo
    que a primeira ser anterior a ela.

    Pela chave `ncm` o motor **não filtra o estabelecimento**: `aliq_ncm` é
    agrupada por `ncm, data, fonte`. Guarda-se aqui quantas e quais filiais
    entraram nessa mediana, que é o que a Ficha 3 não diz.
    """
    colunas = _colunas(_p(mov, "movimentos.parquet"))
    partes = []
    for fonte, (coluna, onde) in FONTES_DA_ENTRADA.items():
        if coluna not in colunas:
            _logar("fonte_de_entrada_ausente", fonte=fonte, coluna=coluna)
            continue
        partes.append(f"""
            SELECT m.cnpj, coalesce(d.codigo_destino, m.codigo) AS codigo,
                   nullif(m.ncm, '') AS ncm, m.data, '{fonte}' AS fonte
            FROM read_parquet('{_p(mov, "movimentos.parquet")}') m
            LEFT JOIN depara d ON d.cnpj = m.cnpj AND d.codigo_origem = m.codigo
            WHERE m.operacao = 'entrada' AND m.{coluna} > 0 AND {onde}""")
    if not partes:
        con.execute("CREATE OR REPLACE TABLE entrada "
                    "(cnpj VARCHAR, codigo VARCHAR, ncm VARCHAR, data DATE, fonte VARCHAR)")
    else:
        con.execute("CREATE OR REPLACE TABLE entrada AS " + " UNION ALL ".join(partes))
    con.execute("""CREATE OR REPLACE TABLE entrada_do_item AS
        SELECT cnpj, codigo, 'item_' || fonte AS origem, min(data) AS primeira
        FROM entrada GROUP BY 1, 2, 3""")
    con.execute("""CREATE OR REPLACE TABLE entrada_do_ncm AS
        SELECT ncm, 'ncm_' || fonte AS origem, min(data) AS primeira,
               count(DISTINCT cnpj) AS filiais,
               list_aggregate(list_sort(array_agg(DISTINCT cnpj)), 'string_agg', ', ') AS quais
        FROM entrada WHERE ncm IS NOT NULL GROUP BY 1, 2""")
    _logar("entradas_refeitas",
           linhas=con.execute("SELECT count(*) FROM entrada").fetchone()[0],
           chaves_por_item=con.execute("SELECT count(*) FROM entrada_do_item").fetchone()[0],
           chaves_por_ncm=con.execute("SELECT count(*) FROM entrada_do_ncm").fetchone()[0])


def _classificar(con, ficha: str, onde: str, com_cascata: bool) -> None:
    """Uma linha por lançamento, com o caso da cascata que o resolveu."""
    enq = ", ".join(str(e) for e in CONFRONTAM_PELA_SAIDA)
    if not com_cascata:
        # sem as fontes da etapa 3 só se distingue cadastro de entrada: é a
        # informação que a própria Ficha 3 já tem, e não se finge mais do que há
        caso = """CASE WHEN f.aliquota IS NULL THEN 'sem_fonte'
                       WHEN f.aliquota_origem IS NOT NULL THEN f.aliquota_origem
                       ELSE 'cad_indeterminado' END"""
        extra, juncoes = ("NULL::VARCHAR AS competencia_do_cadastro, "
                          "NULL::BIGINT AS filiais_do_ncm, NULL::VARCHAR AS quais_filiais, "
                          "NULL::VARCHAR AS passada"), ""
    else:
        # a ordem do CASE é a da cascata do motor, e trocá-la mentiria sobre
        # qual porta resolveu a linha
        caso = """CASE
            WHEN f.aliquota IS NULL THEN 'sem_fonte'
            WHEN f.aliquota_origem IS NOT NULL THEN f.aliquota_origem
            WHEN am.aliq_icms IS NOT NULL THEN 'cad_mes'
            WHEN uc.aliq_icms IS NOT NULL THEN 'cad_outro_mes'
            WHEN ud.aliq_icms IS NOT NULL THEN 'cad_depara'
            ELSE 'cad_indeterminado' END"""
        extra = """CASE WHEN am.aliq_icms IS NULL AND uc.aliq_icms IS NOT NULL
                        THEN strftime(uc.competencia, '%m/%Y') END AS competencia_do_cadastro,
                   en.filiais AS filiais_do_ncm, en.quais AS quais_filiais,
                   CASE WHEN f.aliquota_origem IS NULL THEN NULL
                        WHEN coalesce(ei.primeira, en.primeira) IS NULL THEN NULL
                        WHEN coalesce(ei.primeira, en.primeira) <= f.data THEN 'no_periodo'
                        ELSE 'posterior' END AS passada"""
        juncoes = """
            LEFT JOIN cad_do_mes am ON am.cnpj = f.cnpj AND am.codigo = f.codigo
                                   AND am.competencia = date_trunc('month', f.data)
            LEFT JOIN cad_consolidado uc ON uc.cnpj = f.cnpj AND uc.codigo = f.codigo
            LEFT JOIN depara d ON d.cnpj = f.cnpj AND d.codigo_origem = f.codigo
            LEFT JOIN cad_consolidado ud ON ud.cnpj = f.cnpj AND ud.codigo = d.codigo_destino
            LEFT JOIN entrada_do_item ei ON ei.cnpj = f.cnpj AND ei.codigo = f.codigo
                                        AND ei.origem = f.aliquota_origem
            LEFT JOIN entrada_do_ncm en ON en.ncm = f.ncm AND en.origem = f.aliquota_origem"""
    con.execute(f"""CREATE OR REPLACE TABLE linha AS
        SELECT f.cnpj, f.codigo, coalesce(f.codigo_original, f.codigo) AS codigo_original,
               f.descricao, f.ncm, f.data, f.aliquota, {caso} AS caso, {extra}
        FROM read_parquet('{_p(ficha)}') f{juncoes}
        WHERE {onde} AND f.especie = 'saida' AND NOT f.devolucao
          AND f.enquadramento IN ({enq})""")


# ---------------------------------------------------------------------------
def _rotulo(caso: str, passada: str | None) -> tuple[str, str, str]:
    """Origem, de onde e a prova, com a passada somada ao caso de nota."""
    origem, de_onde, prova = CASOS.get(caso, (caso, "—", ""))
    if passada in ("no_periodo", "posterior"):
        sufixo, explica = NO_PERIODO if passada == "no_periodo" else POSTERIOR
        de_onde = f"{de_onde} — {sufixo}"
        prova = f"{prova}. {explica}"
    return origem, de_onde, prova


def _conferir_base(con, de: str, contra: str, onde: str) -> dict:
    """Prova que as duas rodadas falam da mesma base, antes de cruzá-las.

    O informativo vale a pena quando a alíquota foi lida numa rodada e a ficha
    entregue é de outra. Cruzar rodadas de bases diferentes seria silencioso e
    errado, então a contagem sai no log — e a diferença, se houver, sai como
    aviso e como nota na planilha.
    """
    medidas = {}
    for nome, caminho in (("de", de), ("contra", contra)):
        r = con.execute(f"""
            SELECT count(*), count(DISTINCT (cnpj, codigo))
            FROM read_parquet('{_p(caminho)}') WHERE {onde}""").fetchone()
        medidas[nome] = {"lancamentos": int(r[0]), "mercadorias": int(r[1])}
    iguais = medidas["de"] == medidas["contra"]
    _logar("base_conferida", iguais=iguais, **medidas)
    if not iguais:
        _logar("aviso_bases_diferentes",
               detalhe="as duas rodadas não têm a mesma contagem; o informativo "
                       "descreve a base de origem, não a da ficha entregue")
    return medidas


def montar(de: str, destino: str, filiais: list[str], memoria: str,
           conferir_com: str | None, movimentacao: str | None, depara: str | None) -> int:
    ficha = os.path.join(de, "ficha3.parquet")
    if not os.path.isfile(ficha):
        _logar("ficha_ausente", caminho=ficha)
        return 1
    if conferir_com and not os.path.isfile(os.path.join(conferir_com, "ficha3.parquet")):
        _logar("ficha_ausente", caminho=os.path.join(conferir_com, "ficha3.parquet"))
        return 1
    com_cascata = bool(movimentacao)
    if com_cascata:
        for nome in ("itens.parquet", "itens_da_efd.parquet", "movimentos.parquet"):
            if not os.path.isfile(os.path.join(movimentacao, nome)):
                _logar("fonte_da_movimentacao_ausente",
                       caminho=os.path.join(movimentacao, nome))
                return 1
    if depara is None:
        candidato = os.path.join(de, "depara.parquet")
        depara = candidato if os.path.isfile(candidato) else None

    pasta_do_destino = os.path.dirname(os.path.abspath(destino))
    os.makedirs(pasta_do_destino, exist_ok=True)
    onde = _filtro_de_filial(filiais, "f.")
    _logar("inicio", de=de, destino=destino, filiais=filiais or "todas",
           movimentacao=movimentacao, depara=depara, conferir_com=conferir_com)

    con = duckdb.connect()
    con.execute(f"SET memory_limit='{memoria}'")
    # o rascunho fica ao lado do destino: o gargalo é disco, e a pasta da
    # execução pode estar na unidade cheia
    con.execute(f"SET temp_directory='{_p(pasta_do_destino, '_tmp_informativo')}'")

    medidas = {}
    if conferir_com:
        medidas = _conferir_base(con, ficha, os.path.join(conferir_com, "ficha3.parquet"),
                                 _filtro_de_filial(filiais))

    if com_cascata:
        _cadastro(con, movimentacao, depara)
        _entradas(con, movimentacao)
    _classificar(con, ficha, onde, com_cascata)

    # uma linha por mercadoria × alíquota × caso. A mercadoria que mudou de
    # alíquota ou de fonte no período tem mais de uma linha de propósito:
    # juntá-las apagaria exatamente o que o revisor precisa ver.
    con.execute("""CREATE OR REPLACE TABLE base AS
        SELECT cnpj, codigo, max(codigo_original) AS codigo_original,
               max(descricao) AS descricao, max(ncm) AS ncm,
               aliquota, caso, passada,
               any_value(competencia_do_cadastro) AS competencia_do_cadastro,
               max(filiais_do_ncm) AS filiais_do_ncm,
               any_value(quais_filiais) AS quais_filiais,
               count(*) AS linhas, min(data) AS primeira, max(data) AS ultima
        FROM linha GROUP BY cnpj, codigo, aliquota, caso, passada""")

    # a alíquota que os documentos da mercadoria trazem, para cruzar com a de
    # cima: é o que fecha a lacuna das que não têm fonte, e o que denuncia
    # cadastro em desacordo com a nota onde há as duas
    con.execute(f"""CREATE OR REPLACE TABLE do_documento AS
        SELECT cnpj, codigo, mode(aliquota_documento) AS moda,
               count(aliquota_documento) AS linhas_com_doc,
               count(DISTINCT aliquota_documento) AS distintas
        FROM read_parquet('{_p(ficha)}') f
        WHERE {onde} AND aliquota_documento IS NOT NULL
        GROUP BY 1, 2""")

    total_linhas, total_merc, total_grupos = con.execute(
        "SELECT sum(linhas), count(DISTINCT (cnpj, codigo)), count(*) FROM base").fetchone()
    if not total_grupos:
        _logar("nada_a_informar",
               detalhe="nenhuma saída de enquadramento que confronte pela saída nesta ficha")
        return 2
    sem_fonte_com_doc = con.execute("""
        SELECT count(*) FROM (SELECT DISTINCT b.cnpj, b.codigo FROM base b
            JOIN do_documento d USING (cnpj, codigo)
            WHERE b.caso = 'sem_fonte')""").fetchone()[0]
    _logar("base_montada", linhas_de_saida=int(total_linhas or 0),
           mercadorias=int(total_merc or 0), linhas_do_informativo=int(total_grupos),
           sem_fonte_com_aliquota_no_documento=int(sem_fonte_com_doc))

    resumo = con.execute("""
        SELECT caso, passada, count(DISTINCT (cnpj, codigo)) AS mercadorias,
               sum(linhas) AS linhas, min(aliquota) AS minima, max(aliquota) AS maxima
        FROM base GROUP BY 1, 2 ORDER BY 4 DESC""").fetchall()
    detalhe = con.execute("""
        SELECT b.cnpj, b.codigo, b.codigo_original, b.descricao, b.ncm, b.aliquota,
               b.caso, b.passada, b.competencia_do_cadastro, b.filiais_do_ncm,
               b.quais_filiais, b.linhas, b.primeira, b.ultima,
               d.moda, d.linhas_com_doc, d.distintas
        FROM base b LEFT JOIN do_documento d USING (cnpj, codigo)
        ORDER BY b.cnpj, b.codigo, b.aliquota NULLS LAST""").fetchall()

    _escrever(destino, resumo, detalhe, total_merc, total_linhas,
              sem_fonte_com_doc, medidas, com_cascata)
    tamanho = os.path.getsize(destino)
    _logar("concluido", destino=destino, bytes=tamanho,
           linhas_do_detalhe=len(detalhe), casos=len(resumo))
    print()
    print(f"informativo em {destino}  ({tamanho / 1e6:,.2f} MB)".replace(",", "."))
    print(f"   {_mil(len(detalhe))} linhas no detalhe, {_mil(total_merc)} mercadorias, "
          f"{_mil(total_linhas)} lançamentos de saída")
    for caso, passada, mercadorias, linhas, _mi, _ma in resumo:
        origem, de_onde, _prova = _rotulo(caso, passada)
        print(f"   {origem:<32} {de_onde[:52]:<54} {_mil(mercadorias):>7} merc. "
              f"{_mil(linhas):>12} linhas")
    return 0


def _notas(sem_fonte_com_doc: int, medidas: dict, com_cascata: bool) -> list[str]:
    notas = [
        "A alíquota deste informativo é a **interna da mercadoria** — a que o confronto do "
        "enquadramento 1 usa —, e não a alíquota do documento de cada lançamento (coluna "
        "\"Alíquota do ICMS\" da Ficha 3, que vem do próprio XML/EFD). As duas aparecem lado "
        "a lado na aba \"Por mercadoria\", e onde discordam vale conferir o cadastro.",
        "A ordem de busca do motor é esta, e a primeira que responde vence: 0200 do próprio "
        "mês da saída; 0200 de outra competência do mesmo estabelecimento; 0200 do código de "
        "destino do de-para; nota de entrada do mesmo código, no próprio estabelecimento; nota "
        "de entrada de mesmo NCM, de qualquer estabelecimento. Nas duas últimas, a entrada até "
        "a data da saída vem antes de qualquer posterior.",
        "Só entram as saídas de enquadramento que confronta pela saída (1 e 3): são as únicas "
        "em que a alíquota é aplicada. Na política \"demais saídas\" a venda a consumidor cai "
        "no enquadramento 0, que confronta pela entrada, e por isso a coluna \"Origem da "
        "Alíquota\" da própria Ficha 3 sai em branco — a alíquota não deixou de ser lida.",
        "**Dois ramos pedem conferência antes de valer:** a alíquota de entrada **posterior à "
        "saída**, que é de depois do fato gerador, e a lida **pelo NCM em outro "
        "estabelecimento**, que é da classificação e não da mercadoria. As colunas \"De onde\" "
        "e \"Filiais que emprestaram\" dizem quais linhas são essas.",
    ]
    if not com_cascata:
        notas.append(
            "**Rodado sem `--movimentacao`:** sem as fontes da etapa 3 o informativo só "
            "distingue cadastro de entrada, e todo o cadastro sai como \"sem a fonte "
            "localizada\". Para separar os três 0200 e as duas passadas, rodar de novo "
            "apontando a pasta da movimentação.")
    if sem_fonte_com_doc:
        notas.append(
            f"Das mercadorias sem fonte nenhuma de alíquota, {_mil(sem_fonte_com_doc)} têm "
            "alíquota informada no documento de alguma operação. É por ali que a lacuna se "
            "fecha: a coluna \"Alíquota no documento\" da aba do detalhe traz a mais frequente "
            "de cada uma.")
    if medidas:
        iguais = medidas.get("de") == medidas.get("contra")
        notas.append(
            "Base conferida contra a rodada da ficha entregue: "
            + ("as duas têm as mesmas "
               f"{_mil(medidas['de']['mercadorias'])} mercadorias e os mesmos "
               f"{_mil(medidas['de']['lancamentos'])} lançamentos."
               if iguais else
               "**as contagens não batem** — este informativo descreve a base de origem, "
               f"com {_mil(medidas['de']['lancamentos'])} lançamentos, contra "
               f"{_mil(medidas['contra']['lancamentos'])} da ficha entregue."))
    return notas


def _escrever(destino: str, resumo: list, detalhe: list, total_merc, total_linhas,
              sem_fonte_com_doc: int, medidas: dict, com_cascata: bool) -> None:
    livro = xlsxwriter.Workbook(destino, {"constant_memory": True})
    cab = livro.add_format({"bold": True, "bg_color": "#1F3864", "font_color": "white",
                            "border": 1, "text_wrap": True, "valign": "top"})
    titulo = livro.add_format({"bold": True, "font_size": 13})
    nota = livro.add_format({"text_wrap": True, "valign": "top"})
    pct = livro.add_format({"num_format": "0.0000"})
    num = livro.add_format({"num_format": "#,##0"})
    dia = livro.add_format({"num_format": "dd/mm/yyyy"})

    aba = livro.add_worksheet("Origem da Alíquota")
    for i, w in enumerate((32, 46, 56, 14, 16, 13, 13)):
        aba.set_column(i, i, w)
    aba.write(0, 0, "Informativo — de onde veio a alíquota interna da mercadoria", titulo)
    linha = 2
    for texto in _notas(sem_fonte_com_doc, medidas, com_cascata):
        aba.merge_range(linha, 0, linha + 2, 6, texto, nota)
        linha += 4

    aba.write_row(linha, 0, ("Origem", "De onde", "A prova", "Mercadorias",
                             "Lançamentos de saída", "Alíquota mín.", "Alíquota máx."), cab)
    linha += 1
    for caso, passada, mercadorias, linhas, minima, maxima in resumo:
        origem, de_onde, prova = _rotulo(caso, passada)
        aba.write(linha, 0, origem)
        aba.write(linha, 1, de_onde, nota)
        aba.write(linha, 2, prova, nota)
        aba.write_number(linha, 3, int(mercadorias), num)
        aba.write_number(linha, 4, int(linhas), num)
        if minima is None:
            aba.write_blank(linha, 5, None)
            aba.write_blank(linha, 6, None)
        else:
            aba.write_number(linha, 5, float(minima), pct)
            aba.write_number(linha, 6, float(maxima), pct)
        linha += 1
    # a mercadoria resolvida por mais de um caso aparece em mais de uma faixa
    # acima, e por isso a soma da coluna "Mercadorias" passa do total
    aba.write(linha, 0, "Total (mercadoria contada uma vez)", cab)
    aba.write(linha, 1, "", cab)
    aba.write(linha, 2, "", cab)
    aba.write_number(linha, 3, int(total_merc or 0), num)
    aba.write_number(linha, 4, int(total_linhas or 0), num)
    aba.write(linha, 5, "", cab)
    aba.write(linha, 6, "", cab)

    det = livro.add_worksheet("Por mercadoria")
    titulos = ("CNPJ do Estabelecimento", "Código da Mercadoria", "Código Original",
               "Descrição", "NCM", "Alíquota Interna (%)",
               "Origem da Alíquota", "De onde", "A prova",
               "Competência do cadastro", "Filiais que emprestaram pelo NCM",
               "CNPJ dessas filiais", "Lançamentos de saída",
               "Primeira saída", "Última saída",
               "Alíquota no documento (%)", "Lançamentos com alíquota no documento",
               "Alíquotas distintas no documento")
    for i, w in enumerate((20, 16, 16, 44, 12, 13, 30, 46, 60, 14, 14, 42, 14, 13, 13,
                           14, 16, 14)):
        det.set_column(i, i, w)
    det.write_row(0, 0, titulos, cab)
    det.freeze_panes(1, 0)
    det.autofilter(0, 0, len(detalhe), len(titulos) - 1)
    for i, (cnpj, codigo, codigo_original, descricao, ncm, aliquota, caso, passada,
            competencia, filiais, quais, linhas_m, primeira, ultima,
            moda, com_doc, distintas) in enumerate(detalhe, start=1):
        origem, de_onde, prova = _rotulo(caso, passada)
        det.write_string(i, 0, cnpj or "")
        det.write_string(i, 1, codigo or "")
        det.write_string(i, 2, codigo_original or "")
        det.write_string(i, 3, descricao or "")
        det.write_string(i, 4, ncm or "")
        if aliquota is None:
            det.write_blank(i, 5, None)
        else:
            det.write_number(i, 5, float(aliquota), pct)
        det.write_string(i, 6, origem)
        det.write_string(i, 7, de_onde)
        det.write_string(i, 8, prova)
        det.write_string(i, 9, competencia or "")
        if filiais is None:
            det.write_blank(i, 10, None)
        else:
            det.write_number(i, 10, int(filiais), num)
        det.write_string(i, 11, quais or "")
        det.write_number(i, 12, int(linhas_m), num)
        det.write_datetime(i, 13, datetime(primeira.year, primeira.month, primeira.day), dia)
        det.write_datetime(i, 14, datetime(ultima.year, ultima.month, ultima.day), dia)
        if moda is None:
            det.write_blank(i, 15, None)
            det.write_blank(i, 16, None)
            det.write_blank(i, 17, None)
        else:
            det.write_number(i, 15, float(moda), pct)
            det.write_number(i, 16, int(com_doc), num)
            det.write_number(i, 17, int(distintas), num)
    livro.close()


def principal(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Informativo da origem da alíquota interna das mercadorias da Ficha 3.")
    p.add_argument("razao", help="pasta de trabalho da execução, a que tem ficha3.parquet")
    p.add_argument("destino", help="caminho do xlsx a gerar")
    p.add_argument("--movimentacao", metavar="PASTA", default=None,
                   help="pasta da etapa 3; sem ela o informativo não separa os três 0200 "
                        "nem as duas passadas da entrada")
    p.add_argument("--depara", metavar="PARQUET", default=None,
                   help="de-para a usar; por omissão, depara.parquet da pasta do razão")
    p.add_argument("--filial", action="append", default=[], metavar="CNPJ",
                   help="limita a um estabelecimento; repetível. Sem ela, todos")
    p.add_argument("--memoria", default="3GB", help="limite de memória do DuckDB")
    p.add_argument("--conferir-com", metavar="PASTA", default=None,
                   help="pasta do razão da ficha entregue, para provar que a base é a mesma")
    a = p.parse_args(argv)
    return montar(a.razao, a.destino, a.filial, a.memoria, a.conferir_com,
                  a.movimentacao, a.depara)


if __name__ == "__main__":
    raise SystemExit(principal())
