"""Fator de conversão por CNPJ: confere, filial a filial, se a unidade da nota vira a unidade de venda certa.

O de-para diz que o código comprado é o vendido; falta saber **quantas unidades de
venda** há em cada unidade da nota (1 CX12 = 12 UN). O 0220 da EFD declara esse
fator, mas não basta olhar para ele: em geral é cópia do número da sigla (CX12 =
12), e por isso está sempre "certo". O erro que existe é outro: a nota entrou com a
sigla errada — a caixa de 12 lançada como UN1, ou a unidade lançada como CX12.

## As provas

1. **0220 do próprio CNPJ** — o fator declarado; sem ele, a unidade tem de ser a do cadastro (0200).
2. **Arquivo de fator do cliente** — o mesmo código com o mesmo fator.
3. **Custo da rede** — o custo por unidade convertida contra a mediana das filiais no mesmo mês.
4. **Preço de venda** — o custo convertido tem de ficar entre 0,3 e 1,3 do preço da filial.
5. **XML do fornecedor**, quando existe — qTrib ÷ qCom diz quantas unidades há na caixa.

A nota cujo custo foge da rede **ou** do preço é julgada uma a uma: se outro fator
conhecido do produto (0220 de outra filial, arquivo do cliente, XML, 1) põe o custo
no lugar, ele é o fator provável. Sem fator que explique, é preço, não unidade.

A venda não precisa de fator: a quantidade do relatório já vem em unidade mesmo
quando a sigla diz CX (medido pelo preço — ver `conferir_venda`).

## O fator do par

Nos pares de código aprovados (a peça comprada × o fatiado vendido) há um segundo
fator, entre a unidade do cadastro da compra e a da venda: KG × KG é 1; UN × KG é o
peso que está na descrição (180G = 0,180 KG), conferido pelo preço.

Uso:
    fator_conversao_por_filial.py <pasta de saída> --depara <série> --versao vNN
        --c170 <pasta das partes do C170> --execucao <execução base> --janela AAAA-MM:AAAA-MM
        [--fator-cliente <txt>] [--aprovados <xlsx do item provável>] [--xml <pasta>]...
        [--formato-sistema "<nome>.xlsx"] [--aprovados-em DD/MM/AAAA]

Nada aqui entra no sistema sozinho: é conferência, com colunas para o analista preencher.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor

import duckdb
import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import xlsxwriter

from cat.log import configurar, obter_log
from tools import depara_formato_do_sistema as sistema
from tools import saida_sem_entrada_outros_anos as base
from tools.item_provavel import CFOPS_DE_MERCADORIA
from tools.relatorio_cat42_filial_comum import FAIXA_BOA, SITUACOES_REGULARES

log = obter_log(__name__)

NOME = "Fator de conversão por CNPJ - conferência ({versao}).xlsx"
# fora daqui o custo por unidade não bate com o das outras filiais: a nota é julgada
FAIXA_DA_REDE = (0.6, 1.6)
# fora daqui o custo não bate com o preço de venda nem com margem ruim: também é julgada
FAIXA_LARGA_DO_PRECO = (0.2, 1.8)
# fora daqui nem liquidação explica: o fator está errado mesmo que a rede inteira o repita
PRECO_ABSURDO = (0.2, 3.0)
# a filial que vende por menos que isto do preço da rede só transfere: o preço dela não serve de régua
PRECO_DE_TRANSFERENCIA = 0.8
# quanto o custo pode ficar longe da rede depois de trocado o fator
FOLGA_DO_CANDIDATO = 0.25
OK, ERRADO, CONFERIR, PRECO = "ok", "errado", "conferir", "preço"

S_CONFIRMADO = "confirmado"
S_COM_NOTAS = "confirmado, com nota lançada errada"
S_ERRADO = "fator errado"
S_CONFERIR = "conferir"
S_SO_0220 = "só o 0220 (sem outra prova)"
S_SEM_FATOR = "sem fator no 0220"
ORDEM = [S_ERRADO, S_SEM_FATOR, S_COM_NOTAS, S_CONFERIR, S_SO_0220, S_CONFIRMADO]

_SIGLA = re.compile(r"^([A-Z]+)[\s/]*(\d+(?:[.,]\d+)?)$")
_EM_LITRO = {"L", "LI", "LT", "LTS"}
# o que o fornecedor chama de unidade; pacote e peça ficam fora porque às vezes são a caixa
_UNIDADE_DO_XML = {"UN", "UNI", "UNID", "UND", "UN1", "UNIDAD", "UNIDADE", "UNIDADES", "LAT", "LATA", "GR", "GF",
                   "GAR", "GARRAF", "GARRAFA", "FR", "FRASCO", "PT", "POTE", "BJ", "VD"}
_MEDIDA_DO_XML = {"KG", "KGS", "K", "G", "GRS", "L", "LT", "LTS", "ML", "M", "MT", "M2", "M3", "MIL", "TON", "T"}


# ---------------------------------------------------------------------------
# unidade e fator: o que se decide sem banco
# ---------------------------------------------------------------------------
def partir_unidade(unidade: str | None) -> tuple[str, float | None]:
    """'CX12' → ('CX', 12); 'KG4.5' → ('KG', 4.5); 'L 1' → ('L', 1); sem número → (sigla, None)."""
    u = (unidade or "").strip().upper()
    m = _SIGLA.match(u)
    if not m:
        return re.sub(r"[^A-Z].*$", "", u), None
    return m.group(1), float(m.group(2).replace(",", "."))


def medida_de_venda(unidade: str | None, descricao: str | None = None) -> str:
    """'KG', 'L' ou 'UN'. Caixa e fardo são 'UN': a quantidade já vem convertida."""
    sigla = partir_unidade(unidade)[0]
    if not sigla and descricao:
        texto = base.normalizar(descricao)
        if re.search(r"(?:^|[\s.()])KG\.?\s*$", texto):
            return "KG"
    if sigla == "KG":
        return "KG"
    return "L" if sigla in _EM_LITRO else "UN"


def sem_calibre(descricao: str | None) -> str:
    """Tira o calibre, que o KG da venda a peso faria virar peso: 'AZEIT.PRETA X 90/110 KG' não tem 110 KG."""
    return re.sub(r"(?<![\d/])\d{2,3}/\d{2,3}(?![\d/%])", " ", base.normalizar(descricao))


def conteudo(descricao: str | None, alvo: str) -> float | None:
    """Quanto a descrição diz que a unidade tem, em KG ou em L: 'PRESUNTO FAT.180G' → 0,18 KG."""
    texto = sem_calibre(descricao)
    unidades = {"KG": ((r"KGS?", 1.0), (r"GRS?|G", 0.001)), "L": ((r"LTS?|LITROS?|L", 1.0), (r"ML", 0.001))}[alvo]
    for padrao, vezes in unidades:
        achados = re.findall(r"(?<!\d)(?<!\d[.,])(\d+(?:[.,]\d+)?)\s*(?:" + padrao + r")(?![A-Z0-9])", texto)
        if achados:
            return max(float(a.replace(",", ".")) for a in achados) * vezes or None
    return None


def _br(x: float, casas: int | None = None) -> str:
    return (f"{x:g}" if casas is None else f"{x:.{casas}f}").replace(".", ",")


def _na_faixa(x: float | None, faixa: tuple[float, float]) -> bool:
    return x is not None and faixa[0] <= x <= faixa[1]


def julgar(custo: float, declarado: float, rede: float | None, preco: float | None, candidatos: dict[float, str],
           descricao: str | None = None, fator_xml: float | None = None,
           medida: str = "UN") -> tuple[str, float | None, str]:
    """(veredito, fator provável, por quê) de uma nota cujo custo destoa.

    `custo` é o valor por unidade da nota (sem converter); `rede`, o custo por unidade de
    venda nas outras filiais; `preco`, o preço de venda. O preço manda mais que a rede:
    se todo mundo lançou errado, a rede está errada também.
    """
    no_preco = custo / declarado / preco if preco else None
    preco_ok = _na_faixa(no_preco, FAIXA_BOA) if preco else None
    absurdo = no_preco is not None and not _na_faixa(no_preco, PRECO_ABSURDO)
    rede_ok = _na_faixa(custo / declarado / rede, FAIXA_DA_REDE) if rede else None
    if preco_ok and rede_ok is not False:
        return OK, None, ""

    possiveis = []
    for f in candidatos:
        # menos de 1,5x de diferença o custo não distingue (banana em CX15 ou CX17)
        if f <= 0 or max(f / declarado, declarado / f) < 1.5:
            continue
        perto = rede is not None and abs(custo / f / rede - 1) <= FOLGA_DO_CANDIDATO
        cabe = preco is not None and _na_faixa(custo / f / preco, FAIXA_BOA)
        if (preco is None and perto) or (cabe and (perto or rede is None or rede_ok or absurdo)):
            # sem a rede, o mais perto da margem comum: custo de 0,7 do preço
            longe = abs(math.log(custo / f / rede)) if perto else abs(math.log(custo / f / preco / 0.7))
            possiveis.append((not perto, longe, f))
    if not possiveis:
        if preco_ok:
            return OK, None, "destoa da rede, mas o preço de venda confirma o fator"
        vezes = round(custo / rede) if rede and not rede_ok and medida != "KG" else 0
        if (1 <= vezes <= 30 and max(vezes / declarado, declarado / vezes) >= 1.5 and abs(custo / rede / vezes - 1) <= 0.04
                and (preco is None or _na_faixa(custo / vezes / preco, FAIXA_BOA))):
            return CONFERIR, float(vezes), (f"o custo da nota é {vezes} vezes o da rede; nenhuma fonte traz esse fator, "
                                            "foi calculado pelo custo")
        if rede_ok and not absurdo:
            return OK, None, "o custo é o mesmo das outras filiais; é o preço de venda que está fora"
        if preco is None and set(candidatos) <= {declarado}:
            return OK, None, "o produto só existe nesta unidade: não há o que converter"
        return PRECO, None, "custo fora do padrão, e nenhum fator conhecido do produto explica"

    longe_da_rede, _, f = min(possiveis)
    regua, nome = (preco, "preço de venda") if rede_ok or not rede else (rede, "custo da rede")
    motivo = (f"o custo por unidade fica em {_br(custo / declarado / regua, 2)}x o {nome}; com {_br(f)} fica em "
              f"{_br(custo / f / regua, 2)}x ({candidatos[f]})")
    contagens = set(base._contagens(descricao or ""))
    if fator_xml and abs(fator_xml / f - 1) < 0.01:
        return ERRADO, f, motivo + "; o XML desta nota confirma"
    if fator_xml and abs(fator_xml / declarado - 1) < 0.01:
        return CONFERIR, f, motivo + f"; mas o XML desta nota diz {_br(declarado)}"
    if declarado > 1 and declarado in contagens and f not in contagens:
        return CONFERIR, f, motivo + f"; mas a descrição da nota diz {_br(declarado)}"
    if preco_ok or (rede_ok and not absurdo):
        return CONFERIR, f, motivo + "; o fator declarado também é possível"
    if rede and not rede_ok and abs(math.log(custo / f / rede)) > abs(math.log(custo / declarado / rede)):
        return CONFERIR, f, motivo + "; mas assim o custo fica mais longe da rede do que está: pode ser só o preço"
    if longe_da_rede and len(possiveis) > 1:
        outros = ", ".join(f"{_br(x[2])}" for x in sorted(possiveis)[1:4])
        return CONFERIR, f, motivo + f"; também cabe {outros}"
    if f > 1 and f in contagens:
        motivo += "; a descrição da nota confirma"
    return ERRADO, f, motivo


def por_quilo(descricao: str | None) -> bool:
    """A descrição diz que o item é vendido a peso ('SALAME KG', '(E)KG'), e não o peso dele ('SALAME 1KG')."""
    return bool(re.search(r"(?<!\d)(?<!\d\s)(?<![A-Z])KG(?![A-Z0-9])", sem_calibre(descricao)))


def fator_do_par(medida_compra: str, medida_venda: str, descricao_compra: str, descricao_venda: str,
                 custo: float | None, preco: float | None) -> tuple[float | None, str, bool]:
    """(quantas unidades de venda há em uma unidade do cadastro da compra, como, precisa conferir?)."""
    razao = custo / preco if custo and preco else None
    if {medida_compra, medida_venda} == {"UN", "KG"} and por_quilo(descricao_compra) and por_quilo(descricao_venda):
        # o cadastro de um dos lados diz UN1, mas os dois itens são pesados: 'LING.CALABRESA X KG' e '... (E) KG'
        return 1.0, "as duas descrições são por KG, embora um dos cadastros diga UN", not _na_faixa(razao, FAIXA_BOA)
    if medida_compra == medida_venda:
        if medida_compra != "UN":
            return 1.0, f"compra e venda em {medida_venda}", False
        cabe = _na_faixa(razao, FAIXA_BOA)
        if razao and not cabe:
            # a caixa cadastrada como unidade: 'CERV LT 350ML CX15' comprada, a lata vendida (ou o contrário)
            for texto, lado, inverte in ((descricao_compra, "compra", False), (descricao_venda, "venda", True)):
                for n in base._contagens(texto or ""):
                    if _na_faixa(razao * n if inverte else razao / n, FAIXA_BOA):
                        return (1 / n if inverte else float(n)), (f"a descrição da {lado} diz {n} unidades, e só assim o "
                                                                  "custo cabe no preço"), True
        if base.comparar_medidas(descricao_compra, descricao_venda) == "diferentes":
            if cabe:
                return 1.0, "unidade por unidade; o peso da descrição é outro, mas o custo de uma cabe no preço", False
            return 1.0, "unidade por unidade, mas o peso ou volume da descrição é outro", True
        return 1.0, "unidade por unidade", False
    if medida_compra == "UN":
        peso = conteudo(descricao_compra, medida_venda)
        if peso:
            return peso, f"a descrição da compra diz {_br(peso)} {medida_venda} por unidade", False
        if _na_faixa(razao, (0.45, 1.15)):
            return 1.0, f"a compra está em UN, mas custa como 1 {medida_venda}", True
        return None, f"compra em UN e vende em {medida_venda}: falta o peso da unidade", True
    if medida_venda == "UN":
        peso = conteudo(descricao_venda, medida_compra) or conteudo(descricao_compra, medida_compra)
        if peso:
            return 1 / peso, f"cada unidade vendida tem {_br(peso)} {medida_compra} na descrição", False
        return None, f"compra em {medida_compra} e vende em UN: falta o peso da unidade", True
    return None, f"compra em {medida_compra} e vende em {medida_venda}", True


# ---------------------------------------------------------------------------
# fontes
# ---------------------------------------------------------------------------
def ler_fator_do_cliente(caminho: str | None) -> list[tuple[str, str, float]]:
    """(código, sigla, fator) do arquivo `produto;descrição;apresentação;UNIDADE-FATOR`, sem cabeçalho."""
    if not caminho:
        return []
    saida, tortas = set(), 0
    with open(caminho, encoding="cp1252", errors="replace") as f:
        for linha in f:
            campos = linha.rstrip("\r\n").split(";")
            sigla, _, numero = campos[-1].rpartition("-")
            try:
                fator = float(numero.replace(",", "."))
            except ValueError:
                fator = 0.0
            if len(campos) < 4 or fator <= 0 or not campos[0].strip():
                tortas += bool(linha.strip())
                continue
            saida.add((campos[0].strip(), sigla.strip().upper(), fator))
    log.info("arquivo de fator do cliente lido", extra={"arquivo": caminho, "fatores": len(saida), "tortas": tortas})
    return sorted(saida)


def ler_bloco_0(caminho: str) -> tuple[list[tuple], list[tuple]]:
    """O 0200 (unidade do cadastro) e o 0220 (fator) de uma EFD. Só o bloco 0."""
    cadastro, fatores = [], []
    cnpj = competencia = codigo = ""
    with open(caminho, encoding="cp1252", errors="replace") as f:
        for linha in f:
            c = linha.rstrip("\r\n").split("|")
            if len(c) < 3:
                continue
            if c[1] == "0000":
                cnpj, competencia = c[7], f"{c[4][4:8]}-{c[4][2:4]}"
            elif c[1] == "0200":
                codigo = c[2]
                cadastro.append((cnpj, codigo, competencia, c[6].strip().upper() if len(c) > 6 else "",
                                 c[3].strip()))
            elif c[1] == "0220" and codigo and len(c) > 3:
                try:
                    fator = float(c[3].replace(",", "."))
                except ValueError:
                    continue
                if fator > 0:
                    fatores.append((cnpj, codigo, competencia, c[2].strip().upper(), fator))
            elif c[1] in ("0990", "C001"):
                break
    return cadastro, fatores


def _arquivos_das_partes(pasta: str) -> list[str]:
    caminhos = []
    for nome in sorted(os.listdir(pasta)):
        if nome.endswith(".parquet.json"):
            with open(os.path.join(pasta, nome), encoding="utf-8") as f:
                caminhos.append(json.load(f)["caminho"])
    return caminhos


def unidades_da_efd(pasta_partes: str, rascunho: str, processos: int = 4) -> tuple[str, str]:
    """Parquet do 0200 e do 0220 de todas as EFD das partes. Reaproveita se a lista não mudou."""
    arquivos = _arquivos_das_partes(pasta_partes)
    marca = hashlib.sha256("\n".join(arquivos).encode()).hexdigest()[:16]
    cad, fat = (os.path.join(rascunho, f"{n}_{marca}.parquet").replace("\\", "/") for n in ("cad0200", "fator0220"))
    if os.path.isfile(cad) and os.path.isfile(fat):
        log.info("0200 e 0220 já lidos", extra={"arquivo": fat, "efds": len(arquivos)})
        return cad, fat
    inicio, vazias = time.time(), []
    texto = pa.string()
    ec = pa.schema([(n, texto) for n in ("cnpj", "codigo", "comp", "unidade", "descricao")])
    ef = pa.schema([("cnpj", texto), ("codigo", texto), ("comp", texto), ("unidade", texto), ("fator", pa.float64())])
    with pq.ParquetWriter(cad + ".tmp", ec, compression="zstd") as wc, \
            pq.ParquetWriter(fat + ".tmp", ef, compression="zstd") as wf, ProcessPoolExecutor(processos) as ex:
        for i, (caminho, (linhas_c, linhas_f)) in enumerate(zip(arquivos, ex.map(ler_bloco_0, arquivos, chunksize=2)), 1):
            if not linhas_c:
                vazias.append(os.path.basename(caminho))
            for linhas, escritor, esquema in ((linhas_c, wc, ec), (linhas_f, wf, ef)):
                if linhas:
                    escritor.write_table(pa.table([list(x) for x in zip(*linhas)], schema=esquema))
            if i % 200 == 0:
                log.info("lendo 0200 e 0220", extra={"feitos": i, "total": len(arquivos),
                                                      "segundos": round(time.time() - inicio)})
    if vazias:
        # loja sem movimento no mês entrega o bloco 0 sem item
        log.warning("EFD sem nenhum 0200", extra={"quantas": len(vazias), "arquivos": vazias[:10]})
    os.replace(cad + ".tmp", cad)
    os.replace(fat + ".tmp", fat)
    return cad, fat


def itens_do_xml(pastas: list[str]) -> list[tuple]:
    """(chave, item, valor, qCom, unidades) das notas de entrada em XML. Unidades = None quando não dá para saber."""
    def filho(no, nome):
        return next((x for x in no if x.tag.rsplit("}", 1)[-1] == nome), None) if no is not None else None

    def texto(no, nome):
        achado = filho(no, nome)
        return (achado.text or "").strip() if achado is not None else ""

    saida, vistas, ruins = [], set(), 0
    for pasta in pastas:
        for raiz, _, nomes in os.walk(pasta):
            for nome in nomes:
                if not nome.lower().endswith(".xml"):
                    continue
                try:
                    arvore = ET.parse(os.path.join(raiz, nome)).getroot()
                except (ET.ParseError, OSError) as erro:
                    ruins += 1
                    log.warning("XML ilegível", extra={"arquivo": nome, "erro": str(erro)[:120]})
                    continue
                inf = next((e for e in arvore.iter() if e.tag.rsplit("}", 1)[-1] == "infNFe"), None)
                chave = re.sub(r"\D", "", (inf.get("Id") or "") if inf is not None else "")[-44:]
                if len(chave) != 44 or chave in vistas:
                    continue
                vistas.add(chave)
                for det in inf:
                    prod = filho(det, "prod") if det.tag.rsplit("}", 1)[-1] == "det" else None
                    if prod is None:
                        continue
                    try:
                        item = int(det.get("nItem") or texto(det, "nItem") or 0)
                        q_com, q_trib, valor = (float(texto(prod, c) or 0) for c in ("qCom", "qTrib", "vProd"))
                    except ValueError:
                        continue
                    saida.append((chave, item, valor, q_com,
                                  unidades_no_xml(texto(prod, "uCom"), q_com, texto(prod, "uTrib"), q_trib)))
    log.info("XML lidos", extra={"notas": len(vistas), "itens": len(saida), "ilegiveis": ruins})
    return saida


def unidades_no_xml(u_com: str, q_com: float, u_trib: str, q_trib: float) -> float | None:
    """Quantas unidades a linha do XML tem, quando o fornecedor diz: 5 CX com qTrib 60 UN → 60."""
    u_com, u_trib = u_com.strip().upper(), u_trib.strip().upper()
    if q_com <= 0 or q_trib <= 0:
        return None
    if u_com in _UNIDADE_DO_XML:
        return q_com if u_trib == u_com or u_trib in _UNIDADE_DO_XML else None
    vezes = q_trib / q_com
    if u_trib not in _MEDIDA_DO_XML and u_trib != u_com and vezes > 1 and abs(vezes - round(vezes)) < 0.001:
        return q_trib
    return None


def ler_aprovados(caminho: str | None) -> tuple[list[dict], dict[str, set[str]]]:
    """As linhas da aba 'Item provável' com compra achada, e os códigos de cada família ('Vários para um')."""
    if not caminho:
        return [], {}
    livro = openpyxl.load_workbook(caminho, read_only=True)
    linhas = list(livro["Item provável"].iter_rows(min_row=3, values_only=True))
    itens = [dict(zip(linhas[0], r)) for r in linhas[1:]]
    familias: dict[str, set[str]] = defaultdict(set)
    if "Vários para um" in livro.sheetnames:
        varios = list(livro["Vários para um"].iter_rows(min_row=3, values_only=True))
        for r in varios[1:]:
            d = dict(zip(varios[0], r))
            familias[str(d["COD_ITEM (venda)"])].add(str(d["CÓDIGO DA COMPRA"]))
    livro.close()
    com_compra = [i for i in itens if i.get("CÓDIGO PROVÁVEL (compra)")]
    log.info("pares aprovados lidos", extra={"arquivo": caminho, "linhas": len(itens), "com_compra": len(com_compra),
                                            "familias": len(familias)})
    return com_compra, dict(familias)


# ---------------------------------------------------------------------------
# banco: as compras, com as provas ao lado
# ---------------------------------------------------------------------------
def _tabela(con, nome: str, colunas: dict[str, pa.DataType], linhas: list[tuple]) -> None:
    valores = list(zip(*linhas)) if linhas else [[] for _ in colunas]
    tabela = pa.table([pa.array(list(v), type=t) for v, t in zip(valores, colunas.values())], names=list(colunas))
    con.register(f"_{nome}", tabela)
    con.execute(f"CREATE OR REPLACE TABLE {nome} AS SELECT * FROM _{nome}")
    con.unregister(f"_{nome}")


def incluir_cfop_de_st(con) -> None:
    """Os itens que a filial vendeu com CFOP de ST e o de-para deixou de fora por causa do CST.

    O de-para escolhe os itens pelo CST (x10, x30, x60, x70). Na empresa 17 o relatório do ERP traz CST 00 para
    famílias inteiras (higiene, papel, limpeza, água) enquanto elas ainda eram da ST, com o CFOP certo: 5405 até o mês
    em que a portaria as tirou do regime, 5102 dali em diante. Devolução (x41x) não conta como venda.
    """
    con.execute("""
        CREATE TABLE cfop_de_st AS
        SELECT b.cnpj, b.codigo, string_agg(DISTINCT b.cfop, ', ' ORDER BY b.cfop) AS cfops,
               string_agg(DISTINCT b.cst_icms, ', ' ORDER BY b.cst_icms) AS csts,
               strftime(min(b.data), '%Y-%m') AS de, strftime(max(b.data), '%Y-%m') AS ate, sum(b.valor)::DOUBLE AS valor
        FROM v5.base b
        WHERE b.operacao = 'saida' AND NOT b.devolucao AND substr(b.cfop, 2, 2) = '40' AND b.qtd > 0
          AND NOT EXISTS (SELECT 1 FROM universo u WHERE u.cnpj = b.cnpj AND u.codigo = b.codigo)
        GROUP BY 1, 2""")
    con.execute("INSERT INTO universo SELECT cnpj, codigo, 'venda com CFOP de ST', '' FROM cfop_de_st")
    itens, codigos, valor = con.execute(
        "SELECT count(*), count(DISTINCT codigo), coalesce(sum(valor), 0) FROM cfop_de_st").fetchone()
    log.info("itens com CFOP de ST fora do de-para", extra={"itens": itens, "codigos": codigos, "venda_com_st": round(valor, 2)})


def montar_banco(caminho: str, args: argparse.Namespace, partes: list[dict], aprovados: list[dict],
                 familias: dict[str, set[str]], rascunho: str) -> duckdb.DuckDBPyConnection:
    """As compras de mercadoria do período (e, dos códigos aprovados, de todos os anos) com fator, rede e preço."""
    inicio = time.time()
    cad, fat = unidades_da_efd(args.c170, rascunho)
    if os.path.isfile(caminho):
        os.remove(caminho)
    con = duckdb.connect(caminho)
    con.execute(f"SET memory_limit = '{os.environ.get('CAT_MEMORIA_ANALITICA', '3GB')}'")
    con.execute(f"SET temp_directory = '{rascunho.replace(chr(92), '/')}/duck'")
    texto, real = pa.string(), pa.float64()
    de, ate = args.janela.split(":")

    depara = os.path.join(args.depara, args.versao, "dados.parquet").replace("\\", "/")
    con.execute(f"""
        CREATE TABLE universo AS
        SELECT cnpj, codigo, min(de_onde) AS de_onde, any_value(situacao) AS situacao FROM (
            SELECT c00 AS cnpj, c01 AS codigo, 'COD_ITEM' AS de_onde, c07 AS situacao FROM '{depara}'
            UNION ALL SELECT c00, trim(x), 'código antigo unificado', c07 FROM
                (SELECT c00, c07, unnest(string_split(c02, ',')) AS x FROM '{depara}' WHERE c02 <> '')
            UNION ALL SELECT c00, trim(c09), 'mesmo produto com outro código', c07 FROM '{depara}' WHERE c09 <> '')
        WHERE codigo <> '' GROUP BY 1, 2""")
    execucao = os.path.join(args.execucao, "relatorio_v5.duckdb").replace("\\", "/")
    con.execute(f"ATTACH '{execucao}' AS v5 (READ_ONLY)")
    if args.com_cfop_de_st:
        incluir_cfop_de_st(con)
    codigos = {str(i["CÓDIGO PROVÁVEL (compra)"]) for i in aprovados} | {c for f in familias.values() for c in f}
    _tabela(con, "aprovado", {"codigo": texto}, [(c,) for c in sorted(codigos)])
    _tabela(con, "parte", {"arquivo": texto, "cnpj": texto, "comp": texto},
            [(p["caminho"], p["cnpj"], p["competencia"]) for p in partes])
    _tabela(con, "cliente", {"codigo": texto, "sigla": texto, "fator": real}, ler_fator_do_cliente(args.fator_cliente))
    _tabela(con, "xml", {"chave": texto, "item": pa.int64(), "valor": real, "q_com": real, "unidades": real},
            itens_do_xml(args.xml))
    con.execute(f"""CREATE TABLE f0220 AS SELECT cnpj, codigo, unidade, max_by(fator, comp) AS fator,
                    count(DISTINCT fator) AS fatores FROM '{fat}' GROUP BY 1, 2, 3""")
    con.execute(f"""CREATE TABLE cad AS SELECT cnpj, codigo, max_by(unidade, comp) AS unidade,
                    max_by(descricao, comp) AS descricao FROM '{cad}' GROUP BY 1, 2""")
    con.execute("""CREATE TABLE venda AS SELECT cnpj, codigo, sum(quantidade)::DOUBLE AS q, sum(valor)::DOUBLE AS v,
                   (sum(valor) / sum(quantidade))::DOUBLE AS preco, any_value(unidades) AS unidades
                   FROM v5.sai WHERE quantidade > 0 AND valor > 0 GROUP BY 1, 2""")
    con.execute("CREATE TABLE venda_rede AS SELECT codigo, median(preco) AS preco FROM venda GROUP BY 1")

    # o centro de distribuição só transfere, e transfere pelo custo: a régua dele é o preço das lojas
    con.execute(f"""CREATE TABLE so_transfere AS SELECT v.cnpj, median(v.preco / r.preco) AS parte, count(*) AS itens
                    FROM venda v JOIN venda_rede r USING (codigo) GROUP BY 1
                    HAVING count(*) >= 100 AND median(v.preco / r.preco) < {PRECO_DE_TRANSFERENCIA}""")
    log.info("filiais que só transferem", extra={
        "filiais": {c: round(p, 2) for c, p in con.execute("SELECT cnpj, parte FROM so_transfere").fetchall()}})

    regulares = ", ".join(f"'{s}'" for s in SITUACOES_REGULARES)
    cfops = ", ".join(f"'{c}'" for c in CFOPS_DE_MERCADORIA)
    qtd, bruto, desconto = base._num("QTD"), base._num("VL_ITEM"), base._num("VL_DESC")

    def ler(arquivos: list[str], codigos_de: str) -> str:
        """As linhas de mercadoria dos arquivos, só dos códigos que interessam."""
        nomes = ", ".join(f"'{a}'" for a in arquivos)
        return f"""
            SELECT p.cnpj, p.comp, t.COD_ITEM AS codigo, upper(trim(coalesce(t.UNID, ''))) AS unidade,
                   replace(t.CFOP, '.', '') AS cfop, t.CHV_NFE AS chave, t.NUM_DOC AS numero,
                   coalesce(TRY_STRPTIME(nullif(t.DT_E_S, ''), '%d%m%Y'), TRY_STRPTIME(t.DT_DOC, '%d%m%Y'))::DATE AS data,
                   TRY_CAST(t.NUM_ITEM AS INTEGER) AS item, t.FORNECEDOR AS fornecedor, t.CNPJ_CPF_FORN AS cnpj_fornecedor,
                   {qtd} AS q, {bruto} AS valor_bruto, {bruto} - coalesce({desconto}, 0) AS valor,
                   t.DESCR_ITEM AS descricao, nullif(trim(t.DESCR_COMPL), '') AS descricao_nota,
                   p.comp BETWEEN '{de}' AND '{ate}' AS na_janela
            FROM read_parquet([{nomes}], filename = true) t
            JOIN parte p ON p.arquivo = replace(t.filename, '\\', '/')
            SEMI JOIN {codigos_de} u ON u.codigo = t.COD_ITEM
            WHERE t.COD_SIT IN ({regulares}) AND replace(t.CFOP, '.', '') IN ({cfops})
              AND {qtd} > 0 AND {bruto} - coalesce({desconto}, 0) > 0"""

    # dos outros anos só interessam os códigos dos pares aprovados
    con.execute("CREATE TABLE alvo AS SELECT codigo FROM universo UNION SELECT codigo FROM aprovado")
    dentro = [p["caminho"] for p in partes if de <= p["competencia"] <= ate]
    fora = [p["caminho"] for p in partes if not de <= p["competencia"] <= ate]
    con.execute(f"CREATE TABLE bruta AS {ler(dentro, 'alvo')}")
    if fora and codigos:
        con.execute(f"INSERT INTO bruta {ler(fora, 'aprovado')}")
    con.execute("""
        CREATE TABLE compra AS
        SELECT r.*, coalesce(f.fator, 1) AS fator, f.fator IS NOT NULL AS declarado, c.unidade AS unidade_cad,
               r.valor / r.q AS custo_nota, r.valor / r.q / coalesce(f.fator, 1) AS custo,
               CASE WHEN abs(x.valor - r.valor_bruto) <= 0.02 + 0.01 * x.valor THEN x.unidades END AS unidades_xml
        FROM bruta r
        LEFT JOIN f0220 f ON f.cnpj = r.cnpj AND f.codigo = r.codigo AND f.unidade = r.unidade
        LEFT JOIN cad c ON c.cnpj = r.cnpj AND c.codigo = r.codigo
        LEFT JOIN (SELECT chave, item, any_value(valor) AS valor, any_value(unidades) AS unidades
                   FROM xml GROUP BY 1, 2) x ON x.chave = r.chave AND x.item = r.item""")
    con.execute("DROP TABLE bruta")
    log.info("compras de mercadoria lidas", extra={
        "linhas": con.execute("SELECT count(*) FROM compra").fetchone()[0], "segundos": round(time.time() - inicio)})

    # a rede no mesmo mês; com poucas notas no mês, a rede no ano todo
    con.execute("""CREATE TABLE rede_mes AS SELECT codigo, comp, median(custo) AS custo, count(*) AS n,
                   count(DISTINCT cnpj) AS filiais FROM compra GROUP BY 1, 2""")
    con.execute("""CREATE TABLE rede_ano AS SELECT codigo, left(comp, 4) AS ano, median(custo) AS custo, count(*) AS n,
                   count(DISTINCT cnpj) AS filiais FROM compra GROUP BY 1, 2""")
    con.execute("""
        CREATE TABLE linha AS
        SELECT c.*, CASE WHEN m.n >= 5 AND m.filiais >= 3 THEN m.custo
                         WHEN a.n >= 3 AND a.filiais >= 2 THEN a.custo END AS rede,
               -- preço de 2026 só serve de régua para compra recente
               CASE WHEN NOT c.na_janela THEN NULL
                    WHEN c.cnpj IN (SELECT cnpj FROM so_transfere) THEN coalesce(r.preco, v.preco)
                    ELSE coalesce(v.preco, r.preco) END AS preco
        FROM compra c
        LEFT JOIN rede_mes m ON m.codigo = c.codigo AND m.comp = c.comp
        LEFT JOIN rede_ano a ON a.codigo = c.codigo AND a.ano = left(c.comp, 4)
        LEFT JOIN venda v ON v.cnpj = c.cnpj AND v.codigo = c.codigo
        LEFT JOIN venda_rede r ON r.codigo = c.codigo""")
    con.execute("DROP TABLE compra")
    con.execute("DETACH v5")
    log.info("compras com a rede e o preço ao lado", extra={"segundos": round(time.time() - inicio)})
    return con


def julgar_notas(con) -> Counter:
    """Julga as notas cujo custo destoa da rede ou do preço e grava o veredito na tabela `veredito`."""
    candidatos: dict[str, dict[float, str]] = defaultdict(dict)
    # uma consulta por fonte: juntas num UNION ALL, o DuckDB trava nesta base
    for fonte, sql in (
            ("lançada por unidade", "SELECT DISTINCT codigo, 1.0::DOUBLE FROM linha"),
            ("XML do fornecedor", "SELECT DISTINCT codigo, round(unidades_xml / q) FROM linha WHERE unidades_xml >= q "
                                  "AND abs(unidades_xml / q - round(unidades_xml / q)) < 0.001"),
            ("arquivo de fator do cliente", "SELECT DISTINCT codigo, fator FROM cliente"),
            ("0220 do produto", "SELECT DISTINCT codigo, fator FROM f0220")):
        for codigo, fator in con.execute(sql).fetchall():
            candidatos[codigo].setdefault(float(fator), fonte)
    baixo, alto = FAIXA_DA_REDE
    p_baixo, p_alto = FAIXA_LARGA_DO_PRECO
    suspeitas = con.execute(f"""
        SELECT rowid, codigo, custo_nota, fator, rede, preco, coalesce(descricao_nota, descricao), unidades_xml / q,
               unidade_cad, descricao FROM linha
        WHERE custo / rede NOT BETWEEN {baixo} AND {alto} OR custo / preco NOT BETWEEN {p_baixo} AND {p_alto}
        """).fetchall()
    vereditos, contagem = [], Counter()
    for linha, codigo, custo, fator, rede, preco, descricao, do_xml, unidade_cad, cadastro in suspeitas:
        medida, conhecidos = medida_de_venda(unidade_cad), candidatos[codigo]
        peso = conteudo(cadastro, "KG") if medida == "UN" and fator == 1 else None
        if peso and peso >= 1.5:
            # LINGUICA 5KG comprada a quilo e lançada como UN: cada KG da nota é 1/5 da unidade
            conhecidos = {**conhecidos, round(1 / peso, 6): f"a nota está em KG e a unidade tem {_br(peso)} KG"}
        veredito, provavel, motivo = julgar(custo, fator, rede, preco, conhecidos, descricao, do_xml, medida)
        contagem[veredito] += 1
        vereditos.append((linha, veredito, provavel, motivo))
    _tabela(con, "veredito", {"linha": pa.int64(), "veredito": pa.string(), "provavel": pa.float64(),
                              "motivo": pa.string()}, vereditos)
    con.execute("CREATE VIEW julgada AS SELECT l.rowid AS id, l.*, coalesce(v.veredito, 'ok') AS veredito, "
                "v.provavel, v.motivo FROM linha l LEFT JOIN veredito v ON v.linha = l.rowid")
    log.info("notas julgadas", extra={"suspeitas": len(suspeitas), **{f"v_{k}": v for k, v in contagem.items()}})
    return contagem


_SQL_FATORES = """
    SELECT {chaves}, count(*) AS linhas, count(DISTINCT coalesce(chave, numero)) AS notas, sum(q) AS q,
           any_value(fator) AS fator, any_value(declarado) AS declarado, any_value(unidade_cad) AS unidade_cad,
           sum(q * fator) AS q_conv, sum(valor) AS valor, median(custo) AS custo, median(rede) AS rede,
           any_value(preco) AS preco, min(comp) AS de, max(comp) AS ate, max_by(descricao, comp) AS descricao,
           max_by(descricao_nota, valor) AS descricao_nota,
           count(*) FILTER (WHERE unidades_xml IS NOT NULL) AS xml_total,
           count(*) FILTER (WHERE abs(unidades_xml / (q * fator) - 1) < 0.001) AS xml_ok,
           count(*) FILTER (WHERE veredito = 'errado') AS erradas,
           sum(valor) FILTER (WHERE veredito = 'errado') AS valor_errado,
           mode(provavel) FILTER (WHERE veredito = 'errado') AS provavel,
           sum(q * provavel - q * fator) FILTER (WHERE veredito = 'errado') AS diferenca,
           count(*) FILTER (WHERE veredito = 'conferir') AS a_conferir,
           sum(valor) FILTER (WHERE veredito = 'conferir') AS valor_a_conferir,
           mode(provavel) FILTER (WHERE veredito = 'conferir') AS talvez,
           count(*) FILTER (WHERE veredito = 'preço') AS sem_explicacao,
           sum(valor) FILTER (WHERE veredito = 'preço') AS valor_sem_explicacao
    FROM julgada {juncao} GROUP BY {chaves}"""


def _dicionarios(cursor) -> list[dict]:
    nomes = [d[0] for d in cursor.description]
    return [dict(zip(nomes, r)) for r in cursor.fetchall()]


def provas(f: dict, do_cliente: dict[str, set[float]]) -> tuple[str, str, list[str]]:
    """(o que diz o arquivo do cliente, o que diz o XML, provas a favor do fator)."""
    a_favor = []
    fatores = do_cliente.get(f["codigo"])
    if not fatores:
        cliente = None
    elif f["fator"] in fatores:
        cliente = "confirma"
        a_favor.append("arquivo do cliente")
    else:
        cliente = "só tem " + ", ".join(f"{_br(x)}" for x in sorted(fatores))
    xml = None
    if f["xml_total"]:
        if f["xml_ok"] == f["xml_total"]:
            xml = f"confirma ({f['xml_ok']} itens)"
        else:
            xml = (f"confirma {f['xml_ok']} de {f['xml_total']} itens" if f["xml_ok"] else
                   f"não confirma ({f['xml_total']} {'item' if f['xml_total'] == 1 else 'itens'})")
        if f["xml_ok"] * 2 > f["xml_total"]:
            a_favor.append("XML")
    if f["rede"] and _na_faixa(f["custo"] / f["rede"], FAIXA_DA_REDE):
        a_favor.append("custo da rede")
    if f["preco"] and _na_faixa(f["custo"] / f["preco"], FAIXA_BOA):
        a_favor.append("preço de venda")
    return cliente, xml, a_favor


def situacao(f: dict, a_favor: list[str]) -> tuple[str, float | None, str]:
    """(situação, fator sugerido, o que conferir) de um fator: CNPJ + código + unidade da nota."""
    sigla_nota, n_nota = partir_unidade(f["unidade"])
    sigla_cad, n_cad = partir_unidade(f["unidade_cad"])
    if not f["declarado"] and f["unidade_cad"] and (sigla_nota, n_nota or 1) != (sigla_cad, n_cad or 1):
        return S_SEM_FATOR, None, f"a nota vem em {f['unidade']} e o cadastro está em {f['unidade_cad']}, sem 0220"
    valor = f["valor"]
    if f["erradas"] and (f["valor_errado"] or 0) >= 0.5 * valor:
        return S_ERRADO, f["provavel"], f"{_quantas(f['erradas'], f['linhas'])} com custo de outra embalagem"
    if f["erradas"]:
        return S_COM_NOTAS, f["fator"], (f"{_quantas(f['erradas'], f['linhas'])} com custo de outra embalagem "
                                         f"(fator {_br(f['provavel'])}): ver a aba 'Notas a corrigir'")
    if f["a_conferir"] and (f["valor_a_conferir"] or 0) >= 0.5 * valor:
        return S_CONFERIR, f["talvez"], f"pode ser {_br(f['talvez'])}: ver a aba 'Notas a corrigir'"
    if f["sem_explicacao"] and (f["valor_sem_explicacao"] or 0) >= 0.5 * valor:
        return S_CONFERIR, None, "custo fora do padrão e nenhum fator conhecido explica: pode ser só o preço"
    if not a_favor:
        return S_SO_0220, f["fator"], "nenhuma outra filial compra, não há venda, nem arquivo do cliente, nem XML"
    return S_CONFIRMADO, f["fator"], ""


def _quantas(n: int, total: int) -> str:
    if n == total:
        return "todas as notas" if n > 1 else "a única nota"
    return f"{n} de {total} itens de nota"


# ---------------------------------------------------------------------------
# abas
# ---------------------------------------------------------------------------
CAB_FATOR = [
    "CNPJ da filial", "Filial", "COD_ITEM", "De onde é o código no de-para", "Descrição (cadastro)", "SITUAÇÃO DO FATOR",
    "VALIDAÇÃO", "FATOR CORRETO (preencher)", "Unidade na nota", "Unidade do cadastro (0200)", "FATOR DECLARADO (0220)",
    "FATOR SUGERIDO", "O que conferir", "Fator no arquivo do cliente", "XML do fornecedor", "Provas a favor",
    "Itens de nota", "Qtd na nota", "Qtd convertida", "VALOR DE COMPRA (R$)", "Custo por unidade (R$)",
    "Custo na rede (R$)", "Preço de venda (R$)", "Custo ÷ rede", "Custo ÷ preço de venda", "Itens de nota errados",
    "Valor dos errados (R$)", "Diferença na quantidade", "1ª competência", "Última competência"]
GRUPOS_FATOR = [("#D9D9D9", 0, 5), ("#FFFF00", 6, 7), ("#FCE4D6", 8, 12), ("#DDEBF7", 13, 15), ("#E2EFDA", 16, 29)]
LARGURAS_FATOR = [16.7, 22.7, 10.7, 14.7, 42.7, 24.7, 12.7, 12.7, 10.7, 11.7, 11.7, 11.7, 44.7, 14.7, 18.7, 38.7, 9.7,
                  13.7, 14.7, 15.7, 11.7, 11.7, 11.7, 9.7, 10.7, 10.7, 13.7, 13.7, 11.7, 11.7]
FORMATOS_FATOR = {7: "#,##0.###", 10: "#,##0.###", 11: "#,##0.###", 16: "#,##0", 17: "#,##0.###", 18: "#,##0.###",
                  19: "#,##0.00", 20: "#,##0.00", 21: "#,##0.00", 22: "#,##0.00", 23: "0.00", 24: "0.00", 25: "#,##0",
                  26: "#,##0.00", 27: "#,##0.###"}
CAB_NOTA = [
    "CNPJ da filial", "Filial", "COD_ITEM", "Descrição (cadastro)", "Descrição na nota", "Veredito", "VALIDAÇÃO",
    "FATOR CORRETO (preencher)", "Chave de acesso", "Nº da nota", "Data", "Fornecedor", "CNPJ do fornecedor", "Item",
    "CFOP", "Unidade na nota", "Qtd na nota", "Valor (R$)", "FATOR DECLARADO", "FATOR PROVÁVEL", "Qtd como está",
    "Qtd corrigida", "Custo por unidade como está (R$)", "Custo com o fator provável (R$)", "Custo na rede (R$)",
    "Preço de venda (R$)", "Por quê"]
GRUPOS_NOTA = [("#D9D9D9", 0, 5), ("#FFFF00", 6, 7), ("#E2EFDA", 8, 17), ("#FCE4D6", 18, 26)]
LARGURAS_NOTA = [16.7, 22.7, 10.7, 42.7, 42.7, 14.7, 12.7, 12.7, 46.7, 10.7, 11.7, 32.7, 16.7, 6.7, 7.7, 9.7, 11.7, 13.7,
                 11.7, 11.7, 12.7, 12.7, 13.7, 13.7, 11.7, 11.7, 70.7]
FORMATOS_NOTA = {7: "#,##0.###", 10: "dd/mm/yyyy", 16: "#,##0.###", 17: "#,##0.00", 18: "#,##0.###", 19: "#,##0.###",
                 20: "#,##0.###", 21: "#,##0.###", 22: "#,##0.00", 23: "#,##0.00", 24: "#,##0.00", 25: "#,##0.00"}
CAB_PAR = [
    "CNPJ da filial (venda)", "Filial", "COD_ITEM (venda)", "Descrição de venda", "Medida da venda", "SITUAÇÃO DO FATOR",
    "VALIDAÇÃO", "FATOR CORRETO (preencher)", "CÓDIGO DA COMPRA", "Descrição da compra (cadastro)", "Descrição na nota",
    "CNPJ que comprou", "Filial que comprou", "Onde comprou", "Unidade na nota", "Unidade do cadastro da compra",
    "FATOR DA NOTA (0220)", "Quem declara o 0220", "Fator no arquivo do cliente", "FATOR DO PAR (compra → venda)",
    "Como cheguei no fator do par", "FATOR FINAL (1 unidade da nota = X de venda)", "O que conferir", "Itens de nota",
    "Qtd na nota", "Qtd na medida de venda", "VALOR DE COMPRA (R$)", "Custo na medida de venda (R$)",
    "Preço médio de venda (R$)", "Custo ÷ preço", "Qtd vendida no período", "VALOR DE VENDA (R$)", "Confiança do par"]
GRUPOS_PAR = [("#D9D9D9", 0, 5), ("#FFFF00", 6, 7), ("#E2EFDA", 8, 15), ("#FCE4D6", 16, 22), ("#DDEBF7", 23, 32)]
LARGURAS_PAR = [16.7, 22.7, 10.7, 40.7, 8.7, 20.7, 12.7, 12.7, 11.7, 40.7, 40.7, 16.7, 22.7, 16.7, 9.7, 11.7, 10.7, 22.7,
                14.7, 12.7, 42.7, 14.7, 50.7, 8.7, 12.7, 13.7, 14.7, 12.7, 12.7, 9.7, 13.7, 14.7, 10.7]
FORMATOS_PAR = {7: "#,##0.####", 16: "#,##0.###", 19: "#,##0.####", 21: "#,##0.####", 23: "#,##0", 24: "#,##0.###",
                25: "#,##0.###", 26: "#,##0.00", 27: "#,##0.00", 28: "#,##0.00", 29: "0.00", 30: "#,##0.###",
                31: "#,##0.00"}


def montar_fatores(con, fantasia: dict[str, str], do_cliente: dict[str, set[float]]) -> tuple[list[list], Counter, dict]:
    """Uma linha por CNPJ + código do de-para + unidade da nota."""
    linhas, contagem, por_filial = [], Counter(), defaultdict(Counter)
    sql = _SQL_FATORES.format(chaves="cnpj, codigo, unidade, de_onde", juncao="JOIN universo USING (cnpj, codigo)")
    for f in _dicionarios(con.execute(sql.replace("GROUP BY", "WHERE na_janela GROUP BY"))):
        cliente, xml, a_favor = provas(f, do_cliente)
        estado, sugerido, conferir = situacao(f, a_favor)
        contagem[estado] += 1
        contagem["valor " + estado] += f["valor"]
        p = por_filial[f["cnpj"]]
        p[estado] += 1
        p["fatores"] += 1
        p["valor"] += f["valor"]
        p["valor " + estado] += f["valor"]
        p["notas_erradas"] += f["erradas"]
        p["valor_errado"] += f["valor_errado"] or 0
        linhas.append([
            f["cnpj"], fantasia.get(f["cnpj"]), f["codigo"], f["de_onde"], f["descricao"], estado, None, None, f["unidade"],
            f["unidade_cad"], f["fator"] if f["declarado"] else 1, sugerido, conferir, cliente, xml, ", ".join(a_favor),
            f["linhas"], f["q"], f["q_conv"], f["valor"], f["custo"], f["rede"], f["preco"],
            f["custo"] / f["rede"] if f["rede"] else None, f["custo"] / f["preco"] if f["preco"] else None,
            f["erradas"] or None, f["valor_errado"], f["diferenca"], f["de"], f["ate"]])
    for cnpj, itens in con.execute("""SELECT cnpj, count(DISTINCT codigo) FROM linha SEMI JOIN universo USING (cnpj, codigo)
                                      WHERE na_janela GROUP BY 1""").fetchall():
        por_filial[cnpj]["itens"] = itens
    linhas.sort(key=lambda r: (r[0], -r[19]))
    return linhas, contagem, por_filial


def montar_notas(con, fantasia: dict[str, str]) -> list[list]:
    """As notas com custo de outra embalagem, uma a uma, com a chave para abrir a nota."""
    linhas = []
    for r in _dicionarios(con.execute("""
            SELECT * FROM julgada WHERE na_janela AND veredito IN ('errado', 'conferir')
              AND (cnpj, codigo) IN (SELECT (cnpj, codigo) FROM universo)
            ORDER BY cnpj, veredito DESC, valor DESC""")):
        linhas.append([
            r["cnpj"], fantasia.get(r["cnpj"]), r["codigo"], r["descricao"], r["descricao_nota"],
            "fator errado" if r["veredito"] == ERRADO else "conferir", None, None, r["chave"], r["numero"], r["data"],
            r["fornecedor"], r["cnpj_fornecedor"], r["item"], r["cfop"], r["unidade"], r["q"], r["valor"], r["fator"],
            r["provavel"], r["q"] * r["fator"], r["q"] * r["provavel"], r["custo"], r["custo_nota"] / r["provavel"],
            r["rede"], r["preco"], r["motivo"]])
    return linhas


def montar_pares(con, aprovados: list[dict], familias: dict[str, set[str]], fantasia: dict[str, str],
                 do_cliente: dict[str, set[float]]) -> tuple[list[list], Counter, dict]:
    """Os pares aprovados da saída sem entrada: o fator da nota × o fator entre os dois códigos."""
    sql = _SQL_FATORES.format(chaves="cnpj, codigo, unidade", juncao="")
    so = "WHERE codigo IN (SELECT codigo FROM aprovado) {e} GROUP BY"
    blocos = {}
    for janela, filtro in ((True, "AND na_janela"), (False, "")):
        por_codigo = defaultdict(list)
        for f in _dicionarios(con.execute(sql.replace("GROUP BY", so.format(e=filtro)))):
            por_codigo[(f["cnpj"], f["codigo"])].append(f)
        blocos[janela] = por_codigo
    tem_0220 = {tuple(r) for r in con.execute("SELECT cnpj, codigo, unidade FROM f0220 WHERE codigo IN "
                                              "(SELECT codigo FROM aprovado)").fetchall()}
    unidades_de_venda = {(c, k): u for c, k, u in con.execute("SELECT cnpj, codigo, unidades FROM venda").fetchall()}
    cnpj_da = {nome: cnpj for cnpj, nome in fantasia.items()}
    linhas, contagem, por_filial = [], Counter(), defaultdict(Counter)
    for it in aprovados:
        cnpj, venda = str(it["CNPJ da filial"]), str(it["COD_ITEM"])
        compra = str(it["CÓDIGO PROVÁVEL (compra)"])
        onde = it["Onde comprou"] or ""
        comprador = cnpj_da.get(it["Filial que comprou"], cnpj)
        codigos = [compra] if compra.isdigit() or venda not in familias else sorted(familias[venda])
        achados = []
        for codigo in codigos:
            achados += blocos[True].get((comprador, codigo)) or blocos[False].get((comprador, codigo)) or []
        medidas = {medida_de_venda(u) for u in (unidades_de_venda.get((cnpj, venda)) or []) if u}
        medida = (medidas.pop() if len(medidas) == 1 else medida_de_venda(it["Unid. de venda"], it["Descrição de venda"]))
        por_filial[cnpj]["pares"] += 1
        if not achados:
            contagem["sem compra achada"] += 1
            log.warning("par aprovado sem a compra no C170", extra={"cnpj": cnpj, "venda": venda, "compra": compra})
            continue
        piores = []
        for f in achados:
            linha, estado = _linha_do_par(it, cnpj, medida, f, comprador, onde, fantasia, tem_0220, do_cliente)
            linhas.append(linha)
            contagem[estado] += 1
            piores.append(estado)
        por_filial[cnpj]["pares_" + ("confirmados" if set(piores) == {S_CONFIRMADO} else "a_conferir")] += 1
    linhas.sort(key=lambda r: (r[0], -(r[31] or 0), r[2], -(r[26] or 0)))
    return linhas, contagem, por_filial


def _linha_do_par(it: dict, cnpj: str, medida: str, f: dict, comprador: str, onde: str, fantasia: dict,
                  tem_0220: set, do_cliente: dict) -> tuple[list, str]:
    cliente, _, a_favor = provas(f, do_cliente)
    estado, sugerido, conferir = situacao(f, a_favor)
    motivos = [conferir] if conferir else []
    fator_da_nota, custo_da_nota = f["fator"], f["custo"]
    if estado == S_ERRADO and sugerido and custo_da_nota:
        # o fator final já sai com o sugerido, senão a linha repetiria o erro que ela mesma aponta
        custo_da_nota, fator_da_nota = custo_da_nota * fator_da_nota / sugerido, sugerido
        motivos = [f"{conferir}: o fator da nota deve ser {_br(sugerido)}, e o FATOR FINAL já usa esse"]
    preco = it["Preço médio unit. (R$)"]
    descricao = f["descricao"] or it["Descrição do provável (cadastro)"] or ""
    par, como, duvida = fator_do_par(medida_de_venda(f["unidade_cad"], descricao), medida, descricao,
                                     it["Descrição de venda"] or "", custo_da_nota, preco)
    if par and str(it["COD_ITEM"]) == f["codigo"] and "só assim" in como:
        par, como, duvida = 1.0, "é o mesmo código dos dois lados", False
    if duvida:
        motivos.append(como)
    final = fator_da_nota * par if par else None
    custo = custo_da_nota / par if par and custo_da_nota else None
    razao = custo / preco if custo and preco else None
    # a compra de outro ano não é régua para o preço de hoje
    if razao is not None and f["ate"] >= "2025":
        if not _na_faixa(razao, FAIXA_BOA):
            fora = f"custo de {_br(razao, 2)}x o preço de venda na medida de venda"
            if estado == S_CONFIRMADO and not duvida and _na_faixa(razao, PRECO_ABSURDO):
                # o fator da nota e o peso da descrição já estão provados: o que varia aqui é o preço
                como += f" ({fora})"
            else:
                motivos.append(fora)
        elif estado == S_SO_0220:
            # o preço do item vendido é a prova que faltava
            estado, motivos = S_CONFIRMADO, motivos[1:]
    if f["unidade"] == f["unidade_cad"]:
        quem = "não precisa: a nota já vem na unidade do cadastro"
    elif (cnpj, f["codigo"], f["unidade"]) in tem_0220:
        quem = "este CNPJ"
    else:
        quem = "só o CNPJ que comprou" if (comprador, f["codigo"], f["unidade"]) in tem_0220 else "ninguém"
    if estado in (S_CONFIRMADO, S_COM_NOTAS, S_SO_0220):
        pronto = par is not None and not motivos if estado == S_CONFIRMADO else par is not None and len(motivos) == 1
        estado = estado if pronto else S_CONFERIR
    return [
        cnpj, it["Filial"], str(it["COD_ITEM"]), it["Descrição de venda"], medida, estado, None, None, f["codigo"], descricao,
        f["descricao_nota"], comprador, fantasia.get(comprador), onde, f["unidade"], f["unidade_cad"], f["fator"], quem,
        cliente, par, como, final, "; ".join(motivos), f["linhas"], f["q"], f["q"] * final if final else None, f["valor"],
        custo, preco, razao, it["Qtd vendida"], it["VALOR DE VENDA (R$)"], it["Confiança"]], estado


CAB_RESUMO = [
    "CNPJ da filial", "Filial", "Itens do de-para com compra", "Fatores conferidos (item × unidade da nota)",
    "VALOR DE COMPRA (R$)", "VALIDAÇÃO", "Confirmados", "% do valor confirmado", "Confirmados, com nota lançada errada",
    "Fator errado", "Conferir", "Só o 0220", "Sem fator no 0220", "Itens de nota errados", "Valor dos errados (R$)",
    "Pares aprovados (saída sem entrada)", "Pares confirmados", "Pares a conferir"]
GRUPOS_RESUMO = [("#D9D9D9", 0, 4), ("#FFFF00", 5, 5), ("#E2EFDA", 6, 7), ("#FCE4D6", 8, 14), ("#DDEBF7", 15, 17)]
LARGURAS_RESUMO = [16.7, 24.7, 12.7, 15.7, 17.7, 12.7, 12.7, 11.7, 14.7, 10.7, 10.7, 10.7, 10.7, 11.7, 15.7, 15.7, 12.7, 11.7]
FORMATOS_RESUMO = {**{c: "#,##0" for c in (2, 3, 6, 8, 9, 10, 11, 12, 13, 15, 16, 17)}, 4: "#,##0.00", 7: "0.00%",
                   14: "#,##0.00"}


def montar_resumo(por_filial: dict, dos_pares: dict, fantasia: dict[str, str]) -> list[list]:
    linhas = []
    for cnpj in sorted(set(por_filial) | set(dos_pares)):
        p, a = por_filial.get(cnpj, Counter()), dos_pares.get(cnpj, Counter())
        certo = p["valor " + S_CONFIRMADO] + p["valor " + S_COM_NOTAS]
        linhas.append([cnpj, fantasia.get(cnpj), p["itens"], p["fatores"], p["valor"], None, p[S_CONFIRMADO],
                       (certo / p["valor"]) if p["valor"] else None, p[S_COM_NOTAS], p[S_ERRADO], p[S_CONFERIR],
                       p[S_SO_0220], p[S_SEM_FATOR], p["notas_erradas"], p["valor_errado"], a["pares"],
                       a["pares_confirmados"], a["pares_a_conferir"]])
    total = ["TODAS", None] + [sum(r[c] or 0 for r in linhas) for c in range(2, 18)]
    total[5] = None
    certo = sum((r[7] or 0) * (r[4] or 0) for r in linhas)
    total[7] = certo / total[4] if total[4] else None
    return linhas + [total]


def conferir_venda(con, execucao: str) -> dict:
    """Prova de que a venda em CX já vem em unidade: o preço médio dela contra o da venda em UN/KG."""
    caminho = os.path.join(execucao, "relatorio_v5.duckdb").replace("\\", "/")
    con.execute(f"ATTACH '{caminho}' AS v5 (READ_ONLY)")
    try:
        sql = """
            WITH s AS (SELECT codigo, unidade_nota AS u, sum(valor)::DOUBLE AS v, (sum(qtd / fator_0220))::DOUBLE AS q
                       FROM v5.base WHERE operacao = 'saida' AND NOT devolucao GROUP BY 1, 2),
                 r AS (SELECT codigo, sum(v) / sum(q) AS p FROM s WHERE u IN ('UN', 'KG') AND q > 0 GROUP BY 1)
            SELECT sum(s.v), median(s.v / s.q / r.p), sum(s.v) FILTER (WHERE s.v / s.q / r.p > 1.8)
            FROM s JOIN r USING (codigo) WHERE s.u NOT IN ('UN', 'KG', '') AND s.q > 0 AND r.p > 0"""
        valor, mediana, fora = con.execute(sql).fetchone()
    except duckdb.Error as erro:
        log.warning("conferência da venda não rodou", extra={"execucao": execucao, "erro": str(erro)[:200]})
        return {}
    finally:
        con.execute("DETACH v5")
    log.info("venda em caixa conferida", extra={"valor": valor, "mediana": mediana, "fora": fora})
    return {"valor": valor, "mediana": mediana, "fora": fora or 0.0}


def leia_me(versao: str, janela: tuple[str, str], contagem: Counter, pares: Counter, notas: list[list],
            venda: dict, linhas: int, cliente: bool) -> list[tuple[str, bool]]:
    m, r = base._milhar, base._moeda
    certas = [n for n in notas if n[5] == "fator errado"]
    de, ate = base._rotulo_mes(janela[0]), base._rotulo_mes(janela[1])
    texto = [
        (f"Fator de conversão por CNPJ — conferência sobre o de-para {versao}", True), ("", False),
        ("O QUE É", True),
        (f"Para cada CNPJ e cada código do de-para, quantas unidades de venda há em uma unidade da nota de compra "
         f"(1 CX12 = 12 UN). Compras de mercadoria de {de} a {ate}: {m(linhas)} fatores conferidos.", False),
        ("O 0220 é quase sempre cópia do número da sigla, então ele sozinho não prova nada. O que se confere é se o "
         "custo por unidade convertida faz sentido contra as outras filiais no mesmo mês e contra o preço de venda.", False),
        ("", False), ("RESULTADO", True)]
    for s in ORDEM:
        if contagem[s]:
            texto.append((f"  {s}: {m(contagem[s])} fatores, {r(contagem['valor ' + s])} de compra", False))
    texto += [
        (f"  Notas a corrigir: {m(len(certas))} itens de nota com fator errado ({r(sum(n[17] for n in certas))}) e "
         f"{m(len(notas) - len(certas))} a conferir", False),
        ("  Pares aprovados: " + ", ".join(f"{m(pares[s])} {s}" for s in ORDEM if pares[s])
         + (f"; {m(pares['sem compra achada'])} sem a compra no C170" if pares["sem compra achada"] else "")
         + " (um par com duas unidades de compra dá duas linhas)", False),
        ("", False), ("ABAS", True),
        ("Resumo por CNPJ — uma linha por filial.", False),
        ("Pares aprovados — os itens de 'saída sem entrada' aprovados, com o fator da nota e o fator entre os dois códigos. "
         "FATOR FINAL = fator da nota × fator do par.", False),
        ("A conferir — só os fatores que não estão confirmados. É por aqui que se começa.", False),
        ("Notas a corrigir — as notas que entraram com a sigla errada, com a chave de acesso.", False),
        ("Fator por CNPJ — todos os fatores, inclusive os confirmados.", False),
        ("As colunas amarelas são para preencher: VALIDAÇÃO e, se o sugerido não servir, FATOR CORRETO.", False),
        ("", False), ("SITUAÇÕES", True),
        (f"{S_CONFIRMADO}: o custo convertido bate com a rede ou com o preço de venda, ou o arquivo do cliente ou o XML "
         "trazem o mesmo fator.", False),
        (f"{S_COM_NOTAS}: o fator da unidade está certo, mas alguma nota entrou com a sigla errada.", False),
        (f"{S_ERRADO}: a maior parte do valor entrou com a sigla errada. O fator sugerido é o da maior parte das notas.", False),
        (f"{S_CONFERIR}: o custo está fora do padrão e as provas não fecham.", False),
        (f"{S_SO_0220}: ninguém mais compra o item, não há venda, arquivo nem XML. Só vale o que a EFD declarou.", False),
        (f"{S_SEM_FATOR}: a unidade da nota não é a do cadastro e não há 0220.", False),
        ("", False), ("COMO SE DECIDE", True),
        (f"A nota é examinada quando o custo por unidade fica fora de {_br(FAIXA_DA_REDE[0])} a {_br(FAIXA_DA_REDE[1])} vezes a "
         f"mediana da rede no mês, ou fora de {_br(FAIXA_LARGA_DO_PRECO[0])} a {_br(FAIXA_LARGA_DO_PRECO[1])} vezes o preço "
         "de venda.", False),
        ("Só se sugere outro fator se ele já existe para o produto (0220 de qualquer filial, arquivo do cliente, XML, ou 1) e "
         "põe o custo no lugar. Diferença menor que 1,5x não se distingue de preço (banana em CX15 ou CX17).", False),
        ("Custo e preço são prova indireta: oferta, bonificação e preço da época também tiram o custo do lugar.", False),
        ("Preço de venda = preço médio da filial. Na filial que só transfere (centro de distribuição), o preço das lojas.", False),
        ("Custo na rede = mediana do custo por unidade de venda nas filiais no mesmo mês (no ano, se há poucas notas).", False),
        ("Fator do par: KG com KG é 1. Compra em UN e venda em KG usa o peso da descrição (180G = 0,18). "
         "UN com UN é 1, mesmo que o peso da descrição seja outro (salgado de 80G e de 110G), se o custo de uma cabe no preço "
         f"de venda ({_br(FAIXA_BOA[0])} a {_br(FAIXA_BOA[1])}).", False),
        (f"Par com o fator da nota confirmado e o peso na descrição só vai para conferência se o custo sai de "
         f"{_br(PRECO_ABSURDO[0])} a {_br(PRECO_ABSURDO[1])} vezes o preço: dentro disso a diferença é de preço.", False),
        ("", False), ("FORA DESTA CONFERÊNCIA", True),
        ("Só entram CFOP de mercadoria (compra, transferência, bonificação). Uso e consumo, ativo, industrialização e devolução "
         "ficam fora: o valor deles não é o custo do produto.", False),
        ("Item do de-para sem compra no período não aparece: não há nota para converter.", False)]
    if venda.get("valor"):
        texto += [("", False), ("A VENDA", True),
                  (f"A venda não precisa de fator. O relatório traz {r(venda['valor'])} com sigla CX, FD e outras, mas a quantidade "
                   f"já está em unidade: o preço médio delas é {_br(venda['mediana'], 2)} do preço da venda em UN/KG (é "
                   f"transferência entre lojas). Só {r(venda['fora'])} fogem disso.", False)]
    if cliente:
        texto += [("", False), ("O ARQUIVO DE FATOR DO CLIENTE", True),
                  ("Não traz o CNPJ: o fator vale para a rede toda. Onde o código está no arquivo, a coluna diz se o fator é o "
                   "mesmo; vazio quer dizer que o código não está no arquivo.", False)]
    return texto


def gravar_no_formato_do_sistema(con, args: argparse.Namespace, rascunho: str, fatores: list[list], notas: list[list],
                                 pares: list[list], aprovados: list[dict]) -> dict:
    """O mesmo resultado, uma linha por código de entrada × código de saída, no leiaute De-para do sistema."""
    def entre_codigos(unidade_compra, unidade_venda, descricao_compra, descricao_venda, custo, preco):
        return fator_do_par(medida_de_venda(unidade_compra, descricao_compra), medida_de_venda(unidade_venda, descricao_venda),
                            descricao_compra, descricao_venda, custo, preco)

    return sistema.gravar(
        con, os.path.join(args.destino, args.formato_sistema), rascunho, depara=args.depara, versao=args.versao,
        execucao=args.execucao, fatores=[dict(zip(CAB_FATOR, r)) for r in fatores],
        notas=[dict(zip(CAB_NOTA, r)) for r in notas], pares=[dict(zip(CAB_PAR, r)) for r in pares], aprovados=aprovados,
        recusados=sistema.ler_recusados(args.aprovados), decidido_em=args.aprovados_em, fator_do_par=entre_codigos,
        estados={"confirmado": S_CONFIRMADO, "com_notas": S_COM_NOTAS, "errado": S_ERRADO, "conferir": S_CONFERIR,
                 "so_0220": S_SO_0220}, saidas_anteriores=args.saidas_anteriores, periodo_saidas=args.periodo_saidas)


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("destino", help="pasta onde a planilha é gravada")
    parser.add_argument("--depara", required=True, help="pasta da série de de-para (com vNN/)")
    parser.add_argument("--versao", required=True)
    parser.add_argument("--c170", required=True, help="pasta das partes de tools/c170_entradas_por_filial.py")
    parser.add_argument("--execucao", required=True, help="pasta da execução base (relatorio_v5.duckdb)")
    parser.add_argument("--janela", required=True, help="AAAA-MM:AAAA-MM das compras")
    parser.add_argument("--fator-cliente", help="txt 'produto;descrição;apresentação;UNIDADE-FATOR'")
    parser.add_argument("--aprovados", help="xlsx do item provável, com os pares aprovados")
    parser.add_argument("--formato-sistema", metavar="NOME.xlsx",
                        help="grava também o de-para com o fator no leiaute do relatório De-para do sistema")
    parser.add_argument("--so-formato-sistema", action="store_true",
                        help="não regrava a planilha de conferência (ela pode estar aberta com quem valida)")
    parser.add_argument("--saidas-anteriores", metavar="cat42_saidas.parquet",
                        help="saídas transmitidas antes do período, de tools/entrada_sem_saida_outros_anos.py")
    parser.add_argument("--periodo-saidas", default="", help="período das saídas da base, como se lê: 'jan-ago/2026'")
    parser.add_argument("--com-cfop-de-st", action="store_true",
                        help="inclui os itens vendidos com CFOP de ST que o de-para deixou de fora pelo CST")
    parser.add_argument("--aprovados-em", default="", help="DD/MM/AAAA em que os pares foram aprovados")
    parser.add_argument("--xml", action="append", default=[], help="pasta de XML de entrada (pode repetir)")
    args = parser.parse_args(argv)
    configurar()
    inicio = time.time()
    rascunho = os.path.join(args.destino, "_rascunho")
    os.makedirs(rascunho, exist_ok=True)

    partes, fantasia = base.partes_do_c170(args.c170)
    aprovados, familias = ler_aprovados(args.aprovados)
    con = montar_banco(os.path.join(rascunho, "fator.duckdb"), args, partes, aprovados, familias, rascunho)
    vereditos = julgar_notas(con)
    do_cliente: dict[str, set[float]] = defaultdict(set)
    for codigo, fator in con.execute("SELECT codigo, fator FROM cliente").fetchall():
        do_cliente[codigo].add(fator)
    fatores, contagem, por_filial = montar_fatores(con, fantasia, do_cliente)
    notas = montar_notas(con, fantasia)
    pares, dos_pares, pares_por_filial = montar_pares(con, aprovados, familias, fantasia, do_cliente)
    venda = conferir_venda(con, args.execucao)
    no_sistema = gravar_no_formato_do_sistema(con, args, rascunho, fatores, notas, pares, aprovados) \
        if args.formato_sistema else None
    con.close()
    if args.so_formato_sistema:
        log.info("só o formato do sistema foi pedido", extra={"resultado": no_sistema,
                                                              "minutos": round((time.time() - inicio) / 60, 1)})
        return 0
    a_conferir = [f for f in fatores if f[5] != S_CONFIRMADO]
    resumo = montar_resumo(por_filial, pares_por_filial, fantasia)

    caminho = os.path.join(args.destino, NOME.format(versao=args.versao))
    livro = xlsxwriter.Workbook(caminho + ".tmp.xlsx", {"strings_to_numbers": False, "strings_to_formulas": False,
                                                       "strings_to_urls": False, "tmpdir": rascunho})
    periodo = f"compras de {base._rotulo_mes(args.janela[:7])} a {base._rotulo_mes(args.janela[8:])}"
    gravar = base._gravar_aba
    gravar(livro, "Resumo por CNPJ", f"Fator de conversão por CNPJ, {periodo}: quanto está confirmado e quanto falta conferir "
           "em cada filial.", CAB_RESUMO, resumo, GRUPOS_RESUMO, LARGURAS_RESUMO, FORMATOS_RESUMO)
    if pares:
        gravar(livro, "Pares aprovados", "Os itens de saída sem entrada com a compra aprovada: quantas unidades de venda há em "
               "uma unidade da nota, no CNPJ de cada filial.", CAB_PAR, pares, GRUPOS_PAR, LARGURAS_PAR, FORMATOS_PAR)
    gravar(livro, "A conferir", f"Fatores que não estão confirmados, {periodo}. Comece por aqui: preencha VALIDAÇÃO e, se o "
           "sugerido não servir, FATOR CORRETO.", CAB_FATOR, a_conferir, GRUPOS_FATOR, LARGURAS_FATOR, FORMATOS_FATOR)
    gravar(livro, "Notas a corrigir", "Notas que parecem ter entrado com a sigla errada: o custo por unidade é o de outra "
           "embalagem do mesmo produto.", CAB_NOTA, notas, GRUPOS_NOTA, LARGURAS_NOTA, FORMATOS_NOTA)
    gravar(livro, "Fator por CNPJ", f"Todos os fatores do de-para {args.versao}, por CNPJ, {periodo}.", CAB_FATOR, fatores,
           GRUPOS_FATOR, LARGURAS_FATOR, FORMATOS_FATOR)
    aba = livro.add_worksheet("Leia-me")
    aba.set_column(0, 0, 150.7)
    negrito = livro.add_format({"bold": True})
    janela = tuple(args.janela.split(":"))
    for i, (linha, forte) in enumerate(leia_me(args.versao, janela, contagem, dos_pares, notas, venda, len(fatores),
                                               bool(args.fator_cliente))):
        if linha:
            aba.write_string(i, 0, linha, negrito if forte else None)
    livro.close()
    os.replace(caminho + ".tmp.xlsx", caminho)
    controle = {"gerado_em": time.strftime("%d/%m/%Y %H:%M"), "planilha": caminho, "versao": args.versao,
                "janela": args.janela, "fatores": len(fatores), "situacoes": dict(contagem), "pares": dict(dos_pares),
                "linhas_de_pares": len(pares), "notas": len(notas), "vereditos": dict(vereditos), "venda": venda,
                "formato_do_sistema": no_sistema,
                "minutos": round((time.time() - inicio) / 60, 1)}
    with open(os.path.join(args.destino, "_controle_fator_conversao.json"), "w", encoding="utf-8") as f:
        json.dump(controle, f, ensure_ascii=False, indent=1, default=str)
    log.info("planilha gravada", extra={"arquivo": caminho, "fatores": len(fatores), "pares": len(pares),
                                        "notas": len(notas), "minutos": controle["minutos"]})
    return 0


if __name__ == "__main__":
    raise SystemExit(principal())
