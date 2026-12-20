# O processo do de-para (CAT 42)

Como se monta, se valida e se confere o de-para de uma empresa, do começo ao fim.
Este arquivo é o roteiro. O detalhe de cada passo está nos documentos e no código
citados em cada seção.

Nenhum nome ou CNPJ de cliente entra aqui (`docs/VERSIONAMENTO.md` §5): as empresas
aparecem como `empresa NN` e `projeto NN`. O processo foi desenhado no projeto 1 e
aplicado por inteiro na empresa 17 (projeto 32), entre 19/11 e 20/12/2026.

## Por que existe

A CAT 42 controla o estoque por mercadoria. Quando a loja compra com um código e
vende com outro, o razão monta duas fichas: uma só com entradas, que não pede nada,
e outra só com saídas, que fica negativa e sai do total. O ressarcimento daquele
produto some sem aviso.

O de-para liga o código de compra ao código de venda do mesmo produto, com o
**fator** que converte a unidade da compra na da venda (1 CX12 = 12 UN). É ele que
leva a compra para a Ficha 3 certa.

Casos típicos no varejo:

- o frio entra pelo código da peça e sai pelo código do fatiado;
- o produto pesado na loja sai com o marcador "(E)" da balança e entra sem ele;
- a caixa entra com um código e a unidade sai com outro;
- o item é recadastrado e muda de código no meio do período.

## O caminho, em ordem

| # | Passo | Sai daqui | Quem decide |
|---|---|---|---|
| 1 | Montar a base | movimentos, cadastro, bloco H, C170 por filial | — |
| 2 | O motor propõe os pares | pares com prova, confiança e travas | a prova, ou o analista |
| 3 | Planilha de de-para, versão a versão | uma linha por filial + código, com a situação | — |
| 4 | Procurar as pontas soltas | sugestões para quem ficou sem par | — |
| 5 | Validar as sugestões | par aprovado ou recusado | o analista |
| 6 | Validar o fator por CNPJ | fator de cada unidade da nota, em cada filial | o analista |
| 7 | Conferir no modelo consolidado | amostra e versão completa, por produto | o analista |
| 8 | Refazer a Ficha 3 | o razão com o de-para validado | pedido explícito |

Nada do que é sugestão entra sozinho. A única exceção é o par de prova forte do
passo 2, e mesmo ele cai na revisão quando alguma trava acende.

## 1. A base

A etapa de movimentos do sistema junta:

- a EFD ICMS/IPI (C100, C170, 0200, 0220, bloco H);
- o relatório do ERP de entradas e de saídas;
- os XML, quando houver.

Para olhar além da janela da Ficha 3, entram ainda:

- o **C170 de entrada por filial** desde 2020 (`tools/c170_entradas_por_filial.py`);
- o **C100 sem item** das saídas (`tools/c100_sem_item_por_filial.py`);
- a **CAT 42 já transmitida** pelo cliente, que traz a saída por item que o cupom não
  traz.

Na empresa 17 a base é a execução 239 (entradas de 10/2025 a 08/2026, saídas de 01 a
08/2026), e a Ficha 3 de referência é a da execução 253. Duas fontes de apoio
resumem a base:

- saídas consolidadas: [`../saidas-consolidadas/`](../saidas-consolidadas/README.md);
- entradas consolidadas: [`../entradas-consolidadas/`](../entradas-consolidadas/README.md).

## 2. O motor propõe os pares

Código: `backend/cat/dominio/depara/candidatos.py` e `cat/infraestrutura/analitico/depara.py`.

**Cascata determinística antes de qualquer similaridade** (decisão de 09/09/2026). As
provas, da mais forte para a mais fraca:

1. **GTIN**: o mesmo código de barras.
2. **Sufixo que se repete**: o código de compra é o de venda mais um sufixo que
   aparece em vários pares.
3. **Kit**: "KIT 3X", `K3`. Liga com fator.
4. **Descrição e NCM**: a mesma descrição, limpa de lote e validade e sem o "(E)" da
   balança, com o mesmo NCM.

Só se propõe o grupo que **conserta alguma ficha**, ou seja, que tem um código sem
entrada ou sem saída. No grupo, fica o código de mais saídas.

**Vale sozinho** (14/10/2026) o par de GTIN ou de sufixo com confiança alta, sem kit e
com fator 1. O que separa o que vale do que espera alguém é o fator, não a confiança.

**Travas** (10/11/2026). Mesmo com GTIN ou sufixo, o par vai à revisão quando:

- as descrições têm até 20% das palavras em comum;
- o GTIN aparece em códigos de dois capítulos de NCM;
- os dois códigos convivem nas mesmas 2+ semanas;
- peso ou volume da descrição diferem mais de 10%;
- o custo é incoerente.

