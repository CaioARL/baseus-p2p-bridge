# Baseus P2P Bridge

Veja as câmeras Baseus da HomeStation num **app próprio para o Windows**, no
**navegador** ou no celular (vídeo, som, várias câmeras ao mesmo tempo,
holofote, sirene e configurações), no **VLC** (RTSP) ou em qualquer player,
sem o app da Baseus.

Funciona mesmo quando a HomeStation não aceita acesso pela rede local: o
sistema conecta pelo **ID P2P** dela, como o app oficial faz. Os servidores da
Baseus só "apresentam" o PC à HomeStation, e depois o vídeo vem direto dela.

Testado com a HomeStation **S1UA00** (H1) e as câmeras **SC0441** (S1 Pro),
que têm duas lentes. Outros modelos que usam a HomeStation devem funcionar
com o que tiverem em comum; o que a câmera não informa não aparece.

> **Projeto não oficial**, sem ligação com a Baseus. Use apenas com câmeras
> suas. O login e o "aperto de mão" passam pela nuvem da Baseus, como no app
> oficial; o vídeo vem direto da HomeStation. A interface é em português.

**English summary** — An unofficial, self-hosted bridge and app for Baseus
Security cameras paired with a HomeStation. It reaches the HomeStation through
its P2P ID (like the official app, so it works even without LAN access) and
gives you: RTSP / HLS / WebRTC links for every camera lens, with audio, for VLC,
NVRs or Home Assistant; a web app (PWA) and a Windows app with live view,
multi-view, two-way talk, spotlight, siren, camera settings, motion events,
playback of the recordings stored on the HomeStation, battery charts, privacy
areas, solar panel control and **local** face recognition (OpenCV YuNet +
SFace; nothing leaves your computer). Quick start: copy `.env.example` to
`.env`, fill in your Baseus account (ideally a second account the HomeStation
is shared with, because each account allows one login at a time), run
`docker compose up -d --build` and open http://127.0.0.1:8080. The interface
is in Brazilian Portuguese.

## Instalação

Precisa de:

- **Docker**: no Windows, o Docker Desktop (com WSL 2); no Linux, o Docker
  Engine com o plugin `compose`. No Windows foi testado com o WSL em modo
  espelhado (veja *Liberar para o celular*).
- Uma **conta Baseus Security** que veja a HomeStation. O ideal é uma segunda
  conta com a HomeStation compartilhada (veja *Importante: uma sessão por
  conta*).

Passos:

1. Baixe o código:

   ```powershell
   git clone https://github.com/caioarl/baseus-p2p-bridge.git
   ```

2. Na pasta `baseus-p2p-bridge`, copie `.env.example` para `.env` e preencha
   pelo menos `BASEUS_ACCOUNT` e `BASEUS_PASSWORD`. Para usar o microfone no
   celular, ponha o IP do PC em `HTTPS_HOSTS`. O `.env` fica só no seu PC.
3. Ligue o sistema (o primeiro build baixa cerca de 1,5 GB):

   ```powershell
   docker compose up -d --build
   ```

4. Abra **http://127.0.0.1:8080**. As câmeras aparecem com os nomes do app
   Baseus.
5. Opcional: gere o app do Windows (veja *App do Windows*) e libere as portas
   para o celular (veja *Portas*).

## App

No PC, abra o app **Câmeras** (veja *App do Windows* abaixo) ou
**http://127.0.0.1:8080** no navegador. No celular ou em outro aparelho da
casa, use o IP do PC, por exemplo **http://192.168.0.10:8080**.

O visual segue o do app Baseus: o início (*Minha casa*) mostra cada câmera
num cartão com a última imagem; no celular, as seções ficam numa barra
embaixo (Início, Eventos, Rostos, Gráficos). O ao vivo fica sempre escuro.

- **Aparência:** em *Conta*, escolha Automático (segue o tema claro ou escuro
  do Windows ou do celular), Claro ou Escuro. O app do Windows pinta a barra
  de título junto.
- **Ao vivo com som:** toque numa câmera. O vídeo leva de 5 a 15 segundos para
  aparecer. No navegador o som começa desligado (regra dos navegadores); toque
  em **Som**. O app lembra a sua escolha.
- **Todas ao vivo** (botão *Ver todas ao vivo* no início): todas as visões (cada câmera, em cada lente) lado a
  lado. Escolha quais aparecem no topo. Clique duas vezes numa para ampliar,
  ou use as teclas 1 a 4. O som fica em uma de cada vez.
