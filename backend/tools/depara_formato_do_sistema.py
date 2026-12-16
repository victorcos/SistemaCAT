"""O de-para da planilha, com o fator conferido por CNPJ, no leiaute do relatório De-para do sistema.

O sistema já tem o leiaute em que se lê e se valida um de-para
(`cat/infraestrutura/planilhas/depara.py`): a **Entrada** num bloco, a **Saída** no
outro e **Como se ligaram** no fim, com o Fator. Aqui só se montam as linhas; as
colunas e o gerador são os do próprio sistema, para as duas planilhas nunca terem
caras diferentes.

## O que muda em relação ao relatório da tela

A tela tem uma linha por par de códigos, com o fator **entre os códigos**, porque a
unidade da nota já foi convertida pelo 0220 na extração. Aqui se confere justamente
essa conversão, então a linha é por CNPJ + código de entrada + **unidade da nota** +
código de saída, e:

    Fator = quantas unidades de venda há em UMA unidade da nota
          = fator da unidade (0220) × fator entre os dois códigos
    Qtde que entrou = quantidade da nota × Fator, já na unidade da venda

Por isso a planilha é para **validar**: o Fator dela não se grava como está na tabela
de de-para, que só quer o segundo termo da conta — o 0220 entraria duas vezes.

## Valor unitário mínimo, médio e máximo

Seis colunas a mais que o relatório da tela, três em cada bloco, pedidas por quem valida.
As da entrada são o custo por unidade **da venda** (o da nota ÷ Fator), para se comparar
com o preço da saída ao lado. Com o fator certo, mínimo e máximo andam juntos; a nota
lançada com a sigla errada puxa uma das pontas, e os Avisos dizem qual é a nota quando a
ponta foge de `LONGE_DO_MEDIO` vezes o médio. Médio é valor ÷ quantidade, como na planilha
da CAT 42 por filial.

## A mesma descrição nos dois lados, na ordem da tela

As duas descrições vêm do **cadastro (0200)**: o mesmo código tem o mesmo texto na entrada
e na saída, e descrição diferente só aparece quando o código é outro. O texto que o
fornecedor pôs na nota fica nos Avisos, e só quando a comparação mandou conferir.

Em cada CNPJ vêm os casados, pelo código da saída; depois a entrada sem saída; por fim a
saída sem entrada. Abrir pelos pendentes juntava no topo os pares de código diferente e
parecia que a planilha inteira estava desalinhada: para eles, filtrar a Decisão.

A entrada sem saída diz na própria linha por que está só: o período das saídas é mais curto
que o das compras, e os Avisos trazem a última compra e a última saída já transmitida.

## Onde se lê cada resposta

* **Decisão** — `não precisa` (mesmo código) ou `aprovado` (par) quando está tudo
  provado; `pendente` quando o fator precisa de alguém; `recusado` quando o analista
  marcou "não" na planilha que validou.
* **Vale sozinho** — `sim` só com o fator confirmado por outra prova além do 0220.
* **Explicação** — a conta da linha: `10 CX12 × 12 = 120 UN1`, o custo e as provas.
* **Travas** — o que impede o fator de valer, com o número das notas.
* **Avisos** — a unidade dos dois lados e o que merece olho, sem impedir.
"""
from __future__ import annotations

import os
import re
from collections import Counter, defaultdict
from decimal import Decimal

import duckdb
import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq

from cat.aplicacao.casos_de_uso.depara_do_trabalho import CASADO, ENTRADA_SEM_SAIDA, SAIDA_SEM_ENTRADA
from cat.infraestrutura.planilhas.conferencia import Coluna, gerar
from cat.infraestrutura.planilhas.depara import COLUNAS_DEPARA, ENTRADA, SAIDA
from cat.log import obter_log
from tools.entrada_sem_saida_outros_anos import DEVOLUCOES_DE_COMPRA

log = obter_log(__name__)

NOME = "De-para {versao} - formato do sistema (entrada x saida).xlsx"
NAO_PRECISA, APROVADO, PENDENTE, RECUSADO = "não precisa", "aprovado", "pendente", "recusado"
_CINCO_CASAS = Decimal("0.00001")
_NOTAS_POR_LINHA = 5
LONGE_DO_MEDIO = 3.0
# devolução de compra e baixa de estoque saem, mas não são venda nem transferência
NAO_E_VENDA = (*DEVOLUCOES_DE_COMPRA, "5927")
# o código da matéria-prima: entra para a pizza, o salgado ou o prato, e é a receita que sai no cupom
_INSUMO = re.compile(r"\((ROT|PAD|P\.?\s?FRIOS|FRIOS)\)?|^MP\b")
PODE_SER_INSUMO = "pode ser insumo da produção da loja"
SO_O_0220 = "só o 0220 declara este fator: nenhuma outra filial compra o item e não há venda, XML nem arquivo do cliente"


