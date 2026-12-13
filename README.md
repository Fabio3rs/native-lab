# NativeLab

[Português](README.md) | [English](README.en.md)

**Plataforma atual: somente Linux.** O isolamento depende de user, PID, IPC,
network e UTS namespaces, além de bubblewrap.

> [!CAUTION]
> **NativeLab é uma prova de conceito experimental, não auditada e
> potencialmente perigosa. Não a trate como uma fronteira de segurança para
> malware, instaladores desconhecidos, dependências hostis ou dados valiosos.**

## Por que o NativeLab existe

O NativeLab nasceu de um problema prático no uso de agentes de código para
desenvolvimento e testes.

Um agente pode estar isolado enquanto edita um projeto, mas fluxos reais de
desenvolvimento frequentemente exigem processos que sobrevivem a um único
comando:

- servidores de desenvolvimento Vite/Astro;
- automação de browser com Playwright;
- aplicações gráficas sob Xvfb;
- bancos de teste e serviços locais;
- aplicações nativas que precisam se comunicar por localhost.

Uma solução comum é iniciar esses processos fora da sandbox do agente. Isso
cria uma diferença de autoridade:

```text
agente isolado
    |
    | modifica arquivos do projeto
    v
usuário aprova "npm run dev" fora da sandbox
    |
    v
dev server / hot reload executa código do projeto
com as permissões normais do usuário no host
```

Isso é especialmente indesejável quando o conteúdo do projeto pode ser não
confiável ou influenciado por entrada externa. Uma prompt injection,
dependência maliciosa, arquivo gerado ou repositório comprometido pode afetar
código posteriormente executado por uma ação de desenvolvimento aparentemente
legítima. A aprovação também é uma evidência fraca de intenção: iniciar um
servidor de desenvolvimento é uma ação normal e esperada durante testes.

O NativeLab move o workload de desenvolvimento para uma sandbox persistente:

```text
                 sessão NativeLab
             ┌────────────────────────┐
Codex ───────►│ dev server             │
              │ browser / Playwright   │
              │ Xvfb / aplicação       │
              │ processos de teste     │
              │ localhost privado      │
             └────────────────────────┘
                        │
                 sem rede do host
                 sem HOME real
                 filesystem restrito
```

Processos na mesma sessão se comunicam normalmente, inclusive por localhost,
mas permanecem isolados do host e da Internet. A propriedade pretendida é,
aproximadamente:

```text
Authority(workload) <= Authority(NativeLab session)
```

Executar outro processo de teste não deve conceder implicitamente mais
autoridade no host. Operações que realmente ampliam autoridade — como expor
outro diretório do host ou habilitar rede externa — pertencem à policy
confiável do NativeLab, não à configuração controlada pelo projeto.

Essa motivação orienta as principais decisões do projeto:

| Decisão | Propriedade pretendida |
| --- | --- |
| configuração somente no host | o projeto não pode conceder poderes a si mesmo |
| workspace atual RW | o desenvolvimento continua funcional |
| outros projetos trusted RO | referências e dependências sem modificação |
| HOME real ausente | browser e aplicações não herdam credenciais pessoais |
| `/run` privado | sockets e agentes da sessão desktop não são expostos |
| localhost privado | Vite e Playwright se comunicam sem alcançar o host |
| Internet ausente | o processo testado não recebe egress implícito |

### Modelo de ameaça

O objetivo principal é evitar escalada acidental de capabilities e
*capability laundering* em fluxos de desenvolvimento conduzidos por agentes.
O NativeLab não pretende ser uma fronteira de máquina virtual endurecida para
executar malware arbitrário.

O design prefere deliberadamente:

```text
"este programa não funciona dentro da sandbox"
```

em vez de:

```text
"execute fora da sandbox para o teste funcionar"
```

Esse segundo fallback é exatamente o que o NativeLab foi criado para evitar.

### Fluxo de exemplo

```text
Codex
  ├─ native-lab run -- bash -c 'cd web && npm run dev'
  │      └─ Astro/Vite :4321
  │
  └─ Playwright MCP
         └─ native-lab run playwright-mcp
                └─ Chromium
                     └─ http://localhost:4321
```

Os dois comandos entram na mesma sessão `bubblewrap` do workspace e, portanto,
compartilham os mesmos namespaces e o localhost privado. A entrada ocorre por
OpenSSH sobre Unix socket:

```text
native-lab run npm run dev
                    │
                    │ mesma sessão / 127.0.0.1
                    ▼
native-lab run npx @playwright/mcp ...
```

O SSH transporta stdin, stdout, stderr, EOF e exit status. Não há protocolo
próprio de daemon, multiplexador de pipes ou tmux.

## O alerta de segurança, sem eufemismos

Este PoC reduz bastante o que um processo enxerga, mas ainda compartilha o
kernel e vários recursos escolhidos do host. Um bug no kernel, no bubblewrap,
no parser, nos scripts ou na composição dos mounts pode romper as premissas.

Em particular:

- o workspace atual é persistente e read-write; código executado pode alterar
  ou apagar quase qualquer arquivo nele, exceto os metadados mascarados;
- `.env`, `*.pem`, `*.key` e outros secrets do workspace atual são acessíveis
  deliberadamente;
- `~/.npm-global` e `~/.npm`, quando existem, são montados read-only. Isso
  impede persistência pela sandbox, mas permite ler e executar conteúdo que já
  existe nesses diretórios;
- `extra_read_only` pode expor qualquer dado que o usuário colocar ali;
- `/etc` é uma visão read-only do host e pode conter informação legível pelo
  usuário;
- projetos trusted são filtrados por nomes/globs, não por classificação do
  conteúdo. Um segredo com nome inesperado continua visível;
