# Histórico de mudanças

## v0.8.9
- **Ícone:** volta o desenho original em todos os tamanhos, renderizado com mais nitidez e entregue ao Windows no tamanho da barra de tarefas.

## v0.8.8
- **Abertura mais rápida:** a versão instalada agora fica em pasta, sem se descompactar a cada abertura (no Windows do CI, o carregamento caiu de cerca de 2 s para 0,14 s). As unidades são lidas em segundo plano.
- **Ícone nítido** na barra de tarefas.
- **Segurança:** as tarefas agendadas (e o início com o Windows) passam a executar uma cópia em `Program Files`, que só um administrador altera. Tarefas antigas são migradas ao abrir o programa.
- **Correção:** tarefas criadas pela interface podiam falhar porque o `.exe` sem console não conseguia escrever o progresso.
- **Mapa:** um bloco só fica amarelo quando os arquivos não movíveis são a maior parte do que há nele.
- Removida a seção "O que cada botão faz" das Opções.

## v0.8.7
- **Leitura segura:** interrompe análise e desfragmentação quando o bitmap NTFS está truncado, apresenta lacunas ou não avança, ou quando leituras de extents/MFT revelam dados inválidos ou falhas físicas.
- **Recuperação após interrupção:** adiciona journal durável por volume, registra a intenção antes de cada bloco de movimentação e confirma checkpoints depois dele; ao reiniciar, reanalisa o volume inteiro e reconcilia o estado real sem repetir movimentos ambíguos.
- **Falha segura:** erros do journal, leituras incompletas e impossibilidade de confirmar a localização de arquivos movidos bloqueiam novas movimentações em vez de continuar com um mapa possivelmente desatualizado.
- **Alertas de saúde:** faz uma leitura inicial e verificações periódicas em segundo plano, inclusive na bandeja; notifica quando um disco passa a Atenção/Ruim ou piora de nível, orienta backup/verificação e evita repetir alertas idênticos.
- **Testes:** cobre bitmap incompleto, journal persistente/corrompido, interrupção simulada durante movimento, reconciliação após reinicialização e mensagens de alerta.
- **Compatibilidade:** arquivos bloqueados ou sem permissão continuam sendo ignorados quando não há evidência de falha física de leitura; modos e opções existentes permanecem disponíveis.

## v0.8.6
- **Versão exibida:** corrige a constante interna do aplicativo, que permanecia em 0.8.4 mesmo com o pacote e a release em 0.8.5.
- **Atualização:** sincroniza a versão interna, os metadados do pacote e a versão da release para evitar identificação incorreta e reinstalações desnecessárias.
- **Testes:** adiciona uma regressão que compara a versão interna do aplicativo com os metadados instalados do pacote.

## v0.8.5
- **Auditoria MFT:** adiciona ferramenta de auditoria independente para comparar a enumeração de arquivos com os registros da MFT e identificar divergências.
- **Confiabilidade:** preserva detalhes de erros nativos, distingue falhas de consulta de extents de resultados vazios e registra snapshots de metadados antes e depois da leitura.
- **Validação:** amplia os testes de regressão e a validação Windows de MFT, desfragmentação, integridade e TRIM.
- **Documentação:** registra o procedimento de validação e os limites dos testes em hardware.

## v0.8.4
- **Atualização transacional:** prepara e verifica os executáveis antes de tocar na instalação; mantém cópia dos arquivos anteriores e restaura o conjunto se a substituição falhar.
- **Recuperação após interrupção:** grava um journal e backups fora dos executáveis; na próxima execução do instalador, detecta transações sem confirmação de commit e restaura a versão anterior.
- **Integridade:** compara tamanho e SHA-256 dos arquivos preparados antes da substituição; preserva backups quando a recuperação não pode ser concluída.
- **Testes:** cobre rollback após falha no meio da substituição, remoção de arquivos novos e recuperação de transação interrompida.


## v0.8.3
- **Atualização automática:** corrige a espera pelo encerramento do processo no Windows de 64 bits e cancela a instalação quando o Windows não confirma que o app fechou.
- **Recuperação:** mostra falhas de instalação após o fechamento do app, tenta um segundo método para reabrir o programa e informa o caminho para abertura manual quando necessário.
- **Verificação de atualizações:** deixa de abrir automaticamente o GitHub ao clicar em “Procurar atualização”; a disponibilidade e as ações aparecem na própria interface. O botão “Baixar” continua disponível quando necessário.
- **Testes:** adiciona regressões para falhas de espera do processo e para a verificação manual sem redirecionamento.

## v0.8.2
- **Desinstalador:** corrige o atalho do Menu Iniciar para iniciar `uninstall.exe` com `--uninstall`, abrindo a tela de remoção em vez da instalação.
- **Testes:** verifica que o atalho de desinstalação contém o argumento correto.

## v0.8.1
- **Desinstalação:** corrige a remoção da pasta de instalação quando arquivos do próprio desinstalador ainda estão em uso; agenda a limpeza após o encerramento e repete tentativas por até 60 segundos.
- **Versão:** sincroniza a versão exibida no aplicativo com a versão do pacote.
- **Testes:** adiciona cobertura para o agendamento da limpeza adiada.

