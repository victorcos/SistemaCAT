"""Informativo da origem da alíquota interna das mercadorias de uma Ficha 3.

## Por que existe

A Ficha 3 tem a coluna **Origem da Alíquota** (grupo Valor de Confronto) desde a
decisão de 14/10/2026, e ela sai vazia na rodada cuja política de venda a
consumidor é `demais_saidas`: nessa política a saída de cupom cai no
enquadramento 0, que **não confronta pela saída** — e `_movimento`
(`analitico/razao.py`) só grava `aliquota` e `aliquota_origem` na linha quando o
enquadramento confronta pela saída (1 e 3). Sem confronto pela saída não há
alíquota na linha, e sem alíquota não há origem. A coluna existe, vem no arquivo
e está em branco, o que não é a mesma coisa que não ter sido lida.

A alíquota da mercadoria continua existindo: ela está na rodada que usou
`enquadramento_1` sobre a **mesma base**. Daí a opção `--de`: o informativo é
montado de um razão e, quando se pede, conferido contra outro.

## O que ele não é

Não é a alíquota do documento (coluna "Alíquota do ICMS" da Ficha 3, que vem do
próprio XML/EFD de cada lançamento). É a alíquota **interna da mercadoria**, a
que o confronto do enquadramento 1 usa. As duas saem lado a lado na aba do
detalhe, de propósito: onde a origem é "nenhuma fonte informou" e o documento
diz uma alíquota, é ali que a lacuna se fecha.

## Uso

    python tools/informativo_aliquota_ficha3.py <pasta do razão> <destino.xlsx>
    python tools/informativo_aliquota_ficha3.py <pasta> <destino.xlsx> --filial 00000000000000
    python tools/informativo_aliquota_ficha3.py <pasta> <destino.xlsx> --conferir-com <outra pasta>

`<pasta do razão>` é a pasta de trabalho da execução, a que tem `ficha3.parquet`.
Sem `--filial` entram todos os estabelecimentos da ficha.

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

# os rótulos são os mesmos da tela (`frontend/src/services/razao.ts`,
# ROTULO_DA_FONTE_DA_ALIQUOTA) e as chaves as de `analitico/razao.py`
# (`_CHAVES_DA_ALIQUOTA` × `FONTES_DA_ALIQUOTA`). `cadastro_0200` e `sem_fonte`
# não são chaves do motor: são os dois casos em que `aliquota_origem` fica
# vazia, e separá-los é o ponto deste informativo — uma célula em branco não
# diz se a alíquota veio do cadastro ou se nenhuma fonte a tinha.
ORIGENS: dict[str, tuple[str, str]] = {
    "cadastro_0200": (
        "Cadastro do contribuinte (0200)",
        "Registro 0200 da EFD ICMS/IPI do próprio estabelecimento — declaração "
        "do contribuinte ao fisco, e a primeira fonte que o motor consulta"),
    "item_interna": (
        "Entrada, pelo código do item — ICMS destacado",
        "ICMS destacado em entrada dentro do estado da mesma mercadoria: é a "
        "alíquota que o fornecedor usou na operação própria"),
    "item_st": (
        "Entrada, pelo código do item — ST retido",
        "pICMSST de entrada com ST retido (CST 10, 30, 70): o substituto retém "
        "com a interna do destino"),
    "item_efetiva": (
        "Entrada, pelo código do item — CST 60",
        "pICMSEfet de entrada com CST 60: é a interna já reduzida, e só entra "
        "onde a mercadoria não tem redução de base"),
    "ncm_interna": (
        "Entrada, pelo NCM — ICMS destacado",
        "ICMS destacado em entrada interna de mercadoria do mesmo NCM: alcança "
        "o código que nunca foi comprado"),
    "ncm_st": (
        "Entrada, pelo NCM — ST retido",
        "pICMSST de entrada com ST retido de mercadoria do mesmo NCM"),
    "ncm_efetiva": (
        "Entrada, pelo NCM — CST 60",
        "pICMSEfet de entrada com CST 60 de mercadoria do mesmo NCM"),
    "sem_fonte": (
        "Nenhuma fonte informou",
        "Nem o 0200 do contribuinte nem qualquer entrada da mercadoria ou do "
        "NCM dizem a alíquota: a saída fica sem confronto e sem ressarcimento"),
}

# a célula vazia de `aliquota_origem` tem dois significados, e o informativo
# existe para separá-los
ORIGEM_SQL = """coalesce(aliquota_origem,
    CASE WHEN aliquota IS NULL THEN 'sem_fonte' ELSE 'cadastro_0200' END)"""

# os enquadramentos que confrontam pela saída: são os únicos em que o motor
# grava a alíquota na linha (`EnquadramentoLegal.confronta_com_saida`)
CONFRONTAM_PELA_SAIDA = (1, 3)


def _logar(evento: str, **campos) -> None:
    """Log estruturado numa linha: o evento e o contexto que localiza o erro.

    Vai para a saída padrão porque esta é ferramenta de linha de comando — quem
    a roda em lote redireciona e tem o diário da rodada sem repeti-la.
    """
    print(json.dumps({"evento": evento, "quando": datetime.now().isoformat(timespec="seconds"),
                      **campos}, ensure_ascii=False, default=str), flush=True)


def _mil(v) -> str:
    return f"{int(v or 0):,}".replace(",", ".")


def _ficha(pasta: str) -> str:
    return os.path.join(pasta, "ficha3.parquet")


def _filtro_de_filial(filiais: list[str]) -> str:
    if not filiais:
        return "TRUE"
    return "cnpj IN (" + ", ".join(f"'{c}'" for c in filiais) + ")"


def _conferir_base(con, de: str, contra: str, onde: str) -> dict:
    """Prova que as duas rodadas falam da mesma base, antes de cruzá-las.

    O informativo vale a pena quando a alíquota foi lida numa rodada e a ficha
    entregue é de outra. Cruzar rodadas de bases diferentes seria silencioso e
    errado, então a contagem de mercadorias e de lançamentos sai no log — e a
    diferença, se houver, sai como aviso.
    """
    medidas = {}
    for nome, caminho in (("de", de), ("contra", contra)):
        r = con.execute(f"""
            SELECT count(*), count(DISTINCT (cnpj, codigo))
            FROM read_parquet('{caminho}') WHERE {onde}""").fetchone()
        medidas[nome] = {"lancamentos": int(r[0]), "mercadorias": int(r[1])}
    iguais = medidas["de"] == medidas["contra"]
    _logar("base_conferida", iguais=iguais, **medidas)
    if not iguais:
        _logar("aviso_bases_diferentes",
               detalhe="as duas rodadas não têm a mesma contagem; o informativo "
                       "descreve a base de --de, não a da ficha entregue")
    return medidas


def montar(de: str, destino: str, filiais: list[str], memoria: str,
           conferir_com: str | None) -> int:
    ficha = _ficha(de)
    if not os.path.isfile(ficha):
        _logar("ficha_ausente", caminho=ficha)
        return 1
    if conferir_com and not os.path.isfile(_ficha(conferir_com)):
        _logar("ficha_ausente", caminho=_ficha(conferir_com))
        return 1
    pasta_do_destino = os.path.dirname(os.path.abspath(destino))
    os.makedirs(pasta_do_destino, exist_ok=True)
    onde = _filtro_de_filial(filiais)
    _logar("inicio", de=de, destino=destino, filiais=filiais or "todas",
           conferir_com=conferir_com)

    con = duckdb.connect()
    con.execute(f"SET memory_limit='{memoria}'")
    # o rascunho fica ao lado do destino: o gargalo é disco, e a pasta da
    # execução pode estar na unidade cheia
    con.execute(f"SET temp_directory='{os.path.join(pasta_do_destino, '_tmp_informativo')}'")

    medidas = {}
    if conferir_com:
        medidas = _conferir_base(con, ficha, _ficha(conferir_com), onde)

    # uma linha por mercadoria × alíquota × origem. A mercadoria que mudou de
    # alíquota no período tem mais de uma linha de propósito: juntá-las numa só
    # apagaria exatamente o que o revisor precisa ver.
    #
    # `codigo_original` sai com o mesmo coalesce da Ficha 3 (DERIVACAO em
    # `planilhas/razao.py`): nulo ali quer dizer "o de-para não trocou o
    # código", e a célula vazia confundiria com dado faltando.
    enq = ", ".join(str(e) for e in CONFRONTAM_PELA_SAIDA)
    con.execute(f"""CREATE TABLE base AS
        WITH marcado AS (
            SELECT cnpj, codigo, coalesce(codigo_original, codigo) AS codigo_original,
                   descricao, ncm, data, aliquota, {ORIGEM_SQL} AS origem
            FROM read_parquet('{ficha}')
            WHERE {onde} AND especie = 'saida' AND NOT devolucao
              AND enquadramento IN ({enq}))
        SELECT cnpj, codigo,
               max(codigo_original) AS codigo_original,
               max(descricao) AS descricao,
               max(ncm) AS ncm,
               aliquota, origem,
               count(*) AS linhas,
               min(data) AS primeira,
               max(data) AS ultima
        FROM marcado
        GROUP BY cnpj, codigo, aliquota, origem""")

    # a alíquota que os documentos da mercadoria trazem, para cruzar com a de
    # cima: é o que fecha a lacuna das que não têm fonte, e o que denuncia
    # cadastro em desacordo com a nota onde há as duas
    con.execute(f"""CREATE TABLE do_documento AS
        SELECT cnpj, codigo, mode(aliquota_documento) AS moda,
               count(aliquota_documento) AS linhas_com_doc,
               count(DISTINCT aliquota_documento) AS distintas
        FROM read_parquet('{ficha}')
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
            WHERE b.origem = 'sem_fonte')""").fetchone()[0]
    _logar("base_montada", linhas_de_saida=int(total_linhas or 0),
           mercadorias=int(total_merc or 0), linhas_do_informativo=int(total_grupos),
           sem_fonte_com_aliquota_no_documento=int(sem_fonte_com_doc))

    resumo = con.execute("""
        SELECT origem, count(DISTINCT (cnpj, codigo)) AS mercadorias, sum(linhas) AS linhas,
               min(aliquota) AS minima, max(aliquota) AS maxima
        FROM base GROUP BY 1 ORDER BY 3 DESC""").fetchall()
    detalhe = con.execute("""
        SELECT b.cnpj, b.codigo, b.codigo_original, b.descricao, b.ncm, b.aliquota, b.origem,
               b.linhas, b.primeira, b.ultima, d.moda, d.linhas_com_doc, d.distintas
        FROM base b LEFT JOIN do_documento d USING (cnpj, codigo)
        ORDER BY b.cnpj, b.codigo, b.aliquota NULLS LAST""").fetchall()

    _escrever(destino, resumo, detalhe, total_merc, total_linhas,
              sem_fonte_com_doc, medidas)
    tamanho = os.path.getsize(destino)
    _logar("concluido", destino=destino, bytes=tamanho,
           linhas_do_detalhe=len(detalhe), grupos_de_origem=len(resumo))
    print()
    print(f"informativo em {destino}  ({tamanho / 1e6:,.2f} MB)".replace(",", "."))
    print(f"   {_mil(len(detalhe))} linhas no detalhe, {_mil(total_merc)} mercadorias, "
          f"{_mil(total_linhas)} lançamentos de saída")
    for origem, mercadorias, linhas, _mi, _ma in resumo:
        print(f"   {ORIGENS.get(origem, (origem, ''))[0]:<46} "
              f"{_mil(mercadorias):>7} mercadorias  {_mil(linhas):>12} linhas")
    return 0


def _notas(sem_fonte_com_doc: int, medidas: dict) -> list[str]:
    notas = [
        "A alíquota deste informativo é a **interna da mercadoria** — a que o confronto do "
        "enquadramento 1 usa —, e não a alíquota do documento de cada lançamento (coluna "
        "\"Alíquota do ICMS\" da Ficha 3, que vem do próprio XML/EFD). As duas aparecem lado "
        "a lado na aba \"Por mercadoria\", e onde discordam vale conferir o cadastro.",
        "A ordem de busca do motor é: 0200 do contribuinte primeiro; só onde ele falta, a nota "
        "de entrada — pelo código do item antes do NCM, e com entrada até a data da saída antes "
        "de qualquer outra. Este informativo separa cadastro de entrada; dentro do cadastro não "
        "distingue qual 0200 (do mês, o mais recente, ou o do destino do de-para).",
        "Só entram as saídas de enquadramento que confronta pela saída (1 e 3): são as únicas "
        "em que a alíquota é aplicada. Na política \"demais saídas\" a venda a consumidor cai "
        "no enquadramento 0, que confronta pela entrada, e por isso a coluna \"Origem da "
        "Alíquota\" da própria Ficha 3 sai em branco — a alíquota não deixou de ser lida.",
    ]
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
              sem_fonte_com_doc: int, medidas: dict) -> None:
    livro = xlsxwriter.Workbook(destino, {"constant_memory": True})
    cab = livro.add_format({"bold": True, "bg_color": "#1F3864", "font_color": "white",
                            "border": 1, "text_wrap": True, "valign": "top"})
    titulo = livro.add_format({"bold": True, "font_size": 13})
    nota = livro.add_format({"text_wrap": True, "valign": "top"})
    pct = livro.add_format({"num_format": "0.0000"})
    num = livro.add_format({"num_format": "#,##0"})
    dia = livro.add_format({"num_format": "dd/mm/yyyy"})

    aba = livro.add_worksheet("Origem da Alíquota")
    aba.set_column(0, 0, 44)
    aba.set_column(1, 1, 60)
    aba.set_column(2, 3, 16)
    aba.set_column(4, 5, 13)
    aba.write(0, 0, "Informativo — de onde veio a alíquota interna da mercadoria", titulo)
    linha = 2
    for texto in _notas(sem_fonte_com_doc, medidas):
        aba.merge_range(linha, 0, linha + 2, 5, texto, nota)
        linha += 4

    aba.write_row(linha, 0, ("Origem", "O que é — a prova", "Mercadorias",
                             "Lançamentos de saída", "Alíquota mín.", "Alíquota máx."), cab)
    linha += 1
    for origem, mercadorias, linhas, minima, maxima in resumo:
        rotulo, prova = ORIGENS.get(origem, (origem, ""))
        aba.write(linha, 0, rotulo)
        aba.write(linha, 1, prova, nota)
        aba.write_number(linha, 2, int(mercadorias), num)
        aba.write_number(linha, 3, int(linhas), num)
        if minima is None:
            aba.write_blank(linha, 4, None)
            aba.write_blank(linha, 5, None)
        else:
            aba.write_number(linha, 4, float(minima), pct)
            aba.write_number(linha, 5, float(maxima), pct)
        linha += 1
    # a mercadoria com mais de uma alíquota aparece em mais de uma faixa acima,
    # e por isso a soma das linhas de "Mercadorias" é maior que o total
    aba.write(linha, 0, "Total (mercadoria contada uma vez)", cab)
    aba.write(linha, 1, "", cab)
    aba.write_number(linha, 2, int(total_merc or 0), num)
    aba.write_number(linha, 3, int(total_linhas or 0), num)
    aba.write(linha, 4, "", cab)
    aba.write(linha, 5, "", cab)

    det = livro.add_worksheet("Por mercadoria")
    titulos = ("CNPJ do Estabelecimento", "Código da Mercadoria", "Código Original",
               "Descrição", "NCM", "Alíquota Interna (%)", "Origem da Alíquota",
               "O que é — a prova", "Lançamentos de saída",
               "Primeira saída", "Última saída",
               "Alíquota no documento (%)", "Lançamentos com alíquota no documento",
               "Alíquotas distintas no documento")
    for i, w in enumerate((20, 16, 16, 46, 12, 13, 40, 60, 14, 13, 13, 14, 16, 14)):
        det.set_column(i, i, w)
    det.write_row(0, 0, titulos, cab)
    det.freeze_panes(1, 0)
    det.autofilter(0, 0, len(detalhe), len(titulos) - 1)
    for i, (cnpj, codigo, codigo_original, descricao, ncm, aliquota, origem, linhas_m,
            primeira, ultima, moda, com_doc, distintas) in enumerate(detalhe, start=1):
        rotulo, prova = ORIGENS.get(origem, (origem, ""))
        det.write_string(i, 0, cnpj or "")
        det.write_string(i, 1, codigo or "")
        det.write_string(i, 2, codigo_original or "")
        det.write_string(i, 3, descricao or "")
        det.write_string(i, 4, ncm or "")
        if aliquota is None:
            det.write_blank(i, 5, None)
        else:
            det.write_number(i, 5, float(aliquota), pct)
        det.write_string(i, 6, rotulo)
        det.write_string(i, 7, prova)
        det.write_number(i, 8, int(linhas_m), num)
        det.write_datetime(i, 9, datetime(primeira.year, primeira.month, primeira.day), dia)
        det.write_datetime(i, 10, datetime(ultima.year, ultima.month, ultima.day), dia)
        if moda is None:
            det.write_blank(i, 11, None)
            det.write_blank(i, 12, None)
            det.write_blank(i, 13, None)
        else:
            det.write_number(i, 11, float(moda), pct)
            det.write_number(i, 12, int(com_doc), num)
            det.write_number(i, 13, int(distintas), num)
    livro.close()


def principal(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Informativo da origem da alíquota interna das mercadorias da Ficha 3.")
    p.add_argument("razao", help="pasta de trabalho da execução, a que tem ficha3.parquet")
    p.add_argument("destino", help="caminho do xlsx a gerar")
    p.add_argument("--filial", action="append", default=[], metavar="CNPJ",
                   help="limita a um estabelecimento; repetível. Sem ela, todos")
    p.add_argument("--memoria", default="2GB", help="limite de memória do DuckDB")
    p.add_argument("--conferir-com", metavar="PASTA", default=None,
                   help="pasta do razão da ficha entregue, para provar que a base é a mesma")
    a = p.parse_args(argv)
    return montar(a.razao, a.destino, a.filial, a.memoria, a.conferir_com)


if __name__ == "__main__":
    raise SystemExit(principal())