- read-only impede escrita pela sandbox, mas não cria um snapshot imutável. Um
  processo no host ainda pode mudar uma origem montada durante a sessão;
- a ausência de Internet reduz caminhos de exfiltração, mas dados ainda podem
  ser escritos no workspace, enviados a outro processo no localhost da sessão
  ou impressos;
- o control plane compartilhado é gravável pela própria sandbox. Código dentro
  dela pode derrubar o socket, destruir chaves efêmeras ou causar denial of
  service;
- não existem cgroups, quota, limites de CPU/memória/processos, seccomp próprio,
  Landlock próprio, pidfd ou proteção contra fork bomb;
- não há isolamento de VM: todos os processos usam o kernel do host;
- a implementação é shell + Python e não recebeu auditoria de segurança.

Use somente em workspaces descartáveis ou versionados, mantenha backups e
execute apenas código cujo risco você aceita. Falha ao criar qualquer
propriedade essencial encerra o startup; não existe fallback para execução
direta no host.

## Filesystem policy v4

A raiz não é mais `--ro-bind / /`. Ela começa vazia com `--tmpfs /`, e somente
origens explicitamente permitidas são montadas:

| Visão dentro da sessão | Policy |
| --- | --- |
| `/bin`, `/sbin`, `/usr`, `/etc`, `/lib`, `/lib64` | host RO, se existirem |
| `/nix/store`, `/run/current-system/sw` | host RO, se existirem |
| `~/.npm-global`, `~/.npm` | host RO, se existirem |
| workspace canônico atual | host RW |
| `.git`, `.agents`, `.codex` do workspace | DENY |
| projetos trusted importados | host RO com masks adicionais |
| HOME real restante | não montado |
| pathname lógico do HOME | tmpfs privado RW |
| `/tmp`, `/run`, `/dev/shm` | privados RW |
| `/proc` | novo procfs do PID namespace |
| `/dev` | conjunto mínimo criado pelo bubblewrap |
| `/var`, `/home` e demais árvores | ausentes, salvo mount explícito |

O HOME mantém o pathname retornado por `getpwuid(3)`, por exemplo
`/home/fabio`, mas seu conteúdo começa privado e vazio. Os mounts npm são
aplicados por cima desse HOME. Assim, symlinks como
`~/.npm-global/bin/npm -> ../lib/node_modules/...` continuam funcionando sem
expor o restante do HOME.

`XDG_RUNTIME_DIR` dentro da sessão é `/run/user/$UID`, criado privadamente com
modo `0700`. Ele não é o `$XDG_RUNTIME_DIR` do host. Portanto D-Bus, Wayland,
PipeWire/PulseAudio, gpg-agent, ssh-agent e sockets X11 do host não atravessam
a fronteira. `/dev/shm` também é privado para permitir navegador/Xvfb sem
compartilhar a memória POSIX do host.

### Workspace atual

O resultado de `realpath "$PWD"` é o único root persistente RW. Secrets que
pertencem ao trabalho ativo continuam disponíveis:

```text
.env                 acessível
cert.pem              acessível
private.key           acessível
.git                  negado
.agents               negado
.codex                negado
```

Para caminhos protegidos existentes, NativeLab valida tipo e identidade e
aplica um mount opaco. Symlinks nesses pontos fazem o startup falhar fechado.

Quando `.git`, `.agents` ou `.codex` ainda não existe, bubblewrap precisa de um
mountpoint real sob o bind RW. A solução escolhida para este PoC é visível no
host: NativeLab cria um **diretório vazio temporário** com esse nome e o mantém
durante toda a sessão. Dentro da sandbox ele fica coberto por tmpfs mode `000`
e read-only, portanto não pode ser lido nem receber conteúdo persistente.

Ownership desses placeholders é registrado sob
`$XDG_RUNTIME_DIR/native-lab/synthetic-mounts/`. `stop` remove apenas um
placeholder ainda vazio, com a identidade esperada e sem outro holder ativo.
Múltiplas sessões são contabilizadas. Após `SIGKILL`, a próxima resolução de
policy descarta markers de PIDs mortos e recupera o estado. Se o path mudou de
tipo ou ganhou conteúdo, NativeLab falha fechado e não o apaga.

Consequência operacional: enquanto uma sessão estiver viva, ferramentas no
host verão esses diretórios vazios no workspace. Isso é uma limitação aceita e
documentada do PoC, não um detalhe invisível da implementação.

### Projetos trusted do Codex

Por padrão, NativeLab lê o config global configurado e reconhece o formato:

```toml
[projects."/mnt/projects/Projects/projeto-a"]
trust_level = "trusted"

[projects."/mnt/projects/Projects/projeto-b"]
trust_level = "untrusted"
```

Somente tabelas sob `projects` cujo `trust_level` é exatamente `"trusted"` são
importadas. Os paths são expandidos, canonicalizados, deduplicados e precisam
existir. O workspace atual mantém precedência RW. `/`, o HOME e qualquer
ancestor que exponha todo o HOME são ignorados com warning.

Cada projeto importado é RO. Os seguintes paths são negados:

```text
.git
.agents
.codex
```

Não há bloqueio padrão por extensão: certificados, chaves de teste e `.env`
dos projetos confiáveis permanecem legíveis, somente leitura. A `.ssh` e a
`.gnupg` do usuário ficam fora do HOME isolado por padrão. Sem globs
configurados, não há varredura recursiva de arquivos sensíveis.

`filesystem.trusted_project_allow_paths` aceita caminhos absolutos ou com `~/`
para arquivos e diretórios excluídos dos globs de bloqueio configurados.
Diretórios incluem seus descendentes; as exceções não concedem escrita nem
removem a proteção dos metadados na raiz dos projetos. Exemplo:

