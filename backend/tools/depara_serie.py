"""Série de versões da planilha de de-para (leiaute v5), uma mudança por versão.

É o processo de `docs/especificacoes/depara-planilha/README.md` em código
versionado: lá os scripts de cada versão ficaram na pasta temporária da sessão e
viraram item em aberto. Aqui cada passo é uma função, os caminhos são
parâmetro e nenhum nome de cliente entra no código.

## O estado de cada versão

A planilha é a entrega; o **estado** é a fonte. Cada versão grava, ao lado do
xlsx, uma pasta `vNN/` com a aba Dados em parquet (`dados.parquet`), as outras
abas em parquet e um `meta.json` (títulos, colunas novas, Leia-me em camadas).
A versão seguinte parte do estado da anterior, nunca do xlsx — que o usuário
edita no `Z:`, e cujas edições a versão nova não leva (regra 7 do README).

* a chave é **filial + código** (colunas A e B); a validação compara por ela;
* `_cor` diz de onde veio a linha (amarelo claro = fora do v5, verde =
  complementada, azul = código de entrada rateado) e vira a cor no xlsx;
* `_bloco` e `_seq` guardam a ordem: as linhas novas de uma filial vêm depois
  das da v5 daquela filial;
* coluna nova vai sempre no fim, com a versão na linha das faixas e o título
  começando por "vNN:" (regra 4).

Uso:
    depara_serie.py importar <v5.xlsx> <pasta_da_serie>
    depara_serie.py gravar <pasta_da_serie> <vNN> <saida.xlsx>
    depara_serie.py validar <pasta_da_serie> <vAnterior> <vNova>
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sys
import time

import pyarrow as pa
import pyarrow.parquet as pq
import xlsxwriter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from relatorio_cat42_filial_planilha import CAB_DADOS, FAIXAS  # noqa: E402

log = logging.getLogger("depara_serie")

LINHA_FAIXAS = 10       # linha 11 do Excel: os grupos de colunas
LINHA_TITULOS = 11      # linha 12: os títulos
PRIMEIRA_LINHA = 12     # linha 13: os dados
LIMITE_EXCEL = 1_048_576 - 20

CORES_DA_LINHA = {"": None, "fora_v5": "#FFF2CC", "complemento": "#E2EFDA", "rateio": "#DDEBF7"}
COR_DA_FAIXA = {"Filial": "#404040", "DE-PARA": "#7030A0", "Item": "#595959",
                "ENTRADAS (compras)": "#1F3864", "SAÍDAS (vendas)": "#375623",
                "ENTRADA x SAÍDA": "#833C0C"}
COR_DA_COLUNA_NOVA = "#C6E0B4"   # verde-claro, com letra escura
AMARELAS = {"Sem par": {10, 11, 12}, "Conferir unidade": {14}}


# ---------------------------------------------------------------------------
# tipo e formato de cada coluna, pelo título — a mesma regra da v5
# ---------------------------------------------------------------------------
def tipo_da_coluna(titulo: str) -> str:
    t = titulo or ""
    if "Data Mínima" in t or "Data Máxima" in t:
        return "data"
    if any(x in t for x in ("quantas", "Quantidade de itens", "Quantidade de NFs", "NFs sem ST",
                            "Linhas", "Itens no relatório")):
        return "inteiro"
    if t.endswith("Quantidade") or "Quantidade - " in t or t.startswith("Quantidade "):
        return "quantidade"
    return "livre"


def _chave(linha: dict) -> tuple[str, str]:
    return (str(linha["c00"] or ""), str(linha["c01"] or ""))


# ---------------------------------------------------------------------------
# estado
# ---------------------------------------------------------------------------
class Estado:
    """Uma versão da planilha: a aba Dados, as outras abas e o texto."""

    def __init__(self, versao: str, colunas: list[dict], linhas: list[dict], abas: list[dict],
                 titulos: dict, leia_me: list[dict]):
        self.versao = versao
        self.colunas = colunas      # [{"id": "c00", "titulo": ..., "faixa": ..., "versao": ""}]
        self.linhas = linhas        # dicts com os ids + _cor, _bloco, _seq
        self.abas = abas            # [{"nome", "cabecalho", "linhas", "amarelas", "versao"}]
        self.titulos = titulos      # {"titulo", "linhas": [(linha, coluna, texto)]}
        self.leia_me = leia_me      # camadas, da mais nova para a v5: {"versao", "data", "texto"}

    # ---- ids e títulos
    def id_de(self, titulo: str) -> str:
        for c in self.colunas:
            if c["titulo"] == titulo:
                return c["id"]
        raise KeyError(f"coluna {titulo!r} não existe na {self.versao}")

    def nova_coluna(self, titulo: str, versao: str) -> str:
        ids = [c["id"] for c in self.colunas if c["id"].startswith("x")]
        novo = f"x{len(ids) + 1:02d}"
        self.colunas.append({"id": novo, "titulo": titulo, "faixa": versao, "versao": versao})
        for linha in self.linhas:
            linha.setdefault(novo, None)
        return novo

    def aba(self, nome: str) -> dict:
        for a in self.abas:
            if a["nome"] == nome:
                return a
        raise KeyError(f"aba {nome!r} não existe na {self.versao}")

    def coluna_na_aba(self, nome: str, titulo: str, versao: str) -> int:
        """Coluna nova no fim de uma aba que não é a Dados; devolve a posição dela."""
        a = self.aba(nome)
        a["cabecalho"].append(titulo)
        a.setdefault("novas", {})[len(a["cabecalho"]) - 1] = versao
        for r in a["linhas"]:
            r.append(None)
        return len(a["cabecalho"]) - 1

    def ordenar(self) -> None:
        self.linhas.sort(key=lambda r: (str(r["c00"] or ""), r["_bloco"], r["_seq"]))

    # ---- disco
    def gravar(self, pasta_da_serie: str) -> str:
        pasta = os.path.join(pasta_da_serie, self.versao)
        os.makedirs(pasta, exist_ok=True)
        ids = [c["id"] for c in self.colunas] + ["_cor", "_bloco", "_seq"]
        tipos = {c["id"]: tipo_da_coluna(c["titulo"]) for c in self.colunas}
        pq.write_table(_tabela(self.linhas, ids, tipos), os.path.join(pasta, "dados.parquet"))
        abas_meta = []
        for i, aba in enumerate(self.abas):
            nome_arq = f"aba_{i:02d}.parquet"
            ids_aba = [f"a{j:02d}" for j in range(len(aba["cabecalho"]))]
            linhas = [dict(zip(ids_aba, r)) for r in aba["linhas"]]
            pq.write_table(_tabela(linhas, ids_aba, {}), os.path.join(pasta, nome_arq))
            abas_meta.append({"nome": aba["nome"], "cabecalho": aba["cabecalho"], "arquivo": nome_arq,
                              "amarelas": sorted(aba.get("amarelas") or []),
                              "versao": aba.get("versao", ""), "novas": aba.get("novas") or {}})
        meta = {"versao": self.versao, "colunas": self.colunas, "abas": abas_meta,
                "titulos": self.titulos, "leia_me": self.leia_me}
        with open(os.path.join(pasta, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1, default=str)
        log.info("estado %s gravado: %d linhas na aba Dados, %d abas", self.versao, len(self.linhas),
                 len(self.abas) + 1)
        return pasta

    @classmethod
    def ler(cls, pasta_da_serie: str, versao: str) -> "Estado":
        pasta = os.path.join(pasta_da_serie, versao)
        with open(os.path.join(pasta, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f)
        linhas = pq.read_table(os.path.join(pasta, "dados.parquet")).to_pylist()
        for r in linhas:
            r["_cor"] = r.get("_cor") or ""      # o parquet guarda o texto vazio como nulo
        abas = []
        for a in meta["abas"]:
            tabela = pq.read_table(os.path.join(pasta, a["arquivo"])).to_pylist()
            ids = [f"a{j:02d}" for j in range(len(a["cabecalho"]))]
            abas.append({"nome": a["nome"], "cabecalho": a["cabecalho"], "amarelas": set(a["amarelas"]),
                         "versao": a.get("versao", ""),
                         "novas": {int(k): v for k, v in (a.get("novas") or {}).items()},
                         "linhas": [[r.get(i) for i in ids] for r in tabela]})
        return cls(meta["versao"], meta["colunas"], linhas, abas, meta["titulos"], meta["leia_me"])

    def copiar(self, versao: str) -> "Estado":
        """A próxima versão começa idêntica a esta."""
        return Estado(versao, [dict(c) for c in self.colunas], [dict(r) for r in self.linhas],
                      [{**a, "linhas": [list(r) for r in a["linhas"]], "cabecalho": list(a["cabecalho"]),
                        "novas": dict(a.get("novas") or {})} for a in self.abas],
                      json.loads(json.dumps(self.titulos)), [dict(x) for x in self.leia_me])


def _tabela(linhas: list[dict], ids: list[str], tipos: dict[str, str]) -> pa.Table:
    """Coluna a coluna, com o tipo que os valores têm: número, data ou texto."""
    colunas = {}
    for i in ids:
        valores = [r.get(i) for r in linhas]
        nao_nulos = [v for v in valores if v is not None and v != ""]
        if i in ("_bloco", "_seq"):
            colunas[i] = pa.array([int(v or 0) for v in valores], type=pa.int64())
        elif nao_nulos and all(isinstance(v, (dt.date, dt.datetime)) for v in nao_nulos):
            colunas[i] = pa.array([(v.date() if isinstance(v, dt.datetime) else v) if v not in (None, "")
                                   else None for v in valores], type=pa.date32())
        elif nao_nulos and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in nao_nulos):
            colunas[i] = pa.array([float(v) if v not in (None, "") else None for v in valores],
                                  type=pa.float64())
        else:
            mistos = [v for v in nao_nulos if not isinstance(v, str)]
            if mistos and tipos.get(i) not in (None, "livre"):
                log.warning("coluna %s com tipos misturados: %d valores não-texto viram texto", i, len(mistos))
            colunas[i] = pa.array([None if v in (None, "") else str(v) for v in valores], type=pa.string())
    return pa.table(colunas)


# ---------------------------------------------------------------------------
# v5: do xlsx para o estado
# ---------------------------------------------------------------------------
def importar_v5(xlsx: str, pasta_da_serie: str) -> Estado:
    """Lê a v5 inteira uma vez. Daqui em diante a série só lê estado."""
    import openpyxl

    inicio = time.time()
    livro = openpyxl.load_workbook(xlsx, read_only=True)
    dados = livro["Dados"]
    titulos = {"linhas": []}
    colunas: list[dict] = []
    linhas: list[dict] = []
    faixa_de = {}
    for ini, fim, nome in FAIXAS:
        for j in range(ini, fim):
            faixa_de[j] = nome
    for r, valores in enumerate(dados.iter_rows(values_only=True)):
        if r < LINHA_FAIXAS:
            for j, v in enumerate(valores or ()):
                if v not in (None, ""):
                    titulos["linhas"].append((r, j, v if not hasattr(v, "year") else str(v)))
            continue
        if r == LINHA_FAIXAS:
            continue
        if r == LINHA_TITULOS:
            nomes = [v for v in valores if v is not None]
            if list(nomes) != list(CAB_DADOS):
                raise SystemExit("os títulos da aba Dados não são os da v5 — não é a planilha esperada")
            colunas = [{"id": f"c{j:02d}", "titulo": t, "faixa": faixa_de[j], "versao": ""}
                       for j, t in enumerate(CAB_DADOS)]
            continue
        if not valores or all(v is None for v in valores):
            continue
        linha = {f"c{j:02d}": (valores[j] if j < len(valores) else None) for j in range(len(CAB_DADOS))}
        linha.update({"_cor": "", "_bloco": 0, "_seq": len(linhas)})
        linhas.append(linha)
    titulos["titulo"] = next((t for (r, j, t) in titulos["linhas"] if r == 0 and j == 0), "")
    log.info("aba Dados da v5: %d linhas (%.0fs)", len(linhas), time.time() - inicio)

    abas = []
    leia_me = ""
    for nome in livro.sheetnames:
        if nome == "Dados":
            continue
        ws = livro[nome]
        todas = [list(r) for r in ws.iter_rows(values_only=True)]
        if nome == "Leia-me":
            leia_me = "\n".join("" if not r or r[0] is None else str(r[0]) for r in todas)
            continue
        cabecalho = [c for c in (todas[0] if todas else []) if c is not None]
        corpo = [r[:len(cabecalho)] + [None] * (len(cabecalho) - len(r)) for r in todas[1:]
                 if r and any(v is not None for v in r)]
        abas.append({"nome": nome, "cabecalho": cabecalho, "linhas": corpo,
                     "amarelas": AMARELAS.get(nome, set()), "versao": ""})
        log.info("aba %s: %d linhas", nome, len(corpo))
    estado = Estado("v5", colunas, linhas, abas, titulos,
                    [{"versao": "v5", "data": time.strftime("%d/%m/%Y",
                                                           time.localtime(os.path.getmtime(xlsx))),
                      "texto": leia_me}])
    estado.gravar(pasta_da_serie)
    return estado


# ---------------------------------------------------------------------------
# estado → xlsx
# ---------------------------------------------------------------------------
def gravar_xlsx(estado: Estado, saida: str, rascunho: str | None = None) -> str:
    """A planilha da versão, no leiaute da v5, com as cores de origem e as colunas novas no fim."""
    inicio = time.time()
    provisorio = saida + ".tmp.xlsx"
    opcoes = {"constant_memory": True, "strings_to_formulas": False, "strings_to_urls": False}
    if rascunho:
        opcoes["tmpdir"] = rascunho
    wb = xlsxwriter.Workbook(provisorio, opcoes)
    wb.use_zip64()
    f_titulo = wb.add_format({"bold": True, "font_size": 14})
    f_nota = wb.add_format({"italic": True, "font_color": "#555555"})
    f_cab = {k: wb.add_format({"bold": True, "bg_color": v, "font_color": "white", "text_wrap": True,
                               "valign": "vcenter", "border": 1}) for k, v in COR_DA_FAIXA.items()}
    f_cab_nova = wb.add_format({"bold": True, "bg_color": COR_DA_COLUNA_NOVA, "font_color": "#1F1F1F",
                                "text_wrap": True, "valign": "vcenter", "border": 1})
    f_amarelo = wb.add_format({"bold": True, "bg_color": "#FFD966", "text_wrap": True,
                               "valign": "vcenter", "border": 1})
    numero = {"data": "dd/mm/yyyy", "quantidade": "#,##0.000", "moeda": "#,##0.00", "inteiro": None,
              "texto": None}
    formatos: dict[tuple[str, str], object] = {}

    def fmt(cor: str, tipo: str):
        if (cor, tipo) not in formatos:
            props = {}
            if numero.get(tipo):
                props["num_format"] = numero[tipo]
            if CORES_DA_LINHA.get(cor):
                props["bg_color"] = CORES_DA_LINHA[cor]
            formatos[(cor, tipo)] = wb.add_format(props) if props else None
        return formatos[(cor, tipo)]

    # ------------------------------------------------------------ Dados
    ws = wb.add_worksheet("Dados")
    rotulo = f"{estado.titulos.get('titulo') or 'CAT 42 - Consolidado por filial e produto'}"
    for (r, j, texto) in estado.titulos["linhas"]:
        if r == 0 and j == 0:
            ws.write(0, 0, f"{rotulo} — {estado.versao}", f_titulo)
        elif r == 8 and j == 1:
            ws.write(8, 1, time.strftime("%d/%m/%Y %H:%M"), f_nota)
        else:
            ws.write(r, j, texto, f_nota)
    ws.set_row(LINHA_FAIXAS, 18)
    ws.set_row(LINHA_TITULOS, 64)
    # no modo de memória constante a linha é gravada quando se passa para a próxima: as faixas inteiras primeiro
    for j, c in enumerate(estado.colunas):
        ws.write(LINHA_FAIXAS, j, c["faixa"], f_cab_nova if c.get("versao") else f_cab[c["faixa"]])
    tipos = []
    for j, c in enumerate(estado.colunas):
        nova = bool(c.get("versao"))
        amarela = c["titulo"].endswith("(preencher)")
        ws.write(LINHA_TITULOS, j, c["titulo"],
                 f_amarelo if amarela else (f_cab_nova if nova else f_cab[c["faixa"]]))
        ws.set_column(j, j, 46 if "DESCRI" in c["titulo"].upper() else (19 if j > 16 else 23))
        tipos.append(tipo_da_coluna(c["titulo"]))
    ws.freeze_panes(PRIMEIRA_LINHA, 2)
    ids = [c["id"] for c in estado.colunas]
    linha = PRIMEIRA_LINHA
    for r in estado.linhas:
        if linha >= LIMITE_EXCEL:
            raise SystemExit(f"a aba Dados passou do limite do Excel em {linha} linhas")
        cor = r.get("_cor") or ""
        if CORES_DA_LINHA.get(cor):
            ws.set_row(linha, None, fmt(cor, "texto"))
        for j, i in enumerate(ids):
            v = r.get(i)
            if v is None or v == "":
                continue
            if hasattr(v, "year"):
                ws.write_datetime(linha, j, v, fmt(cor, "data"))
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                tipo = tipos[j] if tipos[j] in ("quantidade", "inteiro") else "moeda"
                if tipo == "moeda" and float(v).is_integer() and tipos[j] == "inteiro":
                    tipo = "inteiro"
                ws.write_number(linha, j, v, fmt(cor, tipo))
            else:
                ws.write_string(linha, j, str(v), fmt(cor, "texto"))
        linha += 1
    log.info("aba Dados: %d linhas", linha - PRIMEIRA_LINHA)

    # ------------------------------------------------------- outras abas
    for aba in estado.abas:
        ws = wb.add_worksheet(aba["nome"][:31])
        ws.set_row(0, 46)
        novas = aba.get("novas") or {}
        for j, nome in enumerate(aba["cabecalho"]):
            nova = bool(aba.get("versao")) or j in novas
            formato = f_amarelo if j in (aba.get("amarelas") or set()) else (
                f_cab_nova if nova else f_cab["Filial"])
            ws.write(0, j, nome, formato)
            ws.set_column(j, j, 46 if "DESCRI" in str(nome).upper() else 17)
        ws.freeze_panes(1, 2)
        for r, valores in enumerate(aba["linhas"], start=1):
            if r >= LIMITE_EXCEL:
                raise SystemExit(f"a aba {aba['nome']} passou do limite do Excel")
            for j, v in enumerate(valores):
                if v is None or v == "":
                    continue
                if hasattr(v, "year"):
                    ws.write_datetime(r, j, v, fmt("", "data"))
                elif isinstance(v, (int, float)) and not isinstance(v, bool):
                    titulo = str(aba["cabecalho"][j]) if j < len(aba["cabecalho"]) else ""
                    t = tipo_da_coluna(titulo)
                    ws.write_number(r, j, v, fmt("", "quantidade" if t == "quantidade" else
                                                 ("inteiro" if float(v).is_integer() else "moeda")))
                else:
                    ws.write_string(r, j, str(v))

    # ----------------------------------------------------------- Leia-me
    ws = wb.add_worksheet("Leia-me")
    ws.set_column(0, 0, 155)
    f_versao = wb.add_format({"bold": True, "font_size": 12})
    r = 0
    for k, camada in enumerate(estado.leia_me):
        if camada["versao"] == "v5":
            cabeca = "LEIA-ME DA v5 (a base da série)"
        elif k == 0:
            cabeca = f"NESTA VERSÃO ({camada['versao']}, {camada['data']})"
        else:
            cabeca = f"VERSÃO ANTERIOR ({camada['versao']}, {camada['data']})"
        ws.write(r, 0, cabeca, f_versao)
        r += 1
        for texto in camada["texto"].split("\n"):
            ws.write_string(r, 0, texto)
            r += 1
        r += 1
    wb.close()
    os.replace(provisorio, saida)
    log.info("planilha %s gravada: %s (%.1f MB, %.0fs)", estado.versao, saida,
             os.path.getsize(saida) / 1e6, time.time() - inicio)
    return saida


# ---------------------------------------------------------------------------
# validação contra a anterior
# ---------------------------------------------------------------------------
def comparar(anterior: Estado, nova: Estado) -> dict:
    """O que mudou de uma versão para a outra, pela chave filial + código.

    Devolve as chaves que entraram e saíram, e, para as que ficaram, quantas
    linhas mudaram em cada coluna (pelo título) — é a prova de que nada mudou
    fora do pretendido.
    """
    a = {_chave(r): r for r in anterior.linhas}
    b = {_chave(r): r for r in nova.linhas}
    if len(a) != len(anterior.linhas) or len(b) != len(nova.linhas):
        log.error("chave filial+código repetida: %d/%d na anterior, %d/%d na nova",
                  len(anterior.linhas) - len(a), len(anterior.linhas), len(nova.linhas) - len(b),
                  len(nova.linhas))
    titulo_de = {c["id"]: c["titulo"] for c in nova.colunas}
    ids_comuns = [c["id"] for c in anterior.colunas if c["id"] in titulo_de]
    novas_colunas = [c["titulo"] for c in nova.colunas if c["id"] not in {x["id"] for x in anterior.colunas}]
    mudou_coluna: dict[str, int] = {}
    linhas_mudadas = set()
    cor_mudou = 0
    for k in a.keys() & b.keys():
        ra, rb = a[k], b[k]
        for i in ids_comuns:
            if _normal(ra.get(i)) != _normal(rb.get(i)):
                mudou_coluna[titulo_de[i]] = mudou_coluna.get(titulo_de[i], 0) + 1
                linhas_mudadas.add(k)
        if (ra.get("_cor") or "") != (rb.get("_cor") or ""):
            cor_mudou += 1
    relatorio = {
        "anterior": anterior.versao, "nova": nova.versao,
        "linhas_anterior": len(anterior.linhas), "linhas_nova": len(nova.linhas),
        "entraram": len(b.keys() - a.keys()), "sairam": len(a.keys() - b.keys()),
        "linhas_que_mudaram": len(linhas_mudadas), "cor_mudou": cor_mudou,
        "colunas_que_mudaram": dict(sorted(mudou_coluna.items(), key=lambda x: -x[1])),
        "colunas_novas": novas_colunas,
        "abas": {x["nome"]: len(x["linhas"]) for x in nova.abas},
        "abas_anterior": {x["nome"]: len(x["linhas"]) for x in anterior.abas},
    }
    relatorio["_chaves_mudadas"] = sorted(linhas_mudadas)
    relatorio["_entraram"] = sorted(b.keys() - a.keys())
    relatorio["_sairam"] = sorted(a.keys() - b.keys())
    return relatorio


def _normal(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, dt.datetime):
        return v.date()
    if v == "":
        return None
    return v


def gravar_validacao(pasta_da_serie: str, relatorio: dict) -> str:
    caminho = os.path.join(pasta_da_serie, f"validacao_{relatorio['nova']}_contra_{relatorio['anterior']}.json")
    publico = {k: v for k, v in relatorio.items() if not k.startswith("_")}
    publico["amostra_chaves_mudadas"] = relatorio["_chaves_mudadas"][:20]
    with open(caminho, "w", encoding="utf-8") as f:
        json.dump(publico, f, ensure_ascii=False, indent=1, default=str)
    log.info("validação %s × %s: %s", relatorio["nova"], relatorio["anterior"],
             json.dumps({k: v for k, v in publico.items() if k != "amostra_chaves_mudadas"},
                        ensure_ascii=False, default=str))
    return caminho


# ---------------------------------------------------------------------------
def principal(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        stream=sys.stdout)
    if not argv:
        print(__doc__)
        return 2
    comando, resto = argv[0], argv[1:]
    if comando == "importar":
        importar_v5(resto[0], resto[1])
    elif comando == "gravar":
        gravar_xlsx(Estado.ler(resto[0], resto[1]), resto[2])
    elif comando == "validar":
        gravar_validacao(resto[0], comparar(Estado.ler(resto[0], resto[1]), Estado.ler(resto[0], resto[2])))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(principal(sys.argv[1:]))