- **Aberta, Zoom e Lado a lado:** troca a lente da câmera ou mostra as duas
  juntas, a aberta à esquerda e o zoom à direita (no celular, uma embaixo da
  outra). Os atalhos também ficam em cada câmera na página inicial. Lado a
  lado, **Foto** salva uma imagem com as duas lentes e **Gravar** salva um
  MP4 para cada lente, com o mesmo horário no nome. Em janelas com menos de
  1400 px de largura, o painel de controles passa para baixo dos vídeos.
- **Zoom digital:** role o mouse sobre o vídeo (ou faça pinça no celular) e
  arraste para mover. Duplo clique volta ao normal.
- **Foto e Gravar:** salvam o quadro atual ou um clipe MP4 com som.
- **Flutuar:** abre a câmera numa janela pequena que fica por cima das outras.
- **Atalhos:** M som, F tela cheia, S foto, R gravar, P flutuar, 1 aberta,
  2 zoom, 3 lado a lado, + e − zoom, 0 zoom normal, Esc volta.
- **Trocar de aba ou de tela não derruba o vídeo:** a conexão só é encerrada
  depois de 45 segundos com o app escondido, para a câmera voltar a dormir.
- **Última imagem enquanto a câmera acorda:** abrir uma câmera leva uns 8 s,
  quase tudo a câmera saindo do modo de economia. Nesse tempo, a tela ao vivo,
  *Todas ao vivo* e a janela flutuante mostram, escurecida, a última imagem
  vista daquela lente (aberta e zoom têm cada uma a sua).
- **Bateria:** no alto do painel da câmera:
  - o nível e de onde vem a carga: painel solar, cabo ou tomada;
  - enquanto carrega, quanto sobe por hora e em quanto tempo fica cheia nesse
    ritmo. Se não sobe, o painel diz que só está segurando a carga;
  - o gasto de bateria por dia (hoje, ontem e a média dos últimos dias), com o
    mesmo aviso do app oficial quando passa de 10% num dia.

  A câmera informa só a porcentagem, a temperatura e se está carregando.
  Potência, tensão e tempo de carga ela não manda (nem para o app oficial), então
  o ritmo e as previsões são calculados com os níveis que o PC guarda a cada
  15 minutos, contando só as leituras desde que a carga começou.
- **Holofote:** acende e apaga a luz da câmera. O ajuste de brilho só aparece
  nos modelos que têm: o app oficial mostra para o S1, e o S1 Pro (o modelo
  destas câmeras) responde que não suporta.
- **Sirene:** segure o botão por 1 segundo para tocar (evita toque sem querer).
  Toque de novo para desligar.
- **Configurações da câmera**, em grupos:
  - *Proteção:* modo de segurança (em casa, fora, desarmado; no modo
    agendado, aparece "Agendado", e os horários ficam na página *Segurança*)
    e câmera ligada.
  - *Detecção:* detectar movimento, tipo de detecção (qualquer movimento ou
    só pessoas), reconhecer veículos, sensibilidade do sensor e zonas de
    detecção.
  - *Gravação e bateria:* modo de gravação, como no app oficial: **Bateria
    máxima** (gravações de até 20 s), **Vigilância máxima** (até 60 s) ou
    **Personalizado**, que mostra a duração máxima de cada gravação (10 a
    120 s), o intervalo entre gravações (0 a 60 s) e parar quando o movimento
    acabar. Mudar um desses três também escolhe *Personalizado*. Por último,
    a economia de energia reforçada (aumenta o intervalo entre detecções, como
    no app oficial) e o microfone nas gravações.
  - *Painel solar* (só nas câmeras com painel que gira, como o S1 Pro):
    **Seguir o sol** liga o giro automático, que muda o ângulo de tempos em
    tempos (até 2 horas entre um ajuste e outro) para gastar menos bateria.
    Desligado, aparecem **Para a esquerda** e **Para a direita** (5° por
    toque) e **Calibrar**, como no app oficial. Deixe espaço livre em volta do
    painel.
  - *Imagem e som:* áreas de privacidade, visão noturna, data e hora na
    imagem, luz de status, volume do alto-falante e volume dos avisos de voz.
  - *Celular:* notificação no celular só com texto (chega antes) ou com foto.
    Vale para o app Baseus no celular.