```toml
[filesystem]
extra_trusted_project_deny_globs = ["**/*.key"]
trusted_project_allow_paths = ["/caminho/projeto/tests/certs"]
```

Os matches dos globs configurados são expandidos no host antes do `bwrap` com `rg --files --hidden
--no-ignore`. Um match que seja symlink ou outro objeto inesperado aborta a
sessão. Não existe fallback silencioso que amplie acesso.

## Configuração confiável

O único config NativeLab procurado é:

```text
${XDG_CONFIG_HOME:-$HOME/.config}/native-lab/config.toml
```

Não se lê configuração do workspace, não há `--config` e não existe
`NATIVE_LAB_CONFIG`. O arquivo, quando presente, deve ser regular, pertencer ao
usuário, não ser symlink e não ter escrita para group/others.

Defaults equivalentes:

```toml
version = 1

[codex]
import_trusted_projects = true
config_path = "~/.codex/config.toml"

[filesystem]
extra_read_only = []
extra_trusted_project_deny_globs = []
trusted_project_allow_paths = []
```

`extra_read_only` adiciona paths aos defaults; não os substitui. Não existe
`extra_read_write`: o workspace permanece o único root persistente RW.
`extra_trusted_project_deny_globs` adiciona globs relativos a cada projeto
trusted. `~` e `~/...` são expandidos sem `eval` usando o HOME real.

Exemplo:

```toml
version = 1

[codex]
import_trusted_projects = true
config_path = "~/.codex/config.toml"

[filesystem]
extra_read_only = ["~/sdk-reference"]
extra_trusted_project_deny_globs = ["**/*.secret", "**/credentials.json"]
```

Tanto esse arquivo quanto o config do Codex são parseados por `python3` com
`tomllib`. O helper produz JSON canônico e argumentos NUL-delimited; ele nunca
gera shell para `eval`.

## GPU AMD por workspace

GPU é opt-in no config confiável do host. `AGENTS.md`, trust do Codex e
arquivos do projeto não concedem GPU. Configs v1 continuam funcionando sem
GPU; para habilitar, altere `version` para `2` e acrescente uma entrada:

```toml
version = 2

[gpu]
default = "none"

[gpu.workspaces."/mnt/projects/Projects/projeto-gpu"]
provider = "amd"
features = ["graphics", "compute"]
devices = "auto"
readonly_roots = ["/opt/amdgpu", "/opt/rocm-6.4.2"]
```

Os prefixos acima são exemplos de uma instalação real, não defaults. Use os
caminhos presentes no seu host; o diagnóstico mostra bibliotecas e cobertura
dos mounts. Não é necessário instalar ROCm para usar gráficos AMD.

- `graphics`: render nodes selecionados para OpenGL/EGL/Vulkan.
- `compute`: render nodes selecionados e `/dev/kfd` para ROCm/HIP.
- Ambas podem coexistir. Lista vazia ou ausência de entrada significa GPU
  desativada, inclusive seus mounts adicionais.
- `devices = "auto"` exige uma única GPU física AMD; `"all"` autoriza todas.
  Uma lista como `["0000:0b:00.0"]` seleciona endereços PCI completos. Todos
  os render nodes associados à GPU selecionada, inclusive partições, entram
  no manifest. `renderD128` não é identidade permanente.
- `readonly_roots` tem default `[]` e só é aplicado com GPU ativa. Roots
  adicionais são explícitos, RO e deduplicados; `/opt` inteiro é recusado.
  Symlinks de prefixos preservam seu destino canônico. Dependências fora das
  árvores autorizadas precisam de autorização própria; não são montadas
  automaticamente. Runtime em `/usr` ou no workspace também pode ser usado.

A chave de workspace é absoluta e canonicalizada como `realpath "$PWD"`;
a autorização é exata, sem herança para subdiretórios. Aliases conflitantes,
chaves desconhecidas, tipos errados e features inválidas causam erro.
`nvidia` é reservado e retorna **provider ainda não implementado**; não há CUDA.

O provider monta individualmente apenas os render nodes autorizados. Não
monta `/dev/dri` inteiro, `card*`, framebuffer ou `/dev/mem`. Compute exige
KFD existente e acessível. Os nodes são verificados por tipo, identidade,
PCI/vendor/driver e abertura `O_RDWR`, novamente antes dos mounts e dentro do
bootstrap. Nenhum workload é liberado se a identidade mudar.

Com GPU ativa, **`/sys` completo é montado read-only**, incluindo metadados de
outros dispositivos, topologia PCI, CPU/NUMA e KFD. Isso amplia a visibilidade
do host. Não há mount adicional de `/run/udev/data`: os testes Mesa/ROCm
funcionaram sem ele. `/usr`, `/lib` e `/etc` já disponibilizam bibliotecas,
loaders e manifests ICD, portanto não são remontados para GPU.

Nenhum driver Vulkan é forçado e variáveis como `VK_DRIVER_FILES`,
`ROCR_VISIBLE_DEVICES`, `HIP_VISIBLE_DEVICES`, `ROCM_PATH` e `LD_LIBRARY_PATH`
não são herdadas automaticamente. Se necessárias ao programa, passe-as
explicitamente com `native-lab run env ...`; visibilidade por variável não
substitui a restrição dos device nodes.

```bash
native-lab doctor gpu                  # host/config; não cria sessão
native-lab run true                    # inicializa com a policy corrente
native-lab doctor gpu --session        # também testa via SSH, sem criar sessão
native-lab run vulkaninfo --summary
native-lab run env EGL_PLATFORM=surfaceless eglinfo -B -p surfaceless
native-lab run /opt/rocm-6.4.2/bin/rocminfo
native-lab run /opt/rocm-6.4.2/bin/hipconfig --full
```

