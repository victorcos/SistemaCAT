"""Saídas consolidadas: a quebra da EFD por registro (C190, C800, C850, C870) e o relatório do ERP, numa planilha só.

O item a item da saída são centenas de milhões de linhas (só o C870 de um mês da empresa 17 tem 6 milhões). Aqui cada
registro sai **somado**, num nível que se lê e se cruza com o de-para, e toda linha diz de onde veio (`ORIGEM`).

De onde sai cada coisa:

- **C190** (NF-e e NFC-e) e **C800 + C850** (CF-e SAT): EFD ICMS/IPI, pelas partes que `c100_sem_item_por_filial.py` já
  extraiu. Nenhum deles traz produto: só filial, mês, CFOP, CST e alíquota.
- **C870** (item do CF-e SAT, resumo por equipamento e dia): **EFD-Contribuições**. A EFD ICMS/IPI tem um C870 próprio,
  com quantidade, mas ele é filho do C860, que a empresa 17 não escritura. O da Contribuições traz produto, CFOP e valor,
  e **não traz quantidade nem unidade**. O `VL_ITEM` já é o valor cobrado: na empresa 17 ele fecha ao centavo com o C850
  em toda filial e mês. O `VL_DESC` **não se abate** dele: leva o ICMS excluído da base do PIS/COFINS.
- **Quantidade do C870**: do registro 1100 da CAT 42 transmitida, só dos documentos de modelo 59 (o mesmo cupom), por
  filial + mês + código + CFOP. Só existe para o item em ST. Sem CAT 42, a coluna fica vazia.
- **Relatório**: os itens de saída de `movimentos.parquet` (o relatório do ERP casado com a EFD), sem a linha que o
  cliente exportou duas vezes (mesma chave, mesmo número de item e mesmos valores).

Abas: "Leia-me", "Itens" (C870 e relatório, uma linha por código + CFOP + CST + unidade + origem, todas as filiais
somadas), "C190", "C800", "C850" e "Conferência" (cada registro contra o outro, por filial e mês).

A base por filial e mês (`itens_por_filial.parquet`) fica na pasta de trabalho: é dela que sai a aba "Itens".

Uso:
    saidas_consolidadas.py <planilha.xlsx> --trabalho <pasta> --partes-efd <partes de c100_sem_item_por_filial>
        --contribuicoes <pasta> [--contribuicoes ...] --movimentos <movimentos.parquet>
        [--cat42 <zip> ...] [--de AAAA-MM] [--ate AAAA-MM] [--leitores 3]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import time
import zipfile
from collections import defaultdict
from concurrent.futures import as_completed
from dataclasses import asdict, dataclass

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from cat.infraestrutura.sped.leitor import BUFFER_DE_REDE, campos, codificacao_de
from cat.log import configurar, obter_log
from tools.c100_sem_item_por_filial import Destinos
from tools.c100_sem_item_por_filial import Leitura as LeituraDaEfd
from tools.c170_entradas_por_filial import (
    LINHAS_POR_ABA,
    Arquivo,
    _dentro,
    _executor,
    _livro,
    achar_arquivos,
    escolher_versoes,
)
from tools.entrada_sem_saida_outros_anos import _NOME_CAT, Membro, membros_da_cat42

log = obter_log(__name__)

ORIGEM_C190 = "C190 - EFD ICMS/IPI"
ORIGEM_C800 = "C800 - EFD ICMS/IPI"
ORIGEM_C850 = "C850 - EFD ICMS/IPI"
ORIGEM_C870 = "C870 - EFD-Contribuições"
ORIGEM_RELATORIO = "Relatório do ERP"
ORIGEM_CAT42 = "CAT 42 transmitida (1100)"

MODELO_SAT = b"59"
COR_DO_CABECALHO = "#1F4E78"

# ---------------------------------------------------------------------------
# C870 da EFD-Contribuições
# ---------------------------------------------------------------------------
ESQUEMA_C870 = pa.schema([
    ("cnpj", pa.string()), ("competencia", pa.string()), ("codigo", pa.string()), ("cfop", pa.string()),
    ("cst_pis", pa.string()), ("linhas", pa.int64()), ("valor", pa.float64()), ("desconto", pa.float64())])
ESQUEMA_CADASTRO = pa.schema([(c, pa.string()) for c in
                              ("cnpj", "competencia", "codigo", "descricao", "ean", "unidade", "ncm")])


@dataclass
class LeituraC870:
    """O que a leitura de uma EFD-Contribuições apurou. Vira o `.json` ao lado da parte."""

    arquivo: str
    caminho: str
    tamanho: int
    modificado: float
    parte: str = ""
    cnpj: str = ""
    competencia: str = ""
    cod_fin: str = ""
    linhas: int = 0
    c860: int = 0
    c870: int = 0
    c870_no_9900: int = -1          # o que o próprio arquivo declara ter (-1 = não declara)
    c870_sem_estabelecimento: int = 0
    valor: float = 0.0
    desconto: float = 0.0
    tem_9999: bool = False
    segundos: float = 0.0


def _numero(texto: bytes) -> float:
    try:
        return float(texto.replace(b",", b".")) if texto else 0.0
    except ValueError:
        return 0.0


def espiar(caminho: str) -> tuple[str, int]:
    """(competência, C870 declarados no 9900) lendo só o começo e o fim do arquivo.

    Serve para não trazer pela rede o arquivo de um mês fora do período ou sem SAT."""
    tamanho = os.path.getsize(caminho)
    with open(caminho, "rb") as arquivo:
        cabecalho = campos(arquivo.readline().decode(codificacao_de(caminho), errors="replace").strip())
        arquivo.seek(max(0, tamanho - 64_000))
        fim = arquivo.read()
    inicio = cabecalho[5] if len(cabecalho) > 5 else ""
    competencia = f"{inicio[4:]}-{inicio[2:4]}" if len(inicio) == 8 else ""
    achado = re.search(rb"\|9900\|C870\|(\d+)\|", fim)
    return competencia, int(achado.group(1)) if achado else 0


def ler_contribuicoes(caminho: str) -> tuple[LeituraC870, dict, dict]:
    """Uma passada: o C870 somado por filial, código, CFOP e CST do PIS, e o 0200 de cada filial.

    O dono do C870 é o último C010; o do 0200, o último 0140."""
    estado = os.stat(caminho)
    leitura = LeituraC870(os.path.basename(caminho), caminho, estado.st_size, estado.st_mtime)
    codificacao = codificacao_de(caminho)
    somas: dict[tuple[bytes, bytes, bytes, bytes], list] = {}
    cadastro: dict[tuple[bytes, bytes], list[bytes]] = {}
    estabelecimento = dono_do_cadastro = b""
    inicio = time.time()
    with open(caminho, "rb", buffering=BUFFER_DE_REDE) as arquivo:
        for numero, linha in enumerate(arquivo, start=1):
            registro = linha[1:5]
            if registro == b"C870":
                leitura.c870 += 1
                if not estabelecimento:
                    leitura.c870_sem_estabelecimento += 1
                p = linha.split(b"|", 7)
                chave = (estabelecimento, p[2], p[3], p[6])
                soma = somas.get(chave)
                if soma is None:
                    somas[chave] = soma = [0, 0.0, 0.0]
                soma[0] += 1
                soma[1] += _numero(p[4])
                soma[2] += _numero(p[5])
            elif registro == b"C860":
                leitura.c860 += 1
            elif registro == b"C010":
                estabelecimento = linha.split(b"|", 3)[2]
            elif registro == b"0200":
                p = linha.rstrip(b"\r\n").split(b"|")
                if len(p) > 8:
                    cadastro[(dono_do_cadastro, p[2])] = [p[3], p[4], p[6], p[8]]
            elif registro == b"0140":
                dono_do_cadastro = linha.split(b"|", 5)[4]
            elif registro == b"0000":
                f = campos(linha.decode(codificacao, errors="replace").strip())
                leitura.cod_fin = f[2]
                leitura.competencia = f"{f[5][4:]}-{f[5][2:4]}"
                leitura.cnpj = f[8]
            elif registro == b"9900" and linha.startswith(b"|9900|C870|"):
                leitura.c870_no_9900 = int(_numero(linha.split(b"|")[3]))
            elif registro == b"9999":
                leitura.tem_9999 = True
                leitura.linhas = numero
                break
            leitura.linhas = numero
    leitura.valor = round(sum(s[1] for s in somas.values()), 2)
    leitura.desconto = round(sum(s[2] for s in somas.values()), 2)
    leitura.segundos = round(time.time() - inicio, 1)
    return leitura, somas, cadastro


def extrair_contribuicoes(arquivo: Arquivo, pasta: str) -> LeituraC870:
    """Lê e grava as duas tabelas do arquivo. Se a parte já fechou, só devolve o que ela diz."""
    base = os.path.join(pasta, f"{os.path.splitext(arquivo.nome)[0]}__{arquivo.tamanho}")
    finais = (base + ".c870.parquet", base + ".cadastro.parquet")
    marca = base + ".json"
    if os.path.isfile(marca) and all(os.path.isfile(f) for f in finais):
        with open(marca, encoding="utf-8") as f:
            return LeituraC870(**json.load(f))
    leitura, somas, cadastro = ler_contribuicoes(arquivo.caminho)
    leitura.parte = os.path.basename(base)

    def texto(b: bytes) -> str:
        return b.decode("cp1252", errors="replace").strip()

    # só o cadastro de quem tem C870: o 0200 traz também o item só comprado
    usados = {(c[0], c[1]) for c in somas}
    linhas = [(texto(c), leitura.competencia, texto(i), texto(cf), texto(cst), n, round(v, 2), round(d, 2))
              for (c, i, cf, cst), (n, v, d) in sorted(somas.items())]
    itens = [(texto(c), leitura.competencia, texto(i), *(texto(x) for x in dados))
             for (c, i), dados in sorted(cadastro.items()) if (c, i) in usados]
    for destino, dados, esquema in ((finais[0], linhas, ESQUEMA_C870), (finais[1], itens, ESQUEMA_CADASTRO)):
        colunas = list(zip(*dados)) if dados else [[] for _ in esquema.names]
        pq.write_table(pa.table([pa.array(c, type=t.type) for c, t in zip(colunas, esquema)], schema=esquema),
                       destino + ".tmp", compression="zstd")
        os.replace(destino + ".tmp", destino)
    with open(marca + ".tmp", "w", encoding="utf-8") as f:
        json.dump(asdict(leitura), f, ensure_ascii=False)
    os.replace(marca + ".tmp", marca)
    return leitura


def ler_c870(origens: list[str], pasta: str, de: str | None, ate: str | None, leitores: int) -> list[LeituraC870]:
    """Todas as EFD-Contribuições do período que têm C870, uma por competência (a retificadora vence)."""
    os.makedirs(pasta, exist_ok=True)
    a_ler = []
    for arquivo in achar_arquivos(origens):
        competencia, declarados = espiar(arquivo.caminho)
        if competencia and _dentro(competencia, de, ate) and declarados:
            a_ler.append(arquivo)
        else:
            log.info("EFD-Contribuições fora do período ou sem C870: não lida",
                     extra={"arquivo": arquivo.nome, "competencia": competencia, "c870": declarados})
    total = sum(a.tamanho for a in a_ler)
    log.info("leitura do C870 começando", extra={"arquivos": len(a_ler), "gb": round(total / 1e9, 2)})
    leituras: list[LeituraC870] = []
    feito, inicio = 0, time.time()
    with _executor(leitores) as pool:
        futuros = {pool.submit(extrair_contribuicoes, a, pasta): a for a in a_ler}
        for futuro in as_completed(futuros):
            leitura = futuro.result()
            feito += leitura.tamanho
            leituras.append(leitura)
            certo = (leitura.tem_9999 and leitura.c870 == leitura.c870_no_9900
                     and not leitura.c870_sem_estabelecimento)
            (log.info if certo else log.error)(
                "EFD-Contribuições lida" if certo else "EFD-Contribuições lida com diferença",
                extra={"arquivo": leitura.arquivo, "competencia": leitura.competencia, "c870": leitura.c870,
                       "c870_no_9900": leitura.c870_no_9900, "valor": leitura.valor, "segundos": leitura.segundos,
                       "faltam_min": round((total - feito) / max(feito / (time.time() - inicio), 1) / 60, 1)})
    escolhidas, descartadas = escolher_versoes(leituras)
    for leitura, motivo in descartadas:
        log.warning("EFD-Contribuições descartada", extra={"arquivo": leitura.arquivo, "motivo": motivo})
    return escolhidas


# ---------------------------------------------------------------------------
# quantidade do cupom, da CAT 42 transmitida
# ---------------------------------------------------------------------------
ESQUEMA_CAT42 = pa.schema([
    ("cnpj", pa.string()), ("competencia", pa.string()), ("codigo", pa.string()), ("cfop", pa.string()),
    ("quantidade", pa.float64()), ("linhas", pa.int64())])


def ler_quantidades(membro: Membro) -> dict:
    """O 1100 de saída do modelo 59 de um TXT da CAT 42, somado por código e CFOP."""
    cnpj = competencia = cod_fin = ""
    somas: dict[tuple[bytes, bytes], list] = {}
    with zipfile.ZipFile(membro.zip) as z, z.open(membro.nome) as arquivo:
        for linha in arquivo:
            if linha.startswith(b"1100|"):
                p = linha.split(b"|", 8)
                if len(p) < 8 or p[4] != b"1" or p[1][20:22] != MODELO_SAT:
                    continue
                soma = somas.get((p[5], p[6]))
                if soma is None:
                    somas[(p[5], p[6])] = soma = [0.0, 0]
                soma[0] += _numero(p[7])
                soma[1] += 1
            elif linha.startswith(b"0000|"):
                p = linha.rstrip(b"\r\n").decode("cp1252", errors="replace").split("|")
                competencia = f"{p[1][2:]}-{p[1][:2]}"
                cnpj = p[3]
                cod_fin = p[7] if len(p) > 7 else ""
    return {"cnpj": cnpj, "competencia": competencia, "cod_fin": cod_fin, "data_no_zip": membro.data_no_zip,
            "nome": membro.nome,
            "somas": [(c.decode("cp1252").strip(), f.decode().strip(), round(q, 4), n)
                      for (c, f), (q, n) in sorted(somas.items())]}


def ler_cat42(zips: list[str], trabalho: str, de: str | None, ate: str | None, leitores: int) -> str | None:
    """Parquet com a quantidade do cupom por filial, mês, código e CFOP; None sem fonte."""
    if not zips:
        return None
    destino = os.path.join(trabalho, "cat42_quantidade_do_cupom.parquet")
    if os.path.isfile(destino):
        log.info("quantidades da CAT 42 reaproveitadas", extra={"arquivo": destino})
        return destino
    membros = []
    for m in membros_da_cat42(zips, os.path.join(trabalho, "zips_internos")):
        achado = _NOME_CAT.search(m.nome)
        if achado and _dentro(f"{achado.group(3)}-{int(achado.group(2)):02d}", de, ate):
            membros.append(m)
    melhores: dict[tuple[str, str], dict] = {}
    with _executor(leitores) as pool:
        for futuro in as_completed([pool.submit(ler_quantidades, m) for m in membros]):
            r = futuro.result()
            atual = melhores.get((r["cnpj"], r["competencia"]))
            # a retificação (COD_FIN maior) vence; no empate, o mais novo no zip
            if atual is None or (r["cod_fin"], r["data_no_zip"]) > (atual["cod_fin"], atual["data_no_zip"]):
                melhores[(r["cnpj"], r["competencia"])] = r
    linhas = [(c, m, *s) for (c, m), r in sorted(melhores.items()) for s in r["somas"]]
    colunas = list(zip(*linhas)) if linhas else [[] for _ in ESQUEMA_CAT42.names]
    pq.write_table(pa.table([pa.array(c, type=t.type) for c, t in zip(colunas, ESQUEMA_CAT42)],
                            schema=ESQUEMA_CAT42), destino + ".tmp", compression="zstd")
    os.replace(destino + ".tmp", destino)
    log.info("quantidades da CAT 42 lidas", extra={"txt": len(membros), "filiais_mes": len(melhores),
                                                   "linhas": len(linhas)})
    return destino


# ---------------------------------------------------------------------------
# consolidação
# ---------------------------------------------------------------------------
def _sql(texto: str) -> str:
    return texto.replace("\\", "/").replace("'", "''")


def _lista(caminhos: list[str]) -> str:
    return "[" + ", ".join(f"'{_sql(c)}'" for c in caminhos) + "]"


def _num(coluna: str) -> str:
    return f"coalesce(TRY_CAST(replace(nullif(trim({coluna}), ''), ',', '.') AS DOUBLE), 0)"


def _ean(coluna: str) -> str:
    """Só os dígitos, sem o `,00` do Excel; zero e vazio viram nulo."""
    limpo = f"regexp_replace(split_part(trim({coluna}), ',', 1), '[^0-9]', '', 'g')"
    return f"CASE WHEN length(ltrim({limpo}, '0')) >= 8 THEN {limpo} END"


def conexao(trabalho: str, memoria: str) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    rascunho = os.path.join(trabalho, "_duck")
    os.makedirs(rascunho, exist_ok=True)
    con.execute(f"SET temp_directory = '{_sql(rascunho)}'")
    con.execute(f"SET memory_limit = '{memoria}'")
    con.execute("SET preserve_insertion_order = false")
    return con


def efd_do_periodo(partes: str, de: str | None, ate: str | None) -> list[LeituraDaEfd]:
    """As EFD ICMS/IPI já extraídas, uma por filial e mês."""
    leituras = []
    for marca in glob.glob(os.path.join(glob.escape(partes), "*.notas.parquet.json")):
        with open(marca, encoding="utf-8") as f:
            leitura = LeituraDaEfd(**json.load(f))
        if leitura.competencia and _dentro(leitura.competencia, de, ate):
            leituras.append(leitura)
    if not leituras:
        raise SystemExit(f"nenhuma parte da EFD ICMS/IPI no período em {partes}")
    return escolher_versoes(leituras)[0]


def carregar_efd(con: duckdb.DuckDBPyConnection, partes: str, efds: list[LeituraDaEfd]) -> None:
    """As tabelas `c190`, `c800`, `c850` e `loja`, somadas por filial e mês."""
    con.execute("""CREATE TABLE c190 (cnpj VARCHAR, competencia VARCHAR, modelo VARCHAR, cfop VARCHAR, cst VARCHAR,
        aliquota DOUBLE, documentos BIGINT, valor DOUBLE, bc_icms DOUBLE, icms DOUBLE, bc_st DOUBLE, icms_st DOUBLE,
        reducao DOUBLE, ipi DOUBLE)""")
    con.execute("""CREATE TABLE c800 (cnpj VARCHAR, competencia VARCHAR, situacao VARCHAR, cupons BIGINT,
        com_st BIGINT, valor DOUBLE, desconto DOUBLE, mercadoria DOUBLE, icms DOUBLE)""")
    con.execute("""CREATE TABLE c850 (cnpj VARCHAR, competencia VARCHAR, cfop VARCHAR, cst VARCHAR, aliquota DOUBLE,
        linhas BIGINT, valor DOUBLE, bc_icms DOUBLE, icms DOUBLE)""")
    con.execute("CREATE TABLE loja (cnpj VARCHAR, nome VARCHAR)")
    nomes: dict[str, str] = {}
    for e in sorted(efds, key=lambda e: e.competencia):
        nomes[e.cnpj] = e.fantasia or nomes.get(e.cnpj) or e.nome
        d = Destinos.da_parte(os.path.join(partes, e.parte))
        quem = f"'{e.cnpj}', '{e.competencia}'"
        if e.c100_saida:
            con.execute(f"""
                INSERT INTO c190 SELECT {quem}, n.COD_MOD, nullif(g.CFOP, ''), nullif(g.CST_ICMS, ''),
                    {_num('g.ALIQ_ICMS')}, count(DISTINCT g.LINHA), sum({_num('g.VL_OPR')}),
                    sum({_num('g.VL_BC_ICMS')}), sum({_num('g.VL_ICMS')}), sum({_num('g.VL_BC_ICMS_ST')}),
                    sum({_num('g.VL_ICMS_ST')}), sum({_num('g.VL_RED_BC')}), sum({_num('g.VL_IPI')})
                FROM read_parquet('{_sql(d.c190)}') g JOIN read_parquet('{_sql(d.notas)}') n ON n.LINHA = g.LINHA
                WHERE n.IND_OPER = '1' GROUP BY ALL""")
        if e.c800:
            con.execute(f"""
                INSERT INTO c800 SELECT {quem}, COD_SIT, count(*), count(*) FILTER (WHERE INDICIO_ST = 'sim'),
                    sum({_num('VL_CFE')}), sum({_num('VL_DESC')}), sum({_num('VL_MERC')}), sum({_num('VL_ICMS')})
                FROM read_parquet('{_sql(d.sat)}') GROUP BY ALL""")
            con.execute(f"""
                INSERT INTO c850 SELECT {quem}, nullif(CFOP, ''), nullif(CST_ICMS, ''), {_num('ALIQ_ICMS')},
                    sum(QTD_C850), sum(VL_OPR), sum(VL_BC_ICMS), sum(VL_ICMS)
                FROM read_parquet('{_sql(d.c850)}') GROUP BY ALL""")
    con.executemany("INSERT INTO loja VALUES (?, ?)", sorted(nomes.items()))


ESQUEMA_ITEM = """(origem VARCHAR, cnpj VARCHAR, competencia VARCHAR, modelo VARCHAR, codigo VARCHAR, descricao VARCHAR,
    ean VARCHAR, ncm VARCHAR, cfop VARCHAR, cst_icms VARCHAR, cst_pis VARCHAR, unidade VARCHAR, quantidade DOUBLE,
    valor DOUBLE, desconto DOUBLE, bc_icms DOUBLE, icms DOUBLE, linhas BIGINT, repetidas BIGINT)"""


def carregar_relatorio(con: duckdb.DuckDBPyConnection, movimentos: str, de: str | None, ate: str | None) -> None:
    """Os itens de saída do relatório em `item`, por filial, mês, código, CFOP, CST e unidade.

    Uma filial por vez: tirar a linha repetida obriga a comparar linha a linha, e a base inteira não cabe na memória.
    A repetida é a que tem a mesma chave, o mesmo número de item e os mesmos valores (o cliente exportou o período
    duas vezes no mesmo arquivo). Dois pães iguais no cupom têm números de item diferentes e continuam os dois."""
    fonte = f"read_parquet('{_sql(movimentos)}')"
    filtro = "operacao = 'saida' AND registro = 'RELATORIO'"
    if de:
        filtro += f" AND competencia >= DATE '{de}-01'"
    if ate:
        filtro += f" AND competencia <= DATE '{ate}-01'"
    filiais = [c for (c,) in con.execute(f"SELECT DISTINCT cnpj FROM {fonte} WHERE {filtro} ORDER BY 1").fetchall()]
    for cnpj in filiais:
        con.execute(f"""
            INSERT INTO item
            WITH unica AS (
                SELECT competencia, modelo, chave, numero_item, codigo, cfop, cst_icms, unidade, quantidade, valor,
                       any_value(desconto) AS desconto, any_value(bc_icms) AS bc_icms,
                       any_value(valor_icms) AS valor_icms,
                       any_value(coalesce(nullif(descricao, ''), descricao_relatorio)) AS descricao,
                       any_value(coalesce({_ean('codigo_barras')}, {_ean('gtin_relatorio')})) AS ean,
                       any_value(coalesce(nullif(ncm, ''), ncm_relatorio)) AS ncm,
                       count(*) AS vezes, bool_or(numero_item IS NULL) AS sem_numero
                FROM {fonte} WHERE {filtro} AND cnpj = '{cnpj}' GROUP BY ALL),
            -- sem número do item não dá para saber se é repetição: conta todas
            peso AS (SELECT *, CASE WHEN sem_numero THEN vezes ELSE 1 END AS n FROM unica)
            SELECT '{ORIGEM_RELATORIO}', '{cnpj}', strftime(competencia, '%Y-%m'), modelo, codigo,
                   arg_max(descricao, valor), max(ean), arg_max(ncm, valor), cfop, right(cst_icms, 2), NULL, unidade,
                   sum(quantidade * n)::DOUBLE, sum(valor * n)::DOUBLE, sum(desconto * n)::DOUBLE,
                   sum(bc_icms * n)::DOUBLE, sum(valor_icms * n)::DOUBLE, sum(n)::BIGINT, sum(vezes - n)::BIGINT
            FROM peso GROUP BY ALL""")
        linhas, repetidas = con.execute("SELECT sum(linhas), sum(repetidas) FROM item WHERE cnpj = ? AND origem = ?",
                                        [cnpj, ORIGEM_RELATORIO]).fetchone()
        log.info("relatório somado", extra={"cnpj": cnpj, "linhas": linhas, "repetidas_fora": repetidas})


def carregar_cobertura(con: duckdb.DuckDBPyConnection, movimentos: str) -> None:
    """Até que dia de cada mês o relatório traz NFC-e, por filial.

    O ERP corta a exportação por tamanho (~230 MB na empresa 17) sem avisar: o arquivo da loja grande para no meio do
    mês. O dia em que ele para é o que se pede de novo ao cliente."""
    con.execute(f"""CREATE TABLE cobertura AS
        SELECT cnpj, strftime(competencia, '%Y-%m') AS competencia, max(data) AS ultimo_dia
        FROM read_parquet('{_sql(movimentos)}')
        WHERE operacao = 'saida' AND registro = 'RELATORIO' AND modelo = '65' GROUP BY ALL""")


def carregar_c870(con: duckdb.DuckDBPyConnection, pasta: str, leituras: list[LeituraC870],
                  quantidades: str | None) -> None:
    """O C870 em `item`, com o cadastro do próprio arquivo e a quantidade da CAT 42 ao lado."""
    if not leituras:
        return
    c870 = _lista([os.path.join(pasta, e.parte + ".c870.parquet") for e in leituras])
    cadastro = _lista([os.path.join(pasta, e.parte + ".cadastro.parquet") for e in leituras])
    q = (f"SELECT cnpj, competencia, codigo, cfop, quantidade FROM read_parquet('{_sql(quantidades)}')" if quantidades
         else "SELECT '' AS cnpj, '' AS competencia, '' AS codigo, '' AS cfop, NULL::DOUBLE AS quantidade WHERE false")
    con.execute(f"""
        INSERT INTO item
        WITH s AS (
            SELECT cnpj, competencia, codigo, cfop, string_agg(DISTINCT cst_pis, ' / ' ORDER BY cst_pis) AS cst_pis,
                   sum(linhas) AS linhas, sum(valor) AS valor, sum(desconto) AS desconto
            FROM read_parquet({c870}) GROUP BY cnpj, competencia, codigo, cfop),
        q AS ({q})
        SELECT '{ORIGEM_C870}', s.cnpj, s.competencia, '59', s.codigo, nullif(c.descricao, ''), {_ean('c.ean')},
               nullif(c.ncm, ''), s.cfop, NULL, s.cst_pis, nullif(c.unidade, ''), q.quantidade, s.valor, s.desconto,
               NULL, NULL, s.linhas, 0
        FROM s LEFT JOIN read_parquet({cadastro}) c USING (cnpj, competencia, codigo)
        LEFT JOIN q USING (cnpj, competencia, codigo, cfop)""")


# a CAT 42 pode cobrir só parte da venda da linha: abaixo disto a quantidade não aparece (dividir o valor todo por ela
# daria um preço falso), mas o valor unitário da parte coberta continua valendo
COBERTURA_MINIMA = 0.98


def itens_consolidados(con: duckdb.DuckDBPyConnection) -> str:
    """Uma linha por origem + código + CFOP + CST + unidade, com todas as filiais somadas.

    O menor e o maior valor unitário são o preço médio do mês numa filial, nas duas origens: o C870 não tem
    preço por linha, e o mínimo por linha do relatório é dominado por centavo de arredondamento da balança."""
    return f"""
        WITH preco AS (
            SELECT *, CASE WHEN quantidade > 0 AND valor > 0 THEN valor / quantidade END AS unitario FROM item),
        g AS (
            SELECT origem, codigo, cfop, cst_icms, unidade,
                   arg_max(descricao, valor) AS descricao, arg_max(ean, valor) AS ean, arg_max(ncm, valor) AS ncm,
                   string_agg(DISTINCT cst_pis, ' / ' ORDER BY cst_pis) AS cst_pis,
                   string_agg(DISTINCT modelo, ' / ' ORDER BY modelo) AS modelos,
                   sum(quantidade) AS quantidade, sum(valor) AS valor, sum(desconto) AS desconto, sum(bc_icms) AS bc_icms, sum(icms) AS icms, min(unitario) AS unit_min,
                   max(unitario) AS unit_max,
                   coalesce(sum(valor) FILTER (WHERE quantidade > 0), 0) AS valor_com_quantidade,
                   count(DISTINCT cnpj) AS filiais, min(competencia) AS de, max(competencia) AS ate,
                   sum(linhas) AS linhas
            FROM preco GROUP BY origem, codigo, cfop, cst_icms, unidade),
        v AS (SELECT *, quantidade > 0 AND (origem <> '{ORIGEM_C870}'
                     OR valor_com_quantidade >= {COBERTURA_MINIMA} * valor) AS inteira FROM g)
        SELECT origem, codigo, descricao, ean, ncm, cfop, cst_icms, cst_pis, modelos, unidade,
               CASE WHEN inteira THEN round(quantidade, 4) END,
               CASE WHEN quantidade > 0 THEN CASE WHEN origem = '{ORIGEM_C870}' THEN '{ORIGEM_CAT42}' ELSE origem END END,
               round(valor, 2), round(unit_min, 4), round(valor_com_quantidade / nullif(quantidade, 0), 4),
               round(unit_max, 4), round(desconto, 2), round(bc_icms, 2), round(icms, 2), filiais, de, ate, linhas
        FROM v ORDER BY TRY_CAST(codigo AS BIGINT), codigo, origem, cfop, cst_icms, unidade"""


CAB_ITENS = ("ORIGEM", "COD_ITEM", "DESCRIÇÃO", "EAN", "NCM", "CFOP", "CST ICMS", "CST PIS/COFINS", "MODELO", "UNIDADE",
             "QUANTIDADE", "ORIGEM DA QUANTIDADE", "VALOR DO ITEM", "VALOR UNITÁRIO MÍNIMO", "VALOR UNITÁRIO MÉDIO",
             "VALOR UNITÁRIO MÁXIMO", "VL_DESC", "BC ICMS", "ICMS",
             "Nº DE FILIAIS", "PRIMEIRO MÊS", "ÚLTIMO MÊS", "LINHAS SOMADAS")
CAB_C190 = ("ORIGEM", "CNPJ", "FILIAL", "MÊS", "MODELO", "CFOP", "CST ICMS", "ALÍQUOTA ICMS", "DOCUMENTOS", "VL_OPR",
            "VL_BC_ICMS", "VL_ICMS", "VL_BC_ICMS_ST", "VL_ICMS_ST", "VL_RED_BC", "VL_IPI")
CAB_C800 = ("ORIGEM", "CNPJ", "FILIAL", "MÊS", "COD_SIT", "CUPONS", "CUPONS COM ITEM EM ST", "VL_CFE", "VL_DESC",
            "VL_MERC", "VL_ICMS")
CAB_C850 = ("ORIGEM", "CNPJ", "FILIAL", "MÊS", "CFOP", "CST ICMS", "ALÍQUOTA ICMS", "LINHAS SOMADAS", "VL_OPR",
            "VL_BC_ICMS", "VL_ICMS")
CAB_CONFERENCIA = ("CNPJ", "FILIAL", "MÊS", "C800 (cupom SAT)", "C850", "C870", "C870 − C850",
                   "C190 NFC-e", "Relatório NFC-e", "Relatório − C190 (NFC-e)", "C190 NF-e", "Relatório NF-e",
                   "Relatório − C190 (NF-e)", "ÚLTIMO DIA DE NFC-e NO RELATÓRIO")


def selecoes(con: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """O SELECT de cada aba dos registros, já na ordem das colunas."""
    r = "round({}, 2)".format
    return {
        "C190": f"""SELECT '{ORIGEM_C190}', cnpj, nome, competencia, modelo, cfop, cst, aliquota, documentos,
                {r('valor')}, {r('bc_icms')}, {r('icms')}, {r('bc_st')}, {r('icms_st')}, {r('reducao')}, {r('ipi')}
            FROM c190 LEFT JOIN loja USING (cnpj) ORDER BY cnpj, competencia, modelo, cfop, cst, aliquota""",
        "C800": f"""SELECT '{ORIGEM_C800}', cnpj, nome, competencia, situacao, cupons, com_st, {r('valor')},
                {r('desconto')}, {r('mercadoria')}, {r('icms')}
            FROM c800 LEFT JOIN loja USING (cnpj) ORDER BY cnpj, competencia, situacao""",
        "C850": f"""SELECT '{ORIGEM_C850}', cnpj, nome, competencia, cfop, cst, aliquota, linhas, {r('valor')},
                {r('bc_icms')}, {r('icms')}
            FROM c850 LEFT JOIN loja USING (cnpj) ORDER BY cnpj, competencia, cfop, cst, aliquota""",
        "Conferência": f"""
            WITH u AS (
                SELECT cnpj, competencia, 'c800' AS k, valor FROM c800 WHERE situacao = '00'
                UNION ALL SELECT cnpj, competencia, 'c850', valor FROM c850
                UNION ALL SELECT cnpj, competencia, 'c870', valor FROM item WHERE origem = '{ORIGEM_C870}'
                UNION ALL SELECT cnpj, competencia, 'n' || modelo, valor FROM c190
                UNION ALL SELECT cnpj, competencia, 'r' || modelo, valor FROM item WHERE origem = '{ORIGEM_RELATORIO}'),
            p AS (SELECT cnpj, competencia, {", ".join(
                f"sum(valor) FILTER (WHERE k = '{k}') AS {k}"
                for k in ('c800', 'c850', 'c870', 'n65', 'r65', 'n55', 'r55'))} FROM u GROUP BY ALL)
            SELECT cnpj, nome, competencia, {r('c800')}, {r('c850')}, {r('c870')},
                   CASE WHEN c850 IS NOT NULL THEN {r('coalesce(c870, 0) - c850')} END,
                   {r('n65')}, {r('r65')},
                   CASE WHEN n65 IS NOT NULL AND tem THEN {r('coalesce(r65, 0) - n65')} END, {r('n55')}, {r('r55')},
                   CASE WHEN n55 IS NOT NULL AND tem THEN {r('coalesce(r55, 0) - n55')} END,
                   CASE WHEN n65 IS NOT NULL THEN strftime(ultimo_dia, '%d/%m/%Y') END
            FROM p LEFT JOIN loja USING (cnpj) LEFT JOIN cobertura USING (cnpj, competencia)
            -- o relatório só cobre parte do período: fora dele não há o que comparar
            LEFT JOIN (SELECT DISTINCT competencia, true AS tem FROM item WHERE origem = '{ORIGEM_RELATORIO}')
                USING (competencia)
            ORDER BY cnpj, competencia""",
    }


# formato da coluna pelo nome dela no cabeçalho
def _formato(coluna: str) -> str | None:
    if coluna == "QUANTIDADE":
        return "#,##0.000"
    if coluna.startswith("VALOR UNITÁRIO"):
        return "#,##0.0000"
    if coluna in ("DOCUMENTOS", "CUPONS", "CUPONS COM ITEM EM ST", "LINHAS SOMADAS", "Nº DE FILIAIS", "Nº DE FORNECEDORES",
                  "NOTAS", "NOTAS COM C170", "NOTAS SEM C170"):
        return "#,##0"
    if (coluna.startswith(("VL_", "VALOR", "C170", "C190 ", "C800", "C850", "C870", "Relatório", "Valor"))
            or coluna in ("BC ICMS", "ICMS", "BC ICMS ST", "ICMS ST", "ALÍQUOTA ICMS")):
        return "#,##0.00"
    return None


LARGURA = {"DESCRIÇÃO": 42, "ORIGEM": 25, "ORIGEM DA QUANTIDADE": 25, "FILIAL": 24, "CNPJ": 16, "EAN": 15,
           "COD_ITEM": 11, "NCM": 10, "CFOP": 7, "CST ICMS": 8, "MODELO": 9, "UNIDADE": 9, "MÊS": 9, "COD_SIT": 8,
           "FORNECEDOR PRINCIPAL": 34, "ARQUIVO": 24}


def gravar_aba(livro, nome: str, cabecalho: tuple[str, ...], cursor) -> int:
    """Uma aba com filtro e cabeçalho fixo; passa de um milhão de linhas, abre `nome_2`."""
    topo = livro.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": COR_DO_CABECALHO, "text_wrap": True,
                             "valign": "vcenter"})
    formatos = {}
    for coluna in cabecalho:
        mascara = _formato(coluna)
        if mascara and mascara not in formatos:
            formatos[mascara] = livro.add_format({"num_format": mascara})
    total, n, aba, na_aba = 0, 0, None, LINHAS_POR_ABA

    def fechar() -> None:
        if aba is not None:
            aba.autofilter(0, 0, max(na_aba, 1), len(cabecalho) - 1)

    while True:
        lote = cursor.fetchmany(50_000)
        if not lote and aba is not None:
            break
        for linha in lote or [None]:
            if na_aba >= LINHAS_POR_ABA:
                fechar()
                n += 1
                aba = livro.add_worksheet(nome if n == 1 else f"{nome}_{n}")
                for i, coluna in enumerate(cabecalho):
                    mascara = _formato(coluna)
                    aba.set_column(i, i, LARGURA.get(coluna, 14), formatos.get(mascara))
                aba.set_row(0, 32)
                aba.write_row(0, 0, cabecalho, topo)
                aba.freeze_panes(1, 3 if nome == "Itens" else 0)
                na_aba = 0
            if linha is None:
                break
            na_aba += 1
            total += 1
            aba.write_row(na_aba, 0, linha)
        if not lote:
            break
    fechar()
    return total


def resumo_das_origens(con: duckdb.DuckDBPyConnection) -> list[tuple]:
    """(origem, arquivo, o que é, de, até, linhas somadas, valor) de cada registro."""
    return con.execute(f"""
        SELECT 1, '{ORIGEM_C190}', 'C190', 'NF-e e NFC-e de saída, por CFOP, CST e alíquota. Sem produto.',
               min(competencia), max(competencia), sum(documentos)::BIGINT, round(sum(valor), 2) FROM c190
        UNION ALL SELECT 2, '{ORIGEM_C800}', 'C800', 'Cupom fiscal eletrônico SAT, só o total do cupom. Sem produto.',
               min(competencia), max(competencia), sum(cupons)::BIGINT, round(sum(valor), 2) FROM c800
        UNION ALL SELECT 3, '{ORIGEM_C850}', 'C850', 'O mesmo cupom SAT, por CFOP, CST e alíquota. Sem produto.',
               min(competencia), max(competencia), sum(linhas)::BIGINT, round(sum(valor), 2) FROM c850
        UNION ALL SELECT 4, '{ORIGEM_C870}', 'Itens', 'O mesmo cupom SAT, por produto e CFOP.',
               min(competencia), max(competencia), sum(linhas)::BIGINT, round(sum(valor), 2)
               FROM item WHERE origem = '{ORIGEM_C870}'
        UNION ALL SELECT 5, '{ORIGEM_RELATORIO}', 'Itens', 'NF-e e NFC-e de saída, por produto, CFOP, CST e unidade.',
               min(competencia), max(competencia), sum(linhas)::BIGINT, round(sum(valor), 2)
               FROM item WHERE origem = '{ORIGEM_RELATORIO}'
        ORDER BY 1""").fetchall()


NOTAS = (
    "A aba Itens é a que cruza com o de-para: uma linha por código, CFOP, CST, unidade e origem, com todas as "
    "filiais somadas.",
    "Não some origens diferentes: C800, C850 e C870 são a mesma venda do cupom SAT; C190 e relatório são a mesma "
    "venda da NF-e e da NFC-e.",
    "O C870 está na EFD-Contribuições. A EFD ICMS/IPI desta empresa não tem C870.",
    "O C870 não traz quantidade nem unidade. A quantidade é a do mesmo cupom na CAT 42 transmitida, que só tem item "
    "em ST. Se ela cobre só parte da venda, a quantidade fica vazia e o valor unitário é o da parte coberta. A unidade "
    "é a do cadastro (0200).",
    "VALOR DO ITEM no C870 é o VL_ITEM, que fecha com o C850. Não abater o VL_DESC: ele leva o ICMS excluído da base "
    "do PIS/COFINS.",
    "Valor unitário mínimo e máximo: o menor e o maior preço médio de um mês numa filial.",
    "CST ICMS com dois dígitos (sem a origem da mercadoria), porque o relatório da NFC-e vem assim. O C870 não tem "
    "CST de ICMS, só o de PIS/COFINS.",
    "Campo vazio: a origem não traz o dado.",
)


def gravar_capa(livro, titulo: str, origens: list[tuple], notas: tuple[str, ...]) -> None:
    """A primeira aba: de onde veio cada origem, quanto somou e o que é preciso saber para ler."""
    capa = livro.add_worksheet("Leia-me")
    topo = livro.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": COR_DO_CABECALHO})
    inteiro = livro.add_format({"num_format": "#,##0"})
    dinheiro = livro.add_format({"num_format": "#,##0.00"})
    capa.write(0, 0, titulo, livro.add_format({"bold": True, "font_size": 13}))
    for i, coluna in enumerate(("Origem", "Aba", "O que é", "De", "Até", "Linhas somadas", "Valor (R$)")):
        capa.write(2, i, coluna, topo)
    linha = 3
    for dados in origens:
        for i, valor in enumerate(dados):
            capa.write(linha, i, valor, {5: inteiro, 6: dinheiro}.get(i))
        linha += 1
    for i, nota in enumerate(notas):
        capa.write(linha + 1 + i, 0, nota)
    for i, largura in enumerate((34, 8, 66, 9, 9, 16, 19)):
        capa.set_column(i, i, largura)


def gravar_planilha(con: duckdb.DuckDBPyConnection, destino: str, trabalho: str) -> dict[str, int]:
    """A planilha inteira; o nome final só aparece quando fechou."""
    provisorio = destino + ".tmp.xlsx"
    livro = _livro(provisorio, trabalho)
    gravar_capa(livro, "Saídas consolidadas por registro", [r[1:] for r in resumo_das_origens(con)], NOTAS)
    contagem = {"Itens": gravar_aba(livro, "Itens", CAB_ITENS, con.execute(itens_consolidados(con)))}
    consultas = selecoes(con)
    for nome, cabecalho in (("C190", CAB_C190), ("C800", CAB_C800), ("C850", CAB_C850),
                            ("Conferência", CAB_CONFERENCIA)):
        contagem[nome] = gravar_aba(livro, nome, cabecalho, con.execute(consultas[nome]))
    livro.close()
    os.replace(provisorio, destino)
    return contagem


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("planilha")
    parser.add_argument("--trabalho", required=True)
    parser.add_argument("--partes-efd", required=True, help="pasta `partes` de c100_sem_item_por_filial.py")
    parser.add_argument("--contribuicoes", action="append", default=[], help="pasta com as EFD-Contribuições")
    parser.add_argument("--movimentos", required=True, help="movimentos.parquet da execução")
    parser.add_argument("--cat42", action="append", default=[], help="zip da CAT 42 transmitida")
    parser.add_argument("--de", help="primeira competência, AAAA-MM")
    parser.add_argument("--ate", help="última competência, AAAA-MM")
    parser.add_argument("--leitores", type=int, default=3)
    parser.add_argument("--memoria", default="5GB")
    parser.add_argument("--so-c870", action="store_true", help="só lê as EFD-Contribuições e para")
    args = parser.parse_args(argv)
    configurar()
    inicio = time.time()
    os.makedirs(args.trabalho, exist_ok=True)
    pasta_c870 = os.path.join(args.trabalho, "c870")
    leituras = (ler_c870(args.contribuicoes, pasta_c870, args.de, args.ate, args.leitores)
                if args.contribuicoes else [])
    if args.so_c870:
        return 0
    quantidades = ler_cat42(args.cat42, args.trabalho, args.de, args.ate, args.leitores)

    con = conexao(args.trabalho, args.memoria)
    carregar_efd(con, args.partes_efd, efd_do_periodo(args.partes_efd, args.de, args.ate))
    log.info("registros da EFD ICMS/IPI somados", extra={"partes": args.partes_efd})
    con.execute(f"CREATE TABLE item {ESQUEMA_ITEM}")
    guardado = os.path.join(args.trabalho, "relatorio_por_filial.parquet")
    if os.path.isfile(guardado):
        con.execute(f"INSERT INTO item SELECT * FROM read_parquet('{_sql(guardado)}')")
        log.info("relatório já somado: reaproveitado", extra={"arquivo": guardado})
    else:
        carregar_relatorio(con, args.movimentos, args.de, args.ate)
        con.execute(f"COPY item TO '{_sql(guardado)}.tmp' (FORMAT parquet, COMPRESSION zstd)")
        os.replace(guardado + ".tmp", guardado)
    carregar_cobertura(con, args.movimentos)
    carregar_c870(con, pasta_c870, leituras, quantidades)
    con.execute(f"COPY (SELECT * FROM item ORDER BY origem, cnpj, codigo, competencia) TO "
                f"'{_sql(os.path.join(args.trabalho, 'itens_por_filial.parquet'))}' (FORMAT parquet, COMPRESSION zstd)")

    os.makedirs(os.path.dirname(os.path.abspath(args.planilha)), exist_ok=True)
    contagem = gravar_planilha(con, args.planilha, args.trabalho)
    totais = defaultdict(float)
    for _, origem, _, _, _, _, _, valor in resumo_das_origens(con):
        totais[origem] = valor or 0.0
    log.info("concluído", extra={"planilha": args.planilha, "linhas": contagem, "valores": dict(totais),
                                 "mb": round(os.path.getsize(args.planilha) / 1e6, 1),
                                 "minutos": round((time.time() - inicio) / 60, 1)})
    return 0


if __name__ == "__main__":
    raise SystemExit(principal())
