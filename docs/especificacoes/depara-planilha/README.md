# De-para em planilha do projeto 1: versões v5 a v12

Histórico da planilha de de-para da CAT 42 de 2026 do projeto 1 (rede de
varejo), entregue ao cliente versão por versão entre 19/11 e 14/12/2026.
Cada versão parte da anterior, muda uma coisa só e diz no Leia-me o que mudou.

> `vNN` aqui é a versão **da planilha entregue**, não do sistema. A versão do
> sistema é o arquivo `VERSAO` e segue `docs/VERSIONAMENTO.md`.

Fica fora do repositório (regra do `CLAUDE.md`): nome e CNPJ do cliente, nomes
das filiais, as planilhas e os scripts que as geram, porque os scripts têm
caminhos com o nome do cliente. No texto, `<cliente>` ocupa o lugar do nome.

## Onde está cada coisa

| O quê | Onde |
|---|---|
| Entregas | pasta da CAT 42 do cliente no `Z:`, `CAT42_por_filial_com_depara_<cliente>_2026_ERP_vNN.xlsx`, todas as versões lado a lado |
| Base de cada versão | cópia do v5 em `backend/data/trabalho/<trabalho>/v5/v5.xlsx` e base da rede em parquet na mesma pasta (`movimentos/`, `razao/`), fora do git |
| Scripts | `depara_vNN.py` (gera) e `valida_vNN.py` (compara com a anterior), na pasta temporária da sessão do Claude. **Não versionados** |

## Linha do tempo

| Versão | Data | Mudança | Linhas na aba Dados |
|---|---|---|---:|
| v5 | 19/11 | base: layout combinado com o usuário | 294.541 |
| v6 | 07/12 | entram os itens com Ficha 3 que não estavam no v5 | 337.611 |
| v7 | 07/12 | descarte de quem nunca entrou com ST (**superada pela v8**) | 334.008 |
| v8 | 07/12 | descarte só de quem não tem nenhuma possibilidade de ST | 337.457 |
| v9 | 09/12 | complemento com as compras de jan-set/2025 | 337.457 |
| v10 | 10/12 | item que entra com outro código na mesma filial | 337.457 |
| v11 | 11/12 | rateio da entrada do código de entrada pela venda | 337.457 |
| v12 | 14/12 | descrição e origem para item sem 0200 na própria filial | 337.457 |

Linha = filial + código. Da v8 em diante o número de linhas não muda: cada
versão completa ou corrige linhas que já existem.

### v5: a base (19/11/2026)

Consolidado por filial e produto, com o de-para por EAN ou por descrição
idêntica. Define o layout que todas as versões seguem.

- Abas: Dados, Sem par, Entrada sem saída, Conferir unidade, Códigos
  unificados, Resumo por filial e Leia-me.
- Aba Dados: cabeçalho do relatório no topo, grupos de colunas na linha 12 e
  os títulos das 65 colunas (A a BM) na linha 13.
- Colunas mais usadas: A filial, B código, C código antigo, D descrição na
  entrada, E descrição na saída, G EAN, H situação, J a P "mesmo produto com
  outro código" (o de-para), M observações, AS/AT NCM e CEST da saída, AX
  unidade de venda.
- Situações: "não precisa: compra e venda no mesmo código", "não precisa:
  saída coberta pelo estoque inicial", "unificado", "sem par: saída sem
  entrada", "só entrada na base", "sem movimento".
- Período: entradas de 01/10/2025 a 30/09/2026, na unidade do cadastro pelo
  0220; saídas de 01/01 a 30/09/2026, do relatório do ERP.
- **A Ficha 3 entregue em 04/12 usa só os itens com de-para no v5** ("não
  precisa" e "unificado"). Nenhuma versão seguinte mudou a Ficha 3.

### v6: itens com Ficha 3 fora do v5 (07/12)

O v5 só lista quem participa da ST (filial + código com alguma linha de ST).
Entraram os 43.070 itens que têm Ficha 3 em jan-set/2026 e não estavam no v5.
Eles abriram com estoque (Ficha 3 anterior ou bloco H) ou só venderam, e quase
nenhum tem entrada com ST.

- Ficam depois das linhas do v5 de cada filial, em **amarelo claro**, com a
  situação começando por `fora do v5 — `.
- Nessas linhas a descrição na saída vem do 0200, o ICMS unitário da saída
  fica em branco e o de-para não foi procurado.
- Sem par: 11.825 (8.759 do v5 e 3.066 de fora dele).

### v7: descarte amplo (07/12), superada

Tirou todo código que nunca entrou com ST em nenhuma filial, de 2020 a
out/2026: 781 códigos, 3.603 linhas, listados na aba nova "Descartados (sem
ST)". O usuário pediu um critério mais estreito, e veio a v8.

Nessa mesma data começou um recorte da Ficha 3 com o mesmo corte, e o usuário
mandou parar: o pedido era só o de-para. Daí vem a regra 8 abaixo.

### v8: descarte só sem possibilidade de ST (07/12)

Sai só o código que não tem nenhuma linha com:

- CST x10/x30/x60/x70 ou CSOSN 201/202/203/500;
- CFOP de ST (x.40x, x.41x, x.65x: 1403, 1409, 5405, 5409, 6404…);
- base ou valor de ST na nota.

