"""C100 + C170 das entradas por filial, só dos códigos do de-para daquela filial.

Uma planilha por filial com as notas de entrada (C100 com `IND_OPER = 0`) e os
itens delas (C170), no leiaute de 80 colunas que o analista usa para conferir o
de-para: CNPJ, PERIODO, o fornecedor (0150), os 29 campos do C100, o C170 com o
cadastro do item (0200) ao lado, e PI/PF. É o leiaute das planilhas
`<cliente>_C100_C170_DEPARA_<CNPJ> - <loja>.xlsx` do projeto 1 (aba única
"Planilha1", cabeçalho na linha 1).

## Que linhas entram

Só as do código que está no de-para **da mesma filial**: o código da linha
(coluna B da aba Dados), o código antigo unificado nele (C) e o código do mesmo
produto ligado pelo de-para (J — na empresa 17, o código de compra do item que
vende pela balança). O resto das entradas do período (transferência e compra de
item fora do de-para) fica de fora, como no projeto 1. A ordem é a da EFD:
competência e, dentro dela, a linha do arquivo.

O de-para vem do **estado** da série (`tools/depara_serie.py`, pasta `vNN/`),
nunca do xlsx que o analista edita.

## Como lê

Igual ao `tools/c170_entradas_por_filial.py`: uma passada por arquivo, guardando
o último C100 de entrada; 0150 e 0200 do próprio arquivo, por código; uma parte
em parquet por EFD (`partes/`), com o `.json` ao lado só quando fechou —
**retomada** pula o que já está pronto; mesmo nome e tamanho em duas origens é
lido uma vez; duas EFD da mesma competência, fica a retificadora. A parte guarda
**todas** as entradas com item; o recorte pelo de-para é só na montagem, então
outro recorte não relê as EFD.

## Tipos na planilha

Como no projeto 1: data como data, valor `#,##0.00`, quantidade e alíquota
`#,##0.######`, CFOP como número, o resto texto (CST `060`, série `003` e
código com zero à esquerda não perdem o zero). Campo vazio na EFD fica vazio.

Uso:
    c100_c170_depara_por_filial.py <destino> --origem <pasta> [--origem ...]
        --depara <pasta da série> --versao vNN [--trabalho <pasta>]
        [--prefixo <texto>] [--de AAAA-MM] [--ate AAAA-MM]
        [--leitores 6] [--escritores 3] [--so-listar]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import time
from collections import defaultdict
from concurrent.futures import as_completed
from dataclasses import asdict, dataclass

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from cat.infraestrutura.sped.leitor import campos, codificacao_de
from cat.infraestrutura.sped.registros_icms import CAMPOS
from cat.log import configurar, obter_log
from tools.c170_entradas_por_filial import (
    PASTA_DAS_PARTES,
    PASTA_DO_RASCUNHO,
    _PROIBIDO_EM_NOME,
    Arquivo,
    _dentro,
    _executor,
    _livro,
    achar_arquivos,
    escolher_versoes,
)

log = obter_log(__name__)

CAMPOS_C100: tuple[str, ...] = CAMPOS["C100"]                  # 29, de REG a VL_COFINS_ST
CAMPOS_C170: tuple[str, ...] = CAMPOS["C170"][:37]             # de REG a COD_CTA (sem VL_ABAT_NT)
CAMPOS_0150 = ("COD_PART", "NOME", "CNPJ", "CPF", "IE", "COD_MUN")
CAMPOS_0200 = ("COD_ITEM", "DESCR_ITEM", "COD_BARRA", "COD_NCM")

# as 80 colunas, na ordem e com os nomes do leiaute do projeto 1 (os quatro do
# 0200 levam dois espaços antes de "C170", como lá)
COLUNAS: tuple[str, ...] = (
    "CNPJ", "PERIODO",
    *(f"0150_{c}" for c in CAMPOS_0150),
    *(f"C100_{c}" for c in CAMPOS_C100),
    "C170_REG", "C170_NUM_ITEM", "C170_COD_ITEM",
    "0200_COD_ITEM  C170", "0200_DESCR_ITEM  C170", "C170_DESCR_COMPL",
    "0200_COD_BARRA  C170", "0200_COD_NCM  C170",
    *(f"C170_{c}" for c in CAMPOS_C170[4:]),
    "PI", "PF",
)

# colunas da parte (texto, como veio do arquivo) — nomes sem espaço
PARTE_0150 = tuple(f"P0150_{c}" for c in CAMPOS_0150)
PARTE_C100 = tuple(f"C100_{c}" for c in CAMPOS_C100)
PARTE_C170 = tuple(f"C170_{c}" for c in CAMPOS_C170)
PARTE_0200 = tuple(f"P0200_{c}" for c in CAMPOS_0200)
COLUNAS_DA_PARTE: tuple[str, ...] = (*PARTE_0150, *PARTE_C100, *PARTE_C170, *PARTE_0200, "LINHA")

# coluna da planilha → coluna da parte (CNPJ, PERIODO, PI e PF vêm do arquivo)
_ORIGEM: dict[str, str] = {
    **{f"0150_{c}": f"P0150_{c}" for c in CAMPOS_0150},
    **{f"C100_{c}": f"C100_{c}" for c in CAMPOS_C100},
    **{f"C170_{c}": f"C170_{c}" for c in CAMPOS_C170},
    "0200_COD_ITEM  C170": "P0200_COD_ITEM", "0200_DESCR_ITEM  C170": "P0200_DESCR_ITEM",
    "0200_COD_BARRA  C170": "P0200_COD_BARRA", "0200_COD_NCM  C170": "P0200_COD_NCM",
}

DATAS = frozenset({"C100_DT_DOC", "C100_DT_E_S"})
QUANTIDADES = frozenset({
    "C170_QTD", "C170_ALIQ_ICMS", "C170_ALIQ_ST", "C170_ALIQ_IPI", "C170_ALIQ_PIS",
    "C170_QUANT_BC_PIS", "C170_ALIQ_PIS_QUANT", "C170_ALIQ_COFINS", "C170_QUANT_BC_COFINS",
    "C170_ALIQ_COFINS_QUANT",
})
VALORES = frozenset(c for c in COLUNAS if re.match(r"C1[07]0_VL_", c))
INTEIROS = frozenset({"C170_CFOP"})

ABA = "Planilha{n}"
LINHAS_POR_ABA = 1_000_000
# larguras do leiaute do projeto 1 (as outras colunas ficam no padrão do Excel)
LARGURAS = {0: 13.71, 3: 79.29, 4: 13.71}
COR_DO_CABECALHO = "#1F4E78"
NOME_DO_CONTROLE = "_controle_c100_c170_depara.json"

P_0150 = {c: CAMPOS["0150"].index(c) for c in CAMPOS_0150}
P_0200 = {c: CAMPOS["0200"].index(c) for c in CAMPOS_0200}
P_0000 = {c: CAMPOS["0000"].index(c) for c in ("COD_FIN", "DT_INI", "DT_FIN", "NOME", "CNPJ")}


@dataclass
class Leitura:
    """O que a leitura de um arquivo apurou. Vira o `.json` ao lado da parte."""

    arquivo: str
    caminho: str
    origem: int
    tamanho: int
    modificado: float
    parte: str = ""
    cnpj: str = ""
    competencia: str = ""
    dt_ini: str = ""
    dt_fin: str = ""
    cod_fin: str = ""
    nome: str = ""
    fantasia: str = ""
    linhas: int = 0
    linhas_tortas: int = 0
    c100_entrada: int = 0
    c100_saida: int = 0
    c170_entrada: int = 0
    c170_de_saida: int = 0
    c170_sem_c100: int = 0
    item_sem_0200: int = 0
    nota_sem_0150: int = 0
    tem_9999: bool = False
    segundos: float = 0.0


def _campo(f: list[str], posicao: int) -> str:
    return f[posicao] if posicao < len(f) else ""


def ler_arquivo(caminho: str) -> tuple[Leitura, dict[str, list[str]]]:
    """Uma passada: cada C170 de entrada com a nota, o fornecedor e o cadastro do item."""
    estado = os.stat(caminho)
    leitura = Leitura(os.path.basename(caminho), caminho, -1, estado.st_size, estado.st_mtime)
    colunas: dict[str, list[str]] = {c: [] for c in COLUNAS_DA_PARTE}
    participantes: dict[str, list[str]] = {}
    produtos: dict[str, list[str]] = {}
    codificacao = codificacao_de(caminho)
    nota: list[str] | None = None
    fornecedor: list[str] = [""] * len(CAMPOS_0150)
    em_saida = False
    inicio = time.time()
    n_c100 = len(CAMPOS_C100)
    n_c170 = len(CAMPOS_C170)
    with open(caminho, "rb", buffering=8 * 1024 * 1024) as arquivo:
        for numero, bruta in enumerate(arquivo, start=1):
            leitura.linhas = numero
            if bruta[:1] != b"|" or bruta[5:6] != b"|":
                leitura.linhas_tortas += 1
                continue
            registro = bruta[1:5]
            if registro == b"C170":
                if nota is None:
                    if em_saida:
                        leitura.c170_de_saida += 1
                    else:
                        leitura.c170_sem_c100 += 1
                    continue
                f = campos(bruta.decode(codificacao, errors="replace"))
                item = produtos.get(_campo(f, 2))
                if item is None:
                    leitura.item_sem_0200 += 1
                    item = [""] * len(CAMPOS_0200)
                for coluna, valor in zip(PARTE_0150, fornecedor):
                    colunas[coluna].append(valor)
                for i, coluna in enumerate(PARTE_C100):
                    colunas[coluna].append(nota[i] if i < n_c100 and i < len(nota) else "")
                for i, coluna in enumerate(PARTE_C170):
                    colunas[coluna].append(f[i] if i < n_c170 and i < len(f) else "")
                for coluna, valor in zip(PARTE_0200, item):
                    colunas[coluna].append(valor)
                colunas["LINHA"].append(str(numero))
                leitura.c170_entrada += 1
            elif registro == b"C100":
                if bruta.startswith(b"|C100|0|"):
                    nota = campos(bruta.decode(codificacao, errors="replace"))
                    em_saida = False
                    leitura.c100_entrada += 1
                    parte = participantes.get(_campo(nota, 3))
                    if parte is None:
                        leitura.nota_sem_0150 += 1
                        fornecedor = [""] * len(CAMPOS_0150)
                    else:
                        fornecedor = parte
                else:
                    nota = None
                    em_saida = True
                    leitura.c100_saida += 1
            elif registro == b"0200":
                f = campos(bruta.decode(codificacao, errors="replace"))
                produtos[_campo(f, 1)] = [_campo(f, P_0200[c]) for c in CAMPOS_0200]
            elif registro == b"0150":
                f = campos(bruta.decode(codificacao, errors="replace"))
                participantes[_campo(f, 1)] = [_campo(f, P_0150[c]) for c in CAMPOS_0150]
            elif registro == b"0000":
                f = campos(bruta.decode(codificacao, errors="replace"))
                leitura.cnpj = _campo(f, P_0000["CNPJ"])
                leitura.cod_fin = _campo(f, P_0000["COD_FIN"])
                leitura.nome = _campo(f, P_0000["NOME"])
                leitura.dt_ini = _campo(f, P_0000["DT_INI"])
                leitura.dt_fin = _campo(f, P_0000["DT_FIN"])
                if len(leitura.dt_ini) == 8:
                    leitura.competencia = f"{leitura.dt_ini[4:]}-{leitura.dt_ini[2:4]}"
            elif registro == b"0005":
                f = campos(bruta.decode(codificacao, errors="replace"))
                leitura.fantasia = _campo(f, 1).strip()
            elif registro in (b"C990", b"D001", b"E001"):
                # fim do bloco C: nenhum C170 daqui em diante é desta nota
                nota = None
                em_saida = False
            elif registro == b"9999":
                leitura.tem_9999 = True
                break
    leitura.segundos = round(time.time() - inicio, 2)
    return leitura, colunas


def _nome_da_parte(arquivo: Arquivo) -> str:
    return f"{os.path.splitext(arquivo.nome)[0]}__{arquivo.tamanho}.parquet"


def extrair_parte(arquivo: Arquivo, pasta_partes: str) -> Leitura:
    """Lê o arquivo e grava a parte. Se a parte já fechou, só devolve o que ela diz."""
    nome = _nome_da_parte(arquivo)
    destino = os.path.join(pasta_partes, nome)
    marca = destino + ".json"
    if os.path.isfile(marca) and os.path.isfile(destino):
        with open(marca, encoding="utf-8") as f:
            return Leitura(**json.load(f))
    try:
        leitura, colunas = ler_arquivo(arquivo.caminho)
    except OSError as erro:
        log.error("arquivo não abriu", extra={"arquivo": arquivo.caminho, "motivo": str(erro)})
        raise
    leitura.origem = arquivo.origem
    leitura.parte = nome
    if not leitura.cnpj or not leitura.competencia:
        log.warning("arquivo sem 0000 legível: não é EFD ICMS/IPI ou veio cortado",
                    extra={"arquivo": arquivo.caminho, "linhas": leitura.linhas})
    if not leitura.tem_9999:
        log.warning("arquivo sem |9999|: pode estar truncado",
                    extra={"arquivo": arquivo.caminho, "linhas": leitura.linhas,
                           "bytes": leitura.tamanho})
    tabela = pa.table({c: pa.array(v, type=pa.string()) for c, v in colunas.items()})
    pq.write_table(tabela, destino + ".tmp", compression="zstd")
    os.replace(destino + ".tmp", destino)
    with open(marca + ".tmp", "w", encoding="utf-8") as f:
        json.dump(asdict(leitura), f, ensure_ascii=False)
    os.replace(marca + ".tmp", marca)
    return leitura


# ---------------------------------------------------------------------------
# de-para
# ---------------------------------------------------------------------------
TITULO_FILIAL = "CNPJ da filial"
TITULOS_DOS_CODIGOS = {
    "B": "COD_ITEM",
    "C": "CÓDIGO ANTIGO (de entrada, unificado neste código)",
    "J": "MESMO PRODUTO com outro código: código",
}


def codigos_do_depara(pasta_da_serie: str, versao: str) -> tuple[dict[str, set[str]], dict]:
    """Os códigos de cada filial no de-para (colunas B, C e J da aba Dados).

    Lê o estado (`vNN/meta.json` + `dados.parquet`), não o xlsx. Volta também a
    contagem por coluna, para o log e o controle.
    """
    pasta = os.path.join(pasta_da_serie, versao)
    with open(os.path.join(pasta, "meta.json"), encoding="utf-8") as f:
        meta = json.load(f)
    ids = {c["titulo"]: c["id"] for c in meta["colunas"]}
    faltando = [t for t in (TITULO_FILIAL, *TITULOS_DOS_CODIGOS.values()) if t not in ids]
    if faltando:
        raise SystemExit(f"o estado {versao} não tem as colunas {faltando}")
    pedidas = [ids[TITULO_FILIAL]] + [ids[t] for t in TITULOS_DOS_CODIGOS.values()]
    tabela = pq.read_table(os.path.join(pasta, "dados.parquet"), columns=pedidas).to_pylist()
    codigos: dict[str, set[str]] = defaultdict(set)
    contagem = {letra: 0 for letra in TITULOS_DOS_CODIGOS}
    for linha in tabela:
        cnpj = str(linha[ids[TITULO_FILIAL]] or "").strip()
        if not cnpj:
            continue
        for letra, titulo in TITULOS_DOS_CODIGOS.items():
            for codigo in re.split(r"[,;]", str(linha[ids[titulo]] or "")):
                codigo = codigo.strip()
                if codigo:
                    codigos[cnpj].add(codigo)
                    contagem[letra] += 1
    log.info("códigos do de-para lidos",
             extra={"versao": versao, "filiais": len(codigos), "linhas": len(tabela),
                    "por_coluna": contagem, "codigos": sum(len(v) for v in codigos.values())})
    return dict(codigos), contagem


# ---------------------------------------------------------------------------
# montagem
# ---------------------------------------------------------------------------
def _data(texto: str) -> dt.datetime | None:
    if len(texto) != 8 or not texto.isdigit():
        return None
    try:
        return dt.datetime(int(texto[4:]), int(texto[2:4]), int(texto[:2]))
    except ValueError:
        return None


def _numero(texto: str) -> float | None:
    try:
        return float(texto.replace(",", "."))
    except ValueError:
        return None


def nome_da_planilha(prefixo: str, cnpj: str, fantasia: str) -> str:
    loja = _PROIBIDO_EM_NOME.sub(" ", fantasia).strip() or "SEM NOME"
    inicio = f"{prefixo}_" if prefixo else ""
    return f"{inicio}C100_C170_DEPARA_{cnpj} - {loja}.xlsx"


def linhas_da_parte(caminho: str, codigos: set[str]) -> pa.Table:
    """As entradas da parte cujo código está no de-para, na ordem do arquivo."""
    tabela = pq.read_table(caminho)
    if not tabela.num_rows:
        return tabela
    filtro = pc.is_in(tabela["C170_COD_ITEM"], value_set=pa.array(sorted(codigos), type=pa.string()))
    tabela = tabela.filter(filtro)
    if not tabela.num_rows:
        return tabela
    ordem = pc.sort_indices(pc.cast(tabela["LINHA"], pa.int64()))
    return tabela.take(ordem)


def gravar_filial(cnpj: str, fantasia: str, partes: list[dict], codigos: set[str], destino: str,
                  rascunho: str, prefixo: str) -> dict:
    """A planilha de uma filial; nome final só quando fechou inteira (retomada)."""
    inicio = time.time()
    caminho = os.path.join(destino, nome_da_planilha(prefixo, cnpj, fantasia))
    ordenadas = sorted(partes, key=lambda p: (p["competencia"], p["arquivo"]))
    if os.path.isfile(caminho):
        linhas = 0
        achados: set[str] = set()
        for p in ordenadas:
            t = linhas_da_parte(p["caminho"], codigos)
            linhas += t.num_rows
            achados.update(t["C170_COD_ITEM"].to_pylist() if t.num_rows else [])
        log.info("planilha da filial já pronta: pulando",
                 extra={"cnpj": cnpj, "arquivo": caminho, "linhas": linhas})
        return {"cnpj": cnpj, "loja": fantasia, "linhas": linhas,
                "abas": max(1, -(-linhas // LINHAS_POR_ABA)), "codigos_no_depara": len(codigos),
                "codigos_com_entrada": len(achados), "efds": len(ordenadas),
                "arquivo": os.path.basename(caminho), "nao_convertidos": 0, "segundos": 0.0}

    provisorio = caminho + ".tmp.xlsx"
    livro = _livro(provisorio, rascunho)
    cabecalho = livro.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": COR_DO_CABECALHO})
    f_data = livro.add_format({"num_format": 14})
    f_valor = livro.add_format({"num_format": "#,##0.00"})
    f_qtd = livro.add_format({"num_format": "#,##0.######"})

    # para cada coluna: (de onde vem, como escreve)
    plano: list[tuple[str, str]] = []
    for coluna in COLUNAS:
        if coluna in ("CNPJ", "PERIODO", "PI", "PF"):
            plano.append((coluna, "arquivo"))
        elif coluna in DATAS:
            plano.append((_ORIGEM[coluna], "data"))
        elif coluna in VALORES:
            plano.append((_ORIGEM[coluna], "valor"))
        elif coluna in QUANTIDADES:
            plano.append((_ORIGEM[coluna], "qtd"))
        elif coluna in INTEIROS:
            plano.append((_ORIGEM[coluna], "inteiro"))
        else:
            plano.append((_ORIGEM[coluna], "texto"))
    i_periodo, i_pi, i_pf = COLUNAS.index("PERIODO"), COLUNAS.index("PI"), COLUNAS.index("PF")

    abas = 0
    planilha = None
    linha_na_aba = 0
    total = 0
    nao_convertidos = 0
    achados = set()

    def nova_aba():
        nonlocal planilha, abas, linha_na_aba
        abas += 1
        planilha = livro.add_worksheet(ABA.format(n=abas))
        planilha.write_row(0, 0, COLUNAS, cabecalho)
        planilha.freeze_panes(1, 0)
        for coluna, largura in LARGURAS.items():
            planilha.set_column(coluna, coluna, largura)
        linha_na_aba = 0

    nova_aba()
    for p in ordenadas:
        tabela = linhas_da_parte(p["caminho"], codigos)
        if not tabela.num_rows:
            continue
        periodo = _data(p["dt_ini"])
        pi = p["dt_ini"][4:] + p["dt_ini"][2:4] if len(p["dt_ini"]) == 8 else ""
        pf = p["dt_fin"][4:] + p["dt_fin"][2:4] if len(p["dt_fin"]) == 8 else ""
        colunas = {nome: tabela[nome].to_pylist() for nome in tabela.column_names}
        achados.update(colunas["C170_COD_ITEM"])
        for k in range(tabela.num_rows):
            if linha_na_aba >= LINHAS_POR_ABA:
                nova_aba()
            linha_na_aba += 1
            r = linha_na_aba
            planilha.write_string(r, 0, cnpj)
            if periodo is not None:
                planilha.write_datetime(r, i_periodo, periodo, f_data)
            if pi:
                planilha.write_string(r, i_pi, pi)
            if pf:
                planilha.write_string(r, i_pf, pf)
            for c, (origem, modo) in enumerate(plano):
                if modo == "arquivo":
                    continue
                valor = colunas[origem][k]
                if not valor:
                    continue
                if modo == "texto":
                    planilha.write_string(r, c, valor)
                    continue
                if modo == "data":
                    d = _data(valor)
                    if d is not None:
                        planilha.write_datetime(r, c, d, f_data)
                        continue
                else:
                    x = _numero(valor)
                    if x is not None:
                        if modo == "inteiro" and x.is_integer():
                            planilha.write_number(r, c, int(x))
                        else:
                            planilha.write_number(r, c, x, f_valor if modo == "valor" else
                                                  f_qtd if modo == "qtd" else None)
                        continue
                # não converteu: fica o texto como veio, e conta
                nao_convertidos += 1
                planilha.write_string(r, c, valor)
        total += tabela.num_rows
    livro.close()
    os.replace(provisorio, caminho)
    segundos = round(time.time() - inicio, 1)
    nivel = log.warning if nao_convertidos else log.info
    nivel("planilha da filial gravada",
          extra={"cnpj": cnpj, "loja": fantasia, "linhas": total, "abas": abas,
                 "codigos_no_depara": len(codigos), "codigos_com_entrada": len(achados),
                 "nao_convertidos": nao_convertidos, "arquivo": caminho,
                 "mb": round(os.path.getsize(caminho) / 1e6, 1), "segundos": segundos})
    return {"cnpj": cnpj, "loja": fantasia, "linhas": total, "abas": abas,
            "codigos_no_depara": len(codigos), "codigos_com_entrada": len(achados),
            "efds": len(ordenadas), "arquivo": os.path.basename(caminho),
            "nao_convertidos": nao_convertidos, "segundos": segundos}


def competencia_do_nome(nome: str) -> str | None:
    """A competência no nome do arquivo da Receita (`<cnpj>-<ie>-<AAAAMMDD>-...`)."""
    m = re.search(r"-(\d{4})(\d{2})\d{2}-\d{8}-", nome)
    return f"{m.group(1)}-{m.group(2)}" if m else None


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("destino", help="pasta das planilhas (só elas: é a pasta que se entrega)")
    parser.add_argument("--origem", action="append", required=True,
                        help="pasta com as EFD ICMS/IPI; a primeira informada vence no repetido")
    parser.add_argument("--depara", required=True, help="pasta da série de de-para (com vNN/)")
    parser.add_argument("--versao", required=True, help="versão do de-para, p.ex. v13")
    parser.add_argument("--trabalho", help="pasta das partes e do rascunho (padrão: o destino)")
    parser.add_argument("--prefixo", default="", help="começo do nome das planilhas")
    parser.add_argument("--de", help="primeira competência, AAAA-MM")
    parser.add_argument("--ate", help="última competência, AAAA-MM")
    parser.add_argument("--leitores", type=int, default=6)
    parser.add_argument("--escritores", type=int, default=3)
    parser.add_argument("--so-listar", action="store_true", help="só varre as origens")
    args = parser.parse_args(argv)
    configurar()

    destino = os.path.abspath(args.destino)
    trabalho = os.path.abspath(args.trabalho or args.destino)
    pasta_partes = os.path.join(trabalho, PASTA_DAS_PARTES)
    rascunho = os.path.join(trabalho, PASTA_DO_RASCUNHO)
    for pasta in (destino, pasta_partes, rascunho):
        os.makedirs(pasta, exist_ok=True)

    inicio = time.time()
    codigos, por_coluna = codigos_do_depara(args.depara, args.versao)
    arquivos = achar_arquivos(args.origem)
    a_ler = [a for a in arquivos
             if (c := competencia_do_nome(a.nome)) is None or _dentro(c, args.de, args.ate)]
    total_bytes = sum(a.tamanho for a in a_ler)
    por_origem: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    for a in a_ler:
        por_origem[a.origem][0] += 1
        por_origem[a.origem][1] += a.tamanho
    for indice, (n, b) in sorted(por_origem.items()):
        log.info("a ler desta origem", extra={"origem": args.origem[indice], "arquivos": n,
                                               "gb": round(b / 1e9, 2)})
    if args.so_listar:
        return 0

    log.info("leitura começando", extra={"arquivos": len(a_ler), "gb": round(total_bytes / 1e9, 2),
                                         "leitores": args.leitores, "de": args.de, "ate": args.ate})
    leituras: list[Leitura] = []
    falhas = 0
    lidos = 0
    with _executor(args.leitores) as pool:
        futuros = {pool.submit(extrair_parte, a, pasta_partes): a for a in a_ler}
        for i, futuro in enumerate(as_completed(futuros), start=1):
            arquivo = futuros[futuro]
            try:
                leitura = futuro.result()
            except Exception as erro:  # registrado e contado; o arquivo fica de fora
                falhas += 1
                log.error("arquivo não lido", extra={"arquivo": arquivo.caminho, "motivo": repr(erro)})
                continue
            leituras.append(leitura)
            lidos += arquivo.tamanho
            decorrido = time.time() - inicio
            ritmo = lidos / decorrido if decorrido else 0
            log.info("arquivo lido",
                     extra={"n": i, "de": len(a_ler), "arquivo": leitura.arquivo,
                            "cnpj": leitura.cnpj, "competencia": leitura.competencia,
                            "c170_entrada": leitura.c170_entrada, "segundos": leitura.segundos,
                            "mb_por_s": round(ritmo / 1e6, 2),
                            "faltam_min": round((total_bytes - lidos) / ritmo / 60, 1) if ritmo else 0})
    if falhas:
        log.error("arquivos que não foram lidos", extra={"quantos": falhas})

    leituras = [x for x in leituras if not x.competencia or _dentro(x.competencia, args.de, args.ate)]
    escolhidas, descartadas = escolher_versoes(leituras)
    fantasia_de: dict[str, str] = {}
    for x in sorted(escolhidas, key=lambda x: x.competencia):
        fantasia_de[x.cnpj] = x.fantasia or x.nome or x.cnpj
    partes_de: dict[str, list[dict]] = defaultdict(list)
    for x in escolhidas:
        partes_de[x.cnpj].append({"caminho": os.path.join(pasta_partes, x.parte), "arquivo": x.arquivo,
                                  "competencia": x.competencia, "dt_ini": x.dt_ini, "dt_fin": x.dt_fin})

    sem_efd = sorted(set(codigos) - set(partes_de))
    fora_do_depara = sorted(set(partes_de) - set(codigos))
    if sem_efd:
        log.warning("filiais do de-para sem EFD no período: ficam sem planilha",
                    extra={"filiais": sem_efd})
    if fora_do_depara:
        log.info("filiais com EFD e fora do de-para: não entram", extra={"filiais": fora_do_depara})
    a_montar = sorted(set(codigos) & set(partes_de),
                      key=lambda c: sum(x.c170_entrada for x in escolhidas if x.cnpj == c), reverse=True)
    log.info("montagem das planilhas começando",
             extra={"filiais": len(a_montar), "efd_usadas": len(escolhidas),
                    "efd_descartadas": len(descartadas), "escritores": args.escritores})

    filiais: list[dict] = []
    with _executor(args.escritores) as pool:
        futuros = {pool.submit(gravar_filial, c, fantasia_de[c], partes_de[c], codigos[c], destino,
                               rascunho, args.prefixo): c for c in a_montar}
        for futuro in as_completed(futuros):
            cnpj = futuros[futuro]
            try:
                filiais.append(futuro.result())
            except Exception as erro:  # registrado; o controle mostra a filial sem planilha
                log.error("planilha da filial falhou", extra={"cnpj": cnpj, "motivo": repr(erro)})
                filiais.append({"cnpj": cnpj, "loja": fantasia_de[cnpj], "linhas": 0, "abas": 0,
                                "arquivo": f"FALHOU: {erro!r}"[:200]})

    # conferência: o que a planilha tem é o que o recorte das partes dá
    esperado = 0
    for c in a_montar:
        for p in partes_de[c]:
            esperado += linhas_da_parte(p["caminho"], codigos[c]).num_rows
    gravado = sum(f["linhas"] for f in filiais)
    controle = {
        "gerado_em": time.strftime("%d/%m/%Y %H:%M"), "depara": args.depara, "versao": args.versao,
        "codigos_por_coluna": por_coluna, "de": args.de, "ate": args.ate, "destino": destino,
        "filiais": sorted(filiais, key=lambda f: f["cnpj"]),
        "filiais_do_depara_sem_efd": sem_efd, "filiais_fora_do_depara": fora_do_depara,
        "linhas_esperadas": esperado, "linhas_gravadas": gravado, "arquivos_com_falha": falhas,
        "efd_usadas": [{"arquivo": x.arquivo, "cnpj": x.cnpj, "competencia": x.competencia,
                        "cod_fin": x.cod_fin, "c170_entrada": x.c170_entrada, "tem_9999": x.tem_9999,
                        "nota_sem_0150": x.nota_sem_0150, "item_sem_0200": x.item_sem_0200}
                       for x in sorted(escolhidas, key=lambda x: (x.cnpj, x.competencia))],
        "efd_descartadas": [{"arquivo": x.arquivo, "motivo": m} for x, m in descartadas],
    }
    caminho_controle = os.path.join(trabalho, NOME_DO_CONTROLE)
    with open(caminho_controle, "w", encoding="utf-8") as f:
        json.dump(controle, f, ensure_ascii=False, indent=1)
    certo = esperado == gravado and not falhas and all("FALHOU" not in f["arquivo"] for f in filiais)
    (log.info if certo else log.error)(
        "concluído", extra={"filiais": len(filiais), "linhas_esperadas": esperado,
                            "linhas_gravadas": gravado, "arquivos_com_falha": falhas,
                            "controle": caminho_controle,
                            "minutos": round((time.time() - inicio) / 60, 1)})
    return 0 if certo else 1


if __name__ == "__main__":
    raise SystemExit(principal())