- **Falar pela câmera:** na tela ao vivo, toque em **Falar pela câmera** e
  toque de novo para parar, ou segure o botão enquanto fala (tecla **T**). A
  sua voz sai no alto-falante da câmera; a faixa no botão mostra o nível do
  microfone. Ligue o **Som** para ouvir a resposta. Funciona
  no app do Windows e no navegador do PC; no celular, abra o app pelo
  endereço seguro `https://<IP-do-PC>:8443` (veja *Endereço seguro*, abaixo).
  Se o microfone
  estiver bloqueado, libere em Configurações do Windows → Privacidade e
  segurança → Microfone (*Permitir que aplicativos da área de trabalho
  acessem o microfone*).
- **Zonas de detecção:** em *Configurações → Zonas de detecção → Editar no
  vídeo*, arraste sobre a imagem para desenhar até 4 retângulos e toque em
  **Salvar zonas**. A câmera só avisa de movimento dentro deles. Sem nenhuma
  zona, ela vigia a imagem inteira.
- **Áreas de privacidade:** em *Configurações → Áreas de privacidade → Editar
  no vídeo*, cubra até 2 partes da imagem (a janela de um vizinho, por
  exemplo) e toque em **Salvar áreas**. A própria câmera pinta essas partes de
  preto, no ao vivo e nas gravações, nas duas lentes.
- **Eventos e vídeos gravados:** a página *Eventos* lista, por dia, os vídeos
  que a HomeStation gravou no disco dela, com o que foi detectado (pessoa,
  veículo, movimento) e a duração. Dá para filtrar por câmera e por tipo
  (**Pessoas**, **Veículos**, **Outros movimentos**), pular para um dia em
  **Ir para o dia** e carregar os mais antigos. Toque num evento e o vídeo vem direto da
  HomeStation (uns 5 segundos para um vídeo de 10 segundos) e começa a tocar,
  com som. Troque entre as lentes **Aberta**, **Zoom** e **Lado a lado** (as
  duas tocando juntas: os controles de qualquer uma valem para as duas, e o
  app lembra essa escolha), passe para o próximo com as setas ou toque em
  **Salvar vídeo** para baixar o MP4 (lado a lado, um arquivo por lente). Os vídeos já
  vistos ficam guardados neste PC (até 3 GB, em `data/recordings`) e abrem
  na hora da segunda vez.
- **Fotos dos movimentos:** além disso, cada movimento fica guardado neste PC,
  com foto, por 60 dias (até 5.000 eventos), em `data/events`. As fotos
  aparecem na página inicial e na tela de cada câmera; abrir uma delas busca
  o vídeo do mesmo momento. Se a nuvem estiver fora do ar, a página *Eventos*
  mostra essas fotos no lugar dos vídeos. Com o app aberto, ele avisa quando
  aparece movimento novo.
- **HomeStation:** na página *Eventos*, o espaço usado no disco das gravações e
  na memória interna, mais o volume dos avisos de voz e a luz de status da base.
- **Gráficos:** a página *Gráficos* mostra, nos últimos 7 ou 30 dias, para
  todas as câmeras ou uma só:
  - o nível da bateria de cada câmera, quanto ela gasta por dia (sem contar as
    recargas) e quantos dias ainda dura nesse ritmo;
  - as detecções por dia, separadas em pessoas, veículos e outros movimentos
    (cada gravação conta uma vez: como pessoa se apareceu alguém);
  - as horas do dia com mais movimento.

  Passe o mouse sobre um gráfico (ou use as setas do teclado) para ver os
  números, ou toque em **Ver tabela**. Os dados vêm da nuvem, os mesmos do app
  oficial, e são lidos de novo a cada 10 minutos. A nuvem guarda um nível de
  bateria por dia (o de hoje é o atual). O PC também guarda o nível a cada
  hora em `data/battery.json`, que o gráfico usa quando a nuvem está fora do
  ar.