def _com_valores(colunas: tuple[Coluna, ...]) -> tuple[Coluna, ...]:
    """O leiaute do sistema com o valor unitário mínimo, médio e máximo no fim dos blocos Entrada e Saída."""
    prontas: list[Coluna] = []
    for i, coluna in enumerate(colunas):
        prontas.append(coluna)
        seguinte = colunas[i + 1].bloco if i + 1 < len(colunas) else ""
        for bloco, lado in ((ENTRADA, "entrada"), (SAIDA, "saida")):
            if coluna.bloco == bloco and seguinte != bloco:
                prontas += [Coluna(f"valor_{campo}_{lado}", f"Valor unitário {titulo}", "numero", 12, bloco=bloco)
                            for campo, titulo in (("min", "mínimo"), ("medio", "médio"), ("max", "máximo"))]
    return tuple(prontas)


COLUNAS = _com_valores(COLUNAS_DEPARA)
_TIPOS = {"texto": pa.string(), "quantidade": pa.decimal128(28, 5), "numero": pa.float64()}


def _br(x: float, casas: int | None = None) -> str:
    """'1.234,5': milhar com ponto, decimal com vírgula, sem zeros sobrando."""
    texto = f"{x:,.{4 if casas is None else casas}f}"
    if casas is None:
        texto = texto.rstrip("0").rstrip(".")
    return texto.translate(str.maketrans(",.", ".,"))


def _decimal(x: float | None) -> Decimal | None:
    """Zero e nulo ficam vazios, como no relatório do sistema."""
    return Decimal(str(x)).quantize(_CINCO_CASAS) if x else None


def limpar(descricao: str | None) -> str:
    """A descrição sem a anotação que a planilha de de-para põe na frente e sem o caractere de controle do cp1252."""
    texto = re.sub(r"^(?:compra [a-z]{3}-[a-z]{3}/\d{4}|rateio do código \d+): ", "", descricao or "")
    return re.sub(r"[\x80-\x9f]", lambda m: m.group().encode("latin-1").decode("cp1252", "ignore"), texto)


def e_insumo(descricao: str | None) -> bool:
    """O cadastro marca o que vai para a rotisseria, a padaria e os frios: '(ROT)', '(PAD)', '(P.FRIOS)', 'MP ...'."""
    return bool(_INSUMO.search((descricao or "").upper()))


def unidade_para_ler(unidade: str | None, medida: str) -> str:
    """A unidade em que a venda se mede: 'UN1' fica; 'CX12' na venda é rótulo, a quantidade já está em UN."""
    return unidade if unidade and re.fullmatch(r"[A-Z]+\s?1?", unidade) else medida


def ler_recusados(caminho: str | None) -> set[tuple[str, str]]:
    """(CNPJ que comprou, código) das compras que o analista marcou 'não' em 'Descrição aproximada'."""
    if not caminho:
        return set()
    livro = openpyxl.load_workbook(caminho, read_only=True, data_only=True)
    recusados = set()
    if "Descrição aproximada" in livro.sheetnames:
        linhas = list(livro["Descrição aproximada"].iter_rows(min_row=3, values_only=True))
        for r in linhas[1:]:
            d = dict(zip(linhas[0], r))
            if str(d.get("VALIDAÇÃO") or "").strip().lower() in ("não", "nao"):
                recusados.add((str(d["CNPJ da filial"]), str(d["COD_ITEM"])))
    livro.close()
    log.info("compras recusadas pelo analista", extra={"arquivo": caminho, "recusadas": len(recusados)})
    return recusados


def sem_jargao(situacao: str) -> str:
    """'fora do v5 — só entrada' → 'só entrada': de que versão veio o item não interessa a quem valida."""
    return re.sub(r"^fora do v\d+ — ", "", situacao or "")


def mes(competencia: str | None) -> str:
    """'2025-10' → '10/2025'."""
    return f"{competencia[5:7]}/{competencia[:4]}" if competencia else ""


def conta(quantidade: float | None, unidade: str, fator: float | None, unidade_venda: str) -> str:
    """'10 CX12 × 12 = 120 UN1'; sem quantidade nesta filial, só a equivalência."""
    if not fator:
        return f"1 {unidade} = ? {unidade_venda}"
    if quantidade:
        return f"{_br(quantidade)} {unidade} × {_br(fator)} = {_br(quantidade * fator)} {unidade_venda}"
    return f"1 {unidade} = {_br(fator)} {unidade_venda}"


def _enumerar(partes: list[str]) -> str:
    return partes[0] if len(partes) == 1 else ", ".join(partes[:-1]) + " e " + partes[-1]


def _numeros_das_notas(notas: list[dict]) -> str:
    # em ordem, para duas rodadas do mesmo dado darem o mesmo texto
    numeros = sorted({str(n["Nº da nota"]) for n in notas}, key=lambda x: (len(x), x))
    resto = f" e mais {len(numeros) - _NOTAS_POR_LINHA}" if len(numeros) > _NOTAS_POR_LINHA else ""
    return ("nota " if len(numeros) == 1 else "notas ") + ", ".join(numeros[:_NOTAS_POR_LINHA]) + resto


