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
| Amostra | começo | situação, o que conferir, validação (sim / não) e observação |
| Filial | começo | CNPJ e nome da filial |
| De-para | ao lado do item | EAN, situação no de-para, código de compra, descrição, EAN, como se ligaram, decisão, parte da compra, fator, trava |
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

## A amostra

`SITUACOES` define 24 grupos e a cota de cada um (somam 1.000; `--itens` muda o total na mesma proporção). Em cada grupo:
metade dos candidatos pelo maior valor, metade ao acaso (por hash, para sair igual de novo), revezando filiais e sem
repetir código enquanto der. Vaga que sobra num grupo vai para os últimos.

O candidato tem de estar na Ficha 3, menos nos dois grupos que mostram quem fica fora dela (CFOP 5405 com CST 00 e
vendido sem CST 60). Nos grupos de código diferente, a compra do par tem de estar na filial e no período; o par aprovado
sem essa compra tem grupo próprio. Sem essas travas, na primeira rodada da empresa 17, 155 de 1.000 itens não tinham
Ficha 3 e 116 de 170 itens de "código diferente" não tinham entrada.

## Prova da saída

A aba "Prova da saída" desce a hierarquia da EFD para a base toda:

1. C100 pela chave: quem emitiu (posições 7 a 20 da chave) × IND_OPER × IND_EMIT × modelo.
2. Item do relatório de saída → C100 de saída da mesma chave → CFOP no C190 dessa nota.
3. Para quem vai a devolução de compra (destinatário é um CNPJ que vendeu para o grupo em qualquer mês da base?).
4. O que a saída é, pelo CFOP e pelo modelo: venda em cupom, venda em NF-e, transferência, perda, devolução, outras.
5. Situação no de-para × o que a saída é.

Na empresa 17 (jan–ago/2026) nenhuma nota de saída é de fornecedor: as notas emitidas por terceiros estão só do lado
das entradas. O que a prova mostra é outra coisa: parte das saídas não é venda (transferência, perda, devolução).

## Entrada

```
modelo_consolidado.py <planilha.xlsx> --trabalho <pasta> --execucao <movimentos> --razao <Ficha 3>
    --depara <dados.parquet da série> --fatores <depara_formato_do_sistema.parquet>
    --partes-c100 <c100_sem_item_por_filial> --partes-c170 <c170_entradas_por_filial>
    [--sugestoes <planilha>]... [--itens 1000] [--empresa "..."] [--cnpj "..."] --de AAAA-MM --ate AAAA-MM
    [--so-planilha]
```

O nome e o CNPJ do cliente vão em `--empresa` e `--cnpj`, pelo lançador, nunca no código.

A conta fica guardada em `<trabalho>/amostra.pkl`. `--so-planilha` regrava a planilha a partir dela sem refazer a conta
(na empresa 17 a conta leva cerca de 28 minutos, quase tudo lendo o disco).
