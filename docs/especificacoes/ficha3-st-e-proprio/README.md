# ST retido e ICMS próprio do substituto na Ficha 3

`backend/tools/ficha3_st_e_proprio.py` separa o ICMS suportado da Ficha 3 em **ST retido** e **ICMS próprio do
substituto**: em cada entrada, em cada saída e no saldo final. Diz por onde cada valor foi separado, e põe ao lado o
ICMS efetivo, o ressarcimento e o complemento que a Ficha 3 calculou.

## Por que existe

Na compra com ST, o ICMS suportado da Ficha 3 é o imposto inteiro sobre a base de retenção: a operação própria do
substituto mais o retido (coluna 12 da Ficha 3 oficial). A razão guarda só o total (`ficha3.parquet`,
`icms_suportado`). Para saber quanto do total é ST e quanto é próprio, é preciso voltar à apuração do suportado.

Pedidos do usuário em 21/12/2026: "relatório do ST e ICMS próprio do que temos na Ficha 3" e, em seguida, "do ST e do
próprio calculado na Ficha 3 também". O "próprio" das colunas de ST × próprio é o do substituto, dentro do suportado.
O ICMS próprio da saída é outra coisa, e vai na coluna do efetivo.

## Como cada entrada se separa

A entrada da Ficha 3 (`especie = 'entrada'`) é ligada à apuração do suportado por filial, chave, número do item e código
de compra (`codigo_original`, ou o código da ficha quando não houve de-para).

| Como se separou | Quando | ST retido | ICMS próprio |
|---|---|---|---|
| BC ST × alíquota, menos o retido informado | o suportado saiu da base do ST | o retido que o relatório do fornecedor informa para a nota e o código | a diferença |
| ICMS próprio e ST destacados na nota | o suportado saiu do documento | o resto | o ICMS destacado |
| Só o retido informado | a nota não traz base do ST | o suportado inteiro | zero: a Ficha 3 não tem o próprio dessas entradas |
| Proporção das entradas da filial que mandou | transferência valorada pela entrada de outra filial | suportado × a fração de ST das entradas de separação direta dela, no mesmo código | o resto |
| Proporção das entradas da própria filial | transferência da mesma filial, ou devolução ao fornecedor | a mesma conta, com as entradas da própria filial | o resto |
| Proporção das entradas do código na rede | a filial não tem entrada de separação direta do código | a mesma conta, com a rede | o resto |
| Não separado | nenhuma entrada do código tem separação direta | — | — |
| Sem ICMS suportado | a entrada está na Ficha 3 com suportado zero | 0 | 0 |

- **Retido rateado:** o retido informado é por nota e código. Quando o código aparece em mais de um item da nota, ele é
  dividido pelo suportado de cada item.
- **A conta fecha:** em cada linha, ST retido + ICMS próprio + não separado = ICMS suportado da Ficha 3.
- **A proporção** usa só as entradas de separação direta (as três primeiras), com suportado positivo e sem devolução.
  "Só o retido informado" entra nela como 100% ST, porque é o que a Ficha 3 tem.
- **O estoque inicial** não é entrada. O Leia-me diz quanto ele soma.

## O calculado na Ficha 3: saídas e saldo final

A Ficha 3 baixa o suportado na saída pelo **custo médio** do saldo. Com custo médio, a saída leva ST e próprio na mesma
proporção em que eles estão no saldo naquela hora, e essa proporção só muda na entrada.

Por isso basta seguir cada ficha na ordem das linhas (`numero`) e guardar, depois de cada entrada, quanto do saldo é ST
(`fracoes`):

- o saldo antes da entrada é o saldo de depois menos o suportado dela. Conferido na empresa 17: o saldo anda assim em
  todas as linhas, menos na devolução ao fornecedor maior que o estoque, em que a Ficha 3 zera o saldo;
- a razão entre esse saldo e o saldo depois da entrada anterior é o quanto as saídas do meio levaram. O ST guardado
  encolhe na mesma razão e recebe o ST da nova entrada;
- onde a Ficha 3 zera o saldo, o ST guardado zera junto. Estoque inicial com valor, se houver, entra como não separado.

Cada saída usa a proporção da última entrada antes dela (`ASOF JOIN` pelo `numero`), e o saldo final usa a da última
entrada da ficha. A saída antes de qualquer entrada consome o estoque inicial, que hoje está sem valor.

Ao lado do ST e do próprio da saída vão o que a Ficha 3 calculou nela: o **efetivo** (o ICMS próprio da operação de
saída, só nos enquadramentos 2, 3 e 4), o **ressarcimento**, o **complemento** e o **crédito da operação própria**
(art. 271, enquadramento 4).