def aviso_dos_extremos(valores: tuple, notas: tuple) -> str:
    """Qual nota puxou o mínimo ou o máximo para longe do médio. Vazio quando os três andam juntos."""
    menor, medio, maior = valores
    if not medio:
        return ""
    partes = []
    if menor is not None and menor * LONGE_DO_MEDIO < medio:
        partes.append(f"valor mínimo muito abaixo do médio: nota {notas[0]}")
    if maior is not None and maior > medio * LONGE_DO_MEDIO:
        partes.append(f"valor máximo muito acima do médio: nota {notas[1]}")
    return "; ".join(partes)


def trava_do_fator(estado: str, declarado: float, sugerido: float | None, motivo: str, notas: list[dict],
                   estados: dict[str, str]) -> str:
    """Por que o fator não vale sozinho, com o número das notas. Vazio quando vale."""
    if estado == estados["confirmado"]:
        return ""
    quais = f": {_numeros_das_notas(notas)}" if notas else ""
    if estado == estados["so_0220"]:
        return SO_O_0220
    if estado == estados["errado"]:
        return f"a sigla da nota dá {_br(declarado)}, mas o custo indica {_br(sugerido)}{quais}"
    if estado == estados["com_notas"]:
        provavel = _enumerar([_br(f) for f in sorted({float(n["FATOR PROVÁVEL"]) for n in notas})] or ["outro"])
        return f"o fator está certo, mas há nota lançada com a sigla errada (o custo indica {provavel}){quais}"
    if estado == estados["conferir"] and sugerido and sugerido != declarado:
        return f"o fator pode ser {_br(sugerido)}{quais}"
    return re.sub(r": ver a aba '[^']*'", "", motivo or "") + (quais if notas else "")


class _Contexto:
    """O que as linhas consultam: cadastro, estoque, preço de venda, fatores e notas."""

    def __init__(self, con: duckdb.DuckDBPyConnection, execucao: str, fatores: list[dict], notas: list[dict],
                 estados: dict[str, str], versao: str, saidas_anteriores: str | None = None, periodo_saidas: str = ""):
        caminho = os.path.join(execucao, "relatorio_v5.duckdb").replace("\\", "/")
        con.execute(f"ATTACH '{caminho}' AS execucao (READ_ONLY)")
        self.ncm = {(c, k): n for c, k, n in con.execute(
            "SELECT cnpj, codigo, any_value(ncm) FROM execucao.cad WHERE ncm <> '' GROUP BY 1, 2").fetchall()}
        self.ncm_da_rede = {k: n for (_, k), n in self.ncm.items()}
        self.estoque = {(c, k): float(q) for c, k, q in con.execute(
            "SELECT cnpj, codigo, sum(quantidade) FROM execucao.estoque GROUP BY 1, 2").fetchall() if q}
        # o cadastro da base é o mais novo; o do C170 cobre o código que só existe na compra
        self.nomes = {(c, k): n for origem in ("cad", "execucao.cad") for c, k, n in con.execute(
            f"SELECT cnpj, codigo, any_value(descricao) FROM {origem} WHERE descricao <> '' GROUP BY 1, 2").fetchall()}
        self.nomes_da_rede = {k: n for (_, k), n in self.nomes.items()}
        con.execute("DETACH execucao")
        self.preco = {(c, k): p for c, k, p in con.execute("SELECT cnpj, codigo, preco FROM venda").fetchall()}
        self.periodo = {(c, k, u): (de, ate, dentro) for c, k, u, de, ate, dentro in con.execute(
            "SELECT cnpj, codigo, unidade, min(comp), max(comp), bool_or(na_janela) FROM linha "
            "WHERE codigo IN (SELECT codigo FROM aprovado) GROUP BY 1, 2, 3").fetchall()}
        self.ultima_compra = {(c, k): ate for c, k, ate in con.execute(
            "SELECT cnpj, codigo, max(comp) FROM linha WHERE na_janela GROUP BY 1, 2").fetchall()}
        self.ultima_saida: dict[tuple[str, str], str] = {}
        if saidas_anteriores:
            arquivo = saidas_anteriores.replace("\\", "/")
            self.ultima_saida = {(c, k): ate for c, k, ate in con.execute(
                f"SELECT cnpj, cod, max(competencia) FROM read_parquet('{arquivo}') WHERE cfop NOT IN {NAO_E_VENDA} "
                "GROUP BY 1, 2").fetchall()}
        self.periodo_saidas = periodo_saidas
        # por unidade da nota, e de preferência só o período; os pares podem ter só compra de outros anos
        self.valores: dict[tuple[str, str, str], tuple] = {}
        self.extremos: dict[tuple[str, str, str], str] = {}
        for c, k, u, menor, media, maior, nota_menor, nota_maior in con.execute("""
            SELECT cnpj, codigo, unidade, coalesce(min(custo_nota) FILTER (WHERE na_janela), min(custo_nota)),
                   coalesce(sum(valor) FILTER (WHERE na_janela) / sum(q) FILTER (WHERE na_janela), sum(valor) / sum(q)),
                   coalesce(max(custo_nota) FILTER (WHERE na_janela), max(custo_nota)),
                   coalesce(arg_min(numero, custo_nota) FILTER (WHERE na_janela), arg_min(numero, custo_nota)),
                   coalesce(arg_max(numero, custo_nota) FILTER (WHERE na_janela), arg_max(numero, custo_nota))
            FROM linha GROUP BY 1, 2, 3""").fetchall():
            self.valores[(c, k, u)] = (menor, media, maior)
            self.extremos[(c, k, u)] = aviso_dos_extremos((menor, media, maior), (nota_menor, nota_maior))
        self.precos: dict[tuple[str, str], tuple] = {}
        self.fatores: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for f in fatores:
            self.fatores[(f["CNPJ da filial"], f["COD_ITEM"])].append(f)
        self.notas: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
        for n in notas:
            self.notas[(n["CNPJ da filial"], n["COD_ITEM"], n["Unidade na nota"])].append(n)
        self.estados = estados
        self.versao = versao

    def custos(self, cnpj: str, codigo: str, unidade: str, fator: float | None) -> tuple:
        """Custo mínimo, médio e máximo da unidade da venda: o da unidade da nota ÷ fator."""
        achado = self.valores.get((cnpj, codigo, unidade))
        return tuple(v / fator for v in achado) if achado and fator else (None, None, None)

    def nome(self, cnpj: str, codigo: str, reserva: str | None = "") -> str:
        """A descrição do cadastro da filial; sem ele, a do cadastro de outra filial; por fim, a que o de-para trouxe."""
        return self.nomes.get((cnpj, codigo)) or self.nomes_da_rede.get(codigo) or reserva or ""

    def por_que_so_entrou(self, cnpj: str, codigo: str, situacao: str) -> tuple[str, list[str]]:
        """Explicação e avisos da entrada sem saída: até quando comprou e até quando saiu."""
        if "devolução" in situacao:
            explicacao = situacao
        else:
            explicacao = f"sem saída em {self.periodo_saidas}" if self.periodo_saidas else "sem saída no período"
        compra, saida = self.ultima_compra.get((cnpj, codigo)), self.ultima_saida.get((cnpj, codigo))
        return explicacao, [f"última compra em {mes(compra)}" if compra else "sem compra no período: só estoque inicial"
                            if self.estoque.get((cnpj, codigo)) else "",
                            f"teve saída até {mes(saida)}, antes do período das saídas" if saida else "",
                            PODE_SER_INSUMO if not saida and e_insumo(self.nome(cnpj, codigo)) else ""]

    def ncm_de(self, cnpj: str, codigo: str) -> str:
        return self.ncm.get((cnpj, codigo)) or self.ncm_da_rede.get(codigo) or ""


