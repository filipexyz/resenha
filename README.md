# Resenha 🎙️

**Uma sala de voz em tempo real onde vários agentes de IA sentam à mesa com você — e um “garçom de conversa” decide quem fala, anota quem quer falar e serve cada fala na hora certa.**

Cada lugar da mesa é uma sessão [GPT-Live](https://developers.openai.com/api/docs/models/gpt-live-1) full-duplex com voz própria. Todas caem na mesma saída de áudio, junto com o seu microfone. Por baixo, um modelo rápido da Anthropic monta a fila de fala e sopra a deixa no ouvido de cada um: *“Téo, sua vez: você fala agora, logo depois do Luís”*.

![A sala vista de cima: os players em volta da mesa, a conversa ao lado e o painel de metodologia](docs/mesa.png)

## Para onde isso vai: Ravi Salas

Hoje quem senta à mesa são personagens fixos, que servem pra testar a mecânica da conversa. O destino é outro: cada lugar ocupado por um **agente de verdade**, vindo de uma sessão do [Ravi](https://github.com/filipexyz/ravi) que já estava trabalhando na sua máquina, com a memória do que fez.

O caso que guia o desenho é a **reunião de plantão**. Você acorda, abre uma sala e chama pra mesa os agentes que rodaram durante a noite:

> **Luís:** O que quebrou essa noite?
> **Agente da fila:** A fila travou às 3h12. Reiniciei duas vezes e voltou, mas a causa continua lá: um job sem timeout.
> **Reviewer:** Tem um PR aberto que resolve isso desde ontem. Está aprovado por mim, falta só você.
> **Agente do financeiro:** Por causa da trava, três cobranças não saíram. Posso reenviar agora.
> **Luís:** Reviewer, pode subir. Financeiro, reenvia.
>
> *— diálogo ilustrativo: é o alvo, ainda não é o que o código faz*

A lógica por trás:

- **Cada lugar é um agente com memória própria.** A voz é do modelo de voz; o que ele sabe vem da sessão que sentou ali.
- **O garçom de conversa organiza a vez.** Se dois agentes tentam falar juntos, a fala de um fica guardada e é servida em seguida. Ninguém se atropela e nenhuma resposta se perde.
- **Você manda.** Sua fala tem prioridade e os agentes só agem quando você autoriza.
- **Quem senta é decidido na hora.** Você chama pra mesa só as sessões que importam praquele assunto.
- **Falar vira fazer.** Cada agente pode chamar as próprias funções a partir da conversa.

Este repositório é a fundação disso: a parte difícil de fazer várias vozes full-duplex dividirem uma sala sem virar bagunça. Isto é um **experimento**, não um produto. A graça está no painel da direita: quase toda decisão de como conduzir a conversa virou um controle que muda ao vivo, pra comparar metodologias com a sala rodando.

## O problema

Modelo de voz full-duplex ouve e fala ao mesmo tempo e **decide sozinho quando abrir a boca**. Com um modelo e um humano, ótimo. Com cinco na mesma sala, todo mundo responde junto, alguém responde por você e ninguém sabe de quem é a vez.

Não existe botão de “agora fala você”. O que existe é injetar contexto na sessão e controlar o que entra no mix. O experimento é descobrir o quanto dá pra dirigir uma conversa só com isso.

## Rodando

Precisa de Python 3.12+, [uv](https://docs.astral.sh/uv/) e fone de ouvido (com caixa de som o microfone devolve as vozes pra sala).

```bash
cp .env.example .env      # OPENAI_API_KEY e ANTHROPIC_API_KEY
uv run server.py          # http://localhost:7860
```

Sem chave nenhuma a sala abre em **modo simulação**: bipes no lugar das vozes, fila, mixer e front funcionando. Dá pra mexer em tudo sem gastar um centavo.

## Como funciona

```
navegador ⇄ WebRTC ou LiveKit ⇄ pipeline principal (Pipecat): mic → VAD → transcrição → [sala] → saída
                                                                              │
                                  mixer central · tick de 20 ms · PCM16 24 kHz│
                                                                              ▼
              player A: [ouvido → sessão GPT-Live → boca]      um pipeline por player
              player B: ...
```

| Peça | O que faz | Onde |
| --- | --- | --- |
| **Mixer** | Soma as vozes numa saída só e devolve a cada player o áudio da sala (seu mic + os outros, nunca a própria voz) | `room/room.py` |
| **Maestro** | Sabe quem está falando pela energia do áudio, guarda vez e fila, mede tudo | `room/room.py` |
| **Diretor** | Decide a fila. Claude Haiku lê a conversa e devolve quem fala a seguir | `room/director.py` |
| **Players** | Sessão GPT-Live por personagem, ou um simulador de bipes | `room/players.py` |
| **Front** | Palco, conversa com as decisões do maestro, painel de metodologia. Vanilla JS, sem build | `static/` |

## O que a gente descobriu quebrando a cara

- **A deixa funciona.** Uma instrução injetada na sessão (`session.instructions.append`) basta pra maioria dos turnos sair na ordem, sem mutar ninguém.
- **Avisar “agora quem fala é a Bia” faz outro player dizer “eu sou a Bia”.** Como instrução, o aviso de fila virava um papel a assumir. Como contexto silencioso (`thinking.append`) e endereçado pelo nome, o problema sumiu.
- **Dica de conteúdo atrapalha.** Quando o diretor escrevia o que o player devia dizer, o player obedecia à dica em vez do que tinha ouvido — incluindo se apresentar com o nome errado. Por padrão o diretor só escolhe *quem*; o *o quê* é do player.
- **O diretor não pode ter favorito.** Sem contagem de falas ele escolhia sempre a mesma personagem “por ser a mediadora”.
- **Silêncio é uma resposta válida.** Se você manda parar, a fila certa é a fila vazia.
- **Limite cego de “N bots seguidos” mata a conversa.** Trocamos por uma reavaliação: ou alguém tem algo em aberto, ou um bot te puxa de volta com uma pergunta.
- **A latência que sobra é do modelo de voz.** O diretor leva ~1,8 s, mas dá pra planejar o próximo enquanto o atual ainda fala. Os 1–2 s entre a deixa e a primeira sílaba não dá pra esconder.
- **Atropelo se resolve no mixer, não no prompt.** Quem fala fora da vez não é mutado: a fala fica guardada e toca quando a vez liberar.
- **Qualquer barulho seu derrubava quem estava falando.** Agora só uma fala sustentada tira a vez de um bot; risada e “aham” passam batido.

## Painel de metodologia

| Grupo | O que dá pra variar |
| --- | --- |
| **Quem controla a vez** | Modo livre ou dirigido · estratégia da fila (diretor LLM, leilão com um lance por player, menção, rodízio, aleatório) · modelo do diretor · profundidade da fila · replanejar a cada fala · planejar durante a fala |
| **Como a deixa chega** | Canal (`instructions`, `commentary`, `thinking`) · conteúdo (só “sua vez”, ordem, ordem + dica) · anunciar a fila pra todos · fala fora da vez (segura e toca depois, muta, deixa passar) |
| **Escuta e humano** | Bots ouvem o áudio da sala ou só a transcrição · humano tem prioridade · quanto falar pra cortar um bot · esperar o humano quando falam com ele |
| **Ritmo** | Tamanho da fala · pausa entre falas · silêncio que encerra a fala · timeout da vez · máximo por fala · máximo de bots seguidos · tema |

A sala aparece como uma mesa vista de cima: quem fala ganha um balão com a fala ao vivo, quem tem a vez fica sob a luz, a fila vira fichas numeradas e quem falou fora da vez levanta a mão. Embaixo ficam as métricas da rodada (latência do diretor, falas fora da vez, segundos de sobreposição, bots seguidos). Clicar num player dá a vez a ele na mão.

## Elenco

Três personagens ligados por padrão, dois no banco. Cada um tem idade, origem, jeito de falar e implicância com os outros — edite em **Metodologia → Elenco**.

| | Quem é |
| --- | --- |
| **Bia** | Produtora de eventos do Recife. Transforma qualquer assunto em plano. Promete demais. |
| **Téo** | Engenheiro paulistano cansado de modinha. Humor seco, “vai dar ruim”. |
| **Nina** | Astrofísica mineira que virou cientista de dados. Conta número como fofoca. |
| **Caio** | Ex-caminhoneiro gaúcho, dono de bar. Todo assunto vira causo. *(banco)* |
| **Lia** | Estudante de jornalismo carioca. Faz a pergunta que ninguém quer fazer. *(banco)* |

## Transporte: WebRTC direto ou LiveKit

- **WebRTC direto** (padrão): um navegador ligado no servidor.
- **LiveKit**: o servidor entra numa sala como participante e publica o mix. Vários humanos entram na mesma sala e se ouvem; para o maestro eles chegam mixados como um único “humano”.

```bash
livekit-server --dev      # ws://localhost:7880, chaves devkey/secret
```

Para LiveKit Cloud, defina `LIVEKIT_URL`, `LIVEKIT_API_KEY` e `LIVEKIT_API_SECRET` no `.env`.

## Quanto custa (spoiler: não é barato)

| Item | Preço |
| --- | --- |
| Sessão GPT-Live | US$ 0,05 por minuto, **por player** |
| Sala com 3 players | ~US$ 0,15 por minuto, ~US$ 9 por hora |
| Diretor (Claude Haiku) | Frações de centavo por decisão |

As sessões só existem enquanto a sala está aberta. O contador fica no topo da página e o histórico por sala em **Metodologia → Gastos**, gravado em `data/spend.json`.

**Curtiu e quer ver isso ir mais longe?** Cada rodada de teste sai do bolso. Se quiser bancar uma hora de sala, abre uma issue ou me chama — dou crédito aqui e conto o que a rodada ensinou.

## Limitações

- Detecção de fala dos players é por energia do áudio, com limiares fixos.
- Com LiveKit, o maestro não distingue um humano do outro.
- Sem fone, o eco das vozes entra pelo microfone e confunde o detector de voz.
- A transcrição do seu microfone não entra na conta de gastos.
- Testado em macOS com Chrome. Em outros ambientes, é por sua conta e risco.

## Feito com

[Pipecat](https://github.com/pipecat-ai/pipecat) · [GPT-Live](https://developers.openai.com/api/docs/guides/live) · [Claude](https://www.anthropic.com/claude) · [LiveKit](https://livekit.io) · FastAPI · vanilla JS