`doctor` diferencia autorização, abertura de devices, bibliotecas/manifests e
runtime; o diagnóstico padrão não comprova aceleração. `--session` verifica
uma sessão existente da policy corrente e identifica software rendering.
`rocminfo` e `hipconfig` não comprovam execução de kernel HIP. O smoke físico
compila e executa um kernel e valida os resultados dentro do NativeLab:

```bash
timeout 240 ./native-lab-gpu-smoke.sh --require-hardware \
  --readonly-root /opt/amdgpu --readonly-root /opt/rocm-6.4.2
```

Permissões do host precisam permitir leitura/escrita nos nodes, por grupos
`render`/`video` ou ACL apropriada. A eficácia deve ser testada após user
namespace e SSH; grupos não mapeados podem aparecer como `65534` sem perder
a autorização efetiva. No host testado, KFD funcionou sem ACL individual e
sem alterar grupos. Se necessário em outra máquina, ACL/udev é uma decisão
administrativa externa: NativeLab não aplica chmod, ACL, memberships ou
capabilities extras.

A GPU continua compartilhada com o host: não há exclusividade, quota de VRAM,
isolamento de desempenho nem garantia contra travamentos/reset do driver.
Acesso aos ioctls amplia a superfície do kernel. `graphics` também permite
computação pelas APIs gráficas; os nomes de features descrevem recursos
expostos, não uma proibição de tipos de algoritmos. X11/Wayland do host e
Internet continuam ausentes; displays virtuais como Xvfb podem ser iniciados
dentro da sessão e precisam de validação própria do renderer.


No host AMD testado, Xvfb + GLX escolheu `llvmpipe` (`Accelerated: no`),
e `glxgears` abriu uma janela renderizada por CPU. `vkcube` encontrou a Radeon,
mas falhou com `No DRI3 support detected` e não apresentou a janela.
`direct rendering: Yes` sozinho não comprova aceleração. Xvfb implementa um
framebuffer em memória, sem a integração DRI3 necessária nesse caminho.
Expor `/dev/dri/renderD*` não transforma Xvfb em um servidor acelerado.
EGL surfaceless e Vulkan sem apresentação são testes separados; para janelas
aceleradas será necessário validar outro servidor/compositor dentro da sessão.

O contrato de recursos separa descoberta, autorização, mounts e diagnóstico.
Um futuro provider NVIDIA poderá aproveitar conceitos de CDI/Container Toolkit,
mas precisará resolver UVM, bibliotecas compatíveis, UUIDs e capabilities próprias.
Nenhum descritor CDI ou hook do workspace será uma fonte confiável de autorização.

## USB por workspace

USB é opt-in no config confiável do host (`~/.config/native-lab/config.toml`,
ou `$XDG_CONFIG_HOME/native-lab/config.toml`). Configs v1 continuam válidos sem
USB; use v2 para autorizar acesso USBFS por libusb/PyUSB:

```toml
version = 2

[usb]
default = "none"

[usb.workspaces."/caminho/do/workspace"]
on_disconnect = "stop-session"
devices = [
  { name = "hantek", vid = "0783", pid = "5725", required = true }
]
```

Acrescente a tabela ao config existente, preservando as outras autorizações.
A chave do workspace é absoluta e canonicalizada, sem herança para filhos.
Ausência de autorização ou `devices = []` desativa USB. `name`, `vid` e `pid`
são obrigatórios; VID/PID são strings de quatro dígitos hexadecimais.
`serial` e `port` são filtros opcionais cumulativos. Exemplo de porta:
`port = "1-6.5"`. Essa topologia pode mudar após alterações no host e não
substitui um serial permanente. Sem serial/porta, exige-se exatamente uma
unidade do VID/PID. Ambiguidades, nomes duplicados, regras sobrepostas e
caminhos `/dev/...` fornecidos no config são recusados.

`required` tem default `true`. Com `false`, a ausência inicial é tolerada;
falhas de permissão ou identidade não são. Equipamentos opcionais ausentes
não são adicionados à sessão quando conectados: uma nova chamada resolve a
policy novamente. `on_disconnect` aceita somente `"stop-session"` (default),
inclusive para dispositivos opcionais que foram montados.

Somente os nós autorizados em `/dev/bus/usb/BBB/DDD` são montados. GPU e USB
compartilham `/sys` read-only: metadados de outros equipamentos podem aparecer
na enumeração libusb, mas seus nós USBFS não ficam acessíveis. Não há montagem
de `/run/udev`, portas `/dev/ttyUSB*` ou `/dev/ttyACM*`. Acesso USBFS permite
operações do dispositivo, não apenas leitura de descritores. O host deve
permitir abertura `O_RDWR`; NativeLab não altera chmod, grupos, ACL ou udev.

Com USB ativo, o Python **do sistema**, usado com `-I`, precisa de `pyudev` e
libudev. Em Debian/Ubuntu, o pacote é `python3-pyudev`. Aplicativos e o probe
precisam de libusb 1.0 (`libusb-1.0-0`). Instalar pyudev apenas no venv do
workspace não atende ao watcher host-side. USB desativado não exige pyudev. Se todos os dispositivos autorizados forem opcionais e estiverem ausentes, o doctor valida USB desativado sem exigir pyudev ou libusb.