def _entrada(codigo: str = "", descricao: str = "", ncm: str = "", quantidade: float | None = None,
             estoque: float | None = None, valores: tuple = (None, None, None)) -> dict:
    return {"codigo_entrada": codigo, "descricao_entrada": limpar(descricao), "ncm_entrada": ncm or "",
            "quantidade_entrada": _decimal(quantidade), "estoque_entrada": _decimal(estoque),
            "valor_min_entrada": valores[0], "valor_medio_entrada": valores[1], "valor_max_entrada": valores[2]}


def _saida(codigo: str = "", descricao: str = "", ncm: str = "", quantidade: float | None = None,
           valores: tuple = (None, None, None)) -> dict:
    return {"codigo_saida": codigo, "descricao_saida": limpar(descricao), "ncm_saida": ncm or "",
            "quantidade_saida": _decimal(quantidade),
            "valor_min_saida": valores[0], "valor_medio_saida": valores[1], "valor_max_saida": valores[2]}


def _ligacao(fator: float | None = None, ficha: str = "", prova: str = "", confianca: str = "", decisao: str = "",
             por: str = "", em: str = "", explicacao: str = "", travas: list[str] | None = None,
             avisos: list[str] | None = None) -> dict:
    travas = [t for t in travas or [] if t]
    return {"fator": _decimal(fator), "ficha_do_codigo": ficha, "como_casou": prova, "confianca": confianca,
            "situacao_do_par": decisao, "vale_sozinho": "sim" if confianca == "alta" and not travas
            and decisao in (NAO_PRECISA, APROVADO, "") else "",
            "decidido_por": por, "decidido_em": em, "explicacao": explicacao, "travas": "; ".join(travas),
            "avisos": "; ".join(a for a in avisos or [] if a)}