- **Rostos:** o PC procura rostos nos vídeos com pessoa que a HomeStation
  gravou e junta os do mesmo rosto numa pessoa. Na página *Rostos*:
  - dê um nome a quem aparece em **Sem nome**. Os próximos vídeos com essa
    pessoa já chegam com o nome. Usar o nome de alguém que já existe junta as
    duas (o app pergunta antes), e **É Fulano?** aparece quando um rosto sem
    nome parece com alguém conhecido;
  - na página de uma pessoa estão todos os rostos dela. Toque num rosto para
    ver o vídeo. **Não é** tira os rostos daquele vídeo da pessoa, e **É a
    mesma pessoa que** junta duas pessoas;
  - em *Eventos*, os rostos aparecem sobre a foto de cada evento e os nomes
    no texto, e dá para filtrar por pessoa;
  - **Reconhecer rostos** liga e desliga. **Apagar todos os rostos** apaga
    rostos e nomes e desliga o reconhecimento; os vídeos ficam.

  A Baseus não oferece reconhecimento facial para esta HomeStation (a nuvem
  não tem nenhum rosto dela), então tudo é feito aqui. Os vídeos com pessoa
  dos últimos 7 dias vêm da HomeStation por P2P, um de cada vez, e os novos
  poucos minutos depois de gravados. A análise pausa enquanto alguém assiste
  ao vivo, e um vídeo aberto no app passa na frente. Contam só rostos de
  frente, nítidos e com pelo menos 40 pixels. Os rostos e os nomes ficam em
  `faces/` no disco do Docker, legível só pelo serviço, e nada vai para a
  nuvem. Rostos de pessoas sem nome somem depois de 90 dias. Quem tem nome
  guarda os 24 melhores rostos para continuar sendo reconhecido. A análise
  usa no máximo 2 núcleos do processador e roda com prioridade baixa, para
  não deixar o PC nem o vídeo lentos.
- **Conta:** o ícone de pessoa no canto do app abre a página *Conta*, com a
  conta Baseus em uso e o estado da sessão da nuvem. Um ponto vermelho no
  ícone avisa quando a sessão caiu. Na página:
  - **Entrar de novo neste PC** abre a sessão outra vez quando o app do celular
    a tomou. Isso desconecta o celular, se ele estiver na mesma conta;
  - **Entrar com outra conta** troca a conta que o PC usa. Antes de trocar, o
    app confere se a conta entra e vê as câmeras; depois o serviço reinicia
    sozinho com ela, e as câmeras ficam alguns segundos fora do ar;
  - **Contas neste PC** lista as contas já usadas aqui, para voltar a uma
    delas ou removê-la.

  A conta do `.env` é a principal e não sai da lista. As outras ficam
  guardadas, com a senha, em `accounts.json` no disco do Docker, legível só
  pelo serviço. Cada uma tem a sua sessão salva, então voltar a uma conta não
  faz login novo enquanto a sessão dela valer. Se a conta escolhida parar de
  funcionar, o serviço volta para a principal ao reiniciar e a página explica
  o que houve.
- **Instalar como app:** no Chrome ou Edge do PC, menu → *Instalar app*. No
  celular, menu → *Adicionar à tela inicial*.

O vídeo do app usa WebRTC (atraso de menos de 1 segundo). Os controles passam
pela nuvem da Baseus, como no app oficial, e levam de 1 a 25 segundos.

## App do Windows

O **Câmeras.exe** (gerado por `desktop\build.ps1`, veja abaixo) é o app
completo numa janela própria, com o que o navegador não faz:

- **Liga o sistema sozinho:** se o Docker ou o container estiverem desligados,
  ele abre o Docker Desktop e inicia o container, mostrando o andamento.
- **Bandeja do Windows:** fechar a janela deixa o app perto do relógio. Ele
  avisa com notificação quando há movimento ou bateria fraca, e o menu do ícone
  abre cada câmera, janelas flutuantes e opções.
- **Janelas flutuantes de verdade:** sempre por cima, mantêm 16:9 ao
  redimensionar e lembram onde ficaram. Esc fecha.
- **Fotos e clipes** vão direto para *Imagens\Câmeras* e *Vídeos\Câmeras*, com
  um botão para mostrar o arquivo.
- **Som liga sozinho** quando você deixou ligado (sem a regra do navegador).
- **Opções no menu da bandeja:** *Sempre visível*, *Avisar movimento*, *Fechar
  para a bandeja* e *Iniciar com o Windows* (abre direto na bandeja).

Ele é um único arquivo, sem instalação. Usa o .NET Framework 4.8 e o WebView2
(o motor do Edge), que já vêm no Windows 11. As configurações ficam em
`%LOCALAPPDATA%\CamerasBaseus`.

Para gerar de novo (por exemplo, depois de mudar o código em `desktop/`):

```powershell
powershell -ExecutionPolicy Bypass -File desktop\build.ps1
```

Ele compila com o compilador C# que já vem no Windows, baixa o WebView2 SDK do
NuGet na primeira vez (confere a assinatura da Microsoft) e grava
*Câmeras.exe* na Área de Trabalho.

### O que ficou de fora