**A conta fecha:** entradas = saídas + saldo final + o que a Ficha 3 zerou. A última linha da aba "Ficha 3 calculada"
mostra esse resto, em valor e em ST e próprio.

## A planilha

| Aba | Uma linha por |
|---|---|
| Leia-me | como a entrada se separou, com o que quer dizer e quanto somou |
| Resumo das entradas | como entrou (compra, transferência recebida, devolução ao fornecedor) × como se separou, com totais |
| Ficha 3 calculada | entradas, saídas por enquadramento, devolução de venda, saldo final e o que a Ficha 3 zerou |
| Filial e mês | filial e mês: entradas (compra, transferência e devolução lado a lado) e saídas |
| Item | filial + código da ficha (todas as fichas): entradas, saídas e saldo final, com ST e próprio por unidade |

"% próprio no separado" = ICMS próprio ÷ (ST retido + ICMS próprio), sem o não separado.

## No modelo da rede

`backend/tools/ficha3_st_e_proprio_rede.py` faz a mesma conta e escreve no leiaute do relatório "Ficha 3 da rede - ST e
ICMS próprio por filial e mês, com a divisão das entradas", que a rede recebeu em 21/12/2026 para outra empresa do
grupo. Pedido do usuário no mesmo dia: "gere no mesmo modelo".

O leiaute tem cinco abas: Resumo, Por filial e mês, Por enquadramento, Entradas e Leia-me. Cada aba traz título,
subtítulo (empresa · Ficha 3 · período), cabeçalho azul fixo com filtro e uma linha Total com `SUBTOTAL(9, …)`. As
colunas oficiais da Ficha 3 aparecem entre parênteses: (12), (15) a (21), (24) a (27).

As colunas do modelo vêm **na mesma ordem e com o mesmo sentido**, para as empresas se lerem lado a lado. O modelo só
divide o suportado onde a nota diz quanto é próprio e quanto é ST, que é a nota com ST destacado. O calculado pela base
do ST e o da transferência ficam "sem divisão".

A divisão completa desta ferramenta vai em **colunas a mais, no fim de cada aba, com o cabeçalho verde**:

| Aba | Colunas a mais |
|---|---|
| Resumo e Por filial e mês | devoluções ao fornecedor; ST, próprio e sem divisão de três grupos: entradas líquidas, baixado líquido e saldo (24) |
| Por enquadramento | o baixado em ST, próprio e sem divisão |
| Entradas | a divisão completa de cada origem |

- **Entradas líquidas** = (12) + devoluções ao fornecedor.
- **Baixado líquido** = (15) a (19) + devoluções de venda.
- Entradas líquidas − baixado líquido − saldo final = o que a Ficha 3 zerou. O Leia-me traz esse valor em ST e próprio.

Pontos em que a empresa difere do modelo:

- **Devolução ao fornecedor:** o modelo não tem essa coluna. Ela fica fora do (12), que é "compras e transferências",
  e entra como coluna a mais e como origem própria na aba Entradas.
- **Devolução de venda:** vai com sinal negativo, como no modelo, porque é o estorno da baixa.
- **Apta, o que trava e os saldos do mês** vêm da apuração do sistema (sexta etapa, `apuracao.parquet`).
  - Se a pasta de `--apuracao` não tem o arquivo, ou ele é mais velho que a Ficha 3, a ferramenta roda
    `cat.infraestrutura.analitico.apuracao.apurar` sobre a razão e grava lá. Nada vai para o banco.
  - O saldo do mês soma só as fichas que se moveram no mês (é o registro 1050). O saldo do Resumo é o de todas as
    fichas no fim do período.
- **A origem de cada entrada (aba Entradas):**
  - critério do suportado de transferência (remetente, própria filial, outra filial, cada um anterior ou posterior);
  - `precisa_estimar` (a estimar);
  - pela fonte da apuração do suportado: documento, informado pelo fornecedor, base × alíquota;
  - sem fonte;
  - devolução ao fornecedor e devolução de venda.

```
ficha3_st_e_proprio_rede.py <planilha.xlsx> --razao <pasta> --suportado <pasta> --trabalho <pasta>
    [--apuracao <pasta>] [--partes-c170 <pasta>] [--empresa "..."] [--rotulo-ficha "..."] [--memoria 5GB]
```

## Entrada

```
ficha3_st_e_proprio.py <planilha.xlsx> --razao <pasta da razão> --suportado <pasta da apuração do suportado>
    --trabalho <pasta> [--partes-c170 <partes de c170_entradas_por_filial>] [--empresa "..."] [--memoria 5GB]
```