O watcher é armado antes do Bubblewrap e revalida após assinar eventos. O supervisor verifica independentemente um heartbeat, renovado apenas após revalidação bem-sucedida, e encerra a sessão se ele ficar mais de 5 segundos sem atualização. Host,
bootstrap e acesso via SSH conferem identidade e abertura. Remoção, troca de
identidade, perda de acesso ou falha do watcher encerram a sessão inteira,
incluindo agentes executados nela. Há reconciliação adicional a cada segundo;
ela não fornece revogação instantânea garantida pelo kernel. Não há remount,
reconexão transparente ou repetição automática do comando interrompido. A
próxima chamada `run` redescobre os equipamentos. Sessões podem compartilhar
o mesmo dispositivo; conflitos de uso/claim ficam a cargo dos aplicativos.

```bash
native-lab doctor usb                # diagnóstico host/config; não cria sessão
native-lab run true                  # inicia a sessão autorizada
native-lab doctor usb --session      # verifica watcher, mounts e libusb via SSH
native-lab status
native-lab stop --all                # funciona mesmo sem o equipamento/config válido
```

`doctor usb` verifica cada regra, ambiguidades, presença, identidade sysfs,
permissões de abertura, inicialização do monitor e biblioteca libusb. Reporta
falhas por dispositivo e orienta sobre permissões udev/ACL. `--session` exige
uma sessão existente da policy atual; compara os nós expostos e enumera, abre
e lê descritores via libusb, sem claim, reset, detach ou comandos Hantek.
Falhas retornam status diferente de zero. O diagnóstico do host sozinho não
comprova acesso depois dos namespaces e SSH. Após desconexão, consulte
`daemon.log` e o motivo de revogação listado junto às outras sessões.

Testes de lógica e supervisão não precisam de hardware:

```bash
python3 -m unittest -v tests.test_usb tests.test_usb_watch tests.test_usb_integration
```

O smoke físico exige opt-in e cria configuração/runtime temporários, sem
alterar seu config. Verifica acesso, compartilhamento, reutilização e um
workspace sem autorização:

```bash
./native-lab-usb-smoke.sh --require-hardware 0783 5725
# Opcionalmente fixe a porta:
./native-lab-usb-smoke.sh --require-hardware 0783 5725 1-6.5
```

Sem `--require-hardware`, retorna 77 (não executado). Para testar desconexão
manualmente, inicie uma sessão autorizada com `native-lab run sleep 120`,
retire o equipamento e confira o encerramento/log. Reconecte e execute
`native-lab run true` seguido de `native-lab doctor usb --session`. Não há
reset/desconexão automática de hardware nos testes.

## Policy digest e identidade da sessão

`POLICY_VERSION=4`, `MANIFEST_VERSION=3`. Antes de escolher uma sessão, o launcher resolve e ordena:

- roots RW e RO;
- projetos trusted;
- masks concretos e regras DENY;
- metadata protegida;
- opções relevantes dos configs.

O JSON canônico recebe SHA-256, formando `POLICY_DIGEST`. O session id usa:

```text
workspace + NUL + profile + NUL + policy_version + NUL + policy_digest
```

Assim, adicionar/remover trust no Codex ou mudar `extra_read_only` produz outro
ID e não reutiliza uma sandbox criada com autorização anterior. O manifest
resolvido e o resumo ficam no runtime; `status` mostra digest, número de roots
RO e projetos trusted.

Uma sessão antiga não perde retroativamente seus mounts quando o config muda.
`run` e `status` informam holders de outras policies do mesmo workspace.
`stop` encerra a sessão da policy corrente; **`stop --all` encerra todas as
sessões verificáveis do workspace canônico atual**, inclusive com config
inválido ou GPU removida. A enumeração usa os manifests salvos e valida hash,
PID, start-time e pares de argumentos; identidade inconclusiva impede sinais.
Nenhuma sessão de outro workspace é selecionada por similaridade de nome.

## Ambiente e host-side TCB

O `bwrap` usa `--clearenv`. A CLI aplica a política de ambiente depois do
bootstrap da sessão, a cada `run`, inclusive quando acionado pelo MCP. Uma nova
invocação lê o ambiente exportado do seu caller. Para o MCP, esse é o ambiente
do processo servidor. Alterar valores exportados não troca o holder. Alterar a
política no TOML muda o digest da sessão.

A allowlist padrão inclui `PATH`, `CMAKE_PREFIX_PATH`, `PKG_CONFIG_PATH`,
`PKG_CONFIG_LIBDIR`, `PKG_CONFIG_SYSROOT_DIR`, `CXX_MODULE_PATH`, `XDG_DATA_DIRS`,
seletores de compilador e toolchain, flags de compilação e linking, opções de
generator e paralelismo do CMake/CTest e `PKG_CONFIG`. Tokens e credenciais cloud
ficam fora da allowlist padrão. `HOME`, `TMPDIR`, os diretórios privados XDG,
variáveis de autenticação e exibição reservadas, `LD_PRELOAD`, `LD_AUDIT`,
`BASH_ENV`, `ENV` e `NATIVE_LAB_*` ficam sob controle do Native Lab.

No config do usuário, `inherit_dev = false` desativa a lista padrão. `inherit`
autoriza nomes adicionais, `set` substitui os valores herdados e `unset` prevalece
sobre ambos, respeitando as variáveis reservadas. Sem um PATH herdado ou
explícito, o Native Lab fornece o PATH de sistema, salvo quando removido por
`unset`.

```toml
[filesystem]
extra_read_only = ["~/.local/sdk"]

[environment]
inherit = ["SDK_ROOT"]
unset = ["CFLAGS"]

[environment.set]
CMAKE_GENERATOR = "Ninja"
```