- **Ajustes que a câmera recusa:** parar a gravação automaticamente e o modo
  `LowPowerMode` (a câmera responde "não suportado") e seguir pessoas (erro).
  A economia de energia funciona pelo *Modo de gravação*, que é o que o app
  oficial usa nesse modelo.
- **Ajustes que o app oficial não mostra para este modelo (S1 Pro):** detectar
  animais (só nos modelos X1 Pro, S2 e U2) e modo patrulha (só em câmeras que
  giram).

## Links para players

Exemplo com duas câmeras chamadas *Entrada* e *Corredor* no app Baseus:

| Visão | VLC (RTSP) | Navegador (HLS) |
|---|---|---|
| Entrada, aberta | `rtsp://127.0.0.1:8554/entrada` | http://127.0.0.1:8888/entrada/ |
| Entrada, zoom | `rtsp://127.0.0.1:8554/entrada-zoom` | http://127.0.0.1:8888/entrada-zoom/ |
| Corredor, aberta | `rtsp://127.0.0.1:8554/corredor` | http://127.0.0.1:8888/corredor/ |
| Corredor, zoom | `rtsp://127.0.0.1:8554/corredor-zoom` | http://127.0.0.1:8888/corredor-zoom/ |

- **No VLC:** Mídia → Abrir fluxo de rede → cole o link.
- **Use 127.0.0.1, não localhost:** com o WSL espelhado, `localhost` tenta
  primeiro o IPv6, que não responde, e players como o VLC ficam esperando.
- **Som:** os links têm som (Opus, 48 kHz). Funciona no VLC, no navegador e
  no app. Quando a câmera não manda som, o link segue com silêncio.
- **De outro aparelho da casa:** troque `127.0.0.1` pelo IP do PC, por exemplo
  `192.168.0.10`. As portas precisam estar liberadas (veja abaixo).
- **Tempo de abertura:** o vídeo leva de 5 a 15 segundos para começar, porque a
  câmera é acordada e conectada só quando alguém abre o link. Ela desliga 10
  segundos depois que ninguém estiver assistindo, para poupar bateria.
- **Pausa automática:** no app, o ao vivo pausa depois de 5 minutos sem
  nenhum toque, clique ou tecla (por exemplo, a janela esquecida aberta atrás
  de outras), e 15 segundos depois que a janela é minimizada ou a aba fica
  escondida. Um toque em **Continuar ao vivo** volta. Gravando ou falando pela
  câmera, não pausa.
- **Segurança:** a página *Segurança* faz o mesmo que a aba Segurança do app
  Baseus, e o que muda num aparece no outro:
  - *Modo agora:* Em casa, Fora de casa, Desarmado ou Agendado, para todas as
    câmeras de uma vez ou para cada uma.
  - *O que cada modo faz:* quando há movimento, em casa e fora: notificação
    no celular, sirene da câmera, holofote piscando e alarme da HomeStation.
    A gravação fica sempre ligada; desarmada, a câmera não faz nada.
  - *Horários:* para gravar só quando precisa (por exemplo à noite) e poupar
    bateria no resto do tempo. Cada horário tem dias, início, fim (pode passar
    da meia-noite) e o modo; fora deles a câmera fica desarmada. *Salvar e
    ativar horários* grava nas câmeras escolhidas e liga o modo Agendado.
    Quem segue é a HomeStation, mesmo com o PC desligado. O início mostra os
    horários de cada câmera.

  Cada mudança acorda a câmera uma vez. Os modos personalizados que o app
  permite criar ainda não aparecem aqui.
- **Nome dos links:** o nome de cada link vem do nome da câmera no app Baseus.
  Se você renomear a câmera no app, reinicie o sistema.

## Portas

| Porta | Para quê |
|---|---|
| 8080 TCP | App |
| 8443 TCP | App em https (microfone no celular) |
| 8189 UDP e TCP | Vídeo do app (WebRTC) |
| 8554 TCP | RTSP (VLC) |
| 8888 TCP | HLS (navegador) |

### Liberar para o celular

Com o WSL em modo espelhado (`networkingMode=mirrored` no `.wslconfig`), o
firewall do Hyper-V bloqueia toda conexão que vem da rede para o Docker. No PC
tudo funciona por `localhost`, mas o celular não alcança. Rode estes dois
comandos num **PowerShell como administrador** para liberar só estas portas:

```powershell
New-NetFirewallHyperVRule -Name 'Cameras-Baseus-TCP' -DisplayName 'Cameras Baseus (TCP)' -Direction Inbound -VMCreatorId '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' -Protocol TCP -LocalPorts 8080,8189,8443,8554,8888 -Action Allow
```

