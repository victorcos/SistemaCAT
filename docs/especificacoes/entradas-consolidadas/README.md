# Entradas consolidadas por registro

`backend/tools/entradas_consolidadas.py` é a irmã de [saidas-consolidadas](../saidas-consolidadas/README.md): mesmo
leiaute, uma linha por código + CFOP + CST + unidade + origem, todas as filiais somadas.

## De onde sai cada registro

| Origem | Arquivo | Tem produto? | Aba |
|---|---|---|---|
| C170 | partes de `c170_entradas_por_filial.py` | sim | Itens |
| Relatório, nota com C170 | `itens_do_relatorio.parquet` da execução | sim | Itens |
| Relatório, nota sem C170 | o mesmo, para a nota de `c100_sem_item_por_filial.py` | sim | Itens |
| C190 | EFD ICMS/IPI, separado em nota com e sem C170 | não | C190 |
| Relatório, nota em nenhuma EFD | o mesmo | só por CFOP | Fora da EFD |

O total das entradas é C170 + "nota sem C170". A "nota com C170" é a mesma compra do C170 e não se soma a ela.

## Regras

- **Filial e mês do relatório** vêm da chave na EFD, não do arquivo do ERP: cada chave está em uma filial só.
- **Quantidade.** O C170 conta embalagem e a sigla traz o número de unidades (CX12, FD6). O relatório conta unidade,
  mesmo com a sigla CX. Na empresa 17, 2026, a quantidade do relatório ÷ a do C170 é o número da sigla em 2.300.670 de
  2.301.976 pares nota + código (99,94%). O resto é peso arredondado na sigla (KG9.6, KG13.8).
- **ST.** O `VL_ITEM` do C170 já inclui o ST e o IPI, sem destacar; por isso o C170 fecha com o C190. O relatório traz o
  item sem o ST e o ST em coluna própria: C170 ≈ relatório + ST.
- **VALOR DO ITEM** = `VL_ITEM` − `VL_DESC`.
- **Fornecedor principal** é o de maior valor na linha consolidada.

## Conferência

A aba "Conferência" compara, por filial e mês, C170 × C190 e relatório × C170. Ela mostra onde o relatório do ERP falha:
mês que não veio, arquivo com a chave em notação científica, arquivo só com saídas.

## Retomada

A pasta `--trabalho` guarda o C190 lido por EFD e o `itens_por_filial.parquet` (filial + mês).
