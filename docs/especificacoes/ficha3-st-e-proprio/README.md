# ST retido e ICMS próprio do substituto na Ficha 3

`backend/tools/ficha3_st_e_proprio.py` separa o ICMS suportado de cada entrada da Ficha 3 em **ST retido** e **ICMS
próprio do substituto**, e diz por onde cada valor foi separado.

## Por que existe

Na compra com ST, o ICMS suportado da Ficha 3 é o imposto inteiro sobre a base de retenção: a operação própria do
substituto mais o retido (coluna 12 da Ficha 3 oficial). A razão guarda só o total (`ficha3.parquet`,
`icms_suportado`). Para saber quanto do total é ST e quanto é próprio, é preciso voltar à apuração do suportado.

Pedido do usuário em 21/12/2026: "relatório do ST e ICMS próprio do que temos na Ficha 3". O "próprio", aqui, é o do
substituto, dentro do suportado das entradas. Não é o ICMS efetivo da saída.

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
- **A saída não entra.** O estoque inicial também não, porque não é entrada. O Leia-me diz quanto ele soma.

## A planilha

| Aba | Uma linha por |
|---|---|
| Leia-me | como se separou, com o que quer dizer e quanto somou |
| Resumo | como entrou (compra, transferência recebida, devolução ao fornecedor) × como se separou, com totais |
| Filial e mês | filial e mês, com compra, transferência e devolução lado a lado |
| Item | filial + código da ficha, com ST e próprio por unidade e o ressarcimento e o complemento da ficha |

"% próprio no separado" = ICMS próprio ÷ (ST retido + ICMS próprio), sem o não separado.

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

Ficha 3 da execução 253, suportado da 251, entradas de janeiro a agosto de 2026. São 793.266 linhas de entrada,
geradas em 7 minutos.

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