def _do_fator(ctx: _Contexto, f: dict, unidade_venda: str, par: float = 1.0) -> dict:
    """Fator, explicação, confiança e trava de uma linha da conferência (CNPJ + código + unidade da nota)."""
    estados, estado = ctx.estados, f["SITUAÇÃO DO FATOR"]
    declarado, sugerido = float(f["FATOR DECLARADO (0220)"]), f["FATOR SUGERIDO"]
    na_nota = float(sugerido) if estado == estados["errado"] and sugerido else declarado
    fator = na_nota * par
    notas = ctx.notas.get((f["CNPJ da filial"], f["COD_ITEM"], f["Unidade na nota"]), [])
    trava = trava_do_fator(estado, declarado, sugerido, f["O que conferir"], notas, estados)
    if estado == estados["so_0220"] and fator == 1 and unidade_venda.startswith("KG"):
        # quilo com quilo: não há o que converter
        trava, estado = "", "kg com kg"
    custo = f["VALOR DE COMPRA (R$)"] / f["Qtd na nota"] / fator
    explicacao = conta(f["Qtd na nota"], f["Unidade na nota"], fator, unidade_venda) + f", a R$ {_br(custo, 2)}"
    preco = f["Preço de venda (R$)"]
    if preco:
        explicacao += f" ({_br(custo / preco, 2)} do preço de venda)"
    if estado == estados["confirmado"] and f["Provas a favor"]:
        explicacao += f"; confirmado por {_enumerar(f['Provas a favor'].split(', '))}"
    confianca = {estados["confirmado"]: "alta", estados["com_notas"]: "alta", estados["errado"]: "media",
                 "kg com kg": "media"}.get(estado, "baixa")
    return {"fator": fator, "quantidade": f["Qtd na nota"] * fator, "custo": custo, "explicacao": explicacao,
            "confianca": confianca, "trava": trava, "valor": f["VALOR DE COMPRA (R$)"],
            "unidade": f"unidade: {f['Unidade na nota']} × {unidade_venda}",
            "extremos": ctx.extremos.get((f["CNPJ da filial"], f["COD_ITEM"], f["Unidade na nota"]), "")}


def linhas_dos_pares(ctx: _Contexto, pares: list[dict], aprovados: list[dict], recusados: set[tuple[str, str]],
                     decidido_em: str) -> list[dict]:
    """A saída sem entrada cujo par foi aprovado: uma linha por unidade em que a compra aparece."""
    estados = ctx.estados
    origem = {(str(i["CNPJ da filial"]), str(i["COD_ITEM"])): i for i in aprovados}
    saida = []
    for p in pares:
        cnpj, venda, compra = p["CNPJ da filial (venda)"], p["COD_ITEM (venda)"], p["CÓDIGO DA COMPRA"]
        comprador, unidade = p["CNPJ que comprou"], p["Unidade na nota"]
        it = origem[(cnpj, venda)]
        estado, fator = p["SITUAÇÃO DO FATOR"], p["FATOR FINAL (1 unidade da nota = X de venda)"]
        de, ate, dentro = ctx.periodo.get((comprador, compra, unidade), ("", "", True))
        aqui = comprador == cnpj and dentro
        unidade_venda = unidade_para_ler(it["Unid. de venda"], p["Medida da venda"])
        explicacao = conta(p["Qtd na nota"] if aqui else None, unidade, fator, unidade_venda)
        custo, razao = p["Custo na medida de venda (R$)"], p["Custo ÷ preço"]
        if custo:
            explicacao += f", a R$ {_br(custo, 2)}" + (f" ({_br(razao, 2)} do preço de venda)" if razao else "")
        explicacao += f"; {p['Como cheguei no fator do par']}"
        travas = []
        avisos = [f"unidade: {unidade} × {unidade_venda}"]
        if estado == estados["so_0220"]:
            # quilo comprado e quilo vendido: não há o que converter, falta só a segunda prova
            if fator == 1 and p["Medida da venda"] == "KG":
                avisos.append("KG com KG, sem outra prova além da unidade")
                estado = "kg com kg"
            else:
                travas = [SO_O_0220]
        elif estado != estados["confirmado"]:
            travas = [re.sub(r": ver a aba '[^']*'", "", p["O que conferir"] or estado).replace("o FATOR FINAL", "o Fator")]
        if comprador != cnpj:
            avisos.append(f"a compra é da filial {p['Filial que comprou']} ({comprador})")
        if not dentro:
            avisos.append(f"compra de {de} a {ate}" if de != ate else f"compra de {de}")
        avisos.append(ctx.extremos.get((comprador, compra, unidade), ""))
        recusado = (comprador, compra) in recusados
        if recusado:
            travas.append(f"a compra do código {compra} foi marcada 'não' na planilha validada")
        confianca = {estados["confirmado"]: "alta", estados["errado"]: "media", "kg com kg": "media"}.get(estado, "baixa")
        linha = {
            "cnpj": cnpj, "casamento": CASADO,
            **_entrada(compra, ctx.nome(comprador, compra, p["Descrição da compra (cadastro)"]), ctx.ncm_de(comprador, compra),
                       p["Qtd na nota"] * fator if aqui and fator else None, ctx.estoque.get((cnpj, compra)),
                       ctx.custos(comprador, compra, unidade, fator)),
            **_saida(venda, ctx.nome(cnpj, venda, p["Descrição de venda"]), it["NCM de venda"] or ctx.ncm_de(cnpj, venda),
                     p["Qtd vendida no período"], ctx.precos.get((cnpj, venda), (None, None, None))),
            **_ligacao(fator, venda, re.sub(r" \(aba '[^']*'\)", "", it["Como achei"] or ""), "" if recusado else confianca,
                       RECUSADO if recusado else PENDENTE if travas else APROVADO, f"item provável {ctx.versao}",
                       decidido_em, explicacao, travas, avisos)}
        saida.append(linha)
    return saida


