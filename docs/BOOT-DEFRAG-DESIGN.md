# BootDefrag — arquitetura e critérios de segurança

## Estado

**Projeto de arquitetura; não implementado e não habilitado nesta versão.**

O agendamento atual via Task Scheduler continua sendo uma operação online, executada depois que o Windows inicia. Ele não é um desfragmentador offline.

## Objetivo

Investigar uma arquitetura separada para operações offline em volumes NTFS, sem substituir o motor online existente.

## Componentes propostos

- **Planner:** inventário somente leitura dos arquivos candidatos e das operações pretendidas.
- **Volume validator:** identifica o volume por GUID, sistema de arquivos, geometria, estado de bloqueio e condição BitLocker.
- **Execution environment:** ambiente de recuperação Windows/WinPE validado, independente da sessão normal.
- **Offline backend:** implementação específica para o ambiente de recuperação. Não deve reutilizar automaticamente o backend online.
- **Write-ahead journal:** registra cada intenção e resultado antes de avançar para a próxima operação.
- **Recovery manager:** detecta execução interrompida, valida o estado real do volume e impede repetição cega de operações.
- **Boot integration:** integração reversível com o ambiente de recuperação, com caminho de retorno ao Windows normal.

## Requisitos de segurança obrigatórios

1. Não alterar a MFT, $LogFile, $Bitmap, $Boot, $BadClus ou outros metadados críticos por manipulação direta.
2. Não usar BootExecute como atalho para executar código experimental no início do boot.
3. Não iniciar operações se a identidade do volume, geometria ou sistema de arquivos não corresponder ao plano.
4. Não tentar operar em volume BitLocker bloqueado. A chave nunca deve ser armazenada no plano ou no journal.
5. Não executar em SSD/NVMe como se fosse HDD; a política de TRIM deve continuar separada.
6. Não operar em volumes dinâmicos, Storage Spaces, RAID ou controladores não validados.
7. Exigir backup e validação de recuperação antes de qualquer teste com escrita.
8. Em caso de journal inconsistente, parar e solicitar validação; nunca presumir que uma movimentação falhou ou teve sucesso.
9. Manter o agendamento atual independente e funcional.
10. Começar com testes em VHD/VHDX descartáveis e máquinas virtuais, nunca em volume de produção.

## Etapas para implementação futura

1. Prova de conceito somente leitura em WinPE.
2. Validação de montagem, identificação e desbloqueio controlado do volume.
3. Testes de journal e recuperação com falhas injetadas.
4. Implementação do backend de movimentação usando somente interfaces documentadas e suportadas no ambiente escolhido.
5. Testes de integridade NTFS após desligamento forçado e reinicialização.
6. Integração opcional na interface, com confirmação explícita e opção de desativar.
7. Revisão de segurança independente antes de habilitar para usuários.

## Critério de liberação

O BootDefrag só poderá ser anunciado como funcional quando todas as etapas anteriores passarem em Windows 10 e 11, com VHD/VHDX, BitLocker e recuperação testados. Até lá, deve permanecer ausente da interface e da inicialização.