Vale nas entradas e nas saídas (EFD C170, XML e relatório do ERP), em qualquer
filial e em toda a base de 2020 a out/2026. Se houver qualquer possibilidade
de destaque, o item fica. O unificado fica se o código antigo tiver essa
possibilidade. Saíram 40 códigos (154 linhas), e o sem par ficou em 11.800.

Apoio: "De-para `<cliente>` 2026 v8 - formato do sistema (entrada x saida)",
de 08/12.

### v9: compras de jan-set/2025 (09/12)

Quem não comprou no período aparecia como "— sem compra nesta filial", mesmo
tendo comprado antes. Essas linhas ficam em **verde** e mudam assim:

- **Comprou o próprio código em jan-set/2025:** as colunas de entrada recebem
  essas compras, e a descrição na entrada começa por "compra jan-set/2025:".
  Se era sem par, a situação passa a `complemento 2025: compra no mesmo código
  (jan-set/2025)`.
- **Não comprou o próprio código:** procura-se, na mesma filial, outro código
  comprado em jan-set/2025 com o mesmo EAN ou a mesma descrição de cadastro
  (o critério dos unificados do v5). Achando, a situação passa a
  `complemento 2025: código de entrada com o mesmo EAN/descrição
  (jan-set/2025)` e o código vai para as colunas J a P.

A aba nova é "Complemento 2025".

### v10: entra com outro código (10/12)

O item vende com um código ("… KG GRANEL") e entra na loja, por compra ou por
transferência 1409/1152, com outro ("… KG ENT"). Como o EAN é diferente, o
de-para por EAN ou descrição não liga os dois. O mesmo vale para caixa → UN e
para recadastro.

- **Como se acha o par:** na mesma filial, um código que entra e quase não
  vende, com o mesmo NCM de 4 dígitos e a mesma descrição sem as palavras de
  embalagem (ENT, GRANEL, KG, CX…). Entram também os pares ENT→GRANEL já
  levantados na rede.
- **Revisão:** cada par passou por **dois revisores independentes**, e só
  entrou o que os dois confirmaram. Sabor, tamanho de varejo ou TRAD × DEF
  diferentes contam como produto diferente.
- **Resultado:** 302 pares, e 4.467 linhas deixaram de ser sem par. Elas ficam
  em verde, com a situação `complemento v10: entra com outro código
  (ENT→GRANEL, caixa→UN, recadastro) — par revisado`.
- **Onde ver:** a aba nova é "Entra com outro código (v10)". Os arquivos de
  apoio são "Revisão dos pares de-para v10", "De-para v10 - pares e análise
  manual" e "De-para v10 - revisar à mão".

Esta versão tinha um defeito, que a v11 corrigiu: a entrada inteira do código
ENT aparecia em cada linha ligada a ele.

### v11: rateio da entrada (11/12)

A entrada do código de entrada é dividida entre as linhas que ela abastece, na
proporção da venda de 2026 de cada uma. A venda é convertida para a unidade de
entrada pelo fator do par. O próprio código ENT entra no rateio quando também
vende com o próprio código, o que acontece em 1.937 dos 1.974 grupos.

- Rateados 1.974 códigos de entrada, em 6.114 linhas.
- Mudam só a quantidade de entrada, a devolução e o valor total. Unitários,
  médias, datas, NFs, MVA e situação ficam como estavam.
- A coluna M diz a parte da linha e com quem ela divide. A linha do próprio
  código de entrada rateado fica em **azul**.
- Abas novas:
  - "Rateio v11", com a conta completa;
  - "Outras descrições", com os outros textos do mesmo código quando a
    descrição termina em "(+N outras)". As fontes são o relatório do ERP, o
    XML de saída e as notas de compra.