Com as travas, o acerto do que passa sozinho foi de 42,1% para 91,7% na empresa 29.
Mais detalhe: [`reforcos-do-depara.md`](reforcos-do-depara.md) e
`docs/DECISOES.md`.

**O que fica gravado é a discordância.** Recusar ou mudar o destino grava a decisão,
e a decisão vence a regra nas rodadas seguintes.

**Relatório do de-para** (`cat/infraestrutura/planilhas/depara.py`). Uma linha por
par e por código solto, com o bloco Entrada e o bloco Saída lado a lado. A ponta
vazia mostra o que falta decidir. É o **leiaute padrão** para validar par e fator:
antes de montar planilha nova, usar este.

## 3. A planilha de de-para, versão a versão

Código: `tools/depara_serie.py` e `tools/depara_serie_passos.py`. História completa:
[`../depara-planilha/README.md`](../depara-planilha/README.md).

Uma linha por **filial + código**, com:

- o bloco de entrada e o de saída;
- a situação ("não precisa: compra e venda no mesmo código", "sem par: saída sem
  entrada", "só entrada na base"...);
- o "mesmo produto com outro código", que é o par.

Cada versão parte do estado da anterior e muda **uma coisa só**:

| Versão | O que muda |
|---|---|
| v5 | a base, com o de-para por EAN ou descrição idêntica |
| v6 | entram os itens com Ficha 3 que não tinham linha de ST |
| v8 | sai só o código sem nenhuma possibilidade de ST (CST, CFOP de ST ou base de ST, em qualquer filial e ano) |
| v9 | entram as compras do ano anterior para quem não comprou no período |
| v10 | entram os pares de código diferente (ENT → GRANEL, caixa → UN, "(E)" da balança) |
| v11 | rateio da compra do código de entrada pela venda de cada código que ele abastece |
| v12 | descrição e origem para o código sem 0200 na própria filial |
| v13 | campo vazio no lugar do aviso, e o cadastro numa coluna própria |

Regras da série:

- o estado em parquet é a fonte, e a planilha é só a entrega;
- coluna nova vai no fim;
- a cor da linha diz de onde ela veio;
- cada versão é validada contra a anterior pela chave filial + código;
- versão anterior não se edita nem se apaga.

Na empresa 17 o v13 tem 154.804 linhas.

## 4. As pontas soltas

Para quem ficou sem par, a busca sai da planilha e vai às compras e vendas de outros
anos e de outras filiais. São sempre **sugestões**, com a coluna VALIDAÇÃO vazia.

| Ponta | Ferramenta | Como procura |
|---|---|---|
| Saída sem entrada | `saida_sem_entrada_outros_anos.py` | compras do mesmo código, na mesma filial, fora da janela (C170 desde 2020) |
| Saída sem entrada | `item_provavel.py` (`--item-provavel`) | EAN das duas pontas, descrição sem a forma de venda (FAT, PECA, KG, "(E)"), NCM, quantidade e preço |
| Entrada sem saída | `entrada_sem_saida_outros_anos.py` | vendas do mesmo código na CAT 42 transmitida |
| As duas | `pontas_soltas_provaveis.py`, `pontas_soltas_restantes.py` | par aprovado em outra filial, EAN, descrição, matéria-prima, "(DEV)", vários sabores |
| Todas juntas | `pontas_soltas_todas.py` | junta as buscas, com o motivo de quem continua sem par |

A EFD não liga os dois códigos (não há K200, K220, 0210, 0221 nem código anterior no
0205). Por isso a busca é por evidência:

- **EAN:** só vale GTIN com dígito verificador certo, e o código de balança (prefixo
  2) não conta.
- **Descrição:** marca diferente, S/ × C/ e PRESUNTO × APRESUNTADO não viram
  candidata.
- **Preço:** o preço de venda tem de ficar entre 0,8 e 6 vezes o custo.

O que sobra é, em boa parte, insumo da produção da loja ("MP", "(PAD)", "(ROT)").
Nesse caso a receita sai no cupom, e não há par item a item.

## 5. A validação

O de-para se valida no leiaute da **"EAN das duas pontas e item provável"**
(`tools/pontas_soltas_para_validar.py`):

- a aba **Por produto** tem uma linha por código vendido, e é o caminho curto (na
  empresa 17, 6.587 itens viraram 381 linhas);
- a aba **Item provável** tem uma linha por filial;
- **"não"** na VALIDAÇÃO recusa a compra, para toda filial cujo par apontava para ela.

O que o analista aprova volta ao sistema como decisão do de-para.

Aprovado não quer dizer certo. Na empresa 17 os pares foram aprovados em bloco, e uma
varredura depois achou 35 errados. Exemplos: macaron ligado a bolinho, e a
matéria-prima "MP COPA" ligada à linguiça da marca, porque o começo da palavra era
lido como marca abreviada. Esses voltam na aba **Rever aprovados**.

## 6. O fator de conversão por CNPJ

Código: `tools/fator_conversao_por_filial.py` e `tools/depara_formato_do_sistema.py`.

O 0220 sozinho não prova nada: na empresa 17 ele é sempre o número da sigla (CX12 =
12), com 1 exceção em 692.857 linhas. O erro que existe é a **nota com a sigla
errada**, como a caixa lançada como UN1. Cada fator é confrontado com:

- o arquivo de fator do cliente;
- o custo nas outras filiais (0,6 a 1,6 da mediana do mês);
- o preço de venda da filial (0,3 a 1,3);
- o XML do fornecedor (qTrib ÷ qCom).

Além do fator da nota, há o **fator do par**, entre a unidade do código comprado e a
do vendido:

- KG com KG é 1;
- UN comprada e KG vendido é o peso da descrição;
- a caixa cadastrada como unidade vai sempre para conferência.

A venda não leva fator: o relatório já conta em unidade.

**Entrega no leiaute do sistema** (`--formato-sistema`). São os blocos Entrada, Saída e
Como se ligaram, com o **valor unitário mínimo, médio e máximo** de cada lado. Cada
linha tem a Decisão (`não precisa`, `aprovado`, `pendente`, `recusado`), as Travas e
a Explicação com a conta (`10 CX12 × 12 = 120 UN1`).

O fator daqui **não** se grava na tabela de de-para, que guarda só o fator entre os
dois códigos. O 0220 já é aplicado na extração e entraria duas vezes.

**CFOP de ST com CST 00** (`--com-cfop-de-st`). Na empresa 17 o relatório do ERP traz
CST 00 para famílias inteiras ainda na ST (higiene, papel, limpeza, água, ração). O
corte por CST tirava 64.999 filial + código vendidos com CFOP 5405, e com esta opção
eles entram.

## 7. A conferência no modelo consolidado

Código: `tools/modelo_consolidado.py`. Detalhe:
[`../modelo-consolidado/README.md`](../modelo-consolidado/README.md).

O de-para validado é conferido no relatório "CAT 42 - Ressarcimento consolidado por
produto", o modelo de 84 colunas usado como referência. Uma linha por filial +
código de venda, com o par ao lado. A conta é a mesma da razão:

- o de-para leva todo o movimento do código de compra;
- o 5929 baixa o estoque;
- X.949 e uso e consumo ficam fora.

Assim a planilha prova se a Ficha 3 leu certo.

- **Amostra:** 1.000 itens em 24 situações (sugestão, par pendente, rateio, fator de
  embalagem, CFOP 5405 com CST 00, transferência, perda, estoque negativo...). Serve
  para validar a leitura antes de rodar a base toda.
- **Versão completa** (`--completo`, 18/12/2026): todo item do de-para, cada um na
  primeira situação em que se encaixa.
- **Só o que vai para a CAT** (18/12 e 20/12/2026, na amostra e na completa). Sai a
  linha de:
  - entrada e saída sem ST nos dois lados;
  - só entrada, sem ST na entrada;
  - só saída, sem ST na saída.

  **Quem diz se o lado tem ST é o CFOP.** O CST sozinho não basta: a venda 5102 com
  CST 60 e ICMS próprio destacado é tributação normal. As colunas "ST na entrada" e
  "ST na saída" dizem por onde se sabe: CFOP e CST, só pelo CFOP, pela base do ST, ou
  "Não, só o CST".

  A regra veio da validação da amostra. Em 20/12/2026 o analista devolveu a planilha
  com uma aba de observações: as três regras acima e dois exemplos. Um deles era a
  venda 5102 com CST 60, que a regra de 18/12 deixava passar porque o CST bastava.
  Na empresa 17:

  | | Ficam | Entrada e saída | Só saída | Só entrada | Saíram |
  |---|---:|---:|---:|---:|---:|
  | Amostra | 902 | 707 | 144 | 51 | 98 |
  | Versão completa | 130.992 | 118.447 | 10.109 | 2.436 | 24.027 |

  Antes do filtro de ST a versão completa tinha 155.019 linhas. Com a regra de 18/12
  ficavam 13.332 só com saída e 2.456 só com entrada. O CFOP tirou mais 3.223 só com
  saída e 20 só com entrada.
- **Situação no de-para:** sai da própria linha, no formato `<o par>: <o que a linha
  tem>` (por exemplo, "Par aprovado: entrada e saída"). Não sai do texto da série,
  que é anterior aos pares aprovados depois dela.
- **Descrição:** uma por linha. Com par, a da saída; sem par, a mais completa.
- **Prova da saída:** a cadeia C100 → C190 → item mostra que a saída é da própria
  loja. Na empresa 17 nenhuma nota de saída é de fornecedor. O que distorce é a saída
  que não é venda (transferência, perda, devolução).

## 8. Do de-para à Ficha 3

A montagem da razão (`gravar_depara`, em `cat/aplicacao/casos_de_uso/montar_razao.py`)
aplica o de-para: a decisão primeiro, depois os pares que valem pela prova.

- **A Ficha 3 não acompanha o de-para sozinha.** Mudança no de-para só vale para a
  Ficha 3 com pedido explícito, e a razão tem de ser refeita.
- A razão **não divide** a compra de um código entre dois de venda: cada origem tem
  um destino só. A planilha divide pela venda (o rateio), e a coluna "Por que difere"
  do modelo consolidado mostra onde isso pesa.
- A Ficha 3 só abre o código que teve saída com CST 60 em alguma loja. O resto é
  não-participante.

## Regras adotadas

- **Nada entra sozinho**, menos o par de prova forte sem trava. Sugestão é sugestão
  até alguém validar.
- **O leiaute é o do sistema.** O pedido traz o recorte, não o leiaute.
- **Campo vazio, não aviso.** Dado ausente fica em branco, e o apoio vai em coluna
  própria. Aviso no lugar do dado atrapalha o filtro.
- **Situação e descrição saem da linha**, nunca de um texto anterior.
- **Quem diz se o item tem ST é o CFOP**, e na entrada também a base do ST. O CST
  sozinho não conta.
- **Entrada** é a compra, com a devolução ao fornecedor negativa. **Saída** é venda,
  transferência, perda e 5929, com a devolução do cliente.
- **Par com a compra em outra filial** vai para a Trava e não soma na entrada.
- **Rateio** da compra pela venda de cada código que ela abastece.
- **Gerar no disco local**, copiar para a rede conferindo o hash, e nunca sobrescrever
  o que o analista está validando.

## O que está aberto na empresa 17 (20/12/2026)

- **Refazer a Ficha 3 com o de-para atual.** Parte dos pares foi aprovada depois da
  razão da execução 253.
- **Loja 15, junho de 2026:** a Ficha 3 contou linha repetida do relatório de saída.
- **CFOP 5405 com CST 00:** entra no de-para e no fator. Na Ficha 3 ainda espera
  decisão.
- **Venda 5102 com CST 60 (20/12/2026):** sai da planilha do modelo consolidado, mas
  a Ficha 3 ainda abre o item pelo CST. Falta decidir se sai dela também.
- **Só devolução ao fornecedor no período (20/12/2026):** 9 linhas da amostra que o
  analista marcou como "somente entrada" saíram como "sem entrada nem saída no
  período". Foram compradas em out–nov/2025, têm estoque inicial e, de janeiro a
  agosto, só tiveram devolução 5411, que é CFOP de ST. Falta decidir se a devolução
  conta como movimento. Na versão completa, quantas das 3.712 linhas sem movimento
  estão no mesmo caso ainda não foi contado.
- **Par pendente:** soma na Entrada da amostra, mas não na Ficha 3. Falta decidir se
  sai da conta até ser aprovado.
- **Série v13:** as colunas de devolução estão trocadas de lado. A Ficha 3 trata
  certo.

## Ferramentas

Todas em `backend/tools/`. Os caminhos e o nome do cliente entram por parâmetro, pelo
lançador, e nunca ficam no código.

| Ferramenta | Para quê |
|---|---|
| `c170_entradas_por_filial.py` | C170 de entrada por filial e mês, desde 2020 |
| `c100_sem_item_por_filial.py` | C100 e C190 das saídas, sem item |
| `entradas_consolidadas.py`, `saidas_consolidadas.py` | a base resumida, com a origem do dado |
| `depara_serie.py`, `depara_serie_passos.py` | a planilha de de-para, versão a versão |
| `c100_c170_depara_por_filial.py` | entradas da EFD dos códigos do de-para, por filial |
| `saida_sem_entrada_outros_anos.py`, `item_provavel.py` | sugestões para a saída sem entrada |
| `entrada_sem_saida_outros_anos.py` | sugestões para a entrada sem saída |
| `pontas_soltas_*.py` | as duas buscas, o que restou e a planilha de validação |
| `fator_conversao_por_filial.py`, `depara_formato_do_sistema.py` | o fator por CNPJ, no leiaute do sistema |
| `modelo_consolidado.py` | a conferência no modelo consolidado (amostra e completa) |