```powershell
New-NetFirewallHyperVRule -Name 'Cameras-Baseus-UDP' -DisplayName 'Cameras Baseus (UDP)' -Direction Inbound -VMCreatorId '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' -Protocol UDP -LocalPorts 8189 -Action Allow
```

Se a regra TCP já existia sem a porta 8443, acrescente a porta (também como
administrador):

```powershell
Set-NetFirewallHyperVRule -Name 'Cameras-Baseus-TCP' -LocalPorts 8080,8189,8443,8554,8888
```

Para desfazer: `Remove-NetFirewallHyperVRule -Name 'Cameras-Baseus-TCP','Cameras-Baseus-UDP'`.

### Endereço seguro (https)

O navegador do celular só libera o microfone em endereço https. O app também
responde em `https://<IP-do-PC>:8443`, com um certificado criado neste PC na primeira vez que o sistema liga
(`/data/tls`, válido por 3 anos e renovado sozinho).

1. No celular, abra `https://<IP-do-PC>:8443` (por exemplo `https://192.168.0.10:8443`).
2. Como nenhuma autoridade pública assina certificados de PCs de casa, o
   navegador avisa que a conexão não é particular. Toque em **Avançado** e
   depois em **Continuar para** o endereço. O aviso volta de tempos em tempos.
3. Para conferir que o certificado é mesmo deste PC, compare a impressão
   digital SHA-256 que o navegador mostra (toque no cadeado ou no aviso) com a
   do registro do sistema: `docker logs baseus-p2p-bridge 2>&1 | findstr SHA-256`.

Se o IP do PC mudar, troque `HTTPS_HOSTS` no `.env` e rode
`docker compose up -d`: o certificado é refeito com o endereço novo. Para
não precisar disso, reserve o IP do PC no roteador.

## Ligar, desligar, atualizar

Rode os comandos dentro desta pasta:

```powershell
docker compose up -d --build
```

```powershell
docker compose down
```

```powershell
docker logs -f baseus-p2p-bridge
```

O container volta sozinho quando o Docker Desktop inicia (`restart: unless-stopped`).

## Configuração (`.env`)

Copie `.env.example` para `.env` e preencha.

| Variável | O que faz |
|---|---|
| `BASEUS_ACCOUNT` / `BASEUS_PASSWORD` | Conta do app Baseus Security |
| `BASEUS_COUNTRYCODE` | `55` para o Brasil |
| `RTSP_USER` / `RTSP_PASS` | Exige usuário e senha para assistir: `rtsp://usuario:senha@IP:8554/...`. Também protegem o app, se `APP_USER` estiver vazio |
| `APP_USER` / `APP_PASS` | Usuário e senha só do app |
| `AUDIO` | `1` (padrão) publica o som das câmeras. `0` publica só o vídeo |
| `STREAM_QUALITY` | `sd` (padrão, testado: 2560x1440, 15 quadros/s) ou `hd` |
| `DUAL_LENS` | `1` cria os links `-zoom`. Use `0` para câmeras de uma lente |
| `CLOSE_AFTER` | Tempo até desligar a câmera sem ninguém assistindo (padrão `10s`) |
| `HTTPS_HOSTS` | IP do PC na rede (separe vários por vírgula), para o certificado do endereço https |
| `HTTPS_PORT` | Porta do app em https (padrão `8443`; `0` desliga) |

### Importante: uma sessão por conta

A conta Baseus aceita **um login por vez**. Quando o sistema faz login, o app
do celular é deslogado, e vice-versa. O vídeo continua funcionando mesmo
assim, porque as chaves P2P ficam guardadas. Mas, para não brigar com o
celular, o ideal é usar uma **segunda conta Baseus** no PC:

1. Crie uma conta Baseus nova, com outro e-mail.
2. No app Baseus da conta principal, compartilhe a HomeStation com ela.
3. No app das câmeras, abra a página *Conta* e use **Entrar com outra conta**.

O sistema reaproveita a sessão salva (a da conta principal fica em
`data/cloud_session.json`). A atualização periódica (bateria, sinal, disco)
nunca faz login novo: se a sessão expirar, ela só registra o aviso no log e o
ícone de conta ganha um ponto vermelho. Login novo só acontece quando o
contêiner reinicia e a sessão salva não vale mais, ou quando você pede na
página *Conta*.

## Como funciona