Exporte no shell os caminhos que as ferramentas consultam, como
`CXX_MODULE_PATH` para o `cxx_execute` e `CMAKE_PREFIX_PATH` para o CMake.
`extra_read_only` autoriza o acesso ao prefixo de forma independente. Use
`native-lab doctor env` para conferir a origem das variáveis e os avisos de
caminhos sem imprimir seus valores.

O PATH do caller não é usado para construir a sandbox. `bwrap`, `ssh`, `socat`,
`python3`, `rg`, `nohup` e `flock` são resolvidos por um PATH host-side fixo,
canonicalizados e rejeitados se estiverem dentro do workspace. O SSH ignora o
config pessoal do cliente com `-F /dev/null`.

Preservar o PATH remoto permite executar `~/.npm-global/bin/npm` e `npx`, mas
não garante que todo componente desse PATH tenha sido montado. `npm install -g`
no prefixo host falhar por read-only é comportamento esperado. Sem Internet,
`npx -y` só funciona quando o pacote necessário já está disponível.

## Namespaces, rede e capabilities

O holder exige:

```text
--unshare-user --unshare-pid --unshare-ipc
--unshare-net  --unshare-uts --new-session
--cap-drop ALL --die-with-parent
```

Loopback funciona entre processos da mesma sessão. O localhost do host não é
visível, a sessão não é visível pelo localhost do host e não há rota para a
Internet.

Capabilities são atualmente sempre removidas. GDB pode funcionar em alguns
casos sem `CAP_SYS_PTRACE`, dependendo de UID, relação pai/filho, Yama e seccomp.
Programas que realmente precisarem de ptrace ou outra capability exigirão um
profile futuro explícito e um novo fingerprint de policy; este PoC não oferece
essa customização ainda.

## Requisitos e instalação

- Linux com user namespaces e network namespaces habilitados;
- Bash 5.1+;
- Python 3.11+ (`tomllib` na stdlib);
- bubblewrap, socat e ripgrep;
- cliente e servidor OpenSSH;
- `flock`, `realpath`, `sha256sum`, `stat`, `awk` e ferramentas Unix usuais;
- `$XDG_RUNTIME_DIR` válido.

Mantenha juntos e executáveis:

```text
native-lab
native-labd
native-lab-session
native-lab-policy.py
native_lab_gpu.py
native-lab-gpu-probe.py
native_lab_usb.py
native-lab-usb-watch.py
native-lab-usb-probe.py
```

`XDG_RUNTIME_DIR` deve ser absoluto, existir, pertencer ao usuário, ter modo
`0700` e ser gravável/pesquisável. Ausência ou permissão diferente causa erro
explícito.

## Uso

No diretório exato que deve ser RW:

```bash
native-lab run COMMAND [ARGS...]
native-lab status
native-lab stop
native-lab stop --all
native-lab doctor gpu
native-lab doctor gpu --session
```

Exemplos:

```bash
native-lab run npm run dev
native-lab run curl http://127.0.0.1:5173
native-lab run -- sh -c 'exit 37'
echo "$?"
# 37
```

O modo padrão usa `ssh -T`: não há PTY, stdin atravessa, stdout e stderr ficam
separados e o exit status é preservado. Argumentos passam por quoting POSIX
cuidadoso. Um futuro `native-lab-exec` poderia substituir essa camada por argv
serializado e `execve(2)`.

TTY, aplicações full-screen e prompts de senha estão fora desta etapa.

### A fronteira é o `native-lab`, não a linha do shell

O launcher `native-lab` é parte do TCB e precisa ser iniciado no host. Depois
de validar/criar a sessão, ele envia ao processo SSH apenas os argumentos
recebidos após `native-lab run`. Isso não faz com que o restante de uma linha
composta seja automaticamente executado dentro da sandbox.

> [!WARNING]
> Metacaracteres não protegidos são interpretados pelo shell do host antes de
> o NativeLab receber os argumentos. Portanto, este comando é perigoso:
>
> ```bash
> native-lab run npm test && npm run build
> ```
>
> Somente `npm test` passa pelo NativeLab; se ele terminar com sucesso,
> `npm run build` é iniciado diretamente pelo shell do host.

Para executar a operação composta inteira dentro da sessão, passe o programa
do shell e seu script como argumentos do `native-lab run`:

```bash
native-lab run -- sh -c 'npm test && npm run build'
```

O mesmo cuidado vale para `||`, `;`, pipes, redirecionamentos, substituições de
comando e globs. Nos exemplos abaixo, `consumer`, o redirecionamento, `probe` e
a expansão de `*.js` pertencem ao shell externo, não ao NativeLab:

```bash
native-lab run producer | consumer
native-lab run command > /tmp/result.log
native-lab run echo "$(probe)"
native-lab run tool *.js
```

Prefira argv direto para um único processo. Quando precisar de sintaxe de
shell, coloque toda a expressão em uma string protegida passada a `sh -c` ou
`bash -c`. A aprovação no host deve cobrir o launcher confiável do NativeLab,
sem comandos adjacentes fora dele.

### Configurar o Playwright MCP no Codex

O servidor Playwright MCP pode ser iniciado diretamente dentro da sessão do
workspace. Adicione ao `~/.codex/config.toml`:

```toml
[mcp_servers.native_lab_playwright]
command = "native-lab"
args = [
    "run",
    "playwright-mcp",
    "--isolated",
    "--output-dir", ".playwright-mcp",
    "--viewport-size", "1920x1080",
    "--allowed-hosts", "127.0.0.1,localhost",
]
startup_timeout_sec = 20.0
tool_timeout_sec = 60.0
env_vars = ["XDG_RUNTIME_DIR"]
default_tools_approval_mode = "prompt"
```

