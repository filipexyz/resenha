"""Estratégias de fila: quem fala a seguir.

`diretor` e `leilao` usam modelos rápidos da Anthropic; as demais são
heurísticas locais (servem de baseline e de fallback quando a API falha).
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
import unicodedata
from dataclasses import dataclass, field

import anthropic

from .spend import director_cost


@dataclass
class Plan:
    queue: list[dict]  # [{"id": ..., "hint": ...}]
    method: str
    reason: str = ""
    latency_ms: int = 0
    error: str | None = None
    extra: dict = field(default_factory=dict)


@dataclass
class PlanContext:
    players: list[dict]  # elegíveis: {"id","name","persona"}
    transcript: list[dict]  # [{"speaker","name","text"}], mais recente por último
    last_speaker: str | None  # id do player ou "human"
    human_name: str
    topic: str
    depth: int
    model: str
    allow_human: bool = False  # a fila pode começar por "human" (sala espera o humano)
    spoken: dict = field(default_factory=dict)  # id → nº de falas até agora
    recent_bots: list = field(default_factory=list)  # nomes das últimas IAs a falar
    streak: int = 0  # >0: já são N falas seguidas de IAs sem o humano — reavaliar


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFD", text.casefold())
    return "".join(c for c in text if unicodedata.category(c) != "Mn")


def addresses_human(ctx: PlanContext) -> bool:
    """A última fala (de um bot) cita o humano pelo nome?"""
    if not ctx.transcript:
        return False
    last = ctx.transcript[-1]
    return last["speaker"] != "human" and _fold(ctx.human_name) in _fold(last["text"])


def _transcript_text(ctx: PlanContext, limit: int = 14) -> str:
    lines = [f"{e['name']}: {e['text']}" for e in ctx.transcript[-limit:]]
    return "\n".join(lines) if lines else "(a conversa ainda não começou)"


class Director:
    def __init__(self) -> None:
        self._client: anthropic.AsyncAnthropic | None = None
        self._rr_last: str | None = None
        self.spent_usd = 0.0  # acumulado desde que o servidor subiu

    @property
    def has_key(self) -> bool:
        return bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"))

    def _get_client(self) -> anthropic.AsyncAnthropic:
        if self._client is None:
            self._client = anthropic.AsyncAnthropic()
        return self._client

    # ---------- heurísticas locais ----------

    def _round_robin(self, ctx: PlanContext, exclude_first: str | None = None) -> list[dict]:
        ids = [p["id"] for p in ctx.players]
        if not ids:
            return []
        anchor = ctx.last_speaker if ctx.last_speaker in ids else self._rr_last
        start = (ids.index(anchor) + 1) % len(ids) if anchor in ids else 0
        order = ids[start:] + ids[:start]
        if exclude_first and len(order) > 1 and order[0] == exclude_first:
            order = order[1:] + order[:1]
        return [{"id": pid, "hint": ""} for pid in order[: ctx.depth]]

    def _random(self, ctx: PlanContext) -> list[dict]:
        ids = [p["id"] for p in ctx.players]
        pool = [i for i in ids if i != ctx.last_speaker] or ids
        random.shuffle(pool)
        return [{"id": pid, "hint": ""} for pid in pool[: ctx.depth]]

    def _mention(self, ctx: PlanContext) -> tuple[list[dict], str]:
        mentioned: list[str] = []
        if ctx.transcript:
            last = ctx.transcript[-1]
            text = _fold(last["text"])
            for p in ctx.players:
                if p["id"] != last["speaker"] and _fold(p["name"]) in text:
                    mentioned.append(p["id"])
        rest = [i["id"] for i in self._round_robin(ctx) if i["id"] not in mentioned]
        rest += [p["id"] for p in ctx.players if p["id"] not in mentioned and p["id"] not in rest]
        order = (mentioned + rest)[: ctx.depth]
        reason = f"citados: {', '.join(mentioned)}" if mentioned else "ninguém citado → rodízio"
        return [{"id": pid, "hint": ""} for pid in order], reason

    # ---------- chamadas ao modelo ----------

    async def _ask_json(self, model: str, system: str, prompt: str, schema: dict) -> dict:
        kwargs: dict = {
            "model": model,
            "max_tokens": 2000,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
            "output_config": {
                "effort": "low",
                "format": {"type": "json_schema", "schema": schema},
            },
        }
        if model.startswith("claude-haiku"):
            # Decisão de fila é latência pura: sem thinking no Haiku.
            kwargs["thinking"] = {"type": "disabled"}
            kwargs["max_tokens"] = 500
        client = self._get_client().with_options(timeout=12.0, max_retries=0)
        response = await client.messages.create(**kwargs)
        self.spent_usd += director_cost(
            model, response.usage.input_tokens, response.usage.output_tokens
        )
        if response.stop_reason == "refusal":
            raise RuntimeError("o modelo recusou a decisão")
        if response.stop_reason == "max_tokens":
            raise RuntimeError("resposta truncada (max_tokens)")
        text = next(b.text for b in response.content if b.type == "text")
        return json.loads(text)

    async def _llm_director(self, ctx: PlanContext) -> tuple[list[dict], str]:
        ids = [p["id"] for p in ctx.players]
        choices = ids + (["human"] if ctx.allow_human else [])
        roster = "\n".join(f"- {p['id']}: {p['name']} — {p['persona']}" for p in ctx.players)
        last = "ninguém ainda"
        if ctx.last_speaker == "human":
            last = f"{ctx.human_name} (humano)"
        elif ctx.last_speaker:
            last = next((p["name"] for p in ctx.players if p["id"] == ctx.last_speaker), "?")
        system = (
            "Você é o diretor de cena de um bate-papo por voz em grupo, em tempo real. "
            "Sua única função é decidir a fila de quem fala a seguir entre os participantes IA.\n"
            "Regras, em ordem de prioridade:\n"
            "1. O humano manda. Leia a última fala dele ao pé da letra. Se ele pediu para "
            "alguém ficar quieto ou parar de falar, essa IA NÃO entra na fila. Se ele chamou "
            "alguém pelo nome, essa IA é a primeira. Se ele quer ouvir os outros, saber quem "
            "está na sala ou pediu que se apresentem, coloque na fila TODAS as IAs que ainda "
            "não falaram (cada uma só diz o nome e uma frase), sem repetir quem já falou. Se "
            "ele fez uma pergunta ao grupo todo (“vocês”, “cada um”, “todo mundo”, “o que "
            "acham”), coloque na fila TODAS as IAs, começando por quem tem menos falas, e "
            "tire só quem já respondeu a essa mesma pergunta.\n"
            "   Se ele pediu silêncio a todos, mandou parar ou claramente quer continuar "
            "falando (frase cortada no meio), devolva a fila VAZIA: ninguém fala e a sala "
            "espera ele.\n"
            "2. Rodízio de verdade: não escolha como primeira a IA que falou por último entre "
            "as IAs, a menos que o humano a tenha chamado pelo nome. Prefira quem tem menos "
            "falas. Nenhuma IA é porta-voz do grupo.\n"
            "3. Quem foi citado ou questionado por outra IA responde.\n"
            + (
                "4. Se a última fala foi de uma IA e foi dirigida ao humano (pergunta a ele ou "
                "o nome dele), o primeiro da fila DEVE ser o id \"human\": a sala espera ele "
                "responder e nenhuma IA responde no lugar dele. Use \"human\" só nesse caso, só "
                "na primeira posição, com dica vazia.\n"
                if ctx.allow_human
                else ""
            )
            + "Dicas: até 12 palavras, dizendo o que abordar, sem escrever a fala. Cada dica é "
            "lida só pela IA daquele id e tem que valer para ELA: nunca diga a uma IA para se "
            "apresentar com o nome de outra nem para responder por outra. Se a pergunta vale "
            "para qualquer um (“sabe teu nome?”), cada IA responde por si. Todos já se "
            "conhecem pelo nome: nunca sugira perguntar quem está na sala."
        )
        counts = ", ".join(f"{p['name']} {ctx.spoken.get(p['id'], 0)}" for p in ctx.players)
        recent = ", ".join(ctx.recent_bots) or "nenhuma"
        size = min(ctx.depth, len(ids))
        prompt = (
            f"Participantes IA (use os ids):\n{roster}\n\n"
            f"Humano na sala: {ctx.human_name}"
            + (" (id: human)" if ctx.allow_human else "")
            + f"\nTema: {ctx.topic or 'livre'}\n"
            f"Falas até agora: {counts}\n"
            f"Últimas IAs a falar (mais recente por último): {recent}\n"
            f"Último a falar: {last}\n\n"
            f"Conversa recente:\n{_transcript_text(ctx)}\n\n"
            f"Monte a fila em ordem de fala. Tamanho normal: {size}. Só passe disso (até "
            f"{len(ids)}) quando a regra 1 pedir que várias IAs falem em sequência."
        )
        if ctx.streak:
            prompt += (
                f"\n\nATENÇÃO: já são {ctx.streak} falas seguidas de IAs sem {ctx.human_name} "
                "falar. Reavalie pelo contexto e devolva UMA IA só:\n"
                "- se ficou algo em aberto entre as IAs (alguém foi questionado e não "
                "respondeu), essa IA responde;\n"
                f"- senão, é hora de trazer {ctx.human_name} de volta: escolha a IA mais "
                "adequada e, na dica, mande ela fazer a ele uma pergunta curta e concreta "
                "ligada ao que acabou de ser dito.\n"
                "Não devolva fila vazia aqui: a conversa não pode morrer no silêncio."
            )
        schema = {
            "type": "object",
            "properties": {
                "queue": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "enum": choices},
                            "hint": {"type": "string"},
                        },
                        "required": ["id", "hint"],
                        "additionalProperties": False,
                    },
                },
                "reason": {"type": "string"},
            },
            "required": ["queue", "reason"],
            "additionalProperties": False,
        }
        data = await self._ask_json(ctx.model, system, prompt, schema)
        queue: list[dict] = []
        for item in data.get("queue", []):
            if item.get("id") == "human" and queue:
                continue  # humano só faz sentido como o próximo
            if item.get("id") in choices and all(q["id"] != item["id"] for q in queue):
                queue.append({"id": item["id"], "hint": str(item.get("hint", ""))[:160]})
        return queue, str(data.get("reason", ""))[:200]  # fila vazia = silêncio pedido

    async def _one_bid(self, ctx: PlanContext, player: dict) -> dict:
        system = (
            f"Você é {player['name']}, participante de um bate-papo por voz em grupo. "
            f"Personalidade: {player['persona']}. "
            "Dê um lance de 0 a 10 dizendo o quanto você quer falar AGORA (10 = falaram "
            "diretamente com você ou você tem algo imperdível; 0 = nada a acrescentar). "
            "Se acabou de falar, dê lance baixo. Inclua uma dica curtíssima do que diria."
        )
        prompt = (
            f"Tema: {ctx.topic or 'livre'}\nHumano na sala: {ctx.human_name}\n\n"
            f"Conversa recente:\n{_transcript_text(ctx, 10)}\n\nSeu lance:"
        )
        schema = {
            "type": "object",
            "properties": {"bid": {"type": "integer"}, "hint": {"type": "string"}},
            "required": ["bid", "hint"],
            "additionalProperties": False,
        }
        data = await self._ask_json(ctx.model, system, prompt, schema)
        bid = max(0, min(10, int(data.get("bid", 0))))
        return {"id": player["id"], "bid": bid, "hint": str(data.get("hint", ""))[:160]}

    async def _auction(self, ctx: PlanContext) -> tuple[list[dict], str, dict]:
        results = await asyncio.gather(
            *(self._one_bid(ctx, p) for p in ctx.players), return_exceptions=True
        )
        bids = [r for r in results if isinstance(r, dict)]
        if not bids:
            first = next((r for r in results if isinstance(r, Exception)), None)
            raise first or RuntimeError("nenhum lance")
        for b in bids:
            # desempate aleatório e leve penalidade pra quem acabou de falar
            b["score"] = b["bid"] + random.random() * 0.5 - (3 if b["id"] == ctx.last_speaker else 0)
        bids.sort(key=lambda b: b["score"], reverse=True)
        names = {p["id"]: p["name"] for p in ctx.players}
        reason = "lances: " + ", ".join(f"{names[b['id']]} {b['bid']}" for b in bids)
        queue = [{"id": b["id"], "hint": b["hint"]} for b in bids[: ctx.depth]]
        return queue, reason, {"bids": {b["id"]: b["bid"] for b in bids}}

    # ---------- entrada única ----------

    async def plan(self, strategy: str, ctx: PlanContext) -> Plan:
        started = time.perf_counter()
        plan = Plan(queue=[], method=strategy)
        if not ctx.players:
            return plan
        try:
            if strategy in ("diretor", "leilao") and not self.has_key:
                raise RuntimeError("ANTHROPIC_API_KEY não configurada")
            if strategy == "round_robin":
                plan.queue = self._round_robin(ctx)
            elif strategy == "aleatorio":
                plan.queue = self._random(ctx)
            elif strategy == "mencao":
                plan.queue, plan.reason = self._mention(ctx)
            elif strategy == "leilao":
                plan.queue, plan.reason, plan.extra = await self._auction(ctx)
            else:
                plan.queue, plan.reason = await self._llm_director(ctx)
        except anthropic.AuthenticationError:
            plan.error = "ANTHROPIC_API_KEY ausente ou inválida"
        except anthropic.RateLimitError:
            plan.error = "rate limit da Anthropic"
        except anthropic.APIStatusError as e:
            plan.error = f"Anthropic {e.status_code}: {e.message}"[:200]
        except anthropic.APIConnectionError:
            plan.error = "falha de rede/timeout na Anthropic"
        except Exception as e:  # JSON inválido, recusa, falta de credencial, etc.
            plan.error = f"{type(e).__name__}: {e}"[:200]
        if plan.error:
            plan.queue = self._round_robin(ctx)
            plan.method = f"{strategy}→round_robin"
        # Estratégias sem LLM (e o fallback) não "entendem" a fala: usam o nome citado.
        llm_decided = strategy == "diretor" and not plan.error
        if ctx.allow_human and not llm_decided and addresses_human(ctx):
            plan.queue = ([{"id": "human", "hint": ""}] + plan.queue)[: max(ctx.depth, 1)]
            plan.reason = (f"{ctx.human_name} foi citado → vez dele. " + plan.reason).strip()
        # fila mais longa que o normal = sequência pedida (ex.: todos se apresentam):
        # a sala cumpre até o fim em vez de replanejar a cada fala
        plan.extra["sticky"] = len([q for q in plan.queue if q["id"] != "human"]) > ctx.depth
        bots = [q["id"] for q in plan.queue if q["id"] != "human"]
        if bots:
            self._rr_last = bots[0]
        plan.latency_ms = int((time.perf_counter() - started) * 1000)
        return plan
