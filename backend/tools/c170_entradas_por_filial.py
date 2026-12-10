"""C170 de entradas por estabelecimento, lido direto da EFD ICMS/IPI.

Uma planilha por filial com **todo item de nota de entrada** (C100 com
`IND_OPER = 0` e os C170 dele) de todas as competências achadas, mais um resumo
(`00_RESUMO_C170_Entradas_Todas_Filiais.xlsx`). É o arquivo com que o analista
cruza o de-para por código, EAN e descrição: cada linha traz o item (C170), a
nota (C100), o fornecedor (0150), o cadastro do produto (0200) e o arquivo de
origem, nas 54 colunas de `COLUNAS`.

## Por que fora da etapa do sistema

A extração de registro do sistema lê o índice da Quebra de SPED, e a etapa só
aceita EFD-Contribuições e ECD (`fontes_do_projeto` em
`cat/aplicacao/casos_de_uso/quebrar_sped.py`). Num projeto de CAT 42 o acervo é
todo EFD ICMS/IPI, então o C170 de entrada não sai pela tela. Os nomes dos
campos vêm de `cat/infraestrutura/sped/registros_icms.CAMPOS`, os mesmos que o
sistema usa — a ferramenta só recorta e junta.

## Como lê

* **uma passada por arquivo**, guardando o último C100 visto: no SPED o vínculo
  entre a nota e o item é a posição, e um C170 solto não diz de que nota é. A
  leitura para no `|9999|` — depois dele vem a assinatura digital, que é
  binária;
* o 0150 e o 0200 entram **por código**, do próprio arquivo: o cadastro muda de
  um mês para o outro, e o item de 2020 tem de sair com a descrição de 2020;
* cada arquivo vira uma parte em parquet (`partes/`), com um `.json` ao lado que
  só aparece depois que a parte fechou inteira. **Retomada**: rodar de novo pula
  o que já está pronto, e uma leitura de horas pela rede não se perde por um
  processo morto no meio;
* várias origens podem ter o mesmo arquivo (cópia local e rede). Vale o mesmo
  **nome e tamanho** uma vez só, da primeira origem informada — põe-se a cópia
  local na frente e a rede só é lida no que falta;
* duas EFD diferentes do mesmo estabelecimento e competência: fica a
  retificadora (`COD_FIN = 1`) e, empatando, a modificada por último. A outra
  aparece em `Arquivos_EFD` como descartada, nunca some calada.

## Por que xlsxwriter e não openpyxl

O `write_only` do openpyxl grava acima de 1.048.576 linhas sem reclamar e o
Excel recusa o arquivo. Aqui a quebra em abas (`C170_1`, `C170_2`...) é
explícita, em `LINHAS_POR_ABA`, e o xlsxwriter em `constant_memory` escreve a
filial grande sem segurar a planilha na memória. Texto que começa com `=` ou
parece endereço continua texto (`strings_to_formulas`, `strings_to_urls`).

Uso:
    c170_entradas_por_filial.py <destino> --origem <pasta> [--origem <pasta> ...]
        [--de AAAA-MM] [--ate AAAA-MM] [--leitores 6] [--escritores 3]
        [--so-listar]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import xlsxwriter

from cat.infraestrutura.sped.leitor import campos, codificacao_de
from cat.infraestrutura.sped.registros_icms import CAMPOS
from cat.log import configurar, obter_log

log = obter_log(__name__)

# As 54 colunas, na ordem da planilha. O prefixo de origem não vai no nome
# quando não há colisão; `C100_VL_ICMS` e `C100_VL_ICMS_ST` levam porque o C170
# tem os mesmos campos.
COLUNAS: tuple[str, ...] = (
    "CNPJ_LOJA", "LOJA", "COMPETENCIA",
    "COD_PART", "FORNECEDOR", "CNPJ_CPF_FORN", "IE_FORN", "COD_MUN_FORN",
    "COD_MOD", "COD_SIT", "SER", "NUM_DOC", "CHV_NFE", "DT_DOC", "DT_E_S",
    "VL_DOC", "C100_VL_ICMS", "C100_VL_ICMS_ST",
    "NUM_ITEM", "COD_ITEM", "DESCR_ITEM", "DESCR_COMPL", "COD_BARRA", "NCM",
    "CEST", "TIPO_ITEM", "QTD", "UNID", "VL_ITEM", "VL_DESC", "IND_MOV",
    "CST_ICMS", "CFOP", "COD_NAT", "VL_BC_ICMS", "ALIQ_ICMS", "VL_ICMS",
    "VL_BC_ICMS_ST", "ALIQ_ST", "VL_ICMS_ST", "CST_IPI", "VL_BC_IPI",
    "ALIQ_IPI", "VL_IPI", "CST_PIS", "VL_BC_PIS", "ALIQ_PIS", "VL_PIS",
    "CST_COFINS", "VL_BC_COFINS", "ALIQ_COFINS", "VL_COFINS", "COD_CTA",
    "ARQUIVO",
)
NUMERICAS = frozenset({
    "VL_DOC", "C100_VL_ICMS", "C100_VL_ICMS_ST", "QTD", "VL_ITEM", "VL_DESC",
    "VL_BC_ICMS", "ALIQ_ICMS", "VL_ICMS", "VL_BC_ICMS_ST", "ALIQ_ST",
    "VL_ICMS_ST", "VL_BC_IPI", "ALIQ_IPI", "VL_IPI", "VL_BC_PIS", "ALIQ_PIS",
    "VL_PIS", "VL_BC_COFINS", "ALIQ_COFINS", "VL_COFINS",
})
DATAS = frozenset({"DT_DOC", "DT_E_S"})

# de onde sai cada coluna: (registro, campo do leiaute). As três primeiras e a
# última são do arquivo, não de registro
_DO_C100 = {
    "COD_PART": "COD_PART", "COD_MOD": "COD_MOD", "COD_SIT": "COD_SIT",
    "SER": "SER", "NUM_DOC": "NUM_DOC", "CHV_NFE": "CHV_NFE",
    "DT_DOC": "DT_DOC", "DT_E_S": "DT_E_S", "VL_DOC": "VL_DOC",
    "C100_VL_ICMS": "VL_ICMS", "C100_VL_ICMS_ST": "VL_ICMS_ST",
}
_DO_C170 = {
    "NUM_ITEM": "NUM_ITEM", "COD_ITEM": "COD_ITEM", "DESCR_COMPL": "DESCR_COMPL",
    "QTD": "QTD", "UNID": "UNID", "VL_ITEM": "VL_ITEM", "VL_DESC": "VL_DESC",
    "IND_MOV": "IND_MOV", "CST_ICMS": "CST_ICMS", "CFOP": "CFOP",
    "COD_NAT": "COD_NAT", "VL_BC_ICMS": "VL_BC_ICMS", "ALIQ_ICMS": "ALIQ_ICMS",
    "VL_ICMS": "VL_ICMS", "VL_BC_ICMS_ST": "VL_BC_ICMS_ST", "ALIQ_ST": "ALIQ_ST",
    "VL_ICMS_ST": "VL_ICMS_ST", "CST_IPI": "CST_IPI", "VL_BC_IPI": "VL_BC_IPI",
    "ALIQ_IPI": "ALIQ_IPI", "VL_IPI": "VL_IPI", "CST_PIS": "CST_PIS",
    "VL_BC_PIS": "VL_BC_PIS", "ALIQ_PIS": "ALIQ_PIS", "VL_PIS": "VL_PIS",
    "CST_COFINS": "CST_COFINS", "VL_BC_COFINS": "VL_BC_COFINS",
    "ALIQ_COFINS": "ALIQ_COFINS", "VL_COFINS": "VL_COFINS", "COD_CTA": "COD_CTA",
}
_DO_0150 = {"FORNECEDOR": "NOME", "IE_FORN": "IE", "COD_MUN_FORN": "COD_MUN"}
_DO_0200 = {"DESCR_ITEM": "DESCR_ITEM", "COD_BARRA": "COD_BARRA", "NCM": "COD_NCM",
            "CEST": "CEST", "TIPO_ITEM": "TIPO_ITEM"}

# a parte guarda texto, como veio do arquivo, mais a ordem da linha; número e
# data viram tipo na montagem (DuckDB converte em bloco, o Python linha a linha)
COLUNAS_DA_PARTE: tuple[str, ...] = (*COLUNAS[3:-1], "LINHA")

LINHAS_POR_ABA = 1_000_000
ABA = "C170_{n}"
NOME_DO_RESUMO = "00_RESUMO_C170_Entradas_Todas_Filiais.xlsx"
PASTA_DAS_PARTES = "partes"
PASTA_DO_RASCUNHO = "_rascunho"
OPCOES_XLSX = {"constant_memory": True, "strings_to_formulas": False,
               "strings_to_urls": False, "strings_to_numbers": False}

_PROIBIDO_EM_NOME = re.compile(r'[\\/:*?"<>|]+')


def _posicoes(registro: str, campos_pedidos: dict[str, str]) -> dict[str, int]:
    """Coluna da planilha → posição do campo na linha, pelo leiaute do sistema."""
    nomes = CAMPOS[registro]
    return {coluna: nomes.index(campo) for coluna, campo in campos_pedidos.items()}


P_C100 = _posicoes("C100", _DO_C100)
P_C170 = _posicoes("C170", _DO_C170)
P_0150 = _posicoes("0150", {**_DO_0150, "CNPJ": "CNPJ", "CPF": "CPF"})
P_0200 = _posicoes("0200", _DO_0200)
P_0000 = _posicoes("0000", {c: c for c in ("COD_FIN", "DT_INI", "DT_FIN", "NOME", "CNPJ")})
P_0005 = {"FANTASIA": 1}


@dataclass
class Arquivo:
    """Um arquivo achado numa origem, antes de ser lido."""

    caminho: str
    nome: str
    tamanho: int
    modificado: float
    origem: int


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


def _campo(campos_da_linha: list[str], posicao: int) -> str:
    return campos_da_linha[posicao] if posicao < len(campos_da_linha) else ""


def achar_arquivos(origens: list[str]) -> list[Arquivo]:
    """Os .txt das origens, sem repetir o mesmo nome e tamanho.

    Pasta com `CERTIFICAD` no nome não é aberta: é onde o cliente guarda o
    certificado digital, que não é SPED e não é para ser lido.
    """
    vistos: dict[tuple[str, int], Arquivo] = {}
    for indice, origem in enumerate(origens):
        if not os.path.isdir(origem):
            log.error("origem não encontrada", extra={"origem": origem, "indice": indice})
            raise SystemExit(f"origem não encontrada: {origem}")
        achados = repetidos = 0
        # scandir e não walk + stat: no Windows o tamanho vem junto com a
        # listagem, e na rede um stat por arquivo custa uma ida ao servidor
        pendentes = [origem]
        while pendentes:
            pasta = pendentes.pop()
            try:
                entradas = list(os.scandir(pasta))
            except OSError as erro:
                log.warning("pasta não listada", extra={"pasta": pasta, "motivo": str(erro)})
                continue
            for entrada in entradas:
                if entrada.is_dir(follow_symlinks=False):
                    if "CERTIFICAD" not in entrada.name.upper():
                        pendentes.append(entrada.path)
                    continue
                if not entrada.name.lower().endswith(".txt"):
                    continue
                try:
                    estado = entrada.stat()
                except OSError as erro:
                    log.warning("arquivo listado e não medido",
                                extra={"arquivo": entrada.path, "motivo": str(erro)})
                    continue
                chave = (entrada.name.upper(), estado.st_size)
                achados += 1
                if chave in vistos:
                    repetidos += 1
                    continue
                vistos[chave] = Arquivo(entrada.path, entrada.name, estado.st_size,
                                        estado.st_mtime, indice)
        log.info("origem varrida", extra={"origem": origem, "indice": indice,
                                          "arquivos": achados, "ja_vistos_antes": repetidos})
    return sorted(vistos.values(), key=lambda a: (a.origem, a.nome))


def ler_arquivo(caminho: str) -> tuple[Leitura, dict[str, list[str]]]:
    """Uma passada no arquivo: os C170 de entrada já com nota, fornecedor e item."""
    estado = os.stat(caminho)
    leitura = Leitura(os.path.basename(caminho), caminho, -1, estado.st_size, estado.st_mtime)
    colunas: dict[str, list[str]] = {c: [] for c in COLUNAS_DA_PARTE}
    participantes: dict[str, list[str]] = {}
    produtos: dict[str, list[str]] = {}
    codificacao = codificacao_de(caminho)
    nota: list[str] | None = None
    fornecedor: list[str] = ["", "", "", ""]
    em_saida = False
    inicio = time.time()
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
                cod_item = _campo(f, P_C170["COD_ITEM"])
                item = produtos.get(cod_item)
                if item is None:
                    leitura.item_sem_0200 += 1
                    item = ["", "", "", "", ""]
                for coluna, posicao in P_C100.items():
                    colunas[coluna].append(_campo(nota, posicao))
                colunas["FORNECEDOR"].append(fornecedor[0])
                colunas["CNPJ_CPF_FORN"].append(fornecedor[1])
                colunas["IE_FORN"].append(fornecedor[2])
                colunas["COD_MUN_FORN"].append(fornecedor[3])
                for coluna, posicao in P_C170.items():
                    colunas[coluna].append(_campo(f, posicao))
                for coluna, valor in zip(_DO_0200, item):
                    colunas[coluna].append(valor)
                colunas["LINHA"].append(str(numero))
                leitura.c170_entrada += 1
            elif registro == b"C100":
                if bruta.startswith(b"|C100|0|"):
                    nota = campos(bruta.decode(codificacao, errors="replace"))
                    em_saida = False
                    leitura.c100_entrada += 1
                    parte = participantes.get(_campo(nota, P_C100["COD_PART"]))
                    if parte is None:
                        leitura.nota_sem_0150 += 1
                        fornecedor = ["", "", "", ""]
                    else:
                        fornecedor = parte
                else:
                    nota = None
                    em_saida = True
                    leitura.c100_saida += 1
            elif registro == b"0200":
                f = campos(bruta.decode(codificacao, errors="replace"))
                produtos[_campo(f, 1)] = [_campo(f, P_0200[c]) for c in _DO_0200]
            elif registro == b"0150":
                f = campos(bruta.decode(codificacao, errors="replace"))
                documento = _campo(f, P_0150["CNPJ"]) or _campo(f, P_0150["CPF"])
                participantes[_campo(f, 1)] = [_campo(f, P_0150["FORNECEDOR"]), documento,
                                               _campo(f, P_0150["IE_FORN"]),
                                               _campo(f, P_0150["COD_MUN_FORN"])]
            elif registro == b"0000":
                f = campos(bruta.decode(codificacao, errors="replace"))
                leitura.cnpj = _campo(f, P_0000["CNPJ"])
                leitura.cod_fin = _campo(f, P_0000["COD_FIN"])
                leitura.nome = _campo(f, P_0000["NOME"])
                inicio_do_periodo = _campo(f, P_0000["DT_INI"])
                if len(inicio_do_periodo) == 8:
                    leitura.competencia = f"{inicio_do_periodo[4:]}-{inicio_do_periodo[2:4]}"
            elif registro == b"0005":
                f = campos(bruta.decode(codificacao, errors="replace"))
                leitura.fantasia = _campo(f, P_0005["FANTASIA"]).strip()
            elif registro in (b"C990", b"D001", b"E001"):
                # fim do bloco C: daqui em diante nenhum C170 é desta nota
                nota = None
                em_saida = False
            elif registro == b"9999":
                leitura.tem_9999 = True
                break
    leitura.segundos = round(time.time() - inicio, 2)
    return leitura, colunas


def _nome_da_parte(arquivo: Arquivo) -> str:
    base = os.path.splitext(arquivo.nome)[0]
    return f"{base}__{arquivo.tamanho}.parquet"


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
    provisorio = destino + ".tmp"
    pq.write_table(tabela, provisorio, compression="zstd")
    os.replace(provisorio, destino)
    with open(marca + ".tmp", "w", encoding="utf-8") as f:
        json.dump(asdict(leitura), f, ensure_ascii=False)
    os.replace(marca + ".tmp", marca)
    return leitura


def escolher_versoes(leituras: list[Leitura]) -> tuple[list[Leitura], list[tuple[Leitura, str]]]:
    """Uma EFD por estabelecimento e competência; as outras voltam com o motivo."""
    grupos: dict[tuple[str, str], list[Leitura]] = defaultdict(list)
    descartadas: list[tuple[Leitura, str]] = []
    for leitura in leituras:
        if not leitura.cnpj or not leitura.competencia:
            descartadas.append((leitura, "sem 0000 legível"))
            continue
        grupos[(leitura.cnpj, leitura.competencia)].append(leitura)
    escolhidas = []
    for (cnpj, competencia), candidatas in sorted(grupos.items()):
        candidatas.sort(key=lambda x: (x.cod_fin == "1", x.modificado), reverse=True)
        escolhidas.append(candidatas[0])
        for outra in candidatas[1:]:
            motivo = f"outra EFD da mesma competência: ficou {candidatas[0].arquivo}"
            descartadas.append((outra, motivo))
            log.warning("duas EFD do mesmo estabelecimento e competência",
                        extra={"cnpj": cnpj, "competencia": competencia,
                               "ficou": candidatas[0].arquivo, "saiu": outra.arquivo})
    return escolhidas, descartadas


def _select_tipado(fantasia: str) -> str:
    """O SELECT que leva a parte (texto) às 54 colunas tipadas da planilha."""
    expressoes = []
    loja = fantasia.replace("'", "''")
    for coluna in COLUNAS:
        if coluna == "CNPJ_LOJA":
            expressoes.append("cnpj AS CNPJ_LOJA")
        elif coluna == "LOJA":
            expressoes.append(f"'{loja}' AS LOJA")
        elif coluna == "COMPETENCIA":
            expressoes.append("competencia AS COMPETENCIA")
        elif coluna == "ARQUIVO":
            expressoes.append("arquivo AS ARQUIVO")
        elif coluna in NUMERICAS:
            expressoes.append(f"TRY_CAST(replace(nullif(trim({coluna}), ''), ',', '.') AS DOUBLE) AS {coluna}")
        elif coluna in DATAS:
            expressoes.append(f"TRY_STRPTIME(nullif({coluna}, ''), '%d%m%Y')::DATE AS {coluna}")
        else:
            expressoes.append(f"nullif({coluna}, '') AS {coluna}")
    return ", ".join(expressoes)


def _linhas_da_parte(caminho: str) -> int:
    return pq.ParquetFile(caminho).metadata.num_rows


def _fonte(partes: list[tuple[str, str, str, str]]) -> str:
    """As partes de uma filial como uma tabela só, com arquivo e competência."""
    blocos = []
    for caminho, arquivo, cnpj, competencia in partes:
        caminho_sql = caminho.replace("'", "''")
        blocos.append(
            f"SELECT *, '{arquivo.replace(chr(39), chr(39) * 2)}' AS arquivo, '{cnpj}' AS cnpj, "
            f"'{competencia}' AS competencia FROM read_parquet('{caminho_sql}')")
    return " UNION ALL ".join(blocos)


def _livro(caminho: str, rascunho: str) -> xlsxwriter.Workbook:
    """Planilha em ZIP64: a aba de 1 milhão de linhas e 54 colunas passa de 4 GB
    descompactada (10/12/2026), e sem ZIP64 o xlsxwriter recusa no fechamento —
    depois de ter escrito tudo. O Excel abre ZIP64 normalmente."""
    livro = xlsxwriter.Workbook(caminho, {**OPCOES_XLSX, "tmpdir": rascunho})
    livro.use_zip64()
    return livro


def nome_da_planilha(cnpj: str, fantasia: str) -> str:
    loja = _PROIBIDO_EM_NOME.sub(" ", fantasia).strip() or "SEM NOME"
    return f"C170_Entradas_{cnpj}_{loja}.xlsx"


def gravar_filial(cnpj: str, fantasia: str, partes: list[tuple[str, str, str, str]],
                  destino: str, rascunho: str) -> dict:
    """A planilha de uma filial. Abas de `LINHAS_POR_ABA`; nome final só no fim."""
    inicio = time.time()
    caminho = os.path.join(destino, nome_da_planilha(cnpj, fantasia))
    provisorio = caminho + ".tmp.xlsx"
    # retomada: o nome final só aparece quando a planilha fechou inteira, então
    # existir é estar completa. Uma filial grande leva meia hora
    if os.path.isfile(caminho):
        linhas = sum(_linhas_da_parte(p[0]) for p in partes)
        abas = max(1, -(-linhas // LINHAS_POR_ABA))
        log.info("planilha da filial já pronta: pulando",
                 extra={"cnpj": cnpj, "arquivo": caminho, "linhas": linhas})
        return {"cnpj": cnpj, "loja": fantasia, "linhas": linhas, "abas": abas,
                "arquivo": os.path.basename(caminho), "segundos": 0.0}
    con = duckdb.connect()
    con.execute(f"SET temp_directory = '{rascunho.replace(chr(39), chr(39) * 2)}'")
    con.execute("SET memory_limit = '1GB'")
    con.execute("SET threads = 2")
    # uma parte por vez, já na ordem: a parte é um arquivo (um mês), e ordenar
    # a filial inteira de uma vez estourou a memória com 1 milhão de linhas e
    # 54 colunas de texto (10/12/2026). Ordenar o mês sozinho cabe folgado
    selecao = _select_tipado(fantasia)
    ordenadas = sorted(partes, key=lambda p: (p[3], p[1]))
    livro = _livro(provisorio, rascunho)
    negrito = livro.add_format({"bold": True})
    data = livro.add_format({"num_format": "dd/mm/yyyy"})
    pos_datas = [COLUNAS.index(c) for c in ("DT_DOC", "DT_E_S")]
    a, b = pos_datas
    abas = 0
    planilha = None
    linha_na_aba = 0
    total = 0

    def nova_aba():
        nonlocal planilha, abas, linha_na_aba
        abas += 1
        planilha = livro.add_worksheet(ABA.format(n=abas))
        planilha.write_row(0, 0, COLUNAS, negrito)
        planilha.freeze_panes(1, 0)
        linha_na_aba = 0

    nova_aba()
    for parte in ordenadas:
        cursor = con.execute(f"SELECT {selecao} FROM ({_fonte([parte])}) "
                             f"ORDER BY TRY_CAST(LINHA AS BIGINT)")
        while True:
            lote = cursor.fetchmany(50_000)
            if not lote:
                break
            for registro in lote:
                if linha_na_aba >= LINHAS_POR_ABA:
                    nova_aba()
                linha_na_aba += 1
                planilha.write_row(linha_na_aba, 0, registro[:a])
                if registro[a] is not None:
                    planilha.write_datetime(linha_na_aba, a, registro[a], data)
                if registro[b] is not None:
                    planilha.write_datetime(linha_na_aba, b, registro[b], data)
                planilha.write_row(linha_na_aba, b + 1, registro[b + 1:])
            total += len(lote)
    livro.close()
    con.close()
    os.replace(provisorio, caminho)
    segundos = round(time.time() - inicio, 1)
    log.info("planilha da filial gravada",
             extra={"cnpj": cnpj, "loja": fantasia, "linhas": total, "abas": abas,
                    "arquivo": caminho, "mb": round(os.path.getsize(caminho) / 1e6, 1),
                    "segundos": segundos})
    return {"cnpj": cnpj, "loja": fantasia, "linhas": total, "abas": abas,
            "arquivo": os.path.basename(caminho), "segundos": segundos}


def _gravar_aba(livro, nome: str, cabecalho: list[str], linhas: list[tuple], negrito) -> None:
    """Uma aba do resumo, quebrando em `nome_2`, `nome_3` se passar do limite."""
    n = 0
    for inicio in range(0, max(len(linhas), 1), LINHAS_POR_ABA):
        n += 1
        aba = livro.add_worksheet(nome if n == 1 else f"{nome}_{n}")
        aba.write_row(0, 0, cabecalho, negrito)
        aba.freeze_panes(1, 0)
        for i, linha in enumerate(linhas[inicio:inicio + LINHAS_POR_ABA], start=1):
            aba.write_row(i, 0, linha)


def gravar_resumo(destino: str, rascunho: str, escolhidas: list[Leitura],
                  descartadas: list[tuple[Leitura, str]], filiais: list[dict],
                  fantasia_de: dict[str, str], pasta_partes: str,
                  origens: list[str]) -> str:
    """O resumo: controle por filial, arquivos lidos e os totais por recorte."""
    caminho = os.path.join(destino, NOME_DO_RESUMO)
    con = duckdb.connect()
    con.execute(f"SET temp_directory = '{rascunho.replace(chr(39), chr(39) * 2)}'")
    con.execute("SET memory_limit = '2GB'")
    partes = [(os.path.join(pasta_partes, x.parte), x.arquivo, x.cnpj, x.competencia)
              for x in escolhidas]
    con.execute("CREATE TEMP TABLE loja (cnpj VARCHAR, loja VARCHAR)")
    con.executemany("INSERT INTO loja VALUES (?, ?)", list(fantasia_de.items()))
    if partes:
        con.execute(f"CREATE TEMP VIEW base AS SELECT * FROM ({_fonte(partes)})")
    else:
        con.execute("CREATE TEMP VIEW base AS SELECT NULL::VARCHAR AS cnpj WHERE false")

    def num(c: str) -> str:
        return f"TRY_CAST(replace(nullif(trim({c}), ''), ',', '.') AS DOUBLE)"

    valores = ("VL_ITEM", "VL_DESC", "VL_BC_ICMS", "VL_ICMS", "VL_BC_ICMS_ST", "VL_ICMS_ST",
               "VL_IPI", "VL_PIS", "VL_COFINS")
    somas = ", ".join(f"round(coalesce(sum({num(v)}), 0), 2) AS {v}" for v in valores)
    recortes = {
        "Loja_Mes": (["CNPJ_LOJA", "LOJA", "COMPETENCIA"],
                     "b.cnpj, l.loja, b.competencia", "1, 3"),
        "Loja_Mes_CFOP_CST": (["CNPJ_LOJA", "LOJA", "COMPETENCIA", "CFOP", "CST_ICMS"],
                              "b.cnpj, l.loja, b.competencia, b.CFOP, b.CST_ICMS", "1, 3, 4, 5"),
        # por posição: `VL_ITEM` é também coluna da base, e o nome seria ambíguo
        "Fornecedor": (["CNPJ_CPF_FORN", "FORNECEDOR"],
                       "b.CNPJ_CPF_FORN, b.FORNECEDOR", "4 DESC"),
        "NCM_CST_CFOP": (["NCM", "CST_ICMS", "CFOP"], "b.NCM, b.CST_ICMS, b.CFOP", "5 DESC"),
    }
    livro = _livro(caminho + ".tmp.xlsx", rascunho)
    negrito = livro.add_format({"bold": True})

    competencias: dict[str, list[str]] = defaultdict(list)
    for x in escolhidas:
        competencias[x.cnpj].append(x.competencia)
    controle = []
    for f in sorted(filiais, key=lambda f: f["cnpj"]):
        meses = sorted(competencias.get(f["cnpj"], []))
        controle.append((f["cnpj"], f["loja"], len(meses), f["linhas"], f["abas"], f["arquivo"],
                         meses[0] if meses else "", meses[-1] if meses else ""))
    _gravar_aba(livro, "Controle_Arquivos",
                ["CNPJ_LOJA", "LOJA", "QTD_EFDS", "LINHAS_C170_ENTRADA", "ABAS", "ARQUIVO_EXCEL",
                 "PRIMEIRA_COMPETENCIA", "ULTIMA_COMPETENCIA"], controle, negrito)

    arquivos = []
    for x, situacao in [(x, "usado") for x in escolhidas] + descartadas:
        arquivos.append((x.arquivo, x.cnpj, x.competencia, x.cod_fin,
                         origens[x.origem] if 0 <= x.origem < len(origens) else "",
                         x.tamanho, x.c100_entrada, x.c170_entrada, x.c100_saida,
                         x.c170_de_saida, x.item_sem_0200, x.nota_sem_0150, x.linhas_tortas,
                         "sim" if x.tem_9999 else "NÃO", situacao))
    arquivos.sort(key=lambda r: (r[1], r[2], r[0]))
    _gravar_aba(livro, "Arquivos_EFD",
                ["ARQUIVO", "CNPJ", "COMPETENCIA", "COD_FIN", "ORIGEM", "BYTES",
                 "C100_ENTRADA", "C170_ENTRADA", "C100_SAIDA", "C170_DE_SAIDA",
                 "ITEM_SEM_0200", "NOTA_SEM_0150", "LINHAS_TORTAS", "TEM_9999", "SITUACAO"],
                arquivos, negrito)

    for aba, (cabecalho, grupo, ordem) in recortes.items():
        linhas = con.execute(
            f"SELECT {grupo}, count(*) AS QTD_ITENS, {somas} FROM base b "
            f"LEFT JOIN loja l ON l.cnpj = b.cnpj GROUP BY ALL ORDER BY {ordem}").fetchall() \
            if partes else []
        _gravar_aba(livro, aba, [*cabecalho, "QTD_ITENS", *valores], linhas, negrito)
        log.info("aba do resumo gravada", extra={"aba": aba, "linhas": len(linhas)})
    livro.close()
    con.close()
    os.replace(caminho + ".tmp.xlsx", caminho)
    return caminho


def _executor(quantos: int):
    """Processos em paralelo; com um só, roda aqui mesmo (teste e depuração)."""
    if quantos <= 1:
        return ThreadPoolExecutor(max_workers=1)
    return ProcessPoolExecutor(max_workers=quantos, initializer=configurar)


def _dentro(competencia: str, de: str | None, ate: str | None) -> bool:
    return (not de or competencia >= de) and (not ate or competencia <= ate)


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("destino")
    parser.add_argument("--origem", action="append", required=True,
                        help="pasta com as EFD ICMS/IPI; a primeira informada vence no repetido")
    parser.add_argument("--de", help="primeira competência, AAAA-MM")
    parser.add_argument("--ate", help="última competência, AAAA-MM")
    parser.add_argument("--leitores", type=int, default=6)
    parser.add_argument("--escritores", type=int, default=3)
    parser.add_argument("--so-listar", action="store_true",
                        help="só varre as origens e diz o que leria")
    args = parser.parse_args(argv)
    configurar()

    destino = os.path.abspath(args.destino)
    pasta_partes = os.path.join(destino, PASTA_DAS_PARTES)
    rascunho = os.path.join(destino, PASTA_DO_RASCUNHO)
    os.makedirs(pasta_partes, exist_ok=True)
    os.makedirs(rascunho, exist_ok=True)

    inicio = time.time()
    arquivos = achar_arquivos(args.origem)
    por_origem = defaultdict(lambda: [0, 0])
    for a in arquivos:
        por_origem[a.origem][0] += 1
        por_origem[a.origem][1] += a.tamanho
    for indice, (n, b) in sorted(por_origem.items()):
        log.info("a ler desta origem", extra={"origem": args.origem[indice], "arquivos": n,
                                               "gb": round(b / 1e9, 2)})
    if args.so_listar:
        return 0

    # a competência só se sabe depois de ler o 0000; o nome do arquivo da
    # Receita a traz (`<cnpj>-<ie>-<AAAAMMDD>-...`), e é por ela que o recorte
    # de período evita ler o que vai ser jogado fora
    def competencia_do_nome(nome: str) -> str | None:
        m = re.search(r"-(\d{4})(\d{2})\d{2}-\d{8}-", nome)
        return f"{m.group(1)}-{m.group(2)}" if m else None

    a_ler = [a for a in arquivos
             if (c := competencia_do_nome(a.nome)) is None or _dentro(c, args.de, args.ate)]
    total_bytes = sum(a.tamanho for a in a_ler)
    log.info("leitura começando", extra={"arquivos": len(a_ler), "gb": round(total_bytes / 1e9, 2),
                                         "leitores": args.leitores})
    leituras: list[Leitura] = []
    falhas = 0
    lidos_bytes = 0
    with _executor(args.leitores) as pool:
        futuros = {pool.submit(extrair_parte, a, pasta_partes): a for a in a_ler}
        for i, futuro in enumerate(as_completed(futuros), start=1):
            arquivo = futuros[futuro]
            try:
                leitura = futuro.result()
            except Exception as erro:  # registrado e contado; o arquivo fica de fora
                falhas += 1
                log.error("arquivo não lido", extra={"arquivo": arquivo.caminho,
                                                     "motivo": repr(erro)})
                continue
            leituras.append(leitura)
            lidos_bytes += arquivo.tamanho
            decorrido = time.time() - inicio
            ritmo = lidos_bytes / decorrido if decorrido else 0
            falta = (total_bytes - lidos_bytes) / ritmo if ritmo else 0
            log.info("arquivo lido",
                     extra={"n": i, "de": len(a_ler), "arquivo": leitura.arquivo,
                            "cnpj": leitura.cnpj, "competencia": leitura.competencia,
                            "c170_entrada": leitura.c170_entrada,
                            "segundos": leitura.segundos,
                            "mb_por_s": round(ritmo / 1e6, 2),
                            "faltam_min": round(falta / 60, 1)})
    if falhas:
        log.error("arquivos que não foram lidos", extra={"quantos": falhas})

    leituras = [x for x in leituras if not x.competencia or _dentro(x.competencia, args.de, args.ate)]
    escolhidas, descartadas = escolher_versoes(leituras)

    # o nome da loja é o da EFD mais recente: é o que o cliente usa hoje
    fantasia_de: dict[str, str] = {}
    for x in sorted(escolhidas, key=lambda x: x.competencia):
        fantasia_de[x.cnpj] = x.fantasia or x.nome or x.cnpj
    partes_de: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    linhas_de: dict[str, int] = defaultdict(int)
    for x in escolhidas:
        partes_de[x.cnpj].append((os.path.join(pasta_partes, x.parte), x.arquivo, x.cnpj,
                                  x.competencia))
        linhas_de[x.cnpj] += x.c170_entrada
    log.info("montagem das planilhas começando",
             extra={"filiais": len(partes_de), "efd_usadas": len(escolhidas),
                    "efd_descartadas": len(descartadas),
                    "linhas": sum(linhas_de.values()), "escritores": args.escritores})

    filiais: list[dict] = []
    ordem = sorted(partes_de, key=lambda c: linhas_de[c], reverse=True)
    with _executor(args.escritores) as pool:
        futuros = {pool.submit(gravar_filial, c, fantasia_de[c], partes_de[c], destino,
                               rascunho): c for c in ordem}
        for futuro in as_completed(futuros):
            cnpj = futuros[futuro]
            try:
                filiais.append(futuro.result())
            except Exception as erro:  # registrado; o resumo mostra a filial sem planilha
                log.error("planilha da filial falhou", extra={"cnpj": cnpj, "motivo": repr(erro)})
                filiais.append({"cnpj": cnpj, "loja": fantasia_de[cnpj], "linhas": 0,
                                "abas": 0, "arquivo": f"FALHOU: {erro!r}"[:200]})

    resumo = gravar_resumo(destino, rascunho, escolhidas, descartadas, filiais, fantasia_de,
                           pasta_partes, args.origem)
    esperado = sum(linhas_de.values())
    gravado = sum(f["linhas"] for f in filiais)
    nivel = log.info if esperado == gravado and not falhas else log.error
    nivel("concluído", extra={"resumo": resumo, "filiais": len(filiais),
                              "linhas_lidas": esperado, "linhas_gravadas": gravado,
                              "arquivos_com_falha": falhas,
                              "minutos": round((time.time() - inicio) / 60, 1)})
    return 0 if esperado == gravado and not falhas else 1


if __name__ == "__main__":
    raise SystemExit(principal())