1. `bridge/serve.py` lê as câmeras na nuvem Baseus, guarda as chaves P2P só em
   memória (`/run/baseus`) e inicia o MediaMTX com um link para cada lente.
   Ele também roda o app (`bridge/app.py`), que é o único a manter a conexão
   MQTT com a nuvem: a conta só aceita uma conexão MQTT por vez.
2. Quando alguém abre um link, o MediaMTX roda `bridge/stream.py <câmera> <lente>`,
   que:
   - pede ao app para acordar a câmera pela nuvem (MQTT);
   - conecta na HomeStation pelo ID P2P;
   - faz login e pede o vídeo;
   - separa a lente pedida, junta o som e publica tudo via ffmpeg.
3. **Duas lentes:** a câmera manda as duas imagens intercaladas no mesmo canal.
   O bit 6 do byte 15 do cabeçalho de cada pacote indica a lente (0 = aberta,
   1 = zoom). O byte 14 indica o tipo de quadro (`0x1a` quadro-chave, `0x2a`
   intermediário).
4. **Som:** chega no canal P2P 2. Cada pacote traz um quadro AAC (16 kHz,
   mono) cifrado junto com um pequeno JSON. A câmera manda o mesmo som duas
   vezes, uma para cada lente, então as cópias repetidas são descartadas pelo
   conteúdo. O ffmpeg converte para Opus, que funciona no WebRTC.
5. Se o vídeo parar por 15 segundos, o processo sai e o MediaMTX abre uma
   conexão nova.
6. **Vídeos gravados** (`bridge/recordings.py`), descobertos no app oficial
   Baseus Security:
   - a lista vem da nuvem (`GetEventList`, a mesma do app), com a pasta e o
     nome de cada arquivo no disco da HomeStation; usa a sessão salva e nunca
     faz login;
   - para tocar, o app conecta na HomeStation por P2P, faz login e manda o
     comando 200 com a câmera, a pasta e o arquivo. A base responde com um
     token e manda o arquivo pelos mesmos canais do ao vivo (as duas lentes no
     canal 1, o som no canal 2), umas 2,5 vezes mais rápido que o tempo real,
     e termina com um pacote vazio. O comando 201 interrompe antes do fim;
   - os quadros são separados por lente e montados em um MP4 por lente, sem
     recodificar. Só comandos de leitura são usados: apagar, formatar e
     reiniciar nunca são enviados.
7. **Falar pela câmera** (`bridge/talk.py`), também tirado do app oficial: a
   página grava o microfone, converte para PCM de 16 kHz e manda por
   WebSocket. O ffmpeg transforma em AAC, e o app abre uma conexão P2P com a
   HomeStation, pede o alto-falante da câmera (comando 10) e manda cada
   quadro AAC no canal 2, cifrado com a chave P2P, no mesmo formato dos
   quadros da câmera. Ao parar, o comando 11 fecha o alto-falante. Uma
   conversa esquecida fecha sozinha depois de 10 minutos, e só uma pessoa
   fala por câmera de cada vez.
8. **Gráficos** (`bridge/stats.py`): a bateria vem de
   `GetDeviceBatteryForLine`, a mesma consulta do gráfico de bateria do app
   oficial (início, fim, fuso horário, produto e número de série da câmera),
   somada aos níveis que o PC guardou; as detecções vêm de `GetEventList`,
   lida em páginas de 60 eventos até cobrir o período. Tudo só com a sessão
   salva: os gráficos nunca fazem login.
   O painel de bateria lê `charge_state` como o app oficial: um campo de bits
   em que 256 = tomada, 4 ou 32 = painel solar e 1 ou 2 = cabo. O gasto por
   dia vem de `GetDeviceMaxPower` (a consulta do aviso de consumo anormal do
   app oficial), um dia de cada vez: hoje e ontem a cada 15 minutos, os
   anteriores uma vez. O valor é a queda líquida do dia, então fica negativo
   quando o painel repôs mais do que a câmera gastou.
9. **Contas** (`bridge/account.py`): a conta em uso é lida quando o serviço
   começa. Trocar de conta grava a escolha e reinicia o serviço no mesmo
   contêiner (`os.execv`), porque a lista de câmeras, as chaves P2P e a
   conexão MQTT vêm da conta. O estado da sessão é conferido com um pedido de
   um evento, só com a sessão salva. Pedidos que mudam alguma coisa (tudo que
   não é leitura, e o microfone) só são aceitos quando vêm do próprio app: se
   outro site aberto no navegador tentar, o servidor recusa.
