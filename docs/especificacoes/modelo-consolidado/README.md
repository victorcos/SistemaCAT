# Amostra no modelo "consolidado por produto"

`backend/tools/modelo_consolidado.py` preenche, para uma amostra de itens, o relatório "CAT 42 - Ressarcimento consolidado
por produto" que serviu de referência para o leiaute do de-para (o de 84 colunas, de "RELEVÂNCIA Interestadual" a
"Não-participante"). Serve para validar a leitura com o cliente antes de preencher a base toda.

Cada linha é uma filial + código de venda. A Ficha 3 é por estabelecimento, então o modelo, que é por produto, vira
filial + produto.

## Colunas

As do modelo, na ordem dele (`modelo_consolidado_planilha.COLUNAS`), com o topo dele: título na linha 1, empresa na 3,
CNPJ na 6, período na 8, faixas na 12, títulos na 13 e dados a partir da 14. O cabeçalho das colunas do modelo é o azul
dele (#001E50); as faixas que ele não tem vão em outra cor:

| Faixa | Onde | O que traz |
|---|---|---|
| Amostra (Controle, na versão completa) | começo | situação, o que conferir, validação (sim / não) e observação |
| Filial | começo | CNPJ e nome da filial |
| De-para | ao lado do item | EAN, situação no de-para, código de compra, descrição do par a validar, EAN, como se ligaram, decisão, parte da compra, fator, trava |
| Conta do estoque | depois do Estoque Final | inicial + entradas − devoluções − saídas contra o saldo da Ficha 3 |
| Prova da saída | fim | quem emitiu cada nota de saída, pela cadeia C100 → C190 → item, e o que a saída é |

Faixa que o sistema não tem fica vazia: Interno (a venda ao consumidor está no enquadramento 0), Fator Ajuste e
Ressarcimento Ajustado (vazias também no modelo).

A formatação também é a do modelo:
- **Fonte e grade:** Arial 10, borda fina em toda célula de dado (inclusive a vazia) e sem as linhas de grade.
- **Topo:** título mesclado em azul; empresa, CNPJ e período em laranja, alinhados à direita do título. As linhas de 1 pt
  entre eles mantêm o topo compacto.
- **Faixas:** o nome de cada faixa vai mesclado sobre as colunas dela.

O que difere do modelo, e por quê:
- **"Gerado em":** sobe para a linha 11, porque as faixas da amostra começam na coluna A.
- **Painel congelado:** só o cabeçalho fica parado. Congelar as colunas da amostra tomava a tela e impedia rolar para o
  lado.
- **Texto longo:** quebra dentro da célula, com a linha fixa em 12,75 pt. Assim não invade a VALIDAÇÃO em branco ao
  lado.
- **Títulos longos:** a coluna é alargada até o título caber em 4 linhas (`linhas_do_titulo`).

Estoque, como no modelo: os números da Ficha 3, com Real = sem ajuste e Ajustado = com o estouro (a quantidade que a
Ficha 3 acrescentou ao inicial por falta de saldo). Estouro, Saldo Parcial Negativo, Unidades diversas e Não-participante são
"Sim"/"Não". Não-participante = sem Ficha 3, porque a razão só abre o código que teve saída com CST 60.

## Regras

A conta segue a da razão (`cat/infraestrutura/analitico/razao.py`), para que a amostra diga se a Ficha 3 leu certo:

- **Entradas** = compra, já na unidade da venda. A devolução ao fornecedor (5202, 5411...) entra negativa aqui.
- **Saídas** = venda, transferência, perda, 5929 e outras saídas. A devolução do cliente (1202, 1411...) fica aqui.
  O 5929 (NF-e de venda que já saiu no cupom) baixa o estoque, como a razão faz com os movimentos (decisão de
  16/09/2026); o valor vai à parte na Prova da saída.
- **Fora das duas**: X.949 e uso e consumo, exatamente o que a razão apaga dos lançamentos.
- **De-para leva tudo**: o código de compra traz para o de venda a compra, a saída (a perda lançada no código de compra,
  por exemplo) e o bloco H, como a razão faz.
- **Fator**: no C170, o do de-para por CNPJ e unidade da nota; sem ele, o do 0220 ou o número da sigla, vezes o fator do
  par. O relatório já conta unidade e só leva o fator do par.
- **Rateio**: o código de compra que abastece mais de um código de venda é dividido pela quantidade vendida de cada um
  (na unidade da venda). A razão não divide: no `depara.parquet` dela cada código de origem tem um destino só, e a
  compra vai inteira para ele. A situação "Uma compra para vários códigos de venda" existe para decidir isso.
- **Sugestão em validação** (`--sugestoes`, as abas "Item provável"): o par não vale e só entra na linha da situação
  "Sugestão aguardando validação".
- **Par com a compra em outra filial**: vai para a Trava e não soma na entrada.
- **Linha repetida do relatório** (mesma chave, item, CFOP, quantidade e valor): conta uma vez. O mês com repetição é o
  que tem mais linhas do que o maior número de item das notas.
- **Ressarcimento** e **estoque ajustado**: os da Ficha 3 já apurada (`--razao`). "Por que difere" explica a diferença
  entre a conta do estoque e o saldo da Ficha 3: abertura que não é o bloco H, linha repetida, par posterior à apuração,
  compra dividida, fator diferente do 0220, ou fora da Ficha 3 (sem saída com CST 60).

### Situação no de-para

A coluna diz `<o par>: <o que a linha tem>` (`situacao_no_depara`). Ela é tirada dos pares que entram na conta e das
próprias colunas de Entradas e Saídas da linha:

- **O par**: Mesmo código, Par aprovado, Par sugerido, Par pendente (combinados com "+" quando há mais de um),
  Par recusado, Par com a compra em outra filial, ou Sem par.
  - "Mesmo código" exige compra do próprio código no período ou antes dele.
- **O que a linha tem**: entrada e saída, só entrada, ou sem movimento. Quando há só saída, diz se houve compra antes do
  período (com o mês da última, pelo C170 por filial, que vai até 2020), se há estoque inicial, ou "saída sem entrada"
  quando não há nenhum dos dois.

O texto do v13 (`c07` da série) não serve aqui. Ele é anterior aos pares aprovados depois dele e às sugestões. Na
primeira amostra da empresa 17, 175 linhas diziam "saída sem entrada" com a compra do par já somada na Entrada. Ele
continua só na seleção dos grupos e no bloco 5 da Prova da saída, com "(v13)" no título.

### Descrição

Cada linha tem uma descrição só (`descricao_do_item`):

- **Com par**: a da saída do próprio código. O produto da linha é o código de venda. Listar a descrição de cada código de
  compra punha até 28 nomes num item só.
- **Sem par**: a mais completa (`mais_completa`: mais palavras e, no empate, mais letras), entre o 0200 e as descrições
  do relatório do ERP, de entrada e de saída. A descrição do C170 é a do fornecedor e fica de fora.

A descrição de um código de compra só aparece na coluna "Descrição do par a validar", quando o par é sugerido, pendente
ou recusado. É o que precisa ser comparado com a venda.

## A amostra

`SITUACOES` define 24 grupos e a cota de cada um (somam 1.000; `--itens` muda o total na mesma proporção). Em cada grupo:
metade dos candidatos pelo maior valor, metade ao acaso (por hash, para sair igual de novo), revezando filiais e sem
repetir código enquanto der. Vaga que sobra num grupo vai para os últimos.

O candidato tem de estar na Ficha 3, menos nos dois grupos que mostram quem fica fora dela (CFOP 5405 com CST 00 e
vendido sem CST 60). Nos grupos de código diferente, a compra do par tem de estar na filial e no período; o par aprovado
sem essa compra tem grupo próprio. Sem essas travas, na primeira rodada da empresa 17, 155 de 1.000 itens não tinham
Ficha 3 e 116 de 170 itens de "código diferente" não tinham entrada.

## O que vai para a CAT (filtro de ST)

A amostra e a versão completa ficam só com as linhas que vão para a CAT (`motivo_sem_st`). O pedido do usuário veio em
18/12/2026 para a versão completa e voltou em 20/12/2026, numa aba de observações da amostra, com dois exemplos. Sai a
linha:

| O que a linha tem | Sai quando |
|---|---|
| entrada e saída | nenhum dos dois lados tem ST |
| só entrada | a entrada não tem ST |
| só saída | a saída não tem ST |
| nem entrada nem saída no período | sempre (não há ST a mostrar) |

**Quem diz se o lado tem ST é o CFOP** (40x, 41x ou 65x), desde 20/12/2026. Até ali o CST de ST bastava. Mas um dos
exemplos do usuário era uma venda 5102 com CST 60 e o ICMS próprio destacado (R$ 6,12 em R$ 33,96), que é tributação
normal. Na entrada vale também a base do ST do relatório de entradas, que é valor de ST na nota, e não código.

O ST de cada lado vai nas colunas "ST na entrada" e "ST na saída", ao lado do item (`st_do_lado`). Tudo o que começa
com "Sim" conta como ST:

| Valor | Quando |
|---|---|
| Sim | CFOP de ST e CST de ST (10, 30, 60, 70 ou CSOSN 201, 202, 203, 500) |
| Sim, só pelo CFOP | CFOP de ST com outro CST: na saída é o 5405 com CST 00, que a Ficha 3 deixa de fora |
| Sim, pela base do ST | CFOP sem ST, mas o relatório de entradas traz base do ST (só na entrada) |
| Não, só o CST | CST de ST com CFOP sem ST. Não conta: a linha só fica se o outro lado tiver ST |
| Não | nem CFOP nem CST de ST |
| (vazio) | o lado não teve movimento no período |

As regras de CST e CFOP são as da série do de-para (`depara_serie_passos.SQL_CST_ST` e `SQL_CFOP_ST`). Na saída só conta
a que baixa o estoque: a devolução ao fornecedor e o X.949 não dizem se o item é ST. Na entrada conta a compra, com a do
par.

A Ficha 3 do sistema ainda abre o item pelo CST 60 da saída: a venda "Não, só o CST" entra nela. Tirar essas vendas da
Ficha 3 é decisão à parte, como a do 5405 com CST 00.

A conta guardada (`amostra.pkl`, `completo.pkl`) leva **todas** as linhas, e o filtro vem na hora de gravar. Assim
`--so-planilha` aplica a regra de hoje sem refazer a conta (`filtrar_guardadas`). A conta guardada antes de 20/12/2026
já vinha filtrada pela regra antiga: o que sai agora soma ao que já tinha saído. A amostra guardada antes das colunas de
ST não tem como ser filtrada e sai como está, com aviso no log.

Quantos saíram por motivo vai no topo da aba Dados e no Leia-me. A amostra perde as linhas que saem e não é completada:
continua com os mesmos itens, para não trocar o que o analista já estava conferindo.

## Versão completa (`--completo`)

Em vez da amostra, todo filial + código do de-para (os mesmos candidatos de onde a amostra sai: o v13 e os códigos de
venda dos pares). Cada linha fica na primeira situação de `SITUACOES` em que se encaixa (`todos_os_itens`); o que não se
encaixa em nenhuma vai para "Demais itens". A faixa "Amostra" passa a se chamar "Controle".

A planilha passa de 20 mil linhas e é escrita linha a linha (`constant_memory` do xlsxwriter), sem segurar as células
na memória. A conta vai para `<trabalho>/completo.pkl`.

**Memória.** Com a base toda, a linha da saída não cabe na memória de uma vez. A primeira rodada da empresa 17 passou de
1h30 só nas saídas, com 35 GB de rascunho no disco USB, e foi interrompida. Por isso:

- `detalhar_saidas` vai **filial por filial** (`_saidas_da_filial`). O `movimentos.parquet` vem agrupado por filial, e o
  filtro pelo CNPJ lê só os blocos dela. A conta é a mesma: cada item é de uma filial só;
- `liberar_memoria` solta as tabelas de cada item antes da prova da saída, que agrupa a base toda por nota.

Na empresa 17 (155.019 itens, 124 milhões de itens de saída) a rodada levou 42 minutos: 9 nas saídas das 30 filiais e
22 na prova da saída, que ainda rodou sem a `liberar_memoria`.

Resultado da empresa 17 (jan–ago/2026), de 155.019 linhas:

| Regra | Ficam | Entrada e saída sem ST | Só saída sem ST | Só entrada sem ST | Sem movimento |
|---|---:|---:|---:|---:|---:|
| CST ou CFOP (18/12/2026) | 134.559 | 15.359 | 1.343 | 46 | 3.712 |
| CFOP (20/12/2026) | 130.992 | 15.683 | 4.566 | 66 | 3.712 |

As 3.567 linhas a mais que saíram em 20/12 tinham só o CST de ST de um lado, ou dos dois. "Sim, só pelo CFOP" aparece
em 35.249 saídas e 39.819 entradas. Na amostra, saem 98 das 1.000 (56 com entrada e saída, 33 só com saída, 9 sem
movimento). A amostra refeita em 20/12 trouxe os mesmos 1.000 itens, com os mesmos valores da de 18/12. A regravação
da versão completa pela conta guardada levou 2 minutos; a amostra inteira, 25.

## Prova da saída

A aba "Prova da saída" desce a hierarquia da EFD para a base toda:

1. C100 pela chave: quem emitiu (posições 7 a 20 da chave) × IND_OPER × IND_EMIT × modelo.
2. Item do relatório de saída → C100 de saída da mesma chave → CFOP no C190 dessa nota.
3. Para quem vai a devolução de compra (destinatário é um CNPJ que vendeu para o grupo em qualquer mês da base?).
4. O que a saída é, pelo CFOP e pelo modelo: venda em cupom, venda em NF-e, transferência, perda, devolução, outras.
5. Situação no de-para (v13) × o que a saída é.

Na empresa 17 (jan–ago/2026) nenhuma nota de saída é de fornecedor: as notas emitidas por terceiros estão só do lado
das entradas. O que a prova mostra é outra coisa: parte das saídas não é venda (transferência, perda, devolução).

## Entrada

```
modelo_consolidado.py <planilha.xlsx> --trabalho <pasta> --execucao <movimentos> --razao <Ficha 3>
    --depara <dados.parquet da série> --fatores <depara_formato_do_sistema.parquet>
    --partes-c100 <c100_sem_item_por_filial> --partes-c170 <c170_entradas_por_filial>
    [--sugestoes <planilha>]... [--itens 1000] [--empresa "..."] [--cnpj "..."] --de AAAA-MM --ate AAAA-MM
    [--so-planilha] [--completo]
```

O nome e o CNPJ do cliente vão em `--empresa` e `--cnpj`, pelo lançador, nunca no código.

A conta fica guardada em `<trabalho>/amostra.pkl`. `--so-planilha` regrava a planilha a partir dela sem refazer a conta
(na empresa 17 a conta leva cerca de 28 minutos, quase tudo lendo o disco).