Depois da entrega, o usuário inseriu na v11 a coluna C ("procv C170 filial
02"), um PROCV contra um C170 externo.

### v12: descrição e origem (14/12)

Algumas linhas "fora do v5" tinham a coluna D só com "cadastro:" e a coluna E
em branco. Isso acontecia porque o código nunca aparece no 0200 da filial que
vende: ela só vende por cupom, e cupom não gera 0200. São, na maioria, itens
feitos na loja (`… DA CASA … (TR)`, vendidos no PDV com 5102) e insumos
(`MP INSUMO …`, baixados com 5927).

**De onde vem a descrição.** O código do item é o mesmo em toda a rede. Por
isso a descrição, o EAN, o NCM, o CEST e a unidade vêm:

- do 0200 de **outra filial**, o mais recente (no empate, a filial de menor
  CNPJ), em 1.160 linhas;
- da **nota mais recente** de qualquer filial (C170 ou XML), em 117 linhas,
  quando nenhuma filial tem o código no 0200.

**O que muda na planilha.**

- Mudaram 1.277 linhas: 1.231 "fora do v5 — saída sem entrada", 42
  "complemento v10" e 4 "sem movimento".
- A coluna D fica "… — cadastro de outra filial: …" (ou "nota de outra
  filial") e a coluna E recebe a descrição.
- As colunas G, AS, AT e AX são preenchidas quando estavam vazias.
- A coluna nova **BN** ("v12: ORIGEM DA DESCRIÇÃO") traz a filial, o CNPJ e a
  competência do 0200 (ou a nota). Ela avisa quando a rede tem mais de um
  texto para o código.
- Na aba Sem par, a origem fica na coluna nova N.

**O que não foi feito.** O de-para **não** foi procurado de novo com esses
textos.

**Validação contra a v11** (sem a coluna C do usuário):

- 337.457 linhas nas duas;
- só mudaram D, E, G, AS, AT, AX e BN, e só nas 1.277 linhas;
- o rateio ficou igual (6.114 linhas, 1.974 grupos);
- a aba Sem par tem 5.255 linhas nas duas versões;
- nenhuma linha ficou sem descrição na saída.

O PROCV da coluna C da v11 achou descrição para 244 das 1.231 linhas: 217
iguais às da v12 e 27 do mesmo produto escrito de outro jeito. As outras 987
davam `#N/A`.

Apoio: "Saída sem entrada - compras do mesmo código em outros anos (v11)", de
14/12. Separa descrição aproximada e divergente, com o valor de compra das
duas pontas, o código, o NCM e o CFOP.

## Como se faz uma versão nova

1. **Gerar do zero, por script.** O script é uma cópia do da versão anterior,
   com uma mudança. Ele lê o v5 aba por aba (openpyxl em modo só leitura) e
   grava em fluxo (xlsxwriter `constant_memory`). A versão anterior nunca é
   editada.
2. **Uma mudança por versão.** O resto fica igual, e a validação prova isso.
3. **Leia-me em camadas.**
   - Abre com "NESTA VERSÃO (vNN, data)", dizendo por quê e como.
   - As versões anteriores vêm logo abaixo, como "VERSÃO ANTERIOR".
   - O texto do v5 fecha a aba.
4. **Coluna nova vai no fim** (a v12 pôs a BN depois da BM). Assim nada muda de
   lugar e as fórmulas do usuário continuam apontando para a mesma coluna. A
   linha 12 recebe a etiqueta da versão e o título começa por "vNN:".
5. **A cor diz de onde veio a linha.**

   | Cor | Origem |
   |---|---|
   | amarelo claro | fora do v5 (v6) |
   | verde | complementada (v9, v10) |
   | azul | código de entrada rateado (v11) |
   | cabeçalho verde-claro | coluna nova da v12 |

6. **Validar contra a anterior** com `valida_vNN.py`:
   - mesma quantidade de linhas;
   - comparação pela chave (filial, código), porque a ordem dos textos
     agregados das colunas T, Z e AR muda de uma execução para outra;
   - lista das colunas que mudaram;
   - prova de que nada mudou fora das linhas pretendidas.
7. **O usuário edita as versões no `Z:`.** Versão nova não leva essas edições:
   avisar na entrega. Para comparar, conferir os títulos da linha 13 e tirar as
   colunas inseridas por ele. Para ler o resultado de uma fórmula dele, usar o
   valor guardado (openpyxl com `data_only=True`).
8. **A Ficha 3 não acompanha o de-para.** Mudança pedida no de-para não vale
   para a Ficha 3 sem pedido explícito.
9. **Não sobrescrever nem apagar** versão anterior sem o usuário pedir. A
   única regerada foi a v7, no mesmo dia, ao corrigir o corte dos unificados.
   Os arquivos de apoio levam a versão no nome.
10. **Disco.** A regra do projeto é gerar no disco local e copiar para a rede
    conferindo o hash. A v12 foi a exceção: com o `C:` sem espaço, foi gravada
    direto no `Z:`. Os temporários do DuckDB e do xlsxwriter ficaram numa pasta
    no `Z:`, apagada no fim.

## O que continua aberto

- **Sem par.** A aba Sem par da v12 tem 5.255 linhas para análise manual. Item
  feito na loja e insumo não têm par item a item.
- **De-para com os textos da v12.** Não foi procurado de novo com as
  descrições trazidas de outra filial.
- **Saídas de out-dez/2025.** Quase não há XML de saída nesse período, e cerca
  de 9,5 mil NF não têm item em nenhuma fonte. Para verificar essas saídas é
  preciso o relatório do ERP ou os XML.
- **ENT→GRANEL na Ficha 3.** Está no de-para desde a v10. Na Ficha 3 ficou
  para depois.
- **Scripts fora do repositório.** Os do projeto 1 continuam fora. O processo
  virou código versionado em `backend/tools/depara_serie*.py` (abaixo), com os
  caminhos como parâmetro.

## A série em código: `tools/depara_serie.py` e `tools/depara_serie_passos.py`

Desde 14/12/2026 o processo acima é código versionado, sem nome de cliente:

- **O estado é a fonte, a planilha é a entrega.** Cada versão grava, ao lado do
  xlsx, a pasta `vNN/` com a aba Dados em parquet, as outras abas e um
  `meta.json` (colunas novas, Leia-me em camadas). A versão seguinte parte do
  estado da anterior, nunca do xlsx que o usuário edita (regra 7).
- **A v5 entra uma vez:** `depara_serie.py importar <v5.xlsx> <pasta>`. A ida e
  volta estado → xlsx → estado não perde nada (testado na base de 147 mil
  linhas e em `tests/unidade/test_depara_serie.py`).
- **Cada passo é uma função** (`passo_v6`, `passo_v8` … `passo_v12`), chamada
  por `depara_serie_passos.py vNN <pasta> ...`. O passo diz o que pretende
  mudar (linhas que entram, que saem, colunas que mudam); a validação contra a
  anterior (`validacao_vNN_contra_vMM.json`) tem de bater com isso, senão a
  planilha não é gravada.
- **A regra 4 e a 5 estão no gravador:** coluna nova no fim, com a versão na
  linha das faixas e o cabeçalho verde-claro; a cor da linha vem de `_cor`.
- A v7 (descarte amplo, superada) não tem passo.

### Aplicada à empresa 17 (projeto 32), 14/12/2026

Base: execução 239 (entradas 10/2025–08/2026, saídas 01–08/2026), razão da
execução 253. O que muda em relação ao projeto 1:

- **v5 refeita na execução 239**, com o período lido dos movimentos (o texto
  fixo "01 a 08/2026" ficou errado com a retroação de 3 meses).
- **v6:** a saída vem do relatório do ERP para todos os itens, então a linha
  "fora do v5" traz os dois blocos completos, não só a descrição do 0200. O
  código antigo já unificado na v5 não volta. As linhas novas entram também em
  Sem par, Entrada sem saída e Conferir unidade, marcadas numa coluna nova (a
  Observação, amarela, continua do analista).
- **v8:** sem XML; as fontes são a base da execução, o C170 de entrada desde
  2020 e o 0200 da CAT 42 transmitida de 2025. O par do de-para aprovado no
  sistema conta como a unificação: o código fica se o ligado tiver ST.
- **v9:** compras de jan-set/2025 pelo C170 de entrada, com o 0220 das
  próprias EFDs. O 2º caso (outro código com o mesmo EAN/descrição) não achou
  nada: quase nenhum sem par tem EAN.
- **v10:** o caso típico é o item pesado na loja, que vende pelo código com o
  marcador "(E)" da balança e entra pelo código sem ele. Pares: o de-para
  aprovado no sistema e os que dois revisores independentes confirmaram. A
  entrada do código de entrada **não** é copiada nesta versão (evita o defeito
  que a v11 do projeto 1 corrigiu).
- **v11:** o rateio põe nas linhas ligadas o bloco do código de entrada, com
  quantidade, devolução, valor e totais de ICMS/base do ST multiplicados pela
  parte; a linha do próprio código fica com a sua parte, em azul.
- **v12:** a descrição na venda já vem do relatório do ERP; o que falta é o
  cadastro. Fonte: 0200 de outra filial na base, senão a nota de entrada mais
  recente (C170 desde 2020).
- **v13 (pedido do usuário, 14/12):** a coluna D fica vazia quando a filial
  não comprou, e a E quando não vendeu. Antes, essas colunas traziam o aviso
  "— sem compra nesta filial — cadastro: …". Vazio, o filtro do Excel acha
  essas linhas na hora. A descrição do cadastro vai para a coluna nova
  "v13: DESCRIÇÃO NO CADASTRO (0200)", preenchida em todas as linhas.

## As duas planilhas que acompanham o de-para (15/12/2026)

O projeto 1 recebeu, junto com o de-para, duas planilhas de conferência. Elas
foram refeitas em código para a empresa 17, com o mesmo leiaute.

### C100 + C170 de entrada por filial: `tools/c100_c170_depara_por_filial.py`

Uma planilha por filial com as entradas da EFD ICMS/IPI (C100 + C170) cujo
código está no de-para **da mesma filial**: coluna B (COD_ITEM), C (código
antigo unificado) e J (o "mesmo produto com outro código"). Leiaute do
projeto 1: 80 colunas na ordem e com os nomes de lá (`CNPJ`, `PERIODO`, seis
do 0150, 29 do C100, as do C170 com o 0200 do item no meio, `PI` e `PF`), aba
`Planilha1`, cabeçalho azul-escuro com letra branca, painel congelado em A2.
Data, valor, quantidade e CFOP saem tipados; código com zero à esquerda fica
texto; campo vazio fica sem célula. A ordem é a da EFD (competência + linha).

- Lê cada EFD uma vez, numa parte em parquet por arquivo, com retomada (o
  `.json` ao lado da parte). Uma EFD por filial e competência: a retificadora
  ganha, depois a mais nova (`escolher_versoes` do C170 de entrada).
- Passa de 1 milhão de linhas numa filial: abre `Planilha2`.
- `_controle_c100_c170_depara.json` na pasta de trabalho diz, por filial, as
  linhas esperadas e as gravadas. A ferramenta só sai com 0 se baterem.

Uso: `c100_c170_depara_por_filial.py <destino> --origem <EFD> ... --depara
<série> --versao vNN --de AAAA-MM --ate AAAA-MM --prefixo <nome no arquivo>`.
O prefixo (nome do cliente no nome do arquivo) é passado na hora, não fica
no código.

### Saída sem entrada × compras em outros anos: `tools/saida_sem_entrada_outros_anos.py`

Para cada item "saída sem entrada" do de-para (vendeu e não tem compra no
período), as compras do **mesmo código na mesma filial** fora da janela da
base, tiradas das partes do C170 de entrada desde 2020
(`tools/c170_entradas_por_filial.py`). Devolução de venda (1202, 1411, 2202,
2411) não é compra. Uma linha por filial + código + descrição da compra.

Três abas, como a do projeto 1: **Descrição aproximada** (a compra antiga é do
mesmo produto), **Descrição divergente** (código reaproveitado, ou outra
medida) e **Leia-me** com as regras e os totais. A coluna F, "VALIDAÇÃO", é a
que o analista do projeto 1 acrescentou para conferir: vem vazia.

A triagem não ficou guardada no projeto 1; foi refeita a partir do Leia-me de
lá e conferida contra a própria planilha: a aba sai igual em 1.357 das 1.359
linhas (os dois casos que divergem estão em
`tests/unidade/test_saida_sem_entrada_outros_anos.py`).

- **Semelhança:** média, nos dois sentidos, de quanto das palavras de um texto
  aparece no outro. Abreviação conta (prefixo, pedaço de 4+ letras, consoantes
  na ordem); a medida entra como palavra; texto colado é comparado letra a
  letra. Compara com todos os textos de venda do item (coluna E, os textos de
  venda da aba "Outras descrições" e o 0200 da própria filial na base) e fica
  com o mais parecido.
- **Medida:** número com g, kg, mg, ml, l ou m, na unidade menor, 5% de
  tolerância. Contagem (C/10, 10 UN) multiplica.
- **Aproximada:** semelhança >= 60% sem medida diferente e NCM no mesmo
  capítulo; ou 2+ palavras em comum, sem medida diferente e NCM no mesmo
  capítulo; ou semelhança >= 45% com o mesmo NCM e a mesma 1ª palavra.
- **Bloco H:** as duas últimas colunas trazem a quantidade do inventário de
  motivo 01 nas datas pedidas, só o que é do informante (IND_PROP 0 e 1). O
  inventário de 31/12 é procurado nas EFD dos três meses seguintes.

Uso: `saida_sem_entrada_outros_anos.py <destino> --depara <série> --versao
vNN --c170 <partes> --janela AAAA-MM:AAAA-MM --execucao <pasta da base>
--inventario AAAA-MM-DD ... --origem <EFD> ... --rotulo-venda "jan-ago/2026"`.

Na empresa 17 a janela é jan/2025–ago/2026 (o C100_C170 usa a mesma), a
venda é de jan-ago/2026 e o bloco H é o de 31/12/2024 e o de 31/12/2025 (o
que abre a Ficha 3 de 2026). O C170 de entrada quase não traz ICMS-ST: a
planilha mostra o CST da compra, como no projeto 1.

#### EAN das duas pontas e item provável: `--item-provavel` (`tools/item_provavel.py`)

Pedido para a empresa 17 em 15/12/2026. A planilha acima só acha quem comprou o
**mesmo código**; a maior parte do valor não está aí: o frio entra pelo código
da peça e vende pelo código do fatiado. A EFD não liga os dois (não há K200,
K220, 0210, 0221 nem código anterior no 0205), então a busca é pelo EAN, pela
descrição, pelo NCM, pela quantidade e pelo preço. Sai com outro nome de
arquivo, com as abas **Por produto** (uma linha por código vendido), **Item
provável** (uma por filial + código) e **Vários para um**, e com o EAN da venda e
o da compra no fim das duas abas de outros anos. É sugestão para conferir: nada
disso entra no de-para sozinho.

- **EAN da compra:** o do 0200 na EFD da compra. **EAN da venda:** o cupom não
  traz o item, então vem do 0200 do código — da filial, de outra filial, de uma
  compra antiga ou da CAT 42 transmitida; só se nenhum tiver é que entra o do
  relatório do ERP, marcado "não escriturado". Só vale GTIN com dígito
  verificador certo, e o código interno de balança (prefixo 2) não conta.
- **Mesma descrição:** iguais depois de tirar a forma de venda (FAT, PECA, RAL,
  (E), KG, MP...); na padaria, também CRU/ASSADO/FRITO. Marca diferente, S/ contra C/
  (S/GORD x C/GORD) e PRESUNTO x APRESUNTADO não viram candidata.
- **Alta:** comprado na filial, na janela, com o mesmo EAN ou a mesma descrição,
  NCM do mesmo capítulo e preço de venda entre 0,8 e 6 vezes o custo.
  **Média:** descrição quase igual, ou compra em outro período ou outra filial.
  **Baixa:** só parecida, outra medida, pacote fechado para item vendido a peso,
  EAN diferente em produto de fábrica (outro sabor), preço que não combina ou quantidade comprada menor que 10% da vendida — o
  acerto entre lojas de 0,2 kg do fatiado (CFOP 1409) não explica a venda.
- **Vários para um** (`--familias <json>`): itens vendidos num código só e
  comprados em vários, como o salgado assado/frito da padaria. A descrição não
  liga os dois; a família é dita no JSON (`codigos`, `nome`, `compra` = regex da
  descrição) e fica fora do repositório. Nunca passa de média.
- "Sobra da compra" é comprada − vendida no próprio código, em unidade do
  cadastro. As entradas da base começam antes da venda, e vários itens podem
  apontar para a mesma peça (fatiado e ralado).

### Entrada sem saída × vendas em outros anos: `tools/entrada_sem_saida_outros_anos.py`

O contrário da anterior, pedido para a empresa 17 em 15/12/2026. Para cada item
"entrada sem saída" do de-para (entrou na base e não vendeu no período de
venda), as saídas do **mesmo código na mesma filial** em outros anos.

A EFD não serve: o cupom (CF-e SAT, C800) e a NFC-e não trazem o item. A fonte
é a CAT 42 que o próprio cliente transmitiu (`CAT5_SP_<CNPJ>_<M>_<AAAA>.txt`,
em zip, às vezes zip dentro de zip, com o mês de um ou dois dígitos): o
registro 1100 com IND_OPER = 1 é a saída por item e documento (código, CFOP,
data, quantidade — **sem valor**). O 0200 do arquivo dá a descrição, o NCM e a
unidade do mês; o 1050, o saldo. Devolução de compra (5201, 5202, 5410, 5411 e
as 6xxx) não é venda. Um arquivo por filial e mês: o de COD_FIN maior e, no
empate, o mais novo no zip.

- Leitura em paralelo (um processo por TXT), só do código-alvo da filial;
  grava `cat42_saidas/cadastro/saldos.parquet` e `cat42_leitura.json` no
  trabalho e reaproveita quando os zips e o alvo não mudaram.
- Mesmo leiaute e mesma triagem da saída sem entrada, com os blocos trocados:
  venda em outros anos (laranja) antes da compra da base (verde). Coluna nova
  "Qtd vendida depois da 1ª entrada da base": a compra que começou a sair antes
  do período de venda.
- Fecha com o bloco H das datas pedidas e o saldo final da CAT 42 de um mês
  (`--saldo-cat42 AAAA-MM`).

Uso: `entrada_sem_saida_outros_anos.py <destino> --depara <série> --versao vNN
--cat42 <zip> ... --execucao <base> --c170 <partes> --inventario AAAA-MM-DD ...
--origem <EFD> ... --saldo-cat42 AAAA-MM --periodo-entrada "..." --periodo-venda "..."`.

### Fator de conversão por CNPJ: `tools/fator_conversao_por_filial.py`

Pedido para a empresa 17 em 15/12/2026, depois que os itens prováveis da saída
sem entrada foram aprovados: validar, no CNPJ de cada filial, quantas unidades
de venda há em uma unidade da nota (1 CX12 = 12 UN).

**O 0220 sozinho não prova nada.** Na empresa 17 ele é sempre o número da sigla
(CX12 = 12), igual em todas as filiais e em todos os meses (1 exceção em 692.857).
O erro que existe é a nota com a sigla errada: a caixa lançada como UN1, ou o
quilo lançado como CX6. Por isso cada fator é confrontado com outras provas:

| Prova | Como |
|---|---|
| Arquivo de fator do cliente | mesmo código, mesmo fator (não traz CNPJ: vale para a rede) |
| Custo na rede | custo por unidade convertida ÷ mediana das filiais no mês: 0,6 a 1,6 |
| Preço de venda | custo convertido ÷ preço médio da filial: 0,3 a 1,3 |
| XML do fornecedor | qTrib ÷ qCom, casado por chave + item + valor |

A nota que sai da rede ou do preço é julgada sozinha. Outro fator só é sugerido
se já existe para o produto e põe o custo no lugar; sem fator que explique, a
diferença é de preço. O preço manda mais que a rede, porque a rede erra junto
quando a maioria lançou errado. Filial que só transfere usa o preço das lojas.

**Fator do par** (aba "Pares aprovados"): além do fator da nota, há o fator entre
a unidade do código comprado e a do vendido.

- KG com KG, e UN com UN, é 1. Peso diferente na descrição (salgado de 80G e de
  110G) não é dúvida quando o custo de uma peça cabe no preço.
- UN comprada e KG vendido é o peso da descrição (180G = 0,18).
- Caixa cadastrada como unidade ("LT 350ML CX15") sai com 15 se só assim o custo
  cabe no preço, e sempre vai para conferência.
- Nota com a sigla errada: o FATOR FINAL já usa o fator sugerido.

**A venda não precisa de fator**: o relatório traz CX e FD na sigla, mas a
quantidade já está em unidade (o preço médio é o de unidade). `conferir_venda`
mede isso a cada rodada e registra no log.

Abas: Resumo por CNPJ, Pares aprovados, A conferir, Notas a corrigir, Fator por
CNPJ e Leia-me. VALIDAÇÃO e FATOR CORRETO (amarelas) saem vazias, para o analista.
Nada entra no sistema sozinho.

Uso: `fator_conversao_por_filial.py <destino> --depara <série> --versao vNN
--c170 <partes> --execucao <base> --janela AAAA-MM:AAAA-MM
[--fator-cliente <txt>] [--aprovados <xlsx do item provável>] [--xml <pasta>]...`.

#### No leiaute do sistema: `--formato-sistema "<nome>.xlsx"`

A conferência com seis abas não serviu para validar: em 16/12/2026 o pedido foi
receber o fator "no nosso leiaute padrão", que é o do relatório **De-para** do
sistema (`cat/infraestrutura/planilhas/depara.py`), o mesmo do apoio da v8. Uma
aba só, blocos Entrada, Saída e Como se ligaram: as 22 colunas do relatório e, no
fim dos blocos Entrada e Saída, o **valor unitário mínimo, médio e máximo** (28 ao
todo). O relatório da tela continua com as 22.

`tools/depara_formato_do_sistema.py` monta as linhas e parte de `COLUNAS_DEPARA`
com o gerador do sistema: o leiaute não é copiado. Uma linha por CNPJ + código de
entrada + **unidade da nota** + código de saída.

| Coluna | O que traz aqui |
|---|---|
| Fator | unidades de venda em **uma unidade da nota**: 0220 × fator entre os códigos. Com a sigla errada, já vem o sugerido |
| Qtde que entrou | quantidade da nota × Fator, na unidade da venda. Vazia quando a compra é de outra filial ou de outro período |
| Valor unitário da entrada | custo por unidade **da venda**: o da nota ÷ Fator, só das compras do período (as de outros anos, se não houver no período). Médio = valor ÷ quantidade. Vazio sem compra |
| Valor unitário da saída | mínimo, médio e máximo que a planilha de de-para já traz |
| Decisão | `não precisa` (mesmo código), `aprovado` (par), `pendente` (o fator espera alguém), `recusado` (o analista marcou "não") |
| Vale sozinho | `sim` quando há outra prova além do 0220 |
| Explicação | a conta da linha: `10 CX12 × 12 = 120 UN1`, o custo e as provas |
| Travas | por que ficou pendente, com o número das notas |
| Avisos | `unidade: CX12 × UN1`, a filial que comprou, o período da compra, e a nota que puxou o mínimo ou o máximo a mais de 3 vezes do médio |

- **As duas descrições vêm do cadastro (0200).** Até a v0.181.0 a da entrada era o
  texto do fornecedor na nota: 115.619 linhas de código igual tinham descrição
  diferente e a planilha parecia desalinhada. O texto da nota foi para os Avisos,
  só quando a comparação mandou conferir. Sobra descrição diferente em código
  igual quando o cadastro muda de uma filial para outra.
- **Ordem do relatório da tela:** em cada CNPJ, os casados pelo código da saída,
  depois a entrada sem saída, depois a saída sem entrada. Abrir pelas pendentes
  juntava no topo os pares de código diferente. Para elas, filtrar a Decisão.
- **Entrada sem saída é esperada:** as compras cobrem 20 meses e as saídas, 8. A
  Explicação diz o período sem saída (`--periodo-saidas "jan-ago/2026"`) e os
  Avisos, a última compra e, com `--saidas-anteriores cat42_saidas.parquet` (de
  `tools/entrada_sem_saida_outros_anos.py`), até quando o código teve saída na
  CAT 42 transmitida. Devolução de compra e baixa (5927) não contam. A CAT 42 só
  tem mercadoria com ST: sem esse aviso não quer dizer que nunca vendeu.
- A quantidade de saída se repete quando o item entrou em duas unidades ou por
  dois códigos, como no relatório da tela: não serve para somar.
- **O Fator daqui não se grava na tabela de de-para.** Ela quer só o fator entre
  os dois códigos; o 0220 já é aplicado na extração e entraria duas vezes.
- `--so-formato-sistema` não regrava a planilha de conferência, que pode estar
  aberta com quem valida.
- "não" na coluna VALIDAÇÃO da aba "Descrição aproximada" recusa a compra, e a
  recusa vale para toda filial cujo par apontava para ela.

#### Itens com CFOP de ST que o CST deixava de fora: `--com-cfop-de-st`

O v5 escolhe os itens pelo **CST** (x10, x30, x60, x70). Na empresa 17 isso tirou
64.999 filial + código que a loja vendeu com CFOP de ST: o relatório do ERP traz
**CST 00** para famílias inteiras (higiene, papel, limpeza, água, ração) enquanto
elas ainda eram da ST. O CFOP é que está certo, e muda no mês em que a norma
paulista tira a família do regime:

| Família | Passa de 5405 para 5102 em | Norma |
|---|---|---|
| Perfumaria e higiene pessoal | 04/2026 | Portaria SRE 94/2025 (01/04/2026) |
| Água mineral | 07/2026 | Portaria SRE 9/2026 (01/07/2026) |
| Limpeza e ração | 08/2026 | Portaria SRE 20/2026 (01/08/2026) |

Com `--com-cfop-de-st`, entra no universo (e o fator é conferido) todo item fora do
de-para que a filial vendeu ou transferiu com CFOP x.40x, sem contar devolução.
"Decidido por" diz `CFOP de ST na venda` e os Avisos trazem o CFOP, o CST e o
período. Com isso, toda a venda com CFOP de ST da base está na planilha.

- Continua fora quem só **entrou** com CFOP de ST (29.609 itens, quase todos com a
  última entrada assim em out-dez/2025) e já vendia com 5102 em 2026.
- Esses itens também não estão na Ficha 3 do projeto, que nasceu do mesmo corte por
  CST. A próxima versão da série deve nascer com os dois critérios.

#### A outra ponta provável: `tools/pontas_soltas_provaveis.py`

A busca do item provável só ia da saída para a entrada. Esta vai também da
**entrada sem saída** para a venda, na mesma filial, e grava as sugestões no mesmo
leiaute, com o EAN dos dois lados e a coluna VALIDAÇÃO vazia. Tudo sai `pendente`.

- Só procura o que o período não explica: quem teve a última venda depois da última
  compra (CAT 42 transmitida) já fechou a conta em 2025.
- Ordem das provas: par já aprovado em outra filial, mesmo EAN, mesma descrição sem a
  forma de venda, descrição quase igual. Confiança baixa só aparece com EAN igual ou
  em item a peso.
- Calibre diferente (azeitona 28/32 × 90/110) é outro produto. A venda menor que um
  décimo da compra não a explica.
- Na descrição quase igual, as palavras que os dois lados dividem têm de servir a no
  máximo 25 códigos do cadastro. "BISC" e "CHOC" servem a 295 e ligavam qualquer
  biscoito de chocolate ao biscoito a granel da padaria. O código "MP", de nome sempre
  genérico, aceita até 90, desde que o preço seja o do custo (0,8 a 1,2).
- A explicação abre o fator quando o 0220 entra na conta: "1 unidade da nota vira 2 de
  venda (2 pela unidade da nota × 1 entre os códigos)".
- O que sobra é, em boa parte, insumo: "(ROT)", "(PAD)", "(P.FRIOS)" e "MP" entram na
  pizza, no salgado e no prato, e é a receita que sai no cupom. A planilha principal
  avisa `pode ser insumo da produção da loja`.

#### O que restou: `tools/pontas_soltas_restantes.py`

A primeira busca exige duas palavras iguais e só olha as vendas da própria filial. Esta
pega quem ficou sem sugestão, que o período não explica e que não tem par em filial
nenhuma. Leiaute igual ao da primeira, mais a coluna **POR QUE ESTÁ SEM PAR**.

- **Matéria-prima** ("MP MORTADELA (PAD) KG"): vale a compra da filial que tem todas as
  palavras da venda e custo igual ao preço da baixa (0,8 a 1,2). Entre várias, a de custo
  mais próximo. O primeiro nome da compra tem de ser o produto: "GELEIA DE DAMASCO" não é
  damasco. A medida vem da descrição, porque há "MP ... KG" cadastrado em UN.
- **"(DEV)"**: código que a loja abre para receber e devolver a nota. Só nele uma palavra
  diferente de cada lado conta como grafia; nos outros é o sabor.
- **Vários sabores**: compra "X SABORES 15G" e vende "X PISTACHE 15G".
- **Mesmo código em outra filial**: a outra ponta é o próprio item. A quantidade da outra
  loja não entra na linha; o aviso diz de qual filial ela é.
- Nenhuma sugestão sai com confiança alta. Compra que parou antes do período da base sai
  com confiança baixa e depois das outras.
- Sem candidato, a linha traz só o motivo: devolvido ao fornecedor e despesa (não precisam
  de par), parado no inventário, comprado há pouco, ou só baixa de estoque (CFOP 5927).
- `--reabrir "compra>venda,..."` refaz a busca de um par aprovado que se mostrou errado. A
  linha sai como `casado`, com a compra aprovada no aviso. Não altera o de-para.

`item_provavel._marcas` lia começo de palavra como marca abreviada: COPA virava COPACOL, e a
linguiça da marca saiu como compra da "MP COPA". `NAO_ABREVIAM_MARCA` lista as nove palavras
em que isso acontecia (COPA, PRES, CONF, LACT, CERA, DORI, TIROL, HELL, ARCO).

#### Todos os itens sem par numa planilha: `tools/pontas_soltas_todas.py`

Junta as duas buscas com o resto das pontas soltas, para a conta fechar no total. Mesmo leiaute,
com a coluna POR QUE ESTÁ SEM PAR. A coluna **Decisão** separa o trabalho:

| Decisão | O que é |
|---|---|
| `pendente` | par de códigos diferentes, para validar |
| `não precisa` | a outra ponta é o próprio código, ou foi devolvido, ou é despesa |
| vazia | sem par conhecido; o motivo está ao lado |

- A maior parte das entradas sem saída é o próprio código: a compra cobre 20 meses e a venda 8.
  A prova é a saída na CAT 42 transmitida (venda ou transferência na filial), depois a venda
  em outra filial.
- **O `cat42_saidas.parquet` precisa trazer os códigos de todas as entradas sem saída, em todas
  as filiais.** Lido só com os códigos da v13, 670 itens acrescentados depois pareciam nunca ter
  vendido.
- `--familias`: a compra em muitos códigos que a padaria vende num só, casada pela descrição do
  fornecedor. A embalagem igual à dos salgados ligou as quiches ao salgado assado.
- Mesmo código com custo fora de 0,8 a 6 vezes o preço da outra filial ganha trava: o par está
  certo, e o suspeito é a unidade da nota.

#### No leiaute de validação do de-para: `tools/pontas_soltas_para_validar.py`

O de-para se valida no leiaute da "Saída sem entrada - EAN das duas pontas e item provável", e não no
do fator. A ferramenta lê `pontas_soltas_todas.parquet` e grava duas planilhas:

- **Saída sem entrada**: "Por produto" (uma linha por código), "Item provável" (uma por filial) e
  "Rever aprovados". As colunas são as de `item_provavel.CAB_PRODUTO` e `CAB_ITEM`, mais a última,
  "Por que está sem par".
- **Entrada sem saída**: as mesmas abas do lado da compra, mais "Mesmo código" (nada a validar) e
  "Sem par" (só o motivo).

Validar pela aba "Por produto" é o caminho curto: na empresa 17, 6.587 itens viram 381 linhas.