## v0.8.0
- **MFT/4Kn:** o Update Sequence Array passa a usar o tamanho lógico do setor informado pelo NTFS; geometrias incompatíveis são recusadas e usam o método clássico.
- **Agendamento:** tarefas `ONSTART` não exigem horário que o Agendador ignora.
- **Desinstalação:** remoção seletiva de tarefas na pasta exclusiva `\\UnfragDark`, sem tocar em tarefas de outros programas; falhas ficam registradas.
- **Cancelamento:** verificação entre blocos e ressincronização após movimentação parcial.
- **Testes:** cobertura para fixups 4Kn, cancelamento durante movimentação e limpeza seletiva de tarefas.
- **Limitações conhecidas:** esta release não inclui execução real do BootDefrag offline nem a decomposição completa da GUI em controllers/views; ambos exigem implementação e validação próprias, sem ativar mecanismos de boot não verificados.


Cada versão tem uma seção `## vX.Y.Z`. O workflow de release usa essa seção como texto da release no GitHub:
**ao subir uma versão nova, escreva aqui o que mudou.**

## v0.7.0
- **Novo:** atualização automática para quem instalou pelo `UnfragSetup.exe`. Quando há versão nova, a barra de aviso ganha o botão **Atualizar agora**: o programa baixa o instalador da release, confere o SHA-256 com o `SHA256SUMS.txt` publicado, fecha, instala por cima (mantendo as configurações e os atalhos) e abre de novo sozinho.
- Versões portáteis (`UnfragDark.exe` e `unfrag.exe`) continuam com o botão **Baixar**, que abre a página da release.
- O instalador ganhou um modo silencioso interno que espera o programa fechar; o registro de cada atualização fica em `%TEMP%\unfrag-setup.log`.

## v0.6.0
- **Novo:** instalador para Windows, `UnfragSetup.exe`, com as cores do app e cantos arredondados. Instala por usuário (sem senha de administrador), cria atalhos no Menu Iniciar e na Área de Trabalho (opcional) e registra o programa em "Aplicativos instalados". A desinstalação mantém as configurações, a menos que o usuário escolha apagá-las.
- O mesmo instalador desinstala o programa (atalho *Desinstalar Unfrag Dark*).
- A versão portátil (`UnfragDark.exe` e `unfrag.exe`) continua na release.

## v0.5.0
- **Novo:** aba **Saúde** com a saúde de cada HD e SSD, no estilo do CrystalDiskInfo: estado (Bom, Atenção, Ruim), temperatura, **tempo ligado** (em horas e em anos, meses e dias), ciclos de energia, vida gasta do SSD, erros de leitura e escrita, tipo, capacidade e a tabela de atributos S.M.A.R.T. com os problemas destacados.
- **Novo:** comando `unfrag health` (`--attributes` mostra a tabela S.M.A.R.T., `--json` para scripts); o código de saída é 1 se algum disco estiver em Atenção ou Ruim.
- A aba lê os discos ao ser aberta (e de novo se os dados tiverem mais de 2 minutos), segue a unidade escolhida na lista e tem o botão *Atualizar*. Tudo é somente leitura, via PowerShell e WMI do Windows, e exige Administrador. Discos virtuais, USB e alguns controladores RAID não informam temperatura nem S.M.A.R.T.
- Validado no Windows real do CI (leitura dos discos, letras das unidades e formato da resposta); a leitura de S.M.A.R.T. de discos físicos foi testada com dados simulados no formato documentado.

## v0.4.0
- **Novo:** tempo restante estimado na análise e na desfragmentação (janela e linha de comando); as pausas não contam.
- **Novo:** botão **Pausar / Retomar**; o Parar continua funcionando durante a pausa.
- **Novo:** tarefa agendada **na inicialização do Windows** (`--frequency inicialização`), roda como SYSTEM antes de os programas abrirem arquivos. `pagefile.sys` e a MFT continuam não movíveis pela API.
- A release agora é publicada automaticamente ao subir uma versão nova na `main`, com o texto vindo deste arquivo.
- **Interface:** cartões de estatísticas com a mesma altura e abas com tamanho fixo (trocar de aba não muda mais a altura da janela).

## v0.3.2
- O botão *Procurar atualização* abre a página da última release.

## v0.3.1
- A janela lembra tela cheia, tamanho, posição e monitor ao fechar para a bandeja, sair e reabrir; tolerância ao abrir maximizada.

## v0.3.0
- **Novo:** otimização de SSD (TRIM), com botão *Otimizar SSD*, `unfrag trim` e agendamento; checagem de SSD antes da análise.
- Revisão da leitura da MFT, da linha de comando, do agendador, das configurações e da interface.

## v0.2.0
- **Novo:** tema AMOLED (preto puro); capturas de tela atualizadas.

## v0.1.9
- Cartões de estatísticas com a mesma altura; o cartão *Última execução* deixou de cortar o texto.

## v0.1.8 e anteriores
- Leitura direta da MFT (padrão), início com o Windows, ícone da bandeja por estado e aviso de versão nova.
- Aviso do Windows nunca trava; arquivos que não abrem viram "ignorados", não falhas.
- Cores personalizáveis, blocos livres em cinza, instância única e detalhe do bloco ao clicar no mapa.
- Interface azul com cartões e abas com ícones; bandeja do sistema ao fechar.
- Análise mais rápida (leitura paralela, arquivos triviais, parser de bitmap, GC pausado) e modo Espaço livre mais rápido.
- Opção de threads de leitura; correção do erro "intervalo já livre" (hard links duplicados e mapa desatualizado).
- Ícone original, dicas (tooltips) e explicação de cada modo.