- `--razao`: `ficha3.parquet` e `fichas.parquet`.
- `--suportado`: `suportado.parquet` e `retido_informado.parquet`, da apuração que a razão usou.
- `--partes-c170`: só para o nome das filiais. Sem ele, a coluna FILIAL fica vazia.

O nome do cliente vai em `--empresa`, pelo lançador, nunca no código.

## Empresa 17 (21/12/2026)

Ficha 3 da execução 253, suportado da 251, janeiro a agosto de 2026. São 793.266 linhas de entrada e 44.833.226 de
saída, e a planilha sai em 8 minutos.

### Entradas

| Como entrou | ICMS suportado | ST retido | ICMS próprio | % próprio |
|---|---:|---:|---:|---:|
| Compra e outras entradas | 54.002.137,03 | 26.572.754,75 | 27.429.382,28 | 50,8% |
| Transferência recebida | 40.313.749,43 | 23.408.805,28 | 16.904.944,15 | 41,9% |
| Devolução ao fornecedor | −497.287,33 | −201.600,67 | −290.920,44 | 59,1% |
| **Total** | **93.818.599,13** | **49.779.959,36** | **44.043.405,99** | **46,9%** |

- Ficaram sem separar R$ 4.766,22, em 48 devoluções de código sem compra separada em nenhuma filial.
- Na compra por BC ST × alíquota (R$ 51,96 mi), o próprio é 52,8%, e confirma a medição de 03/12/2026 no acervo de
  XML (47,2% no CST 60).
- As compras com "só o retido informado" (4.082 linhas, R$ 2,02 mi) não têm o próprio na Ficha 3.
- 241.122 entradas estão na Ficha 3 sem ICMS suportado: 160.659 compras, 54.374 transferências e 26.089 devoluções.
- O estoque inicial (9.488.489 unidades em 77.360 fichas) entrou sem ICMS suportado.

### O calculado

| Movimento | ICMS suportado | ST retido | ICMS próprio | % próprio | Efetivo | Ressarcimento |
|---|---:|---:|---:|---:|---:|---:|
| Entradas | 93.818.599,13 | 49.779.959,36 | 44.043.405,99 | 46,9% | | |
| Saída, enquadramento 0 | 76.582.232,38 | 40.121.692,72 | 36.461.450,38 | 47,6% | | 0,00 |
| Saída, enquadramento 2 | 1.308.041,94 | 687.989,41 | 620.086,84 | 47,4% | 545.508,33 | 776.576,99 |
| Saída, enquadramento 4 | 269.486,81 | 186.054,81 | 83.432,00 | 31,0% | 181.264,91 | 131.626,22 |
| Devolução de venda | −54.896,61 | −29.889,31 | −25.007,30 | 45,6% | | |
| **Saídas** | **78.104.864,52** | **40.965.847,63** | **37.139.961,93** | **47,6%** | **726.849,84** | **908.203,21** |
| Saldo final | 15.668.844,82 | 8.787.577,06 | 6.881.287,02 | 43,9% | | |
| Zerado pela Ficha 3 | 44.889,78 | 26.534,67 | 22.157,04 | | | |

- A venda a consumidor está no enquadramento 0 (decisão do projeto, como a empresa transmitiu): a Ficha 3 baixa o
  suportado dela, mas não calcula efetivo nem ressarcimento.
- A única saída de enquadramento 3 tem efetivo de R$ 76,60 e nenhum suportado.
- O crédito da operação própria (R$ 181.264,91) é o efetivo do enquadramento 4.

### No modelo da rede

A planilha sai em 11 minutos: a apuração do sistema leva 3 minutos e a divisão, 8. São 29 filiais, 227 linhas de filial
e mês, 58 de enquadramento e 343 de origem das entradas.

- **(12)** = R$ 94.315.886,46, que é compra + transferência:
  - base × alíquota: R$ 51,96 mi;
  - transferência: R$ 40,31 mi;
  - retido informado: R$ 2,02 mi;
  - nota com destaque: R$ 18 mil.
- **Colunas a mais:** fecham com as tabelas acima. Nas entradas líquidas, ST R$ 49,78 mi e próprio R$ 44,04 mi; no
  baixado líquido, ST R$ 40,97 mi e próprio R$ 37,14 mi; no saldo, ST R$ 8,79 mi e próprio R$ 6,88 mi.
- **Nenhuma das 227 competências está apta** para o arquivo digital. Em 223, a ficha foi aberta para cobrir estoque
  negativo e não há inventário no mês. Nas outras 4, só falta o inventário.
