"""Entrada sem saída: vendas do mesmo código, na mesma filial, em outros anos (CAT 42 transmitida).

O contrário de `tools/saida_sem_entrada_outros_anos.py`. Os itens "entrada sem
saída" do de-para (filial + código que entrou na base e não vendeu no período
de venda) muitas vezes venderam o mesmo código fora dele — tipicamente a compra
de out-dez/2025 que saiu ainda em 2025, antes do período de venda da base.

A EFD não serve para achar essa venda: o cupom (CF-e SAT, C800) e a NFC-e não
trazem o item. A fonte é a CAT 42 que o próprio cliente transmitiu
(`CAT5_SP_<CNPJ>_<MM>_<AAAA>.txt`, dentro de zips, às vezes zip dentro de zip):
o registro 1100 com IND_OPER = 1 é a saída por item e por documento, com
código, CFOP, data e quantidade — sem o valor da venda. O 0200 do mesmo arquivo
dá a descrição, o NCM e a unidade da época; o 1050 dá o saldo do mês.

Mesmo leiaute da planilha da saída sem entrada (abas Descrição aproximada,
Descrição divergente e Leia-me, coluna F "VALIDAÇÃO" vazia), com os blocos
trocados: primeiro a venda em outros anos, depois a compra da base.

Uso:
    entrada_sem_saida_outros_anos.py <pasta de saída> --depara <série> --versao vNN
        --cat42 <zip ou pasta> [--cat42 ...] [--execucao <pasta da execução base>]
        [--inventario AAAA-MM-DD ...] [--origem <pasta das EFD> ...]
        [--saldo-cat42 AAAA-MM] [--periodo-entrada "out/2025 a ago/2026"]
        [--periodo-venda "jan-ago/2026"] [--processos 6]
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import time
import zipfile
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import xlsxwriter

from cat.log import configurar, obter_log
from tools import saida_sem_entrada_outros_anos as base

log = obter_log(__name__)

SITUACAO_ALVO = "só entrada na base"
DEVOLUCOES_DE_COMPRA = ("5201", "5202", "5410", "5411", "6201", "6202", "6410", "6411")
NOME = "Entrada sem saída - vendas do mesmo código em outros anos ({versao}).xlsx"
T_ENTRADA = {
    "descricao": "DESCRIÇÃO NA ENTRADA (como veio na nota de compra)",
    "ncm": "ENTRADA - NCM", "cfops": "ENTRADA - CFOPs", "qtd": "ENTRADA - Quantidade",
    "unid": "ENTRADA - Unidade", "valor": "ENTRADA - Valor Total", "custo": "ENTRADA - Valor Unitário Médio",
    "dmin": "ENTRADA - Data Mínima", "dmax": "ENTRADA - Data Máxima", "cst": "ENTRADA - CST ICMS / CSOSN",
}
_NOME_CAT = re.compile(r"CAT5_SP_(\d{14})_(\d{1,2})_(\d{4})\.txt$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# leitura da CAT 42 transmitida
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Membro:
    """Um TXT da CAT 42 dentro de um zip (o zip interno já extraído para o disco)."""

    zip: str
    nome: str
    tamanho: int
    data_no_zip: str


def membros_da_cat42(fontes: list[str], pasta_extraidos: str) -> list[Membro]:
    """Os TXT `CAT5_SP_*` das fontes (zip, zip dentro de zip, ou pasta com zips)."""
    zips: list[str] = []
    for fonte in fontes:
        if os.path.isdir(fonte):
            zips += sorted(os.path.join(fonte, n) for n in os.listdir(fonte) if n.lower().endswith(".zip"))
        elif os.path.isfile(fonte):
            zips.append(fonte)
        else:
            raise SystemExit(f"fonte da CAT 42 não encontrada: {fonte}")
    membros: list[Membro] = []
    pendentes = list(zips)
    while pendentes:
        caminho = pendentes.pop(0)
        with zipfile.ZipFile(caminho) as z:
            for info in z.infolist():
                if info.is_dir():
                    continue
                nome = info.filename
                if nome.lower().endswith(".zip"):
                    os.makedirs(pasta_extraidos, exist_ok=True)
                    destino = os.path.join(pasta_extraidos, os.path.basename(nome))
                    if not (os.path.isfile(destino) and os.path.getsize(destino) == info.file_size):
                        log.info("extraindo zip interno", extra={"zip": os.path.basename(caminho), "interno": nome,
                                                                 "mb": round(info.file_size / 1e6, 1)})
                        with z.open(info) as origem, open(destino + ".tmp", "wb") as saida:
                            while bloco := origem.read(16 * 1024 * 1024):
                                saida.write(bloco)
                        os.replace(destino + ".tmp", destino)
                    pendentes.append(destino)
                elif _NOME_CAT.search(nome):
                    membros.append(Membro(caminho.replace("\\", "/"), nome, info.file_size,
                                          "%04d-%02d-%02d %02d:%02d:%02d" % info.date_time))
    log.info("TXT da CAT 42 achados", extra={"zips": len(zips), "txt": len(membros),
                                             "gb": round(sum(m.tamanho for m in membros) / 1e9, 2)})
    return membros


_ALVO: dict[bytes, set[bytes]] = {}


def _iniciar(alvo: dict[str, list[str]]) -> None:
    configurar()
    _ALVO.clear()
    _ALVO.update({c.encode(): {x.encode("cp1252", "replace") for x in v} for c, v in alvo.items()})


def _num(texto: bytes) -> float:
    try:
        return float(texto.replace(b",", b".")) if texto.strip() else 0.0
    except ValueError:
        return 0.0


def ler_txt(membro: Membro) -> dict:
    """Lê um TXT da CAT 42: o 0000, e o 1100 de saída, o 0200 e o 1050 dos códigos-alvo da filial."""
    inicio = time.time()
    cnpj = comp = cod_fin = ""
    codigos: set[bytes] = set()
    saidas: dict[tuple[bytes, bytes, bytes], list] = {}
    cadastro: dict[bytes, list[bytes]] = {}
    saldos: dict[bytes, tuple[float, float]] = {}
    linhas_1100 = saidas_1100 = 0
    with zipfile.ZipFile(membro.zip) as z, z.open(membro.nome) as f:
        for linha in f:
            reg = linha[:5]
            if reg == b"1100|":
                linhas_1100 += 1
                p = linha.split(b"|", 9)
                if len(p) < 8 or p[4] != b"1":
                    continue
                saidas_1100 += 1
                if p[5] not in codigos:
                    continue
                chave = (p[5], p[2], p[6])                      # código, data, CFOP
                acc = saidas.get(chave)
                if acc is None:
                    saidas[chave] = acc = [0.0, set()]
                acc[0] += _num(p[7])
                acc[1].add(p[1])
            elif reg == b"0200|":
                p = linha.rstrip(b"\r\n").split(b"|")
                if len(p) > 5 and p[1] in codigos:
                    cadastro[p[1]] = p[2:6]                     # descrição, EAN, unidade, NCM
            elif reg == b"1050|":
                p = linha.rstrip(b"\r\n").split(b"|")
                if len(p) > 4 and p[1] in codigos:
                    saldos[p[1]] = (_num(p[2]), _num(p[4]))
            elif reg == b"0000|":
                p = linha.rstrip(b"\r\n").split(b"|")
                comp_bruta = p[1].decode() if len(p) > 1 else ""
                cnpj = p[3].decode() if len(p) > 3 else ""
                cod_fin = p[7].decode() if len(p) > 7 else ""
                comp = f"{comp_bruta[2:]}-{comp_bruta[:2]}" if len(comp_bruta) == 6 else ""
                codigos = _ALVO.get(cnpj.encode(), set())
    if not cnpj:
        m = _NOME_CAT.search(membro.nome)
        if m:
            cnpj, comp = m.group(1), f"{m.group(3)}-{int(m.group(2)):02d}"

    def txt(b: bytes) -> str:
        return b.decode("cp1252", "replace").strip()

    return {
        "membro": asdict(membro), "cnpj": cnpj, "competencia": comp, "cod_fin": cod_fin,
        "linhas_1100": linhas_1100, "saidas_1100": saidas_1100, "segundos": round(time.time() - inicio, 2),
        "saidas": [(txt(c), txt(d), txt(cf), q, len(ch)) for (c, d, cf), (q, ch) in saidas.items()],
        "cadastro": [(txt(c), *(txt(x) for x in v)) for c, v in cadastro.items()],
        "saldos": [(txt(c), a, b) for c, (a, b) in saldos.items()],
    }


def _assinatura(membros: list[Membro], alvo: dict[str, list[str]]) -> str:
    h = hashlib.sha1()
    for m in sorted(membros, key=lambda x: (x.zip, x.nome)):
        h.update(f"{m.zip}|{m.nome}|{m.tamanho}|{m.data_no_zip}\n".encode())
    for c in sorted(alvo):
        h.update(f"{c}:{','.join(sorted(alvo[c]))}\n".encode())
    return h.hexdigest()


def ler_cat42(membros: list[Membro], alvo: dict[str, list[str]], trabalho: str, processos: int) -> dict:
    """Lê todos os TXT (em paralelo) e grava três parquets no trabalho; reaproveita se nada mudou."""
    os.makedirs(trabalho, exist_ok=True)
    controle = os.path.join(trabalho, "cat42_leitura.json")
    assinatura = _assinatura(membros, alvo)
    if os.path.isfile(controle):
        with open(controle, encoding="utf-8") as f:
            antigo = json.load(f)
        if antigo.get("assinatura") == assinatura and all(
                os.path.isfile(os.path.join(trabalho, f"cat42_{t}.parquet")) for t in ("saidas", "cadastro", "saldos")):
            log.info("leitura da CAT 42 reaproveitada", extra={"controle": controle})
            return antigo
    lidos: list[dict] = []
    falhas: list[dict] = []
    inicio = time.time()
    total_mb = sum(m.tamanho for m in membros) / 1e6
    feito_mb = 0.0
    executor = (ThreadPoolExecutor(max_workers=1) if processos <= 1 else
                ProcessPoolExecutor(max_workers=processos, initializer=_iniciar, initargs=(alvo,)))
    if processos <= 1:
        _iniciar(alvo)
    with executor:
        futuros = {executor.submit(ler_txt, m): m for m in sorted(membros, key=lambda x: -x.tamanho)}
        for n, futuro in enumerate(as_completed(futuros), start=1):
            m = futuros[futuro]
            feito_mb += m.tamanho / 1e6
            try:
                lidos.append(futuro.result())
            except Exception as erro:  # noqa: BLE001 — um TXT ruim não derruba os outros; vai para o controle
                log.error("TXT da CAT 42 não lido", extra={"zip": m.zip, "membro": m.nome, "erro": repr(erro)})
                falhas.append({"zip": m.zip, "membro": m.nome, "erro": repr(erro)})
                continue
            if n % 50 == 0 or n == len(futuros):
                passou = time.time() - inicio
                log.info("CAT 42 em leitura", extra={"n": n, "de": len(futuros), "mb_por_s": round(feito_mb / passou, 1),
                                                     "faltam_min": round((total_mb - feito_mb) / max(feito_mb, 1)
                                                                         * passou / 60, 1)})
    # um arquivo por filial e mês: o de COD_FIN maior (retificação) e, no empate, o mais novo no zip
    escolhidos: dict[tuple[str, str], dict] = {}
    descartados = []
    for r in lidos:
        chave = (r["cnpj"], r["competencia"])
        atual = escolhidos.get(chave)
        if atual is None or (r["cod_fin"], r["membro"]["data_no_zip"]) > (atual["cod_fin"], atual["membro"]["data_no_zip"]):
            if atual is not None:
                descartados.append(atual["membro"]["nome"])
            escolhidos[chave] = r
        else:
            descartados.append(r["membro"]["nome"])
    s, c, sd = defaultdict(list), defaultdict(list), defaultdict(list)
    for (cnpj, comp), r in escolhidos.items():
        for cod, data, cfop, q, ndocs in r["saidas"]:
            for k, v in zip(("cnpj", "competencia", "cod", "data", "cfop", "qtd", "documentos"),
                            (cnpj, comp, cod, data, cfop, q, ndocs)):
                s[k].append(v)
        for cod, descr, ean, unid, ncm in r["cadastro"]:
            for k, v in zip(("cnpj", "competencia", "cod", "descricao", "ean", "unidade", "ncm"),
                            (cnpj, comp, cod, descr, ean, unid, ncm)):
                c[k].append(v)
        for cod, ini, fim in r["saldos"]:
            for k, v in zip(("cnpj", "competencia", "cod", "qtd_ini", "qtd_fim"), (cnpj, comp, cod, ini, fim)):
                sd[k].append(v)
    esquemas = {
        "saidas": pa.schema([("cnpj", pa.string()), ("competencia", pa.string()), ("cod", pa.string()),
                             ("data", pa.string()), ("cfop", pa.string()), ("qtd", pa.float64()),
                             ("documentos", pa.int64())]),
        "cadastro": pa.schema([(k, pa.string()) for k in ("cnpj", "competencia", "cod", "descricao", "ean",
                                                          "unidade", "ncm")]),
        "saldos": pa.schema([("cnpj", pa.string()), ("competencia", pa.string()), ("cod", pa.string()),
                             ("qtd_ini", pa.float64()), ("qtd_fim", pa.float64())]),
    }
    for nome, dados in (("saidas", s), ("cadastro", c), ("saldos", sd)):
        pq.write_table(pa.table({k: dados.get(k, []) for k in esquemas[nome].names}, schema=esquemas[nome]),
                       os.path.join(trabalho, f"cat42_{nome}.parquet"))
    por_ano: dict[str, set] = defaultdict(set)
    for cnpj, comp in escolhidos:
        por_ano[comp[:4]].add(cnpj)
    comps = sorted(comp for _, comp in escolhidos if comp)
    resumo = {
        "assinatura": assinatura, "txt_lidos": len(lidos), "falhas": falhas, "descartados": descartados,
        "arquivos": len(escolhidos), "de": comps[0] if comps else None, "ate": comps[-1] if comps else None,
        "filiais_por_ano": {a: len(v) for a, v in sorted(por_ano.items())},
        "linhas_1100": sum(r["linhas_1100"] for r in escolhidos.values()),
        "saidas_1100": sum(r["saidas_1100"] for r in escolhidos.values()),
        "minutos": round((time.time() - inicio) / 60, 1),
    }
    with open(controle, "w", encoding="utf-8") as f:
        json.dump(resumo, f, ensure_ascii=False, indent=1)
    log.info("CAT 42 lida", extra={k: v for k, v in resumo.items() if k not in ("descartados", "assinatura")})
    return resumo


# ---------------------------------------------------------------------------
# agregação e planilha
# ---------------------------------------------------------------------------
def vendas_em_outros_anos(trabalho: str, itens: list[dict]) -> list[dict]:
    """As saídas da CAT 42 de cada filial + código + descrição da época, menos a devolução de compra."""
    con = duckdb.connect()
    con.execute("CREATE TABLE item (cnpj VARCHAR, cod VARCHAR, dmin DATE)")
    con.executemany("INSERT INTO item VALUES (?, ?, ?)",
                    [(i["cnpj"], i["cod"], i["dmin"] if isinstance(i["dmin"], dt.date) else None) for i in itens])
    s = os.path.join(trabalho, "cat42_saidas.parquet").replace("\\", "/")
    c = os.path.join(trabalho, "cat42_cadastro.parquet").replace("\\", "/")
    linhas = con.execute(f"""
        WITH v AS (
            SELECT s.cnpj, s.cod, s.competencia, s.cfop, s.qtd, s.documentos,
                   TRY_STRPTIME(s.data, '%d%m%Y')::DATE AS data,
                   c.descricao, c.ncm, c.unidade,
                   upper(trim(regexp_replace(coalesce(c.descricao, ''), '\\s+', ' ', 'g'))) AS chave
            FROM read_parquet('{s}') s
            LEFT JOIN read_parquet('{c}') c USING (cnpj, competencia, cod)
            WHERE s.cfop NOT IN {DEVOLUCOES_DE_COMPRA})
        SELECT v.cnpj, v.cod, v.chave,
               arg_max(v.descricao, v.qtd) AS descr,
               arg_max(v.ncm, v.data) AS ncm,
               string_agg(DISTINCT v.cfop, ', ' ORDER BY v.cfop) AS cfops,
               string_agg(DISTINCT substr(v.competencia, 1, 4), ', ' ORDER BY substr(v.competencia, 1, 4)) AS anos,
               min(v.data) AS primeira, max(v.data) AS ultima, sum(v.documentos) AS documentos,
               sum(v.qtd) AS qtd, string_agg(DISTINCT v.unidade, ', ' ORDER BY v.unidade) AS unid,
               sum(v.qtd) FILTER (WHERE i.dmin IS NOT NULL AND v.data >= i.dmin) AS qtd_depois
        FROM v JOIN item i USING (cnpj, cod)
        GROUP BY v.cnpj, v.cod, v.chave""").fetchall()
    nomes = ("cnpj", "cod", "chave", "descr", "ncm", "cfops", "anos", "primeira", "ultima", "documentos", "qtd",
             "unid", "qtd_depois")
    con.close()
    vendas = [dict(zip(nomes, r)) for r in linhas]
    log.info("vendas em outros anos apuradas", extra={"grupos": len(vendas),
                                                      "itens": len({(v["cnpj"], v["cod"]) for v in vendas})})
    return vendas


def saldos_da_cat42(trabalho: str, competencia: str | None) -> dict[tuple[str, str], float]:
    if not competencia:
        return {}
    t = pq.read_table(os.path.join(trabalho, "cat42_saldos.parquet")).to_pylist()
    return {(r["cnpj"], r["cod"]): r["qtd_fim"] for r in t if r["competencia"] == competencia}


def cabecalho(versao: str, datas: list[dt.date], saldo: str | None) -> list[str]:
    d1, d2 = (list(datas) + [None, None])[:2]
    return [
        "CNPJ da filial", "Filial", "COD_ITEM", f"Situação na {versao}", "EAN (cadastro)", "VALIDAÇÃO",
        "Descrição da venda (0200 da CAT 42 transmitida)", "NCM da venda (0200 da CAT 42)", "CFOPs da venda",
        "Anos", "1ª saída", "Última saída", "Nº documentos", "Qtd vendida", "Unid. da venda (0200 da CAT 42)",
        "Qtd vendida depois da 1ª entrada da base",
        f"Descrição de entrada (coluna D da {versao})", "Descrição no cadastro 0200 de 2026", "NCM de entrada",
        "CFOPs de entrada", "Qtd comprada (base)", "Unid. de entrada", "VALOR DE COMPRA (R$)",
        "Custo médio unit. (R$)", "1ª entrada (base)", "Última entrada (base)", "CST ICMS da entrada",
        "Semelhança da descrição", "Texto de compra mais parecido", "NCM igual?", "Medidas (números da descrição)",
        "Por que caiu nesta aba",
        f"Bloco H {d1:%d/%m/%Y} (qtd)" if d1 else "Bloco H (qtd)",
        f"Bloco H {d2:%d/%m/%Y} (qtd)" if d2 else "Bloco H (qtd) ",
        f"Saldo final da CAT 42 de {base._rotulo_mes(saldo)} (qtd)" if saldo else "Saldo final da CAT 42 (qtd)",
    ]


GRUPOS = [("#D9D9D9", 0, 4), ("#FFFF00", 5, 5), ("#FCE4D6", 6, 15), ("#E2EFDA", 16, 26), ("#DDEBF7", 27, 34)]
LARGURAS = [16.7, 26.7, 10.7, 28.7, 15.7, 12.1, 40.7, 12.7, 14.7, 14.7, 11.7, 11.7, 10.7, 12.7, 9.7, 14.7,
            40.7, 34.7, 11.7, 12.7, 12.7, 9.7, 14.7, 11.7, 11.7, 11.7, 12.7, 10.7, 34.7, 10.7, 11.7, 34.7,
            11.7, 11.7, 13.7]
FORMATOS = {10: 14, 11: 14, 13: "#,##0.000", 15: "#,##0.000", 20: "#,##0.000", 22: "#,##0.00", 23: "#,##0.00",
            24: 14, 25: 14, 27: "0%", 32: "#,##0.000", 33: "#,##0.000", 34: "#,##0.000"}


def _data(valor):
    return valor if isinstance(valor, (dt.date, dt.datetime)) else None


def montar_linhas(itens: list[dict], textos: dict, cadastro: dict, vendas: list[dict], fantasia: dict,
                  inventario: dict, datas: list[dt.date], saldos: dict) -> tuple[list[list], list[list], dict]:
    por_item = {(it["cnpj"], it["cod"]): it for it in itens}
    aproximadas, divergentes = [], []
    itens_a, itens_d = set(), set()
    for v in vendas:
        chave = (v["cnpj"], v["cod"])
        it = por_item[chave]
        cad = cadastro.get(chave)
        t = base.triar(v["descr"] or "", textos.get(chave, []) + ([cad] if cad else []), v["ncm"], it["ncm"])
        linha = [
            v["cnpj"], fantasia.get(v["cnpj"], ""), v["cod"], it["situacao"], it["ean"], None,
            v["descr"], v["ncm"], v["cfops"], v["anos"], v["primeira"], v["ultima"], v["documentos"], v["qtd"],
            v["unid"], v["qtd_depois"],
            it["descricao"], cad, it["ncm"], it["cfops"], it["qtd"], it["unid"], it["valor"], it["custo"],
            _data(it["dmin"]), _data(it["dmax"]), it["cst"],
            t["semelhanca"], t["texto"], t["ncm_igual"], t["medidas"], t["motivo"],
            *[inventario.get((v["cnpj"], d, v["cod"])) for d in datas[:2]],
        ]
        linha += [None] * (34 - len(linha))
        linha.append(saldos.get(chave))
        (aproximadas if t["aproximada"] else divergentes).append(linha)
        (itens_a if t["aproximada"] else itens_d).add(chave)

    def ordem(r):
        return (r[0], -(r[22] or 0), r[2], -(r[13] or 0))

    aproximadas.sort(key=ordem)
    divergentes.sort(key=ordem)

    def compra(chaves):
        return round(sum(por_item[c]["valor"] or 0 for c in chaves), 2)

    def depois(linhas):
        return round(sum(r[15] or 0 for r in linhas), 3)

    com_venda = itens_a | itens_d
    totais = {
        "itens_alvo": len(itens),
        "aproximada": {"linhas": len(aproximadas), "itens": len(itens_a), "qtd_vendida": round(sum(r[13] or 0 for r in aproximadas), 3),
                       "qtd_depois_da_compra": depois(aproximadas), "compra": compra(itens_a)},
        "divergente": {"linhas": len(divergentes), "itens": len(itens_d), "qtd_vendida": round(sum(r[13] or 0 for r in divergentes), 3),
                       "qtd_depois_da_compra": depois(divergentes), "compra": compra(itens_d)},
        "nas_duas": len(itens_a & itens_d),
        "itens_com_venda_depois_da_compra": len({(r[0], r[2]) for r in aproximadas if r[15]}),
        "sem_venda_em_outros_anos": len(set(por_item) - com_venda),
        "compra_sem_venda_em_outros_anos": compra(set(por_item) - com_venda),
        "maiores_sem_venda": [
            [fantasia.get(c[0], c[0]), c[1], por_item[c]["descricao"], por_item[c]["cfops"],
             round(por_item[c]["valor"] or 0, 2)]
            for c in sorted(set(por_item) - com_venda, key=lambda c: -(por_item[c]["valor"] or 0))[:5]],
    }
    return aproximadas, divergentes, totais


def leia_me(versao: str, totais: dict, leitura: dict, periodo_entrada: str, periodo_venda: str,
            datas: list[dt.date], saldo: str | None, achados: dict, zerados: list[str], nomes: dict,
            abertura: str | None) -> list[tuple[str, bool]]:
    a, d = totais["aproximada"], totais["divergente"]
    m = base._milhar
    de = base._rotulo_mes(leitura["de"]) if leitura.get("de") else "—"
    ate = base._rotulo_mes(leitura["ate"]) if leitura.get("ate") else "—"
    por_ano = ", ".join(f"{ano}: {n}" for ano, n in leitura.get("filiais_por_ano", {}).items())
    texto = [
        (f"O QUE É (gerado em {time.strftime('%d/%m/%Y %H:%M')})", True),
        (f"  Os itens 'entrada sem saída' da {versao} ({m(totais['itens_alvo'])} filial + código) entraram na base "
         f"({periodo_entrada}) e não têm venda em {periodo_venda}.", False),
        (f"  Aqui estão as saídas do MESMO código, na MESMA filial, na CAT 42 que o cliente transmitiu: {de} a {ate}.",
         False),
        ("  Fonte: registro 1100 de saída (IND_OPER = 1) dos arquivos CAT5_SP transmitidos — "
         f"{m(leitura['arquivos'])} arquivos (filial x mês); filiais por ano: {por_ano}.", False),
        ("  A EFD não serve aqui: o cupom (CF-e SAT, C800) e a NFC-e não trazem o item.", False),
        ("  A CAT 42 não traz o valor da venda: a planilha mostra a quantidade. Devolução de compra (CFOP "
         f"{'/'.join(DEVOLUCOES_DE_COMPRA)}) ficou fora: não é venda.", False),
        ("", False),
        ("  Uma linha por filial + código + descrição da venda (0200 do arquivo CAT 42 do mês). Um item que saiu com dois "
         "textos diferentes aparece em duas linhas (e pode", False),
        ("  estar nas duas abas). As colunas de COMPRA se repetem em cada linha do item — para somar a compra, conte "
         "cada filial + código uma vez.", False),
        ("  A coluna F (VALIDAÇÃO) vem vazia, para a conferência.", False),
        ("  'Qtd vendida depois da 1ª entrada da base' = saídas a partir da data da 1ª compra da base (coluna '1ª "
         "entrada'). Quando ela existe, a compra", False),
        (f"  já começou a sair antes do período de venda da base ({periodo_venda}) — por isso não aparece como venda "
         "no de-para.", False),
        ("  'Descrição no cadastro 0200 de 2026' é o 0200 da própria filial na base do de-para (vazio se a filial "
         "não tem o código no 0200).", False),
        ("", False),
        ("COMO SEPAROU", True),
        (f"  'Semelhança' compara a descrição da venda com TODOS os textos de compra do item (coluna D da {versao}, os "
         "outros textos das notas de entrada e o", False),
        ("  cadastro 0200 da base) e fica com o mais parecido. Abreviação conta (LING = LINGUICA, HID = HIDRATANTE, "
         "TART dentro de ANTITARTARO).", False),
        ("  APROXIMADA: (a) semelhança >= 60%, sem medida diferente e NCM no mesmo capítulo; (b) escrita diferente mas "
         "2+ palavras em comum", False),
        ("  (marca, sabor...) sem medida diferente e NCM no mesmo capítulo; ou (c) semelhança >= 45% com o MESMO NCM e "
         "a mesma 1ª palavra (aqui confira a marca).", False),
        ("  'Medida' = número com g, kg, mg, ml, l ou m (tolerância de 5%: 74,3 g = 75 g); contagem (C/10, 10 UN) não é "
         "medida, mas multiplica (8 G C/10 = 80 G).", False),
        ("  DIVERGENTE: o resto. 'Por que caiu nesta aba' diz o motivo — inclusive 'mesmo produto com OUTRA MEDIDA' "
         "(ex.: 900 ml x 500 ml).", False),
        ("  É uma triagem automática, a mesma da planilha 'Saída sem entrada - compras do mesmo código em outros anos': "
         "confira a coluna 'Semelhança' perto de 45-70%.", False),
        ("", False),
        ("TOTAIS", True),
        (f"  Aproximada: {m(a['linhas'])} linhas, {m(a['itens'])} itens | qtd vendida {base._moeda(a['qtd_vendida'])} "
         f"(depois da 1ª entrada da base: {base._moeda(a['qtd_depois_da_compra'])}) | compra desses itens na base R$ "
         f"{base._moeda(a['compra'])}", False),
        (f"  Divergente: {m(d['linhas'])} linhas, {m(d['itens'])} itens | qtd vendida {base._moeda(d['qtd_vendida'])} | "
         f"compra desses itens na base R$ {base._moeda(d['compra'])}", False),
        (f"  Itens nas duas abas (saíram com um texto parecido e outro diferente): {m(totais['nas_duas'])}", False),
        (f"  Itens da aba aproximada com venda depois da 1ª entrada da base: {m(totais['itens_com_venda_depois_da_compra'])}",
         False),
        (f"  Itens 'entrada sem saída' sem nenhuma venda do mesmo código na filial na CAT 42 transmitida: "
         f"{m(totais['sem_venda_em_outros_anos'])} (compra na base R$ {base._moeda(totais['compra_sem_venda_em_outros_anos'])}; "
         "não aparecem aqui). Os cinco de maior compra:", False),
        *[(f"    {loja} | {cod} | {descr} | CFOP {cfops} | R$ {base._moeda(valor)}", False)
          for loja, cod, descr, cfops, valor in totais["maiores_sem_venda"]],
        ("", False),
        ("PARA PESAR NA CAT", True),
        ("  Entrada sem saída não pede ressarcimento: o que importa é se a mercadoria saiu (e então a venda está em "
         "outro código ou em outro período) ou ficou no estoque.", False),
        (f"  As três últimas colunas trazem o bloco H (motivo 01) de {' e '.join(f'{x:%d/%m/%Y}' for x in datas[:2]) or '—'}"
         + (f" e o saldo final que a CAT 42 transmitida informou em {base._rotulo_mes(saldo)} (registro 1050)." if saldo
            else "."), False),
        ("  Vazio = o código não estava no inventário / no saldo da filial.", False),
    ]
    for data in datas[:2]:
        com = [k.split("|")[0] for k in achados if k.endswith(f"|{data}")]
        zer = sorted(nomes.get(c, c) for c in (k.split("|")[0] for k in zerados if k.endswith(f"|{data}")))
        texto.append((f"  Inventário de {data:%d/%m/%Y}: achado em {m(len(com))} filiais"
                      + (f", {m(len(zer))} delas com o inventário zerado (H005 sem item): " + ", ".join(zer) if zer else "")
                      + ".", False))
    if abertura:
        texto.append((f"  {abertura}", False))
    return texto


def principal(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("destino", help="pasta onde a planilha é gravada")
    parser.add_argument("--depara", required=True, help="pasta da série de de-para (com vNN/)")
    parser.add_argument("--versao", required=True)
    parser.add_argument("--cat42", action="append", required=True,
                        help="zip da CAT 42 transmitida (zip dentro de zip vale) ou pasta com os zips")
    parser.add_argument("--trabalho", help="pasta da leitura da CAT 42 (padrão: <destino>/_trabalho)")
    parser.add_argument("--execucao", help="pasta da execução base (relatorio_v5.duckdb, tabela cad)")
    parser.add_argument("--c170", help="pasta das partes do C170 de entrada (só para o nome das lojas)")
    parser.add_argument("--inventario", action="append", default=[], help="data do bloco H, AAAA-MM-DD")
    parser.add_argument("--origem", action="append", default=[], help="pasta das EFD (para o bloco H)")
    parser.add_argument("--saldo-cat42", help="AAAA-MM do saldo final (1050) a mostrar")
    parser.add_argument("--periodo-entrada", default="o período da base")
    parser.add_argument("--periodo-venda", default="o período de venda")
    parser.add_argument("--abertura", help="frase final do Leia-me sobre a abertura da Ficha 3")
    parser.add_argument("--processos", type=int, default=6)
    args = parser.parse_args(argv)
    configurar()
    inicio = time.time()
    datas = [dt.date.fromisoformat(x) for x in args.inventario]
    trabalho = args.trabalho or os.path.join(args.destino, "_trabalho")
    os.makedirs(args.destino, exist_ok=True)
    rascunho = os.path.join(trabalho, "_rascunho")
    os.makedirs(rascunho, exist_ok=True)

    itens, textos = base.itens_da_situacao(args.depara, args.versao, SITUACAO_ALVO, T_ENTRADA, "compra")
    alvo: dict[str, list[str]] = defaultdict(list)
    for it in itens:
        alvo[it["cnpj"]].append(it["cod"])
    membros = membros_da_cat42(args.cat42, os.path.join(trabalho, "zips_internos"))
    leitura = ler_cat42(membros, dict(alvo), trabalho, args.processos)
    if leitura["falhas"]:
        log.error("TXT da CAT 42 com falha: a planilha não é gravada", extra={"falhas": leitura["falhas"]})
        return 1
    cadastro = base.cadastro_da_base(args.execucao)
    fantasia = base.partes_do_c170(args.c170)[1] if args.c170 else {}
    vendas = vendas_em_outros_anos(trabalho, itens)
    saldos = saldos_da_cat42(trabalho, args.saldo_cat42)
    inventario, achados, zerados = base.inventarios(args.origem, datas)
    aproximadas, divergentes, totais = montar_linhas(itens, textos, cadastro, vendas, fantasia, inventario, datas,
                                                     saldos)
    cab = cabecalho(args.versao, datas, args.saldo_cat42)
    caminho = os.path.join(args.destino, NOME.format(versao=args.versao))
    livro = xlsxwriter.Workbook(caminho + ".tmp.xlsx", {"strings_to_numbers": False, "strings_to_formulas": False,
                                                       "strings_to_urls": False, "tmpdir": rascunho})
    base._gravar_aba(livro, "Descrição aproximada",
                     f"Vendas em outros anos do MESMO produto: o código que entrou na base ({args.periodo_entrada}) e "
                     f"não vendeu em {args.periodo_venda} já tinha saído nesta filial, com descrição parecida.",
                     cab, aproximadas, GRUPOS, LARGURAS, FORMATOS)
    base._gravar_aba(livro, "Descrição divergente",
                     "Vendas em outros anos de OUTRO produto (ou outra medida) com o mesmo código: o código foi "
                     "reaproveitado — a venda antiga não é do item comprado na base.",
                     cab, divergentes, GRUPOS, LARGURAS, FORMATOS)
    aba = livro.add_worksheet("Leia-me")
    aba.set_column(0, 0, 140.7)
    negrito = livro.add_format({"bold": True})
    for i, (linha, forte) in enumerate(leia_me(args.versao, totais, leitura, args.periodo_entrada, args.periodo_venda,
                                                datas, args.saldo_cat42, achados, zerados, fantasia, args.abertura)):
        if linha:
            aba.write_string(i, 0, linha, negrito if forte else None)
    livro.close()
    os.replace(caminho + ".tmp.xlsx", caminho)
    controle = {"gerado_em": time.strftime("%d/%m/%Y %H:%M"), "planilha": caminho, "versao": args.versao,
                "totais": totais, "cat42": {k: v for k, v in leitura.items() if k != "assinatura"},
                "inventario_achado_em": achados, "inventario_zerado": zerados,
                "minutos": round((time.time() - inicio) / 60, 1)}
    with open(os.path.join(args.destino, "_controle_entrada_sem_saida.json"), "w", encoding="utf-8") as f:
        json.dump(controle, f, ensure_ascii=False, indent=1, default=str)
    log.info("planilha gravada", extra={"arquivo": caminho, "totais": totais, "minutos": controle["minutos"]})
    return 0


if __name__ == "__main__":
    raise SystemExit(principal())
