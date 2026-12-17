# Saídas consolidadas por registro

`backend/tools/saidas_consolidadas.py` junta numa planilha só o que a EFD e o relatório do ERP dizem da saída, somado
num nível que se lê e se cruza com o de-para. O item a item seriam centenas de milhões de linhas.

## De onde sai cada registro

| Origem | Arquivo | Tem produto? | Aba |
|---|---|---|---|
| C190 | EFD ICMS/IPI (NF-e e NFC-e) | não | C190 |
| C800 | EFD ICMS/IPI (CF-e SAT) | não | C800 |
| C850 | EFD ICMS/IPI (CF-e SAT, por CFOP/CST) | não | C850 |
| C870 | **EFD-Contribuições** (item do SAT por equipamento e dia) | sim, sem quantidade | Itens |
| Relatório | `movimentos.parquet` da execução | sim | Itens |

Toda linha leva a coluna `ORIGEM`. Origens diferentes não se somam: C800, C850 e C870 são a mesma venda; C190 e
relatório também.

## Regras

- **C870 do ICMS/IPI × o da Contribuições.** O da EFD ICMS/IPI traz quantidade, mas é filho do C860, que a empresa 17
  não escritura. O da Contribuições não traz quantidade nem unidade.
- **Valor do C870 = `VL_ITEM`.** Fecha com o C850 (R$ 59,85 de diferença em R$ 1,49 bi na empresa 17, 2025). O
  `VL_DESC` não se abate: leva o ICMS excluído da base do PIS/COFINS.
- **Quantidade do C870** vem do 1100 da CAT 42 transmitida, só do modelo 59, por filial + mês + código + CFOP. Se cobre
  menos de 98% do valor da linha, a quantidade fica vazia e o valor unitário é o da parte coberta.
- **Linha repetida do relatório** (mesma chave, mesmo número de item, mesmos valores) conta uma vez. O mesmo produto em
  dois itens do cupom conta duas.
- **CST com dois dígitos**: o relatório da NFC-e não traz a origem da mercadoria.

## Conferência

A aba "Conferência" põe cada registro contra o outro por filial e mês e diz até que dia o relatório traz NFC-e. O ERP da
empresa 17 corta a exportação por tamanho (~230 MB) sem avisar: o mês inteiro de uma loja grande para no meio. Contagem
de linhas não acusa isso; o C190 contra o relatório acusa.

## Retomada

A pasta `--trabalho` guarda o C870 somado por arquivo, as quantidades da CAT 42, o relatório somado por filial e o
`itens_por_filial.parquet` (filial + mês), de onde sai qualquer outro recorte sem reler a EFD.