def _do_relatorio_do_cliente(d: dict, unidade_venda: str) -> dict:
    """A compra que a v13 tem e o C170 de mercadoria não: vale a conversão que o de-para já trazia."""
    achado = re.match(r"^(\S+) x(\d+(?:\.\d+)?)$", d["conversao"] or "")
    unidade, fator = (achado.group(1), float(achado.group(2))) if achado else (unidade_venda, 1.0)
    return {"fator": fator, "quantidade": d["entrou"], "explicacao": conta(d["entrou"] / fator, unidade, fator, unidade_venda),
            "unidade": f"unidade: {unidade} × {unidade_venda}",
            "aviso": "sem nota de mercadoria no C170: a compra vem do relatório do cliente e o custo não foi conferido"}


def linhas_do_depara(ctx: _Contexto, dados: list[dict], resolvidos: set[tuple[str, str]], com_par: set[tuple[str, str]],
                     fator_do_par) -> list[dict]:
    """As linhas da planilha de de-para: o mesmo código, o unificado, o par revisado e as pontas soltas."""
    saida = []
    for d in dados:
        por_que = d.get("por") or f"de-para {ctx.versao}"
        cnpj, codigo, situacao = d["cnpj"], d["codigo"], sem_jargao(d["situacao"])
        if (cnpj, codigo) in com_par:
            continue
        vende = bool(d["saiu"])
        do_cadastro = d["unidade_saida"] or d["unidade_entrada"]
        proprios = ctx.fatores.get((cnpj, codigo), [])
        unidade_venda = (proprios[0]["Unidade do cadastro (0200)"] if proprios else None) or do_cadastro or "UN1"
        estoque = ctx.estoque.get((cnpj, codigo))
        bate = ""
        if vende and d["descricao_entrada"] and str(d["bate"] or "").startswith("conferir"):
            bate = f"na nota do fornecedor: '{limpar(d['descricao_entrada'])}' ({d['bate']})"
        bate = "; ".join(x for x in (bate, d.get("aviso")) if x)
        lado_saida = _saida(codigo, ctx.nome(cnpj, codigo, d["descricao_saida"]), d["ncm_saida"] or ctx.ncm_de(cnpj, codigo), d["saiu"],
                            ctx.precos[(cnpj, codigo)]) if vende else _saida()

        if "saída sem entrada" in situacao:
            outras = int(d["outras_filiais"] or 0)
            saida.append({"cnpj": cnpj, "casamento": SAIDA_SEM_ENTRADA, **_entrada(), **lado_saida, **_ligacao(
                por=por_que, explicacao=situacao,
                avisos=[f"este código tem compra em {outras} outra(s) filial(is)" if outras else "", d.get("aviso", "")])})
            continue

        # o mesmo código dos dois lados (ou só a entrada, quando não vendeu)
        casamento = CASADO if vende else ENTRADA_SEM_SAIDA
        decisao = NAO_PRECISA if vende else ""
        prova = "mesmo código" if vende else ""
        ficha = codigo if vende else ""
        if not vende and (cnpj, codigo) in resolvidos:
            continue
        ncm = d["ncm_entrada"] or ctx.ncm_de(cnpj, codigo)
        so_entrou: list[str] = []
        if not vende:
            situacao, so_entrou = ctx.por_que_so_entrou(cnpj, codigo, situacao)
        for f in proprios:
            r = _do_fator(ctx, f, unidade_venda)
            saida.append({"cnpj": cnpj, "casamento": casamento, **_entrada(
                codigo, ctx.nome(cnpj, codigo, f["Descrição (cadastro)"]), ncm, r["quantidade"], estoque,
                ctx.custos(cnpj, codigo, f["Unidade na nota"], r["fator"])), **lado_saida,
                **_ligacao(r["fator"], ficha, prova, r["confianca"], PENDENTE if r["trava"] else decisao, por_que, "",
                           r["explicacao"] + f"; {situacao}", [r["trava"]], [r["unidade"], *so_entrou, r["extremos"], bate])})

        # os códigos por onde o item entrou: o antigo unificado e o do par revisado
        antigos = {x.strip() for x in (d["antigo"] or "").split(",") if x.strip()}
        outros = sorted(antigos | ({d["outro"]} if d["outro"] else set()))
        for outro in outros:
            for f in ctx.fatores.get((cnpj, outro), []):
                descricao = f["Descrição (cadastro)"] or d["descricao_outro"] or ""
                custo = f["Custo por unidade (R$)"]
                preco = ctx.preco.get((cnpj, codigo))
                par, como, duvida = fator_do_par(f["Unidade do cadastro (0200)"], unidade_venda, descricao,
                                                 d["descricao_saida"] or "", custo, preco)
                r = _do_fator(ctx, {**f, "Preço de venda (R$)": preco}, unidade_venda, par or 1.0)
                travas = [r["trava"], como if duvida else ""]
                parte = re.search(r"fica com ([\d.,]+%)", d["quem"] or "")
                saida.append({"cnpj": cnpj, "casamento": CASADO, **_entrada(
                    outro, ctx.nome(cnpj, outro, descricao), ctx.ncm_de(cnpj, outro), r["quantidade"], ctx.estoque.get((cnpj, outro)),
                    ctx.custos(cnpj, outro, f["Unidade na nota"], r["fator"])),
                    **lado_saida, **_ligacao(
                        r["fator"], codigo, (d["motivo"] or "unificado").split(": ")[0], "baixa" if duvida else r["confianca"],
                        PENDENTE if any(travas) else APROVADO, por_que, "", r["explicacao"] + f"; {situacao}", travas,
                        [r["unidade"], r["extremos"], f"entrada rateada: fica com {parte.group(1).replace('.', ',')}" if parte else "", bate])})

        if not proprios and not any(ctx.fatores.get((cnpj, o)) for o in outros):
            if d["entrou"]:
                r = _do_relatorio_do_cliente(d, unidade_venda)
                ligacao = _ligacao(r["fator"], ficha, prova, "media", decisao, por_que, "", r["explicacao"] + f"; {situacao}",
                                   [], [r["unidade"], *so_entrou, r["aviso"], bate])
            else:
                ligacao = _ligacao(1.0 if vende else None, ficha, prova, "", decisao, por_que, "", situacao, [], [*so_entrou, bate])
            saida.append({"cnpj": cnpj, "casamento": casamento, **_entrada(
                codigo, ctx.nome(cnpj, codigo, d["descricao_entrada"]), ncm, d["entrou"], estoque,
                (d["e_min"], d["e_medio"], d["e_max"]) if d["entrou"] else (None, None, None)), **lado_saida, **ligacao})
    return saida