O `native-lab run` faz o servidor MCP entrar na sessão associada ao diretório
de trabalho do Codex. `XDG_RUNTIME_DIR` precisa ser encaminhado para que o
cliente encontre o runtime e o Unix socket do NativeLab. O Chromium do MCP e
um servidor iniciado separadamente com `native-lab run npm run dev`, por
exemplo, compartilham então o mesmo localhost privado.

Essa configuração pressupõe que `native-lab` e `playwright-mcp` estejam no
PATH recebido pelo processo e que seus arquivos necessários estejam visíveis
na sandbox.

Se for necessário usar uma instalação do Google Chrome em
`/opt/google/chrome`, exponha-a read-only no config confiável do NativeLab,
`$HOME/.config/native-lab/config.toml`:

```toml
[filesystem]
extra_read_only = [
    "/opt/google/chrome",
]
```

Alterar esse arquivo muda o policy digest e cria uma sessão com a nova policy;
uma sessão antiga já em execução não recebe o mount retroativamente.

### Servidor MCP genérico

O adapter Python expõe gerenciamento assíncrono de processos sem interpretar
shell no host:

| Tool | Operação |
| --- | --- |
| `run` | inicia um `argv` estruturado e devolve `process_id` imediatamente |
| `head` / `tail` | consulta o ring buffer limitado de stdout/stderr |
| `expect` | espera output literal futuro ou histórico sem polling |
| `wait` | espera o processo terminar ou o timeout expirar, com tail opcional |
| `write` | escreve UTF-8 no stdin e pode enviar EOF |
| `kill` | sinaliza o grupo do cliente SSH (`TERM`, ou `KILL` com `force`) |
| `processes` | lista os handles pertencentes à instância do servidor MCP |
| `diagnostics` | contexto e caminhos do servidor MCP, sem iniciar sessões |

Crie o ambiente e instale o lock preparado no repositório:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
```

Uma configuração Codex usando paths absolutos fica assim:

```toml
[mcp_servers.native_lab]
command = "/caminho/para/native-lab/.venv/bin/python"
args = ["/caminho/para/native-lab/native-lab-mcp"]
env_vars = ["XDG_RUNTIME_DIR"]
startup_timeout_sec = 20.0
tool_timeout_sec = 3600.0
```

O servidor deve ser iniciado com o workspace do agente como diretório atual.
Ele usa esse diretório para selecionar a sessão NativeLab; `NATIVE_LAB_BIN`
pode apontar para outro launcher confiável. Cada processo é executado como:

```text
native-lab run -- argv[0] argv[1] ...
```

Se a CLI foi instalada em `~/.local/bin`, alinhe o MCP com essa instalação:

```toml
[mcp_servers.native_lab.env]
NATIVE_LAB_BIN = "/home/usuario/.local/bin/native-lab"
```

Use seu caminho absoluto real e reinicie o servidor MCP após a alteração.
Sem esse override, o MCP usa o launcher ao lado do pacote no checkout. CLI e
MCP podem encontrar o mesmo session ID, mas caminhos de daemon diferentes são
recusados pela verificação de identidade. Não é necessário desligar uma sessão
válida para corrigir a configuração do cliente.

`diagnostics` é somente leitura e informa o contexto do próprio servidor MCP:
PID, UID/grupos, namespaces PID/mount/user, cwd, XDG_RUNTIME_DIR e launcher/daemon
selecionados. Não confunda esse contexto com o shell do agente. Erros de holder
agora incluem a causa; o helper `holder-check --diagnose` aceita os mesmos
argumentos de identidade e retorna JSON sem relaxar a validação. PID ausente em
`/proc` pode significar processo encerrado ou invisível em outro namespace.


O `expect` faz matching literal, inclusive através de boundaries das leituras.
`from_position="now"` é o default e observa somente eventos novos;
`from_position="start"` pesquisa o histórico ainda retido. `after_cursor`
retoma precisamente depois de um cursor opaco devolvido pelas tools e tem
precedência sobre `from_position`. O buffer default é de 1 MiB de caracteres
por processo e pode ser alterado no ambiente confiável com
`NATIVE_LAB_MCP_BUFFER_CHARS`. Cada buffer também retém no máximo 4096 eventos.
Uma instância retém até 64 handles por default; ao atingir a cota, o handle
encerrado mais antigo é descartado, mas processos concorrentes nunca são
removidos. O ambiente confiável pode alterar a cota com
`NATIVE_LAB_MCP_MAX_PROCESSES`.

O `wait(process_id, timeout_seconds, tail_lines=0, stream="both")` aguarda o
processo terminar sem encerrá-lo quando o timeout expira. `tail_lines` pode
pedir de 1 a 100 linhas finais do buffer, inclusive em respostas de timeout;
`stream` seleciona `stdout`, `stderr` ou ambos.

O `mcp-types` 2.2.0 ainda contém modelos *types-only* das Tasks antigas de
2025, mas o SDK oficial não implementa a extensão Tasks wire-incompatível de
2026. Por isso este primeiro adapter mantém `expect` como uma chamada
bloqueante, cancelável e com timeout. O registry não depende do MCP, então uma
extensão Tasks futura pode envolver a mesma espera sem alterar processos,
buffers ou cursores.

Os processos pertencem à vida da instância MCP. Quando ela encerra, o adapter
envia `SIGTERM` aos grupos ainda ativos e usa `SIGKILL` após um grace period.

### Orientar o agente sem o MCP genérico

Quando o adapter acima não estiver configurado, instrua o agente a prefixar
processos de desenvolvimento e teste com `native-lab run`. Um exemplo de
orientação para `AGENTS.md` ou para o prompt:

```text
Execute código do projeto, servidores e testes dentro do NativeLab. Para um
processo simples, use argv direto: `native-lab run <programa> <argumentos>`.
Para expressões compostas, coloque toda a expressão dentro da sessão, por
exemplo: `native-lab run -- sh -c '<comando 1> && <comando 2>'`. Nunca deixe
`&&`, `||`, `;`, pipes, redirecionamentos, substituições de comando ou globs
para o shell externo. Processos iniciados no mesmo workspace compartilham
localhost. Se algo não funcionar na sandbox, não o execute diretamente no
host como fallback; relate a limitação.
```

## Runtime e lifecycle

```text
$XDG_RUNTIME_DIR/native-lab/
├── policy-mount.lock
├── synthetic-mounts/
└── <session-id>/
    ├── start.lock
    ├── holder.pid
    ├── session.info
    ├── resolved-policy.json
    ├── deny-mask
    ├── daemon.log
    └── control/
        ├── lab-ssh.sock
        ├── client_ed25519
        ├── ssh_host_ed25519_key
        ├── authorized_keys
        ├── known_hosts
        ├── sshd_config
        └── ...