10. **Rostos** (`bridge/faces.py`): o app oficial tem reconhecimento facial
   na nuvem (`GetFaceList`, `AddFaceFeature` e outras), mas só para os
   aparelhos que a Baseus libera. Para esta HomeStation a nuvem responde com
   listas vazias, e os eventos não trazem rostos. Por isso o PC faz tudo. De
   cada vídeo com pessoa, as duas lentes (2560 × 1440) passam pelo ffmpeg a
   2 quadros por segundo. O YuNet acha os rostos e cinco pontos (olhos, nariz,
   cantos da boca), e o SFace tira de cada rosto nítido e de frente uma
   assinatura de 128 números. As assinaturas são comparadas pelo cosseno:
   - no mesmo vídeo, um rosto seguido de um quadro para o outro (mesmo lugar,
     mesmo tamanho) é a mesma pessoa, e dois rostos com cosseno de 0,40 ou
     mais também;
   - entre vídeos, a pessoa nova entra numa conhecida a partir de 0,42 (0,50
     se a melhor vista for ruim). Senão, vira uma pessoa sem nome, mas só se
     tiver um rosto bom o bastante;
   - a sugestão **É Fulano?** aparece a partir de 0,30.

   No teste com vídeos reais, o mesmo rosto deu de 0,4 a 0,65 e rostos
   diferentes ficaram abaixo de 0,30. Rostos olhando para baixo, de lado ou na
   lente aberta dão números menores. Por isso o app prefere separar a juntar
   errado: juntar é um toque.
11. **Ajustes** (`bridge/settings.py`): cada ajuste vai pela nuvem (MQTT
   `AppControl`) com o nome que a própria câmera usa, e a resposta da câmera
   confirma o valor. O significado de cada número saiu do app oficial:
   `detection_type` 0 = qualquer movimento, 1 = só pessoas; `alert_type` é
   uma soma em que 8 = veículos; `workMode.work_mode` 0 = bateria máxima,
   1 = vigilância máxima, 2 = personalizado; `NotificationMode` 0 = só texto,
   1 = com foto; `Privacy_Area` são retângulos `{x, y, w, h}` em pixels da
   imagem de 2560 × 1440. O filtro por tipo da página *Eventos* usa os mesmos
   rótulos da nuvem (4 = pessoa, 14 = veículo, 2 = movimento).
   O painel solar é `SolarPanelControl` `{mode, angle, direction}`: mode 0 =
   segue o sol, 1 = manual. Girar manda mode 1, angle 5 e direction 1
   (esquerda) ou 2 (direita); calibrar é a ação `SolarPanelCalibration`
   `{"action": 0}`. Os mesmos valores do app oficial, que mostra essa tela
   para S1, S1 Pro, S2 e X1 Pro.

Diagnóstico de pacotes: `docker exec baseus-p2p-bridge python -m bridge.probe entrada 1`

## Créditos

O Dockerfile baixa estes projetos numa versão fixa, para uso local. O código
deles não é copiado para cá.

- [al-wi/baseus-camera-bridge](https://github.com/al-wi/baseus-camera-bridge) (MIT):
  login na nuvem, MQTT e montagem dos quadros de vídeo.
- [gazirov/baseus-security-ha](https://github.com/gazirov/baseus-security-ha)
  (sem arquivo de licença): conexão P2P pela internet (PPCS).
- [MediaMTX](https://github.com/bluenviron/mediamtx): servidor RTSP, HLS e WebRTC.
- [OpenCV](https://opencv.org) (Apache-2.0) e dois modelos do
  [OpenCV Zoo](https://github.com/opencv/opencv_zoo), numa versão fixa e
  conferidos pelo SHA-256 (`tools/fetch_models.py`): YuNet (MIT), que acha
  os rostos, e SFace (Apache-2.0), que os compara.
- O app oficial Baseus Security (Android), analisado localmente com o
  [jadx](https://github.com/skylot/jadx), para os comandos de lista e
  reprodução dos vídeos gravados, os modos de criptografia dos quadros e o
  formato da voz para falar pela câmera, e para saber que o reconhecimento
  facial da Baseus fica na nuvem.

Use apenas com câmeras suas.

## Licença

O código deste repositório é MIT (veja `LICENSE`). Os projetos acima têm as
licenças deles e são baixados pelo Dockerfile, não distribuídos aqui. Baseus é
marca da Baseus; este projeto não tem ligação com ela.