def ler_depara(depara: str, versao: str) -> list[dict]:
    """As colunas da planilha de de-para que o leiaute do sistema usa."""
    caminho = os.path.join(depara, versao, "dados.parquet").replace("\\", "/")
    con = duckdb.connect()
    cursor = con.execute(f"""
        SELECT c00 AS cnpj, c01 AS codigo, c02 AS antigo, c03 AS descricao_entrada, c04 AS descricao_saida, c05 AS bate,
               coalesce(c07, '') AS situacao, c08 AS outras_filiais, nullif(trim(c09), '') AS outro, c10 AS descricao_outro,
               c12 AS quem, c14 AS motivo, c20 AS ncm_entrada, c23 AS entrou, c25 AS unidade_entrada, c43 AS conversao,
               c44 AS ncm_saida, c47 AS saiu, c49 AS unidade_saida,
               c28 AS e_min, c30 AS e_medio, c29 AS e_max, c51 AS s_min, c53 AS s_medio, c52 AS s_max
        FROM '{caminho}' ORDER BY c00, c01""")
    nomes = [c[0] for c in cursor.description]
    linhas = [dict(zip(nomes, r)) for r in cursor.fetchall()]
    con.close()
    return linhas


def itens_com_cfop_de_st(con: duckdb.DuckDBPyConnection, execucao: str, versao: str) -> list[dict]:
    """Os itens da tabela `cfop_de_st` (vendidos com CFOP de ST, fora do de-para) com as colunas de `ler_depara`."""
    caminho = os.path.join(execucao, "relatorio_v5.duckdb").replace("\\", "/")
    con.execute(f"ATTACH '{caminho}' AS v5 (READ_ONLY)")
    cursor = con.execute("""
        SELECT f.cnpj, f.codigo, e.descricao AS descricao_entrada, s.descricao AS descricao_saida,
               e.quantidade::DOUBLE AS entrou, e.unidades[1] AS unidade_entrada, array_to_string(e.conversoes, ', ') AS conversao,
               e.ncms[1] AS ncm_entrada, s.ncms[1] AS ncm_saida, s.quantidade::DOUBLE AS saiu, s.unidades[1] AS unidade_saida,
               e.unit_min AS e_min, (e.valor / nullif(e.quantidade, 0))::DOUBLE AS e_medio, e.unit_max AS e_max,
               s.unit_min AS s_min, (s.valor / nullif(s.quantidade, 0))::DOUBLE AS s_medio, s.unit_max AS s_max,
               coalesce(q.quantidade, 0)::DOUBLE AS estoque, l.codigo IS NOT NULL AS tem_nota,
               coalesce(r.filiais, 0) AS outras_filiais, f.cfops, f.csts, f.de, f.ate
        FROM cfop_de_st f
        JOIN v5.sai s ON s.cnpj = f.cnpj AND s.codigo = f.codigo
        LEFT JOIN v5.ent e ON e.cnpj = f.cnpj AND e.codigo = f.codigo
        LEFT JOIN (SELECT cnpj, codigo, sum(quantidade) AS quantidade FROM v5.estoque GROUP BY 1, 2) q
               ON q.cnpj = f.cnpj AND q.codigo = f.codigo
        LEFT JOIN (SELECT DISTINCT cnpj, codigo FROM linha WHERE na_janela) l ON l.cnpj = f.cnpj AND l.codigo = f.codigo
        LEFT JOIN (SELECT codigo, count(DISTINCT cnpj) AS filiais FROM linha WHERE na_janela GROUP BY 1) r ON r.codigo = f.codigo
        ORDER BY 1, 2""")
    nomes = [c[0] for c in cursor.description]
    linhas = [dict(zip(nomes, r)) for r in cursor.fetchall()]
    con.execute("DETACH v5")
    for d in linhas:
        if d["tem_nota"] or d["entrou"]:
            d["situacao"] = "não precisa: compra e venda no mesmo código"
        else:
            d["situacao"] = "não precisa: saída coberta pelo estoque inicial" if d["estoque"] > 0 else "sem par: saída sem entrada"
        quando = f"de {mes(d['de'])} a {mes(d['ate'])}" if d["de"] != d["ate"] else f"em {mes(d['de'])}"
        d.update(antigo=None, bate=None, outro=None, descricao_outro=None, quem=None, motivo=None, por="CFOP de ST na venda",
                 aviso=f"não estava no de-para {versao}: venda com CFOP {d['cfops']} e CST {d['csts']} {quando}")
    log.info("itens com CFOP de ST trazidos para a planilha", extra={
        "itens": len(linhas), "situacao": dict(Counter(d["situacao"] for d in linhas))})
    return linhas


