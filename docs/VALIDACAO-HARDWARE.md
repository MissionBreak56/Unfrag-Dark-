# Validação em hardware físico

A validação do GitHub Actions usa discos virtuais do runner. Ela comprova o comportamento em Windows/NTFS automatizado, mas não substitui testes em SSDs e HDDs físicos, controladores SATA/NVMe e diferentes firmwares.

## Antes de testar

- Faça backup dos dados importantes.
- Use uma unidade NTFS secundária ou um VHDX descartável. Não comece desfragmentando a unidade do Windows.
- Execute o terminal como Administrador.
- Registre o modelo e o tipo do disco, a versão do Windows e o sistema de arquivos.
- Não compartilhe número de série, identificadores pessoais ou caminhos que revelem dados privados.

## Coleta inicial, sem mover arquivos

No terminal, execute:

```powershell
unfrag health --json
unfrag analyze X:
```

Substitua `X:` pela letra da unidade de teste. Guarde a saída e confirme que a análise termina sem erro. Para SSD, confirme que o programa identifica o tipo de mídia e oferece TRIM em vez de recomendar desfragmentação convencional.

## Teste controlado

1. Crie um VHDX descartável, monte-o e formate-o como NTFS.
2. Copie arquivos de teste não importantes para esse volume.
3. Execute a análise e registre o número de arquivos fragmentados e extents.
4. Faça a operação de desfragmentação somente nesse volume descartável.
5. Compare SHA-256 dos arquivos antes e depois.
6. Em SSD físico, teste somente a otimização TRIM; não force desfragmentação convencional.
7. Repita após reiniciar o Windows e confira se não houve erros no Visualizador de Eventos.

## Dados a registrar

- Windows (edição, versão e build):
- Unidade testada (VHDX/SSD/HDD):
- Modelo e interface (SATA/NVMe/USB):
- Sistema de arquivos:
- Resultado de `unfrag health --json` (remova série e dados pessoais):
- Resultado de `unfrag analyze X:`:
- Arquivos testados e hashes antes/depois:
- Resultado da operação:
- Erros ou avisos:

## Critério de aprovação

Aprovar somente se a análise terminar sem erro inesperado, os arquivos mantiverem seus hashes, não houver corrupção ou perda de dados, o tipo de mídia for identificado corretamente quando o Windows o informar e a operação respeitar as restrições de SSD. Resultados ausentes do firmware (por exemplo, temperatura ou S.M.A.R.T.) devem ser registrados como indisponíveis, não como falha automática.

**Limite atual:** o CI não representa hardware físico variado. A etapa física permanece pendente até ser executada em uma máquina e unidade reais.


## Auditoria das divergências entre MFT e leitura clássica

Para comparar a enumeração bruta da MFT com os extents consultados individualmente ao Windows, execute em um volume NTFS de teste, com PowerShell aberto como Administrador:

```powershell
python tools/audit_mft.py X: --output D:\\auditoria\\mft-audit.json
```

O utilitário não move, desfragmenta nem altera os arquivos de origem. Ele grava o JSON no caminho passado em `--output`; salve-o em outro volume para evitar gravações no volume examinado. A partir do schema 2, a coleta faz uma fotografia da árvore antes da leitura bruta da MFT, inclui arquivos pequenos nos dois métodos e registra falhas de enumeração de diretórios e consultas por arquivo. Os estados incluem `match`, `extent_mismatch`, `size_mismatch`, `missing_from_mft`, `missing_from_classic`, `unavailable_extents`, `changed_during_audit` e `not_compared`. Falhas de consulta não são interpretadas como divergência: aparecem em `file_errors`/`directory_errors` e resultam em `not_compared`. A comparação de metadados não detecta toda alteração de alocação que ocorra sem mudança de tamanho, mtime ou atributos.

Faça a coleta preferencialmente em um volume de teste estável. Antes de compartilhar o JSON, revise e remova caminhos e nomes privados. Para investigar as 44 divergências históricas, é necessário executar essa auditoria no mesmo volume e cenário que geraram a comparação original; os dados antigos não foram preservados no repositório, então uma execução nova não prova retroativamente a causa das 44 diferenças.