```

Startup concorrente é serializado por `flock`. Um PID ou socket isolado não
declara prontidão: o cliente executa um probe SSH `true`. O holder supervisiona
o bubblewrap, e `--die-with-parent` encerra a sandbox após morte abrupta.

Antes de sinalizar um holder, `stop` valida PID, start-time de `/proc`, argv,
workspace, session dir e policy digest. Em seguida envia `SIGTERM`, aguarda e
usa `SIGKILL` apenas se necessário. Estado stale é recuperado na próxima
execução.

O control plane continua intencionalmente simples. Cliente e sandbox ainda
enxergam as chaves efêmeras no diretório compartilhado; separar material
host-private, shared e sandbox-private é hardening futuro.

## Testes

Os testes precisam rodar num host que permita user/network namespaces; um
sandbox externo pode retornar `EPERM` antes do NativeLab começar.

```bash
./native-lab-smoke.sh
./native-lab-policy-smoke.sh
```

O primeiro cobre lifecycle, concorrência, namespaces, localhost, ausência de
Internet, streaming, stdio, exit status, quoting e recuperação stale. O segundo
cria configs Codex/NativeLab e projetos temporários para cobrir RW/RO, secrets,
metadata, HOME/runtime/shm privados, npm RO, trusted/untrusted, digest e TCB.

O smoke de policy cria dois arquivos-probe com nome único em `~/.npm-global` e
`~/.npm` para comprovar os mounts default e os remove no cleanup. Se os
diretórios não existirem, ele os cria e depois tenta removê-los somente se
continuarem vazios.

O workflow GitHub Actions roda ambos em `ubuntu-24.04`, instala as dependências,
habilita user namespaces na VM efêmera, valida Bash/Python/ShellCheck, modos
executáveis e ausência de runtime/chaves privadas versionados. O relaxamento de
AppArmor no runner descartável não é recomendação para uma máquina real.

## O que entra no Git

Devem ser versionados os executáveis e helpers, smoke tests, documentação,
`.gitignore` e `.github/workflows/ci.yml`. Não devem entrar sockets, logs,
chaves SSH, `resolved-policy.json`, runtimes, fixtures temporárias ou
`__pycache__`. O `.gitignore` cobre os artefatos locais conhecidos e o CI
rejeita runtime antigo e private keys rastreadas.

## Diagnóstico

```bash
native-lab status
```

Falhas de startup exibem o caminho e o conteúdo de `daemon.log`. Use
`native-lab run --verbose bash` para exibir esse log também quando a sessão
iniciar com sucesso (ou reutilizar uma sessão existente). O log registra etapas
com horário e tempo decorrido, contagem dos argumentos de montagem do bubblewrap
e caminho do plano completo (`bwrap-plan.txt`, um argumento escapado por linha),
entrada no bootstrap, validações e preparação do SSH. Em falhas, registra o
código de saída ou, no timeout, o estado e `wchan` do processo e filhos diretos.
O plano de montagem não identifica qual operação está em execução; a mensagem
de entrada no bootstrap confirma que o bubblewrap concluiu as montagens.
Mounts somente leitura já cobertos por um diretório montado são omitidos.
As máscaras de arquivos sensíveis continuam necessárias: somente leitura ainda
permite ler o conteúdo. O daemon espera 10 segundos pelo reconhecimento do bootstrap; o cliente permite
15 segundos para a inicialização completa e os diagnósticos do daemon.

Erros comuns:

- `XDG_RUNTIME_DIR is not set`: runtime do usuário indisponível;
- `missing dependency`: falta uma ferramenta host-side;
- `Operation not permitted`: kernel, LSM ou sandbox externo bloqueou namespaces;
- `failed to resolve filesystem policy`: config inválido, path inseguro, erro
  no scan ou mask que não pode ser construído fail-closed;
- `Read-only file system`/`Permission denied`: escrita fora dos roots permitidos;
- socket longo demais: use um runtime com pathname menor.

Os probes e comandos que fundamentaram as decisões estão em
[DISCOVERIES.md](DISCOVERIES.md).

## Fora de escopo

Não há protocolo daemon próprio, tmux, C/C++, cgroups, proxy de Internet, proxy
MCP, Xvfb integrado, acesso ao display do host, Docker, pidfd, seccomp próprio
ou profiles de capabilities. Antes de qualquer uso como ferramenta de
segurança são necessários threat model formal, revisão especializada, testes
adversariais e hardening adicional.

## Roadmap

- integrar `expect` à extensão MCP Tasks quando o SDK oficial oferecer o
  lifecycle server-side correspondente;
- manter qualquer ampliação de filesystem, rede ou capabilities sob controle
  da policy confiável do host.