def gravar(con: duckdb.DuckDBPyConnection, destino: str, rascunho: str, *, depara: str, versao: str, execucao: str,
           fatores: list[dict], notas: list[dict], pares: list[dict], aprovados: list[dict],
           recusados: set[tuple[str, str]], decidido_em: str, estados: dict[str, str], fator_do_par,
           saidas_anteriores: str | None = None, periodo_saidas: str = "") -> dict:
    """Monta as linhas e grava pelo gerador do sistema. Devolve a contagem por situação e por decisão."""
    ctx = _Contexto(con, execucao, fatores, notas, estados, versao, saidas_anteriores, periodo_saidas)
    dados = ler_depara(depara, versao)
    if con.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name = 'cfop_de_st'").fetchone()[0]:
        dados += itens_com_cfop_de_st(con, execucao, versao)
    ctx.precos = {(d["cnpj"], d["codigo"]): (d["s_min"], d["s_medio"], d["s_max"]) for d in dados}
    dos_pares = linhas_dos_pares(ctx, pares, aprovados, recusados, decidido_em)
    com_par = {(x["cnpj"], x["codigo_saida"]) for x in dos_pares}
    # o código que entrou e virou a entrada de um par deixa de ser ponta solta (a recusa não resolve nada)
    resolvidos = {(x["cnpj"], x["codigo_entrada"]) for x in dos_pares if x["situacao_do_par"] != RECUSADO}
    resolvidos |= {(d["cnpj"], d["outro"]) for d in dados if d["outro"]}
    linhas = dos_pares + linhas_do_depara(ctx, dados, resolvidos, com_par, fator_do_par)
    # a ordem do relatório da tela: os casados pelo código da saída, depois as pontas soltas
    grupo = {CASADO: 0, ENTRADA_SEM_SAIDA: 1, SAIDA_SEM_ENTRADA: 2}
    linhas.sort(key=lambda x: (x["cnpj"], grupo[x["casamento"]], x["codigo_saida"] or x["codigo_entrada"],
                               x["codigo_entrada"] != x["codigo_saida"], x["codigo_entrada"],
                               -(x["quantidade_entrada"] or 0)))

    faltam = ({(d["cnpj"], d["codigo"]) for d in dados} - resolvidos
              - {(x["cnpj"], x["codigo_entrada"]) for x in linhas} - {(x["cnpj"], x["codigo_saida"]) for x in linhas})
    if faltam:
        log.error("item do de-para sem linha no formato do sistema", extra={
            "faltam": len(faltam), "exemplos": [list(x) for x in sorted(faltam)[:10]]})
        raise RuntimeError(f"{len(faltam)} itens do de-para ficaram sem linha")
    origem = os.path.join(rascunho, "depara_formato_do_sistema.parquet")
    esquema = pa.schema([(c.campo, _TIPOS[c.tipo]) for c in COLUNAS])
    pq.write_table(pa.table({c.campo: [x[c.campo] for x in linhas] for c in COLUNAS}, schema=esquema), origem,
                   compression="zstd")
    gravadas = gerar(origem, destino, COLUNAS, "De-para")
    contagem = {"linhas": gravadas, "itens_do_depara": len(dados),
                "situacao": dict(Counter(x["casamento"] for x in linhas)),
                "decisao": dict(Counter(x["situacao_do_par"] or "(vazia)" for x in linhas)),
                "vale_sozinho": sum(x["vale_sozinho"] == "sim" for x in linhas),
                "descricao_diferente_no_mesmo_codigo": sum(x["casamento"] == CASADO and x["codigo_entrada"] == x["codigo_saida"]
                                                           and x["descricao_entrada"] != x["descricao_saida"] for x in linhas),
                "entrada_sem_saida_que_ja_saiu": sum(x["casamento"] == ENTRADA_SEM_SAIDA and "teve saída até" in x["avisos"]
                                                     for x in linhas)}
    log.info("de-para no formato do sistema", extra={"arquivo": destino, **contagem})
    return contagem
